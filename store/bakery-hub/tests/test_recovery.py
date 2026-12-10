from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

import production_backup_guard as guard
import recovery
import recovery_cli


SERVICE = "ci_approved_backup"
ARCHIVE = "bakeryhub_20261209_030000_abcdef123456.dump.age"
HOST = "dpg-synthetic-a.example-postgres.render.com"


@pytest.fixture
def setup(tmp_path, monkeypatch):
    home = tmp_path / "BakeryHub-Backup"
    home.mkdir(mode=0o700)
    folder = home / "database"
    folder.mkdir(mode=0o700)
    config = tmp_path / "config"
    config.mkdir(mode=0o700)
    service = config / "pg_service.conf"
    service.write_text(f"[{SERVICE}]\nhost={HOST}\ndbname=bakery_test\nport=5432\n"
                       "user=test_reader\nsslmode=verify-full\n")
    service.chmod(0o600)
    (config / "pgpass").touch(mode=0o600)
    usb = tmp_path / "BakeryHub-Key"
    keys = usb / "keys"
    keys.mkdir(parents=True)
    (keys / recovery.IDENTITY_NAME).touch(mode=0o600)
    destination = usb / "backups/database"
    destination.mkdir(parents=True)
    monkeypatch.setattr(guard, "BACKUP_DIR", folder)
    settings = recovery.Settings(config, usb)
    return SimpleNamespace(settings=settings, service=service, folder=folder, destination=destination)


def approve(setup):
    source = recovery.inspect_source(setup.settings, SERVICE)
    recovery.approve_source(setup.settings, source, "bakery_test")
    return source


def fake_tools(setup, monkeypatch, *, post_change=False, source_number=180007, dump_version="18.7"):
    calls = []
    identity = {
        "database": "bakery_test", "address": "192.0.2.18", "port": 5432,
        "postgres_major": 18, "server_version_num": source_number, "read_only": True,
        "revision": "synthetic", "tls": True,
        "observed_at": "2026-12-09T03:00:00+09:00",
    }

    @contextmanager
    def snapshot(service, env, run):
        yield "00000003-0000001B-1", {"algorithm": recovery.recovery_snapshot.ALGORITHM,
                                    "revision": "synthetic", "objects": {}, "orphans": [],
                                    "tables": [{"schema": "public", "name": "datasets", "rows": 1,
                                                "sha256": "a" * 64}]}

    def run(command, *, env=None, timeout):
        if command[-1] == "--version":
            tool = command[0]
            return f"{tool} (PostgreSQL) {dump_version if tool == 'pg_dump' else '18.6'} (synthetic)"
        if command[0] == "psql":
            calls.append("identity")
            assert "BEGIN READ ONLY" in command[-1]
            config = Path(env["PGSERVICEFILE"]).read_text()
            assert config.count("default_transaction_read_only=on") == 1
            assert env["PGSSLROOTCERT"].endswith("ca-certificates.crt")
            observed = identity.copy()
            if post_change and calls.count("identity") > 1:
                observed["address"] = "192.0.2.19"
            return json.dumps(observed)
        if command[2] == "backup-encrypted":
            calls.append("acquire")
            assert "--web-db-match-confirmed" in command
            assert command[command.index("--snapshot") + 1] == "00000003-0000001B-1"
            assert Path(env["PGSERVICEFILE"]) != setup.service
            assert "PGHOST" not in env
            archive = setup.folder / ARCHIVE
            archive.write_bytes(b"synthetic archive")
            archive.chmod(0o600)
            digest = hashlib.sha256(archive.read_bytes()).hexdigest()
            return f"ENCRYPTED: {archive}; size={archive.stat().st_size} bytes; SHA-256={digest}; synthetic"
        assert command[2] == "verify-encrypted"
        calls.append("verify")
        path = Path(command[-1])
        assert hashlib.sha256(path.read_bytes()).hexdigest() == command[-2]
        assert Path(command[4]).resolve() == setup.settings.usb / "keys" / recovery.IDENTITY_NAME
        assert command[command.index("--expected-source-version") + 1] == recovery.postgres.server_release(source_number)
        assert command[command.index("--expected-pg-dump-version") + 1] == dump_version
        return "PASS"

    @contextmanager
    def mock_usb(path, folder):
        fd = recovery.open_directory(path)
        try:
            yield fd
        finally:
            os.close(fd)

    monkeypatch.setattr(recovery, "run", run)
    monkeypatch.setattr(recovery.recovery_snapshot, "capture", snapshot)
    monkeypatch.setattr(recovery, "mounted_usb", mock_usb)
    return calls


