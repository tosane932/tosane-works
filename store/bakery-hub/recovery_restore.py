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
import recovery_diagnostics as diagnostics
import recovery_postgres as postgres
import recovery_snapshot


IMAGE = "postgres:18.7"
DOCKER = ("docker", "--host", "unix:///var/run/docker.sock")
PG_ROOT = "/var/lib/postgresql"
TARGET = "isolated_restore"
INIT_SOCKET_PORT = "5432"
RESTORE_SOCKET_PORT = "5433"
RESTORE_APPLICATION = "bakeryhub_restore"
RESTORE_SQLSTATE = "/tmp/bakeryhub-restore-sqlstate"
RESTORE_SOURCE = "/tmp/bakeryhub-restore-source"
SOURCE_PATTERN = "|".join(re.escape(name) for name in sorted(diagnostics.BACKEND_FILES))
# Capture the first SQLSTATE and optional allowlisted source location from that
# backend. The PostgreSQL messages themselves do not reach the container log.
RESTORE_ENTRYPOINT = rf"""
exec docker-entrypoint.sh "$@" 2> >(
    umask 077
    state=
    backend=
    while IFS= read -r line; do
        if [[ -z $state &&
              $line =~ ^BAKERYHUB_SQLSTATE[[:space:]]{RESTORE_APPLICATION}[[:space:]]([0-9]+)[[:space:]]([A-Z0-9]{{5}})[[:space:]](ERROR|FATAL|PANIC): ]]; then
            backend=${{BASH_REMATCH[1]}}
            state=${{BASH_REMATCH[2]}}
            printf '%s\n' "$state" > {RESTORE_SQLSTATE}
        elif [[ -n $state && ! -e {RESTORE_SOURCE} &&
                $line =~ ^BAKERYHUB_SQLSTATE[[:space:]]{RESTORE_APPLICATION}[[:space:]]$backend[[:space:]]$state[[:space:]]LOCATION:[[:space:]]+[^,]+,[[:space:]]+({SOURCE_PATTERN}):([1-9][0-9]{{0,5}})$ ]]; then
            printf '%s:%s\n' "${{BASH_REMATCH[1]}}" "${{BASH_REMATCH[2]}}" > {RESTORE_SOURCE}
        fi
    done
)
"""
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
  'server_version_num', current_setting('server_version_num')::integer,
  'socket', inet_server_addr() IS NULL, 'path', current_setting('data_directory'),
  'port', current_setting('port'),
  'sessions', (SELECT count(*) FROM pg_stat_activity WHERE datname=current_database()),
  'empty', NOT EXISTS(SELECT FROM pg_namespace WHERE nspname !~ '^pg_'
                     AND nspname NOT IN ('public','information_schema'))
       AND NOT EXISTS(SELECT FROM pg_class WHERE relnamespace='public'::regnamespace)
);
"""
STAGE_LABELS = {
    "source_record": "取得元記録の検証", "client_version": "PostgreSQLクライアントの確認",
    "memory": "メモリ・スワップの確認", "usb": "USB・鍵の確認", "archive_verify": "原本の検証・復号",
    "container_prepare": "隔離DBの準備", "restore_preflight": "復元直前の隔離DB確認",
    "restore_compatibility": "隔離DBとアーカイブの互換性確認",
    "restore_stream": "隔離DBへの復元", "manifest_sql": "復元後の整合性検査",
    "manifest_compare": "取得時点と復元結果の照合", "cleanup": "隔離コンテナの後処理",
}


@dataclass(frozen=True)
class RestoreResult:
    backup_id: str
    status: str


class TargetCheckError(ValueError):
    def __init__(self, category):
        super().__init__("The isolated restore target did not pass its checks")
        self.category = category


def local_environment():
    env = {key: value for key, value in os.environ.items() if not key.startswith(("PG", "DOCKER"))}
    return env | {"LC_ALL": "C"}


def docker(*args, timeout=25, input_text=None):
    tool = "psql" if args[:2] == ("exec", "-i") else "docker"
    return diagnostics.run([*DOCKER, *args], tool=tool, env=local_environment(),
                           input_text=input_text, timeout=timeout)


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
        recovery.recorded_archive_versions(record)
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
        raise TargetCheckError("isolation_mismatch")
    return data


def target_client(container):
    return ("exec", "-i", container, "psql", "-X", "-w", "-qAt", "-v", "ON_ERROR_STOP=1", "-v", "VERBOSITY=verbose",
            "-h", "/var/run/postgresql", "-p", RESTORE_SOCKET_PORT, "-U", "postgres", "-d", TARGET)


def ensure_empty(container, label):
    image_id = inspect_container(container, label)["Image"]
    if not IMAGE_ID.fullmatch(image_id):
        raise TargetCheckError("target_image_unknown")
    data = json.loads(docker(*target_client(container), "-c", EMPTY_TARGET, timeout=5))
    number = data.pop("server_version_num", None) if isinstance(data, dict) else None
    if data != {"database": TARGET, "major": 18, "socket": True, "path": PG_ROOT + "/18/docker",
                "port": RESTORE_SOCKET_PORT, "sessions": 1, "empty": True}:
        category = "target_identity_mismatch"
        if isinstance(data, dict):
            if data.get("major") != 18:
                category = "target_version_mismatch"
            elif data.get("empty") is False:
                category = "target_not_empty"
            elif isinstance(data.get("sessions"), int) and data["sessions"] != 1:
                category = "target_sessions_unexpected"
        raise TargetCheckError(category)
    try:
        version = postgres.server_release(number)
        if postgres.release(version)[0] != postgres.SUPPORTED_MAJOR:
            raise ValueError
    except ValueError:
        raise TargetCheckError("target_version_mismatch") from None
    return {"image": IMAGE, "image_id": image_id, "server": version}


def check_restore_compatibility(archive_versions, runtime):
    source, dump = archive_versions["source_version"], archive_versions["pg_dump_version"]
    if postgres.release(runtime["pg_restore"])[0] != postgres.SUPPORTED_MAJOR:
        raise recovery.RecoveryError("restore_worker_version", "隔離イメージのpg_restoreが18系ではありません。",
                                     f"承認済みの {IMAGE} と、その実際のクライアント版を確認してください。")
    if (postgres.uses_legacy_attribute_dump(source, dump)
            and postgres.release(runtime["server"]) < postgres.ATTRIBUTE_VERSION_RELEASE):
        raise recovery.RecoveryError(
            "restore_pg_attver",
            f"取得元 {source}・pg_dump {dump} の原本は、隔離DB {runtime['server']} と既知の非互換があります。",
            f"暗号化原本を保持し、PostgreSQL 18.7以降に対応した隔離イメージで再試験してください（現在の指定: {IMAGE}）。",
        )


def remove_owned(label):
    try:
        found = docker("container", "ls", "-aq", "--no-trunc", "--filter", f"label={ACTIVITY_LABEL}={label}")
        for container in found.splitlines():
            data, = json.loads(docker("container", "inspect", container))
            if not CONTAINER_ID.fullmatch(container) or data["Config"]["Labels"].get(ACTIVITY_LABEL) != label:
                raise ValueError
            try:
                docker("container", "rm", "-fv", container)
            except (subprocess.CalledProcessError, diagnostics.CommandFailure):
                # --rm can remove it first as PostgreSQL shuts down.
                if docker("container", "ls", "-aq", "--filter", f"id={container}"):
                    raise
        if docker("container", "ls", "-aq", "--filter", f"label={ACTIVITY_LABEL}={label}"):
            raise ValueError
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as exc:
        raise recovery.RecoveryError(
            "restore_cleanup", "隔離コンテナの後処理を確認できませんでした。",
            f"スワップを戻す前に、一時コンテナ bakeryhub-restore-{label} の停止・削除を確認してください。",
        ) from (exc if isinstance(exc, diagnostics.CommandFailure) else None)


@contextmanager
def isolated_container():
    require_memory()
    try:
        image = docker("image", "inspect", "--format", "{{.Id}}", IMAGE)
        if not IMAGE_ID.fullmatch(image):
            raise ValueError
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise recovery.RecoveryError("restore_docker", "ローカルDockerまたは復元用イメージを確認できません。",
                                     f"Dockerを起動し、ローカルに {IMAGE} があることを確認してください。") from (
                                         exc if isinstance(exc, diagnostics.CommandFailure) else None)

    label = uuid4().hex
    mounts = [arg for path, options in TMPFS.items() for arg in ("--tmpfs", f"{path}:{options}")]
    try:
        container = docker(
            "run", "-d", "--rm", "--pull=never", "--name", f"bakeryhub-restore-{label}",
            "--label", f"{ACTIVITY_LABEL}={label}", "--network", "none",
            "--read-only", "--log-driver", "none", "--user", "999:999", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges=true", *mounts,
            "--env", "POSTGRES_HOST_AUTH_METHOD=trust", "--env", f"POSTGRES_DB={TARGET}",
            # The image appends PGPORT to the temporary init server's options.
            # Only the final postmaster owns the restore socket suffix.
            "--env", f"PGPORT={INIT_SOCKET_PORT}",
            "--entrypoint", "/usr/bin/timeout", image, "--signal=TERM", "--kill-after=15s", "40m",
            "/bin/bash", "-c", RESTORE_ENTRYPOINT, "bakeryhub-entrypoint", "postgres", "-p", RESTORE_SOCKET_PORT,
            "-c", "listen_addresses=", "-c", "logging_collector=off",
            "-c", f"log_line_prefix=BAKERYHUB_SQLSTATE %a %p %e ", "-c", "log_min_messages=error",
            "-c", "log_error_verbosity=verbose", "-c", "log_min_error_statement=panic", "-c", "lc_messages=C",
        )
        if not CONTAINER_ID.fullmatch(container):
            raise ValueError("Invalid Docker container ID")
        inspect_container(container, label)
        deadline = time.monotonic() + 60
        while True:
            try:
                ensure_empty(container, label)
                break
            except diagnostics.CommandFailure:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.5)
        yield container, label
    except BaseException as original:
        try:
            remove_owned(label)
        except recovery.RecoveryError as cleanup:
            cleanup.operation_error = original
            raise
        raise
    else:
        remove_owned(label)


def restore_stream(container, label, archive, identity):
    try:
        require_memory()
        ensure_empty(container, label)
    except (recovery.RecoveryError, OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as exc:
        exc.restore_stage = "restore_preflight"
        raise
    try:
        # pg_restore emits the phase and TOC ID at INFO level only.
        # The diagnostic filter discards the verbose progress and object names.
        diagnostics.restore_pipe(
            ["age", "--decrypt", "--identity", str(identity), str(archive)],
            [*DOCKER, "exec", "-i", "--env", f"PGAPPNAME={RESTORE_APPLICATION}", "--env", "LC_ALL=C",
             container, "pg_restore", "--verbose",
             "--single-transaction", "--exit-on-error", "--no-owner", "--no-acl",
             "-h", "/var/run/postgresql", "-p", RESTORE_SOCKET_PORT, "-U", "postgres", "-d", TARGET],
            env=local_environment(), timeout=900,
        )
    except diagnostics.CommandFailure as exc:
        if any(item.tool == "pg_restore" and item.exit_code is not None for item in exc.commands):
            state, source = restore_backend_error(container)
            if state:
                raise diagnostics.restore_sql_failure(exc, state, source) from None
        raise


def restore_backend_error(container):
    # The stderr filter may finish just after pg_restore exits.
    state = None
    for attempt in range(4):
        if attempt:
            time.sleep(0.1)
        try:
            output = docker("exec", container, "/bin/bash", "-c", (
                f"if test -s {RESTORE_SQLSTATE}; then cat {RESTORE_SQLSTATE}; fi\n"
                f"if test -s {RESTORE_SOURCE}; then cat {RESTORE_SOURCE}; fi"
            ), timeout=2).splitlines()
        except (ValueError, OSError, subprocess.SubprocessError):
            break
        if output and output[0] in diagnostics.SQLSTATES:
            state = output[0]
            if len(output) == 2:
                return state, output[1]
    return state, None


def verify_archive(archive, record, identity):
    deadline = time.monotonic() + 900
    versions = {}

    def observed_pipe(producer, consumer, **kwargs):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise diagnostics.CommandFailure(diagnostics.CommandStatus("pg_restore", None, "timeout"))
        result = diagnostics.restore_pipe(producer, consumer, env=local_environment(), timeout=remaining, **kwargs)
        if kwargs.get("capture"):
            versions.update(diagnostics.archive_versions(result))
        return result

    guard.verify_encrypted_archive(archive, identity, record["sha256"], pipe=observed_pipe,
                                   expected_major=record["before"]["postgres_major"],
                                   expected_database=record["before"]["database"],
                                   expected_versions=recovery.recorded_archive_versions(record))
    try:
        if any(postgres.release(versions[key])[0] != postgres.SUPPORTED_MAJOR
               for key in ("source_version", "pg_dump_version")):
            raise ValueError
    except (ValueError, KeyError):
        raise guard.ArchiveValidationError("archive_version_unknown", "Could not confirm PostgreSQL 18 archive releases") from None
    return versions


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
    versions = {}
    runtime = {}
    report = {"status": "failed"}
    stage = "source_record"
    try:
        revision = verify_source(record)
        stage = "client_version"
        runtime["local_pg_restore"] = recovery.local_client_release("pg_restore", env=local_environment())
        if postgres.release(runtime["local_pg_restore"])[0] != postgres.SUPPORTED_MAJOR:
            raise recovery.RecoveryError("restore_version", "PostgreSQLクライアントの版が一致しません。",
                                         "pg_restore 18系を使ってください。")
        stage = "memory"
        require_memory()
        stage = "usb"
        with recovery.mounted_usb(settings.usb, folder) as usb, recovery.usb_identity(usb) as identity:
            stage = "archive_verify"
            try:
                versions = verify_archive(archive, record, identity)
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                if isinstance(exc, guard.ArchiveValidationError) and exc.category in {
                    "archive_version_mismatch", "archive_version_unknown",
                }:
                    raise recovery.RecoveryError(
                        "restore_archive_version", "原本と取得元記録のPostgreSQL版を確認できません。",
                        "同じ世代の原本と取得元記録を確認してください。対応版の取得手順を運用ガイドで確認できます。",
                    ) from exc
                raise recovery.RecoveryError("restore_archive", "SHA-256または完全復号が一致しません。",
                                             "G580原本、取得元記録、USB鍵を確認してください。") from (
                                                 exc if isinstance(exc, (diagnostics.CommandFailure,
                                                                        guard.ArchiveValidationError)) else None)
            notify("archive_checked", archive.name)
            stage = "container_prepare"
            with isolated_container() as (container, label):
                stage = "restore_compatibility"
                runtime.update(ensure_empty(container, label))
                runtime["pg_restore"] = postgres.client_release(
                    "pg_restore", docker("exec", container, "pg_restore", "--version", timeout=5),
                )
                check_restore_compatibility(versions, runtime)
                notify("isolated_ready", archive.name)
                stage = "restore_stream"
                restore_stream(container, label, archive, identity)
                notify("restored", archive.name)
                stage = "manifest_sql"
                baseline = record.get("snapshot")
                algorithm = baseline["algorithm"] if baseline else recovery_snapshot.ALGORITHM
                actual = recovery_snapshot.parse_manifest(
                    docker(*target_client(container), "-f", "-",
                           input_text=recovery_snapshot.isolated_sql(algorithm), timeout=900),
                    algorithm,
                )
                stage = "manifest_compare"
                comparison, problems = recovery_snapshot.compare(baseline, actual, revision)
                stage = "cleanup"
        report = {"status": ("failed" if problems else "matched" if comparison == "matched" else "validated"),
                  "comparison": comparison, "problems": problems, "isolated": actual}
    except recovery.RecoveryError as exc:
        error = exc
        if error.code == "restore_cleanup":
            original = getattr(exc, "operation_error", None)
            if original is not None:
                report["previous_failure"] = failure_details(stage, original)
            stage = "cleanup"
        report["diagnostic"] = failure_details(stage, exc)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        detail = failure_details(stage, exc)
        report["diagnostic"] = detail
        error = recovery.RecoveryError("restore_check", f"{STAGE_LABELS[detail['stage']]}で停止しました。",
                                       "同じ世代の .restore.json で工程・分類・終了コードを確認してください。")
    if error is None and report["status"] == "failed":
        error = recovery.RecoveryError("restore_mismatch", "隔離復元の照合で不一致または異常が見つかりました。",
                                       "G580の同じ世代の .restore.json を確認してください。")
        report["diagnostic"] = diagnostics.diagnostic("manifest_compare", None, "mismatch")
    if error:
        report["error"] = error.code
    if versions:
        report["archive_versions"] = versions
    if runtime:
        report["restore_versions"] = runtime
    recovery.save_operation(folder, record, recovery.RESTORE_SUFFIX, report)
    if error:
        error.restore_diagnostic = {key: report[key] for key in
                                    ("status", "error", "diagnostic", "previous_failure", "archive_versions",
                                     "restore_versions")
                                    if key in report}
        raise error
    notify("restore_checked", archive.name)
    return RestoreResult(archive.name, report["status"])


def failure_details(stage, error):
    stage = getattr(error, "restore_stage", stage)
    failure = error.__cause__ if isinstance(error.__cause__, (diagnostics.CommandFailure,
                                                            guard.ArchiveValidationError)) else error
    fallback = error.code if isinstance(error, recovery.RecoveryError) else "precondition_or_output_invalid"
    if isinstance(failure, (guard.ArchiveValidationError, TargetCheckError)):
        fallback = failure.category
    elif isinstance(failure, subprocess.CalledProcessError) and stage == "client_version":
        failure = diagnostics.CommandFailure(diagnostics.CommandStatus("pg_restore", failure.returncode,
                                                                       "command_failed"))
    return diagnostics.diagnostic(stage, failure, fallback)
