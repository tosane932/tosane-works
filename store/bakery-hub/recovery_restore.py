"""暗号文から一時Docker DBへ復元し、G580の保護領域に結果を残す。"""

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
import time
from uuid import uuid4

import production_backup_guard as guard
import recovery
import recovery_snapshot


IMAGE = "postgres:18.6"
DOCKER = ("docker", "--host", "unix:///var/run/docker.sock")
PG_ROOT = "/var/lib/postgresql"
TARGET = "isolated_restore"
ACTIVITY_LABEL = "bakeryhub.recovery"
CONTAINER_ID = re.compile(r"[0-9a-f]{64}")
IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}")
TMPFS = {
    PG_ROOT: "rw,noexec,nosuid,nodev,size=512m,mode=0700,uid=999,gid=999",
    "/var/run/postgresql": "rw,noexec,nosuid,nodev,size=16m,mode=0775,uid=999,gid=999",
    "/tmp": "rw,noexec,nosuid,nodev,size=64m,mode=1777",
}
EMPTY_TARGET = """
SELECT json_build_object(
  'database', current_database(), 'major', current_setting('server_version_num')::integer / 10000,
  'socket', inet_server_addr() IS NULL, 'path', current_setting('data_directory'),
  'sessions', (SELECT count(*) FROM pg_stat_activity WHERE datname=current_database()),
  'empty', NOT EXISTS(SELECT FROM pg_namespace WHERE nspname !~ '^pg_'
                     AND nspname NOT IN ('public','information_schema'))
       AND NOT EXISTS(SELECT FROM pg_class WHERE relnamespace='public'::regnamespace)
);
"""


@dataclass(frozen=True)
class RestoreResult:
    backup_id: str
    status: str


def local_environment():
    return {key: value for key, value in os.environ.items() if not key.startswith(("PG", "DOCKER"))}


def docker(*args, timeout=25, input_text=None):
    result = subprocess.run([*DOCKER, *args], env=local_environment(), input=input_text,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            text=True, check=True, timeout=timeout)
    return result.stdout.strip()


def require_memory():
    swaps = Path("/proc/swaps").read_text().splitlines()
    available = re.search(r"^MemAvailable:\s+(\d+) kB", Path("/proc/meminfo").read_text(), re.MULTILINE)
    if len(swaps) != 1 or not swaps[0].startswith("Filename") or not available or int(available[1]) < 768 * 1024:
        raise recovery.RecoveryError(
            "restore_memory", "復元に必要なRAMまたはスワップの安全条件を満たしていません。",
            "復元前に既存のG580隔離復元手順でスワップ停止と768MiB以上の空きRAMを確認してください。",
        )


def verify_source(record):
    try:
        host = recovery.RENDER_HOST.fullmatch(record["host"])
        if not host or record["render_id"] != host[1] or not guard.SERVICE.fullmatch(record["service"]):
            raise ValueError
        before, after = record["before"], record["after"]
        fields = ("database", "address", "port", "postgres_major", "revision", "tls")
        if any(before[key] != after[key] for key in fields):
            raise ValueError
        if before["postgres_major"] != 18:
            raise recovery.RecoveryError("restore_version", "このバックアップのPostgreSQL版には対応していません。",
                                         "現行の隔離環境は18系専用です。対応版の復元手順を確認してください。")
        ipaddress.ip_address(before["address"])
        if (not guard.DATABASE.fullmatch(before["database"]) or type(before["port"]) is not int
                or not 1 <= before["port"] <= 65535 or before["tls"] is not True
                or not isinstance(before["revision"], str) or not before["revision"]):
            raise ValueError
        times = [datetime.fromisoformat(record[key]) for key in ("approval_at", "started_at", "finished_at")]
        if any(t.utcoffset() is None for t in times) or times != sorted(times):
            raise ValueError
        if "snapshot" in record:
            recovery_snapshot.validate_baseline(record["snapshot"], before["revision"])
        return before["revision"]
    except (KeyError, TypeError, ValueError):
        raise recovery.RecoveryError("restore_source", "取得元識別記録または同一時点の比較記録を確認できません。",
                                     "G580にある同じ世代の元の記録を確認してください。") from None