def test_one_usb_full_workflow_preserves_existing_key_and_backups(setup, monkeypatch):
    approve(setup)
    assert setup.settings.approval.stat().st_mode & 0o777 == 0o600
    calls = fake_tools(setup, monkeypatch)
    old = setup.destination / "existing.dump.age"
    old.write_bytes(b"keep existing")
    key = setup.settings.usb / "keys" / recovery.IDENTITY_NAME
    original_key = key.read_bytes()
    monkeypatch.setenv("PGHOST", "unapproved.example.test")
    events = []
    result = recovery.run_backup(setup.settings, notify=lambda *event: events.append(event))
    assert result.backup_id == ARCHIVE
    assert calls == ["identity", "acquire", "identity", "verify"]
    assert [stage for stage, _ in events] == ["source_checked", "captured", "verified", "copied"]
    for name in (ARCHIVE, ARCHIVE + recovery.RECORD_SUFFIX):
        assert (setup.destination / name).read_bytes() == (setup.folder / name).read_bytes()
    record = json.loads((setup.folder / (ARCHIVE + recovery.RECORD_SUFFIX)).read_bytes())
    assert record["before"]["revision"] == record["after"]["revision"] == "synthetic"
    assert record["before"]["postgres_version"] == record["after"]["postgres_version"] == "18.7"
    assert record["before"]["read_only"] is True and record["after"]["read_only"] is True
    assert record["tools"] == {"psql": "18.6", "pg_dump": "18.7", "pg_restore": "18.6"}
    assert record["render_id"] == "dpg-synthetic-a"
    assert old.read_bytes() == b"keep existing"
    assert key.read_bytes() == original_key
    assert not list(setup.settings.config.glob(".recovery-service-*"))


def test_known_minor_mismatch_stops_before_snapshot_or_archive_creation(setup, monkeypatch):
    approve(setup)
    calls = fake_tools(setup, monkeypatch, dump_version="18.6")
    monkeypatch.setattr(recovery.recovery_snapshot, "capture", lambda *a, **kw: pytest.fail("snapshot opened"))
    with pytest.raises(recovery.RecoveryError) as error:
        recovery.run_backup(setup.settings)
    assert error.value.code == "backup_pg_attver"
    assert "18.7" in error.value.remedy
    assert calls == ["identity"]
    assert not list(setup.folder.glob("*.dump.age"))
    assert not list(setup.destination.iterdir())


@pytest.mark.parametrize(("source_number", "dump_version"), [(180006, "18.7"), (180008, "18.7")])
def test_other_same_major_minor_differences_can_capture(setup, monkeypatch, source_number, dump_version):
    approve(setup)
    fake_tools(setup, monkeypatch, source_number=source_number, dump_version=dump_version)
    assert recovery.run_backup(setup.settings).backup_id == ARCHIVE


def test_usb_absent_keeps_backup_and_resume_does_not_contact_source(setup, monkeypatch, capsys):
    approve(setup)
    calls = fake_tools(setup, monkeypatch)
    mounted = recovery.mounted_usb

    @contextmanager
    def absent(path, folder):
        raise recovery.RecoveryError("usb_missing", "USBなし", "接続してください。")
        yield

    monkeypatch.setattr(recovery, "mounted_usb", absent)
    monkeypatch.setattr(recovery.Settings, "for_g580", lambda config=None: setup.settings)
    assert recovery_cli.main(["backup"]) == 2
    assert "原本はG580に保存されています" in capsys.readouterr().err
    assert (setup.folder / ARCHIVE).is_file()
    assert calls == ["identity", "acquire", "identity"]
    monkeypatch.setattr(recovery, "mounted_usb", mounted)
    setup.settings.approval.unlink()
    assert recovery_cli.main(["resume"]) == 0
    assert calls == ["identity", "acquire", "identity", "verify"]


