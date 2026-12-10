"""Bakery Hub Recovery のバックアップ処理。画面表示と承認の入力は呼出側で行う。"""

import configparser
from contextlib import contextmanager
import ctypes
from dataclasses import dataclass
from datetime import datetime
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
from zoneinfo import ZoneInfo

import production_backup_guard as guard
import recovery_postgres as postgres
import recovery_snapshot


GUARD_SCRIPT = Path(guard.__file__).resolve()
JST = ZoneInfo("Asia/Tokyo")
RENDER_HOST = re.compile(r"(dpg-[a-z0-9]+-[a-z0-9]+)\.[a-z0-9-]+-postgres\.render\.com")
SHA256 = re.compile(r"[a-f0-9]{64}")
BACKUP_OUTPUT = re.compile(r"ENCRYPTED: (.+); size=(\d+) bytes; SHA-256=([a-f0-9]{64}); .+")
IDENTITY_NAME = "bakeryhub-age-identity.txt"
RECIPIENT_NAME = "bakeryhub-age-recipient.txt"
RECORD_SUFFIX = ".source.json"
USB_SUFFIX = ".usb.json"
RESTORE_SUFFIX = ".restore.json"
PROGRESS = {
    "source_checked": "取得元を確認しました。",
    "captured": "暗号化原本と取得元記録をG580に保存しました。",
    "verified": "SHA-256と完全復号を確認しました。",
    "copied": "USBへ保存し、原本と取得元記録の再読取照合が一致しました。",
    "archive_checked": "取得元記録、SHA-256、完全復号を確認しました。",
    "isolated_ready": "書き込み先を隔離DBに限定しました。",
    "restored": "隔離DBに復元しました。",
    "restore_checked": "表・データ指紋・制約を検証し、結果を保存しました。",
}
SOURCE_QUERY = """
BEGIN READ ONLY;
SELECT json_build_object(
    'database', current_database(),
    'address', host(inet_server_addr()),
    'port', inet_server_port(),
    'postgres_major', current_setting('server_version_num')::integer / 10000,
    'server_version_num', current_setting('server_version_num')::integer,
    'read_only', current_setting('transaction_read_only')::boolean,
    'revision', (SELECT version_num FROM public.alembic_version),
    'tls', (SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid()),
    'observed_at', statement_timestamp()
);
COMMIT;
"""


@dataclass(frozen=True)
class Settings:
    config: Path
    usb: Path

    @classmethod
    def for_g580(cls, config=None):
        try:
            folder = (Path.home() / ".config/bakeryhub" if config is None
                      else Path(config).expanduser().absolute())
        except (OSError, RuntimeError, ValueError):
            raise RecoveryError("config_path", "接続設定ディレクトリを特定できません。",
                                "既存の設定ディレクトリを指定してください。") from None
        return cls(folder, Path("/media/tosane/BakeryHub-Key"))

    @property
    def approval(self):
        return self.config / "recovery-source.json"


@dataclass(frozen=True)
class Source:
    service: str
    database: str
    host: str
    render_id: str
    config_sha256: str


@dataclass(frozen=True)
class BackupResult:
    backup_id: str


@dataclass(frozen=True)
class BackupSummary:
    backup_id: str
    acquired_at: datetime
    usb_at: datetime | None = None
    restore_status: str | None = None


class RecoveryError(Exception):
    def __init__(self, code, message, remedy, backup_id=None):
        super().__init__(message)
        self.code = code
        self.remedy = remedy
        self.backup_id = backup_id


def now():
    return datetime.now(JST).isoformat(timespec="seconds")


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")


def read_private_json(path, max_size=64 * 1024):
    path = guard.private_file(path)
    if path.stat().st_size > max_size:
        raise ValueError("Recovery metadata is too large")
    return json.loads(path.read_bytes())