def inspect_container(container, label):
    data, = json.loads(docker("container", "inspect", container))
    host = data["HostConfig"]
    net = data["NetworkSettings"]
    if (data["Id"] != container or data["Config"]["Labels"].get(ACTIVITY_LABEL) != label
            or host["NetworkMode"] != "none" or set(net["Networks"]) != {"none"}
            or host["PortBindings"] or any((net.get("Ports") or {}).values())
            or host["Privileged"] or not host["ReadonlyRootfs"]
            or host["LogConfig"]["Type"] != "none" or host["Binds"]
            or set(host["Tmpfs"] or {}) != set(TMPFS)
            or any(m["Type"] != "tmpfs" or m["Destination"] not in TMPFS for m in data["Mounts"])):
        raise ValueError("Invalid restore sandbox")
    return data


def target_client(container):
    return ("exec", "-i", container, "psql", "-X", "-w", "-qAt", "-v", "ON_ERROR_STOP=1",
            "-h", "/var/run/postgresql", "-U", "postgres", "-d", TARGET)


def ensure_empty(container, label):
    inspect_container(container, label)
    data = json.loads(docker(*target_client(container), "-c", EMPTY_TARGET, timeout=5))
    if data != {"database": TARGET, "major": 18, "socket": True, "path": PG_ROOT + "/18/docker",
                "sessions": 1, "empty": True}:
        raise ValueError("Restore target is not the empty PostgreSQL 18 sandbox")


def remove_owned(label):
    try:
        found = docker("container", "ls", "-aq", "--no-trunc", "--filter", f"label={ACTIVITY_LABEL}={label}")
        for container in found.splitlines():
            data, = json.loads(docker("container", "inspect", container))
            if not CONTAINER_ID.fullmatch(container) or data["Config"]["Labels"].get(ACTIVITY_LABEL) != label:
                raise ValueError
            try:
                docker("container", "rm", "-fv", container)
            except subprocess.CalledProcessError:
                # --rm can remove it first as PostgreSQL shuts down.
                if docker("container", "ls", "-aq", "--filter", f"id={container}"):
                    raise
        if docker("container", "ls", "-aq", "--filter", f"label={ACTIVITY_LABEL}={label}"):
            raise ValueError
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        raise recovery.RecoveryError(
            "restore_cleanup", "隔離コンテナの後処理を確認できませんでした。",
            f"スワップを戻す前に、一時コンテナ bakeryhub-restore-{label} の停止・削除を確認してください。",
        ) from None


@contextmanager
def isolated_container():
    require_memory()
    try:
        image = docker("image", "inspect", "--format", "{{.Id}}", IMAGE)
        if not IMAGE_ID.fullmatch(image):
            raise ValueError
    except (OSError, ValueError, subprocess.SubprocessError):
        raise recovery.RecoveryError("restore_docker", "ローカルDockerまたは復元用イメージを確認できません。",
                                     f"Dockerを起動し、ローカルに {IMAGE} があることを確認してください。") from None

    label = uuid4().hex
    mounts = [arg for path, options in TMPFS.items() for arg in ("--tmpfs", f"{path}:{options}")]
    try:
        container = docker(
            "run", "-d", "--rm", "--pull=never", "--name", f"bakeryhub-restore-{label}",
            "--label", f"{ACTIVITY_LABEL}={label}", "--network", "none",
            "--read-only", "--log-driver", "none", "--user", "999:999", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges=true", *mounts,
            "--env", "POSTGRES_HOST_AUTH_METHOD=trust", "--env", f"POSTGRES_DB={TARGET}",
            "--entrypoint", "/usr/bin/timeout", image, "--signal=TERM", "--kill-after=15s", "40m",
            "docker-entrypoint.sh", "postgres", "-c", "listen_addresses=", "-c", "logging_collector=off",
        )
        if not CONTAINER_ID.fullmatch(container):
            raise ValueError("Invalid Docker container ID")
        inspect_container(container, label)
        deadline = time.monotonic() + 60
        while True:
            try:
                ensure_empty(container, label)
                break
            except subprocess.CalledProcessError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.5)
        yield container, label
    finally:
        remove_owned(label)