def test_missing_approval_and_changed_connection_fail_before_db_call(setup, monkeypatch):
    monkeypatch.setattr(recovery, "run", lambda *a, **kw: pytest.fail("unexpected call"))
    with pytest.raises(recovery.RecoveryError, match="承認済み"):
        recovery.run_backup(setup.settings)
    source = recovery.inspect_source(setup.settings, SERVICE)
    with pytest.raises(recovery.RecoveryError, match="承認できません"):
        recovery.approve_source(setup.settings, source, "wrong")
    approve(setup)
    setup.service.write_text(setup.service.read_text().replace(HOST, HOST.replace("synthetic", "next")))
    with pytest.raises(recovery.RecoveryError, match="接続設定が変わりました"):
        recovery.run_backup(setup.settings)
    assert approve(setup).render_id == "dpg-next-a"


def test_cli_config_dir_reuses_files_and_approval_in_place(setup, monkeypatch):
    pass_file = setup.settings.config / "pgpass"
    before = setup.service.read_bytes(), pass_file.read_bytes(), pass_file.stat().st_ino
    monkeypatch.setattr("builtins.input", lambda prompt: "bakery_test")
    args = ["--config-dir", str(setup.settings.config)]
    assert recovery_cli.main(args + ["approve-source", SERVICE]) == 0
    assert setup.settings.approval.is_file()
    assert recovery.approved_source(recovery.Settings.for_g580(setup.settings.config)).service == SERVICE
    calls = fake_tools(setup, monkeypatch)
    mounted = recovery.mounted_usb

    def synthetic_usb(requested, folder):
        assert requested == Path("/media/tosane/BakeryHub-Key")
        return mounted(setup.settings.usb, folder)

    monkeypatch.setattr(recovery, "mounted_usb", synthetic_usb)
    assert recovery_cli.main(args + ["backup"]) == 0
    assert calls == ["identity", "acquire", "identity", "verify"]
    assert (setup.service.read_bytes(), pass_file.read_bytes(), pass_file.stat().st_ino) == before


@pytest.mark.parametrize("unsafe_dir", ["link", "shared"])
def test_explicit_config_dir_still_requires_an_owned_private_directory(setup, unsafe_dir, monkeypatch):
    directory = setup.settings.config
    if unsafe_dir == "link":
        link = directory.with_name("linked")
        link.symlink_to(directory, target_is_directory=True)
        directory = link
    else:
        directory.chmod(0o755)
    monkeypatch.setattr(recovery, "run", lambda *args, **kwargs: pytest.fail("unexpected DB request"))
    assert recovery_cli.main(["--config-dir", str(directory), "approve-source", SERVICE]) == 1
    assert not setup.settings.approval.exists()


def test_displayed_source_must_still_match_even_after_external_reapproval(setup, monkeypatch):
    displayed = approve(setup)
    assert recovery.approved_source(setup.settings) == displayed
    assert not list(setup.settings.config.glob(".recovery-service-*"))
    setup.service.write_text(setup.service.read_text().replace(HOST, HOST.replace("synthetic", "next")))
    assert approve(setup) != displayed
    monkeypatch.setattr(recovery, "run", lambda *args, **kwargs: pytest.fail("unexpected DB request"))
    with pytest.raises(recovery.RecoveryError, match="画面表示後"):
        recovery.run_backup(setup.settings, expected_source=displayed)


def test_backup_catalog_uses_receipt_dates_and_excludes_incomplete_pairs(setup, monkeypatch):
    approve(setup)
    fake_tools(setup, monkeypatch)
    recovery.run_backup(setup.settings)
    original = setup.folder / (ARCHIVE + recovery.RECORD_SUFFIX)
    older_id = ARCHIVE.replace("030000", "040000")
    (setup.folder / older_id).write_bytes((setup.folder / ARCHIVE).read_bytes())
    (setup.folder / older_id).chmod(0o600)
    older = json.loads(original.read_bytes()) | {"backup_id": older_id, "finished_at": "2026-12-08T11:00:00Z"}
    recovery.save_private_json(setup.folder / (older_id + recovery.RECORD_SUFFIX), older)
    bad_id = ARCHIVE.replace("030000", "050000")
    recovery.save_private_json(setup.folder / (bad_id + recovery.RECORD_SUFFIX), older | {"backup_id": bad_id})
    newest, previous = recovery.backup_catalog()
    assert (newest.backup_id, previous.backup_id) == (ARCHIVE, older_id)
    assert previous.acquired_at.isoformat() == "2026-12-08T20:00:00+09:00"