def save_private_json(path, payload, *, replace=False):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".recovery-", delete=False) as sink:
        temp = Path(sink.name)
        try:
            sink.write(json_bytes(payload))
            sink.flush()
            os.fsync(sink.fileno())
            if replace:
                os.replace(temp, path)
            else:
                os.link(temp, path)
            sync_directory(path.parent)
        finally:
            temp.unlink(missing_ok=True)


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def source_configuration(settings, service):
    try:
        guard.private_directory(settings.config)
        path = guard.private_file(settings.config / "pg_service.conf")
        guard.private_file(settings.config / "pgpass")
        config = configparser.ConfigParser(interpolation=None)
        with path.open(encoding="utf-8") as stream:
            config.read_file(stream)
        if config.defaults() or not guard.SERVICE.fullmatch(service):
            raise ValueError
        record = dict(config[service])
        host = record.get("host", "")
        match = RENDER_HOST.fullmatch(host)
        database = record.get("dbname", "")
        if not match or not guard.DATABASE.fullmatch(database) or not record.get("user"):
            raise ValueError
        if (record.get("port", "5432") != "5432" or record.get("sslmode") != "verify-full"
                or record.keys() & {"password", "passfile", "service", "hostaddr"}
                or record.get("options", "-c default_transaction_read_only=on")
                != "-c default_transaction_read_only=on"
                or any("\n" in value or "\r" in value for value in record.values())):
            raise ValueError
        record["options"] = "-c default_transaction_read_only=on"
    except (OSError, KeyError, ValueError, configparser.Error):
        raise RecoveryError(
            "source_config", "接続設定から有効なRender PostgreSQLを特定できません。",
            "pg_service.conf と pgpass の権限、service名、外部ホスト、sslmode=verify-full を確認してください。",
        ) from None
    digest = hashlib.sha256(json_bytes(record)).hexdigest()
    return Source(service, database, host, match.group(1), digest), record


def inspect_source(settings, service):
    """承認画面に表示できる、資格情報を含まない候補を返す。"""
    return source_configuration(settings, service)[0]


def approve_source(settings, source, confirmation):
    """管理画面での人による照合後にだけ、既存設定をローカルで承認する。"""
    actual = inspect_source(settings, source.service)
    if confirmation != source.database or actual != source:
        raise RecoveryError("source_approval", "取得元を承認できません。",
                            "表示したDB名とRenderのWeb接続先を確認し、承認をやり直してください。")
    if settings.approval.exists() or settings.approval.is_symlink():
        guard.private_file(settings.approval)
    save_private_json(settings.approval, {"source": vars(source), "approved_at": now()},
                      replace=True)


def _approved_profile(settings):
    try:
        guard.private_directory(settings.config)
        approval = read_private_json(settings.approval)
        source = Source(**approval["source"])
        approved_at = datetime.fromisoformat(approval["approved_at"])
        if not isinstance(source.service, str) or approved_at.utcoffset() is None:
            raise ValueError
    except (OSError, KeyError, ValueError, TypeError):
        raise RecoveryError("source_approval", "承認済みの取得元がありません。",
                            "Render管理画面で接続先を照合し、approve-source を実行してください。") from None
    actual, record = source_configuration(settings, source.service)
    if source != actual:
        raise RecoveryError("source_changed", "承認後に取得元の接続設定が変わりました。",
                            "Render管理画面で現在の接続先を確認し、approve-source で再承認してください。")
    return source, approval["approved_at"], record


def approved_source(settings):
    """現在のローカル承認を照合する。DB接続や設定ファイルの作成は行わない。"""
    source, _, _ = _approved_profile(settings)
    return source


def desktop_selection(base):
    """戻り値の承認情報は起動中の表示・操作における照合基準。"""
    path = base.config / "recovery-desktop.json"
    if not os.path.lexists(path):
        return base, None
    try:
        guard.private_directory(base.config)
        record = read_private_json(path)
        if record["version"] != 1 or not Path(record["config"]).is_absolute():
            raise ValueError
        return Settings(Path(record["config"]), base.usb), Source(**record["source"])
    except (OSError, ValueError, TypeError, KeyError):
        raise RecoveryError("desktop_selection", "保存したデスクトップ設定を確認できません。",
                            "--config-dir で既存の設定を指定し、内容を確認してください。") from None


def remember_desktop_selection(base, settings, displayed):
    if approved_source(settings) != displayed:
        raise RecoveryError("source_changed", "画面表示後に承認済みの取得元が変わりました。",
                            "取得元を確認してから選び直してください。")
    try:
        base.config.mkdir(parents=True, mode=0o700, exist_ok=True)
        guard.private_directory(base.config)
        path = base.config / "recovery-desktop.json"
        if os.path.lexists(path):
            guard.private_file(path)
        save_private_json(path, {"version": 1, "config": str(settings.config),
                                 "source": vars(displayed)}, replace=True)
    except (OSError, ValueError):
        raise RecoveryError("desktop_selection", "次回の接続設定を保存できません。",
                            "設定ディレクトリの所有者と権限を確認してください。") from None


