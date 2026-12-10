"""Safety boundaries for the Recovery offline workflow and desktop preferences."""

from dataclasses import replace
import json
from pathlib import Path
import subprocess

import pytest

import recovery
import recovery_diagnostics as diagnostics
import recovery_restore
from test_recovery import ARCHIVE, SERVICE, approve, fake_tools, setup


def test_db_can_change_without_overwriting_old_config_or_saved_operator_intent(setup, monkeypatch, tmp_path):
    old_source = approve(setup)
    calls = fake_tools(setup, monkeypatch)
    recovery.run_backup(setup.settings)
    old_backup = (setup.folder / ARCHIVE).read_bytes()
    old_config = setup.service.read_bytes()
    old_pass = (setup.settings.config / "pgpass").read_bytes()

    base = replace(setup.settings, config=tmp_path / "desktop-preferences")
    recovery.remember_desktop_selection(base, setup.settings, old_source)
    assert recovery.desktop_selection(base) == (setup.settings, old_source)

    new_dir = tmp_path / "next-generation"
    new_dir.mkdir(mode=0o700)
    new_file = new_dir / "pg_service.conf"
    new_file.write_bytes(old_config.replace(b"bakery_test", b"another_test")
                         .replace(b"dpg-synthetic-a", b"dpg-next-a"))
    new_file.chmod(0o600)
    (new_dir / "pgpass").touch(mode=0o600)
    new = replace(setup.settings, config=new_dir)
    with pytest.raises(recovery.RecoveryError, match="承認済み"):
        recovery.approved_source(new)

    new_source = recovery.inspect_source(new, SERVICE)
    recovery.approve_source(new, new_source, new_source.database)
    recovery.remember_desktop_selection(base, new, new_source)
    assert recovery.desktop_selection(base) == (new, new_source)
    with pytest.raises(recovery.RecoveryError, match="画面表示後"):
        recovery.run_backup(new, expected_source=old_source)
    assert (setup.folder / ARCHIVE).read_bytes() == old_backup
    assert setup.service.read_bytes() == old_config
    assert (setup.settings.config / "pgpass").read_bytes() == old_pass
    assert recovery.approved_source(setup.settings) == old_source
    assert calls == ["identity", "acquire", "identity", "verify"]


def test_older_catalog_entries_keep_their_usb_status_across_restarts(setup, monkeypatch):
    approve(setup)
    fake_tools(setup, monkeypatch)
    recovery.run_backup(setup.settings)
    entry, = recovery.backup_catalog()
    assert entry.usb_at and entry.restore_status is None
    marker = setup.folder / (ARCHIVE + recovery.USB_SUFFIX)
    assert marker.stat().st_mode & 0o077 == 0
    assert recovery.backup_catalog()[0].usb_at == entry.usb_at
    forged = json.loads(marker.read_text()) | {"sha256": "e" * 64}
    recovery.save_private_json(marker, forged, replace=True)
    assert recovery.backup_catalog()[0].usb_at is None


def test_legacy_manifest_retains_its_own_verification_algorithm():
    snapshot = recovery.recovery_snapshot
    baseline = {
        "algorithm": snapshot.LEGACY_ALGORITHM, "revision": "synthetic",
        "tables": [{"schema": "public", "name": "datasets", "rows": 1, "sha256": "a" * 64}],
        "objects": {}, "orphans": [], "sequence_states": [],
    }
    snapshot.validate_baseline(baseline, "synthetic")
    assert "\\set canonical_checks false" in snapshot.isolated_sql(baseline["algorithm"])
    assert snapshot.compare(baseline, baseline, "synthetic") == ("matched", [])
    assert snapshot.compare(baseline, baseline | {"algorithm": snapshot.ALGORITHM}, "synthetic")[0] == "mismatch"


@pytest.mark.parametrize("defect", ["version", "mismatch", "sha"])
def test_restore_checks_provenance_or_archive_before_creating_docker(setup, monkeypatch, defect):
    approve(setup)
    fake_tools(setup, monkeypatch)
    recovery.run_backup(setup.settings)
    receipt = setup.folder / (ARCHIVE + recovery.RECORD_SUFFIX)
    record = json.loads(receipt.read_text())
    if defect == "version":
        record["before"]["postgres_major"] = record["after"]["postgres_major"] = 19
    elif defect == "mismatch":
        record["after"]["database"] = "changed_database"
    else:
        def damaged(*args, **kwargs):
            raise ValueError

        monkeypatch.setattr(recovery_restore, "verify_archive", damaged)
    recovery.save_private_json(receipt, record, replace=True)
    monkeypatch.setattr(recovery, "local_client_release", lambda *args, **kw: "18.7")
    monkeypatch.setattr(recovery_restore, "require_memory", lambda: None)
    monkeypatch.setattr(recovery_restore, "docker", lambda *args: pytest.fail("Docker contacted before validation"))
    expected = {"version": "restore_version", "mismatch": "restore_source", "sha": "restore_archive"}
    with pytest.raises(recovery.RecoveryError) as error:
        recovery_restore.restore_backup(setup.settings, ARCHIVE, confirmed=True)
    assert error.value.code == expected[defect]
    assert recovery.backup_catalog()[0].restore_status == "failed"
    saved = recovery.operation_record(setup.folder, record, recovery.RESTORE_SUFFIX)
    assert saved["diagnostic"]["stage"] == ("archive_verify" if defect == "sha" else "source_record")