def restore_stream(container, label, archive, identity):
    require_memory()
    ensure_empty(container, label)
    guard.pipe_commands(
        ["age", "--decrypt", "--identity", str(identity), str(archive)],
        [*DOCKER, "exec", "-i", container, "pg_restore", "--single-transaction", "--exit-on-error",
         "--no-owner", "--no-acl", "-h", "/var/run/postgresql", "-U", "postgres", "-d", TARGET],
        env=local_environment(), timeout=900,
    )


def restore_backup(settings, backup_id, *, confirmed=False, notify=None):
    """実行前に選択世代と一時DBへの書き込みを確認した場合だけ復元する。"""
    if not confirmed or not backup_id:
        raise recovery.RecoveryError("restore_confirm", "隔離復元の実行が確認されていません。",
                                     "対象世代を選び、隔離環境への復元を確認してください。")
    notify = notify or (lambda stage, archive: None)
    try:
        folder = guard.backup_directory()
        with recovery.exclusive_backup(folder):
            archive, _, record = recovery.existing(folder, backup_id)
            return _verify(settings, folder, archive, record, notify)
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        raise recovery.RecoveryError("restore_storage", "G580の原本または復元結果を確認できません。",
                                     "保護された保存先の権限と空き容量を確認してください。") from None


def _verify(settings, folder, archive, record, notify):
    error = None
    report = {"status": "failed"}
    try:
        revision = verify_source(record)
        if guard.client_major("pg_restore") != 18:
            raise recovery.RecoveryError("restore_version", "PostgreSQLクライアントの版が一致しません。",
                                         "pg_restore 18系を使ってください。")
        require_memory()
        with recovery.mounted_usb(settings.usb, folder) as usb, recovery.usb_identity(usb) as identity:
            try:
                recovery.check_archive(archive, record["sha256"], identity, expected_source=record["before"])
            except (OSError, ValueError, subprocess.SubprocessError):
                raise recovery.RecoveryError("restore_archive", "SHA-256または完全復号が一致しません。",
                                             "G580原本、取得元記録、USB鍵を確認してください。") from None
            notify("archive_checked", archive.name)
            with isolated_container() as (container, label):
                notify("isolated_ready", archive.name)
                restore_stream(container, label, archive, identity)
                notify("restored", archive.name)
                actual = recovery_snapshot.parse_manifest(
                    docker(*target_client(container), "-f", "-", input_text=recovery_snapshot.isolated_sql(), timeout=900),
                )
                comparison, problems = recovery_snapshot.compare(record.get("snapshot"), actual, revision)
        report = {"status": ("failed" if problems else "matched" if comparison == "matched" else "validated"),
                  "comparison": comparison, "problems": problems, "isolated": actual}
    except recovery.RecoveryError as exc:
        error = exc
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        error = recovery.RecoveryError("restore_check", "隔離DBの作成・復元・整合性検証を完了できません。",
                                       "Docker、PostgreSQL 18、RAM、原本を確認してください。")
    if error:
        report.update(error=error.code)
    recovery.save_operation(folder, record, recovery.RESTORE_SUFFIX, report)
    if error:
        raise error
    if report["status"] == "failed":
        raise recovery.RecoveryError("restore_mismatch", "隔離復元の照合で不一致または異常が見つかりました。",
                                     "G580の同じ世代の .restore.json を確認してください。")
    notify("restore_checked", archive.name)
    return RestoreResult(archive.name, report["status"])