@contextmanager
def approved_connection(settings):
    source, approved_at, record = _approved_profile(settings)
    with service_connection(settings.config, source.service, record) as env:
        yield source, approved_at, env


@contextmanager
def service_connection(directory, name, record):
    # この取得中だけ検証済みの設定を固定する。パスワードは既存の pgpass を使う。
    config = configparser.ConfigParser(interpolation=None)
    config[name] = record
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory,
                                     prefix=".recovery-service-") as service:
        # libpq のサービスファイルでは接続オプション名の直後に = が必要。
        config.write(service, space_around_delimiters=False)
        service.flush()
        env = {key: value for key, value in os.environ.items() if not key.startswith("PG")}
        env.update(PGSERVICEFILE=service.name, PGPASSFILE=str(directory / "pgpass"),
                   PGCONNECT_TIMEOUT="10", PGSSLROOTCERT="/etc/ssl/certs/ca-certificates.crt")
        yield env


def run(command, *, env=None, timeout):
    # タイムアウトと中断で既存ガードの子（pg_dump / age 等）も終了させる。
    with subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, text=True, start_new_session=True) as process:
        try:
            output, _ = process.communicate(timeout=timeout)
        except (subprocess.TimeoutExpired, KeyboardInterrupt):
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.communicate()
            raise
        if process.returncode:
            raise subprocess.CalledProcessError(process.returncode, command)
        return output.strip()


def live_identity(source, env):
    try:
        output = run(["psql", "-X", "-w", "-Aqt", "-v", "ON_ERROR_STOP=1",
                      "--dbname", f"service={source.service}", "-c", SOURCE_QUERY],
                     env=env, timeout=25)
        data = json.loads(output)
        version = postgres.server_release(data.pop("server_version_num"))
        if (data["database"] != source.database or data["postgres_major"] != postgres.SUPPORTED_MAJOR
                or postgres.release(version)[0] != data["postgres_major"] or data["read_only"] is not True
                or data["tls"] is not True or not data["address"] or not data["port"]
                or not data["revision"]):
            raise ValueError
        return data | {"postgres_version": version}
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError):
        raise RecoveryError("source_connection", "取得元のDB名・読み取り専用・TLS・PG18・Alembicを確認できません。",
                            "Renderの稼働状況、G580の許可IP、CA証明書、DBの読み取り権限を確認してください。") from None


def local_client_release(tool, *, env=None):
    return postgres.client_release(tool, run([tool, "--version"], env=env, timeout=10))


def capture_versions(source_version, env):
    try:
        versions = {tool: local_client_release(tool, env=env) for tool in ("psql", "pg_dump", "pg_restore")}
        if any(postgres.release(versions[tool])[0] != postgres.SUPPORTED_MAJOR for tool in ("pg_dump", "pg_restore")):
            raise ValueError
    except (OSError, ValueError, subprocess.SubprocessError):
        raise RecoveryError("backup_client_version", "ローカルのPostgreSQLツールの版を確認できません。",
                            "psqlの版と、pg_dump・pg_restore が18系であることを確認してください。") from None
    if postgres.uses_legacy_attribute_dump(source_version, versions["pg_dump"]):
        raise RecoveryError("backup_pg_attver",
                            f"取得元 {source_version} と pg_dump {versions['pg_dump']} は既知の非互換があります。",
                            "G580のpg_dumpを18.7以降の18系に更新・確認してから、新規取得をやり直してください。")
    return versions


def recorded_archive_versions(record):
    before, after = record["before"], record["after"]
    if "tools" not in record and all("postgres_version" not in item for item in (before, after)):
        return {}  # Existing receipts have the original major-only schema.
    source, tools = before["postgres_version"], record["tools"]
    if (source != after["postgres_version"] or postgres.release(source)[0] != before["postgres_major"]
            or not all(item.get("read_only") is True for item in (before, after))):
        raise ValueError("Invalid PostgreSQL capture provenance")
    postgres.release(tools["psql"])
    if any(postgres.release(tools[tool])[0] != postgres.SUPPORTED_MAJOR for tool in ("pg_dump", "pg_restore")):
        raise ValueError("Invalid recorded PostgreSQL client release")
    return {"source_version": source, "pg_dump_version": tools["pg_dump"]}