def test_refuses_active_swap(monkeypatch):
    paths = {Path("/proc/swaps"): "Filename\tType\n/swapfile file\n",
             Path("/proc/meminfo"): "MemAvailable:   9999999 kB\n"}
    monkeypatch.setattr(Path, "read_text", lambda path: paths[path])
    with pytest.raises(recovery.RecoveryError, match="スワップ"):
        recovery_restore.require_memory()


@pytest.mark.parametrize(("source", "dump", "target", "blocked"), [
    ("18.7", "18.6", "18.6", True),
    ("18.8", "18.5", "18.6", True),
    ("18.7", "18.6", "18.7", False),
    ("18.8", "18.7", "18.7", False),
    ("18.6", "18.7", "18.6", False),
])
def test_target_compatibility_rule_rejects_the_known_pg_attver_combination_only(source, dump, target, blocked):
    record = {"source_version": source, "pg_dump_version": dump}
    runtime = {"server": target, "pg_restore": "18.6"}
    if blocked:
        with pytest.raises(recovery.RecoveryError) as error:
            recovery_restore.check_restore_compatibility(record, runtime)
        assert error.value.code == "restore_pg_attver"
        assert "18.7" in error.value.remedy
    else:
        recovery_restore.check_restore_compatibility(record, runtime)


def test_cleanup_refuses_a_container_without_its_job_label(monkeypatch):
    container = "a" * 64
    commands = []

    def docker(*args):
        commands.append(args)
        if args[1] == "ls":
            return container
        return json.dumps([{"Config": {"Labels": {recovery_restore.ACTIVITY_LABEL: "another-job"}}}])

    monkeypatch.setattr(recovery_restore, "docker", docker)
    with pytest.raises(recovery.RecoveryError, match="後処理"):
        recovery_restore.remove_owned("original-job")
    assert not any(args[1] == "rm" for args in commands)


def test_cleanup_after_start_error(monkeypatch):
    cleanup = []
    monkeypatch.setattr(recovery_restore, "require_memory", lambda: None)
    monkeypatch.setattr(recovery_restore, "remove_owned", cleanup.append)

    def docker(*args):
        if args[0] == "image":
            return "sha256:" + "a" * 64
        assert args[0] == "run"
        raise subprocess.CalledProcessError(1, args)

    monkeypatch.setattr(recovery_restore, "docker", docker)
    with pytest.raises(subprocess.CalledProcessError):
        with recovery_restore.isolated_container():
            pytest.fail("unexpected sandbox")
    assert len(cleanup) == 1 and len(cleanup[0]) == 32


@pytest.mark.parametrize("cleanup_fails", [False, True])
def test_failed_restore_report_keeps_precise_stage_and_exit_without_altering_original(setup, monkeypatch,
                                                                                     cleanup_fails):
    approve(setup)
    fake_tools(setup, monkeypatch)
    recovery.run_backup(setup.settings)
    archive = setup.folder / ARCHIVE
    original = archive.read_bytes()
    record = json.loads((setup.folder / (ARCHIVE + recovery.RECORD_SUFFIX)).read_text())
    monkeypatch.setattr(recovery_restore, "verify_archive",
                        lambda *args: {"source_version": "18.7", "pg_dump_version": "18.7"})
    monkeypatch.setattr(recovery_restore, "require_memory", lambda: None)
    monkeypatch.setattr(recovery, "local_client_release", lambda *args, **kw: "18.7")
    monkeypatch.setattr(recovery_restore, "inspect_container", lambda *args: None)
    monkeypatch.setattr(recovery_restore, "ensure_empty", lambda *args: {"server": "18.7"})

    def docker(*args, **kwargs):
        return {"image": "sha256:" + "b" * 64, "run": "c" * 64,
                "exec": "pg_restore (PostgreSQL) 18.7"}[args[0]]

    monkeypatch.setattr(recovery_restore, "docker", docker)

    def stream(*args):
        raise diagnostics.CommandFailure(diagnostics.CommandStatus("pg_restore", 1, "extension_unavailable"))

    def cleanup(label):
        if cleanup_fails:
            raise recovery.RecoveryError("restore_cleanup", "後処理失敗", "削除を確認")

    monkeypatch.setattr(recovery_restore, "restore_stream", stream)
    monkeypatch.setattr(recovery_restore, "remove_owned", cleanup)
    with pytest.raises(recovery.RecoveryError) as caught:
        recovery_restore.restore_backup(setup.settings, ARCHIVE, confirmed=True)
    saved = recovery.operation_record(setup.folder, record, recovery.RESTORE_SUFFIX)
    primary = {"stage": "restore_stream", "category": "extension_unavailable", "commands": [
        {"tool": "pg_restore", "exit_code": 1, "category": "extension_unavailable"},
    ]}
    assert saved["status"] == "failed"
    assert caught.value.restore_diagnostic == {k: saved[k] for k in
                                              ("status", "error", "diagnostic", "previous_failure",
                                               "archive_versions", "restore_versions") if k in saved}
    if cleanup_fails:
        assert saved["previous_failure"] == primary
        assert saved["diagnostic"]["stage"] == "cleanup"
    else:
        assert saved["diagnostic"] == primary
    assert archive.read_bytes() == original