@pytest.mark.parametrize("edit", ["sslmode=require", "sslmode=disable", "hostaddr=192.0.2.11",
                                 "options=-c default_transaction_read_only=off"])
def test_unsafe_libpq_options_are_rejected(setup, edit):
    config = setup.service.read_text()
    setup.service.write_text(config.replace("sslmode=verify-full", edit)
                             if edit.startswith("sslmode=") else config + edit + "\n")
    with pytest.raises(recovery.RecoveryError) as error:
        recovery.inspect_source(setup.settings, SERVICE)
    assert error.value.code == "source_config"
    assert "verify-full" in error.value.remedy


def test_changed_identity_keeps_ciphertext_without_claiming_verified_source(setup, monkeypatch):
    approve(setup)
    calls = fake_tools(setup, monkeypatch, post_change=True)
    with pytest.raises(recovery.RecoveryError, match="取得後に取得元の一致"):
        recovery.run_backup(setup.settings)
    assert (setup.folder / ARCHIVE).is_file()
    assert not list(setup.folder.glob("*.source.json"))
    assert not list(setup.destination.iterdir())
    assert calls == ["identity", "acquire", "identity"]


def test_copy_conflict_is_never_overwritten_and_resume_can_reuse_matching_copy(setup, monkeypatch):
    approve(setup)
    fake_tools(setup, monkeypatch)
    dest = setup.destination / ARCHIVE
    dest.write_bytes(b"previous")
    with pytest.raises(recovery.RecoveryError, match="内容が違う同名ファイル"):
        recovery.run_backup(setup.settings)
    assert dest.read_bytes() == b"previous"
    assert not list(setup.destination.glob("*.source.json"))
    dest.write_bytes((setup.folder / ARCHIVE).read_bytes())
    recovery.run_backup(setup.settings, resume=True, backup_id=ARCHIVE)
    assert (setup.destination / (ARCHIVE + recovery.RECORD_SUFFIX)).is_file()


def test_simultaneous_runs_do_not_start_second_acquisition(setup, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("コンカレント処理は取得を呼べません")

    monkeypatch.setattr(recovery, "acquire", unexpected)
    with recovery.exclusive_backup(setup.folder):
        with pytest.raises(recovery.RecoveryError, match="別のバックアップ"):
            recovery.run_backup(setup.settings)


def test_verify_failure_does_not_publish_to_usb(setup, monkeypatch):
    approve(setup)
    fake_tools(setup, monkeypatch)
    run = recovery.run

    def broken(command, **kwargs):
        if "verify-encrypted" in command:
            raise subprocess.CalledProcessError(1, command)
        return run(command, **kwargs)

    monkeypatch.setattr(recovery, "run", broken)
    with pytest.raises(recovery.RecoveryError, match="完全復号"):
        recovery.run_backup(setup.settings)
    assert not list(setup.destination.iterdir())


def test_unmounted_usb_rejected_without_treating_home_as_backup_disk(setup):
    with pytest.raises(recovery.RecoveryError, match="アンロック"):
        with recovery.mounted_usb(setup.settings.usb, setup.folder):
            pytest.fail("unexpected mount")


def test_reject_copy_symlink_and_keep_link_contents(setup):
    archive = setup.folder / ARCHIVE
    archive.write_bytes(b"sample")
    existing = setup.destination / "existing"
    existing.write_bytes(b"keep")
    target = setup.destination / ARCHIVE
    target.symlink_to(existing)
    descriptor = recovery.open_directory(setup.destination)
    try:
        with pytest.raises(OSError):
            recovery.copy_checked(archive, descriptor, hashlib.sha256(b"sample").hexdigest())
    finally:
        os.close(descriptor)
    assert target.is_symlink()
    assert existing.read_bytes() == b"keep"