@contextmanager
def exclusive_backup(folder):
    with open(folder / ".recovery.lock", "a", opener=lambda p, flags:
              os.open(p, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)) as lock:
        guard.private_file(Path(lock.name))
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RecoveryError("busy", "別のバックアップ処理が進行中です。",
                                "先の処理が終了してから再実行してください。") from None
        yield


def acquire(settings, folder, notify, expected_source=None):
    with approved_connection(settings) as (source, approved_at, env):
        if expected_source is not None and source != expected_source:
            raise RecoveryError("source_changed", "画面表示後に承認済みの取得元が変わりました。",
                                "表示を更新し、取得元のDBを確認してください。")
        before = live_identity(source, env)
        tools = capture_versions(before["postgres_version"], env)
        notify("source_checked", None)
        start = now()
        try:
            with recovery_snapshot.capture(source.service, env, run) as (token, snapshot):
                recovery_snapshot.validate_baseline(snapshot, before["revision"])
                if len(json_bytes(snapshot)) > 56 * 1024:
                    raise ValueError("Snapshot metadata exceeds the protected receipt limit")
                output = run([sys.executable, str(GUARD_SCRIPT), "backup-encrypted",
                              "--source-service", source.service, "--source-database", source.database,
                              "--confirm-source", source.database, "--web-db-match-confirmed",
                              "--recipient-file", str(folder.parent / "keys" / RECIPIENT_NAME),
                              "--snapshot", token], env=env, timeout=900)
            match = BACKUP_OUTPUT.fullmatch(output)
            if not match:
                raise ValueError
            path, size, digest = match.groups()
            archive = Path(path)
            if (archive.parent != folder or not guard.ENCRYPTED_NAME.fullmatch(archive.name)
                    or guard.private_file(archive).stat().st_size != int(size)
                    or int(size) <= 0):
                raise ValueError
        except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
            raise RecoveryError("dump", "同一時点の照合記録または暗号化取得の完了を確認できません。",
                                "接続、保存先の権限・空き容量、pg_dump 18、age公開鍵を確認してください。") from None
        try:
            after = live_identity(source, env)
            checks = ("database", "address", "port", "postgres_major", "postgres_version", "revision")
            if any(before[key] != after[key] for key in checks):
                raise ValueError
        except (RecoveryError, KeyError, ValueError):
            raise RecoveryError("source_unconfirmed", "暗号化原本の取得後に取得元の一致を確認できません。",
                                "G580の原本を保持し、接続先を確認してから新たに取得してください。") from None
    record = {"version": 1, "backup_id": archive.name, "size": int(size), "sha256": digest,
              "service": source.service, "host": source.host, "render_id": source.render_id,
              "approval_at": approved_at, "started_at": start, "finished_at": now(),
              "before": before, "after": after, "tools": tools, "snapshot": snapshot}
    receipt = folder / (archive.name + RECORD_SUFFIX)
    try:
        save_private_json(receipt, record)
    except OSError:
        raise RecoveryError("record", "暗号化原本は残りましたが、取得元記録を保存できません。",
                            "G580の空き容量と権限を確認し、原本を保持してください。") from None
    notify("captured", archive.name)
    return archive, receipt, record


def existing(folder, backup_id):
    if backup_id is None:
        receipts = sorted(folder.glob("*.dump.age" + RECORD_SUFFIX))
        backup_id = receipts[-1].name.removesuffix(RECORD_SUFFIX) if receipts else ""
    if not guard.ENCRYPTED_NAME.fullmatch(backup_id):
        raise RecoveryError("archive_id", "再開できるバックアップが見つかりません。",
                            "Phase 1で取得したバックアップIDを確認してください。")
    archive = folder / backup_id
    receipt = folder / (backup_id + RECORD_SUFFIX)
    try:
        record = read_private_json(receipt)
        if (record["version"] != 1 or record["backup_id"] != backup_id
                or not SHA256.fullmatch(record["sha256"]) or type(record["size"]) is not int
                or record["size"] <= 0 or guard.private_file(archive).stat().st_size != record["size"]):
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError):
        raise RecoveryError("archive_record", "原本と取得元記録を確認できません。",
                            "G580の暗号化原本と取得元記録を同じ世代で照合してください。") from None
    return archive, receipt, record


def backup_catalog():
    """再開候補を取得日時の降順で返す。完全復号とSHA-256照合は再開時に行う。"""
    try:
        folder = guard.backup_directory()
    except (OSError, ValueError):
        raise RecoveryError("local_storage", "G580の保護された保存先を使用できません。",
                            "BakeryHub-Backup の所有者、権限を確認してください。") from None
    backups = []
    for receipt in folder.glob("*.dump.age" + RECORD_SUFFIX):
        backup_id = receipt.name.removesuffix(RECORD_SUFFIX)
        try:
            _, _, record = existing(folder, backup_id)
            timestamp = datetime.fromisoformat(record["finished_at"])
            if timestamp.utcoffset() is None:
                continue
        except (RecoveryError, KeyError, TypeError, ValueError):
            continue
        usb = operation_record(folder, record, USB_SUFFIX)
        restore = operation_record(folder, record, RESTORE_SUFFIX)
        usb_at = datetime.fromisoformat(usb["finished_at"]).astimezone(JST) if usb else None
        backups.append(BackupSummary(backup_id, timestamp.astimezone(JST), usb_at,
                                     restore.get("status") if restore else None))
    return sorted(backups, key=lambda backup: (backup.acquired_at, backup.backup_id), reverse=True)


def operation_record(folder, record, suffix):
    try:
        path = folder / (record["backup_id"] + suffix)
        result = read_private_json(path, max_size=1024 * 1024)
        if ((result["backup_id"], result["sha256"]) != (record["backup_id"], record["sha256"])
                or datetime.fromisoformat(result["finished_at"]).utcoffset() is None):
            return None
        return result
    except (OSError, ValueError, TypeError, KeyError):
        return None


def save_operation(folder, record, suffix, report):
    path = folder / (record["backup_id"] + suffix)
    if os.path.lexists(path):
        guard.private_file(path)
    save_private_json(path, {"version": 1, "backup_id": record["backup_id"], "sha256": record["sha256"],
                             "finished_at": now(), **report}, replace=True)


def open_directory(name, *, parent=None):
    return os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)


@contextmanager
def mounted_usb(path, folder):
    if not os.path.ismount(path):
        raise RecoveryError("usb_missing", "BakeryHub-Keyが接続・アンロックされていません。",
                            "既存の暗号化USBを接続し、アンロックしてください。")
    fd = open_directory(path)
    try:
        device = os.fstat(fd).st_dev
        if (not os.path.ismount(path) or path.stat().st_dev != device
                or device == folder.stat().st_dev):
            raise RecoveryError("usb_device", "USBとG580の保存先を区別できません。",
                                "BakeryHub-Keyのマウント状態を確認してください。")
        yield fd
    finally:
        os.close(fd)


def check_usb(settings):
    """同じマウントガードでUSBの接続だけを確認する。鍵やアーカイブは読まない。"""
    try:
        with mounted_usb(settings.usb, guard.backup_directory()):
            pass
    except (OSError, ValueError):
        raise RecoveryError("usb_status", "USBまたはG580の保存先を確認できません。",
                            "接続、アンロック、保存先の権限を確認してください。") from None


@contextmanager
def usb_identity(usb):
    # マウント済みのディレクトリFDから鍵を開き、途中で別の媒体へ切り替えない。
    fd = open_directory("keys", parent=usb)
    try:
        if os.fstat(fd).st_dev != os.fstat(usb).st_dev:
            raise ValueError("Key folder is another filesystem")
        yield guard.private_file(Path(f"/proc/{os.getpid()}/fd/{fd}") / IDENTITY_NAME)
    finally:
        os.close(fd)


def check_archive(archive, digest, identity, *, expected_source=None, expected_versions=None):
    command = [sys.executable, str(GUARD_SCRIPT), "verify-encrypted", "--identity-file", str(identity)]
    if expected_source:
        command.extend(["--expected-major", str(expected_source["postgres_major"]),
                        "--expected-database", expected_source["database"]])
    if expected_versions:
        command.extend(["--expected-source-version", expected_versions["source_version"],
                        "--expected-pg-dump-version", expected_versions["pg_dump_version"]])
    run(command + ["--sha256", digest, str(archive)], timeout=900)


def hash_at(directory, name):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("Backup copy is not a regular file")
        return hashlib.file_digest(stream, "sha256").hexdigest()


def publish_copy(directory, temporary, name):
    # Linux の同一ディレクトリ内で、名前が競合した場合も原子的に上書きを拒否する。
    rename = ctypes.CDLL(None, use_errno=True).renameat2
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int,
                       ctypes.c_char_p, ctypes.c_uint]
    if rename(directory, os.fsencode(temporary), directory, os.fsencode(name), 1) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def copy_checked(path, directory, expected):
    try:
        current = hash_at(directory, path.name)
    except FileNotFoundError:
        current = None
    if current is not None:
        if current != expected:
            raise FileExistsError(errno.EEXIST, "Conflicting copy")
        return
    temporary = f".recovery-{os.urandom(10).hex()}.partial"
    fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "wb") as sink, path.open("rb") as source:
            shutil.copyfileobj(source, sink)
            sink.flush()
            os.fsync(sink.fileno())
        if hash_at(directory, temporary) != expected:
            raise ValueError("Copy checksum differs")
        publish_copy(directory, temporary, path.name)
        if hash_at(directory, path.name) != expected:
            raise ValueError("Published copy checksum differs")
    finally:
        try:
            os.unlink(temporary, dir_fd=directory)
        except FileNotFoundError:
            pass


def verify_and_copy(settings, folder, archive, receipt, record, notify):
    try:
        with mounted_usb(settings.usb, folder) as usb:
            try:
                with usb_identity(usb) as identity:
                    check_archive(archive, record["sha256"], identity, expected_source=record["before"],
                                  expected_versions=recorded_archive_versions(record))
            except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
                raise RecoveryError("archive_verify", "原本のSHA-256または完全復号を確認できません。",
                                    "鍵ファイル、暗号文、pg_restore 18とageを確認してください。") from None
            notify("verified", archive.name)
            backups = open_directory("backups", parent=usb)
            try:
                destination = open_directory("database", parent=backups)
                try:
                    if os.fstat(destination).st_dev != os.fstat(usb).st_dev:
                        raise ValueError
                    with receipt.open("rb") as file:
                        record_sha = hashlib.file_digest(file, "sha256").hexdigest()
                    copy_checked(archive, destination, record["sha256"])
                    copy_checked(receipt, destination, record_sha)
                    os.fsync(destination)
                finally:
                    os.close(destination)
            finally:
                os.close(backups)
    except RecoveryError as error:
        error.backup_id = archive.name
        raise
    except FileExistsError:
        raise RecoveryError("copy_conflict", "USBに内容が違う同名ファイルがあります。",
                            "USBの既存ファイルを保持し、対象の世代を確認してください。", archive.name) from None
    except (OSError, ValueError):
        raise RecoveryError("usb_copy", "USBへのコピーまたは再読取照合が完了しませんでした。",
                            "USBの接続、空き容量、backups/database の権限を確認してください。", archive.name) from None
    try:
        save_operation(folder, record, USB_SUFFIX, {"status": "saved"})
    except (OSError, ValueError):
        raise RecoveryError("usb_record", "USBの照合後、保存完了日時をG580に記録できませんでした。",
                            "G580の空き容量と権限を確認して再開してください。", archive.name) from None
    notify("copied", archive.name)
    return BackupResult(archive.name)


def run_backup(settings, *, resume=False, backup_id=None, notify=None, expected_source=None):
    """通常取得または検証とコピーだけの再開。結果・進捗・失敗理由を呼出側に返す。"""
    if notify is None:
        def notify(stage, backup_id):
            pass
    try:
        folder = guard.backup_directory()
        with exclusive_backup(folder):
            if resume:
                archive, receipt, record = existing(folder, backup_id)
                if expected_source is not None and (approved_source(settings) != expected_source
                        or record.get("render_id") != expected_source.render_id):
                    raise RecoveryError("source_changed", "予定済みの取得元と原本の取得元が一致しません。",
                                        "承認済み取得元とバックアップ世代を確認してください。")
            else:
                archive, receipt, record = acquire(settings, folder, notify, expected_source)
            return verify_and_copy(settings, folder, archive, receipt, record, notify)
    except RecoveryError:
        raise
    except (OSError, ValueError):
        raise RecoveryError("local_storage", "G580の保護された保存先を使用できません。",
                            "BakeryHub-Backup の所有者、権限、空き容量を確認してください。") from None
