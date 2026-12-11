"""Run with RECOVERY_DESKTOP_SYNTHETIC_TEST=1 in a disposable X display."""

from contextlib import contextmanager
from dataclasses import replace
import os
from threading import Event
import time

import pytest

import recovery
import recovery_gui
import recovery_restore
from test_recovery import ARCHIVE, SERVICE, approve, fake_tools, setup
from test_recovery_phase4 import CANDIDATE_ID, RUNNING_ID, scenario


pytestmark = pytest.mark.skipif(os.environ.get("RECOVERY_DESKTOP_SYNTHETIC_TEST") != "1",
                                reason="requires a disposable X display")


@pytest.fixture
def window(setup):
    root = recovery_gui.tk.Tk()
    window = recovery_gui.RecoveryWindow(root, setup.settings)
    root.update()
    yield window
    window.close()


def wait_until(root, condition):
    deadline = time.monotonic() + 5
    while not condition():
        root.update()
        if time.monotonic() > deadline:
            pytest.fail("desktop worker did not complete")
        time.sleep(0.01)
    root.update()


def test_schedule_window_keeps_deadline_source_visible_and_edits_local_settings(setup, monkeypatch):
    import recovery_monitor as monitor
    import recovery_schedule as schedule
    import recovery_schedule_gui as gui

    approve(setup)
    root = recovery_gui.tk.Tk()
    monkeypatch.setattr(schedule, "timer_status", lambda: "未確認")
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *args, **kwargs: True)
    store = schedule.Store(setup.settings)
    expiry = (schedule.moment() + schedule.timedelta(days=3)).isoformat()
    monitor.manual(store, setup.settings, expiry)

    def no_desktop(*args):
        raise FileNotFoundError("simulated")

    monitor.cycle(store, send=no_desktop)
    child = gui.ScheduleWindow(root, setup.settings, setup.settings)
    try:
        wait_until(root, lambda: not child.busy)
        assert "定期実行無効" in child.backup.get()
        assert "重要" in child.expiry.get()
        assert "Dashboardの手動登録" in child.expiry_text.get()
        assert "現在の承認済みDB　bakery_test" in child.expiry_text.get()
        assert "重要（デスクトップ通知失敗）" in child.notice_text.get()
        child.enabled.set(True)
        child.clock.set("19:45")
        child.save_button.invoke()
        wait_until(root, lambda: not child.busy)
        assert store.config()["clock"] == "19:45"
        assert "実行予定" in child.backup.get()
        assert "隔離復元未検証" in child.backup_text.get()
        assert "ユーザータイマー　未確認" in child.backup_text.get()
        assert "Dashboardの手動登録" in child.expiry_text.get()
    finally:
        wait_until(root, lambda: not child.busy)
        child.close()
        root.destroy()


def test_production_window_displays_roles_and_requires_its_own_confirmation(scenario, monkeypatch):
    from recovery_phase4_gui import ProductionWindow, production, simpledialog

    settings = scenario[0].settings
    root = recovery_gui.tk.Tk()
    child = ProductionWindow(root, settings, (recovery_gui.INK, recovery_gui.AMBER, recovery_gui.RED))
    try:
        wait_until(root, lambda: not child.busy)
        assert child.backup.get() == ARCHIVE
        assert "bakery_test" in child.running.get()
        assert child.restore_button.instate(["disabled"])
        child.candidate.set(CANDIDATE_ID)
        answers = iter([RUNNING_ID, scenario[4]["started_at"], None])
        monkeypatch.setattr(simpledialog, "askstring", lambda *args, **kwargs: next(answers))
        child.prepare_button.invoke()
        wait_until(root, lambda: not child.busy)
        assert child.row["stage"] == "prepared"
        assert "復元先候補　bakery_future" in child.result.get()
        child.restore_button.invoke()
        assert scenario[3] == []
        assert child.row["stage"] == "prepared"

        monkeypatch.setattr(simpledialog, "askstring", lambda *args, **kwargs: production.confirm_restore_text(child.row))
        child.restore_button.invoke()
        assert child.restore_button.instate(["disabled"])
        child.restore()
        wait_until(root, lambda: not child.busy)
        assert child.row["stage"] == "matched"
        assert scenario[3] == ["restored"]
        assert child.restore_button.instate(["disabled"])
        assert "接続変更" in child.detail.get()
    finally:
        wait_until(root, lambda: not child.busy)
        child.close()
        root.destroy()


def test_desktop_can_continue_the_same_archive_after_usb_is_connected(setup, window, monkeypatch):
    approve(setup)
    calls = fake_tools(setup, monkeypatch)
    run = recovery.run_backup
    mounted = recovery.mounted_usb
    plugged_in = False
    verifying = Event()
    unpause = Event()

    @contextmanager
    def usb(path, folder):
        if not plugged_in:
            raise recovery.RecoveryError("usb_missing", "USBが接続されていません。", "USBを接続してください。")
        with mounted(path, folder) as fd:
            yield fd

    def operate(settings, **kwargs):
        assert settings == setup.settings
        if not kwargs["resume"]:
            verifying.set()
            assert unpause.wait(5)
        return run(settings, **kwargs)

    monkeypatch.setattr(recovery, "mounted_usb", usb)
    monkeypatch.setattr(recovery, "run_backup", operate)
    window.refresh(interactive=True)
    assert window.source_text.get() == f"bakery_test（{SERVICE}）"
    assert window.usb_text.get() == "未接続・ロック中"
    assert not calls

    window.backup_button.invoke()
    try:
        assert verifying.wait(5)
        assert window.backup_button.instate(["disabled"])
        assert window.choose_button.instate(["disabled"])
        window.start_backup()
        window.close()
        assert window.root.winfo_exists()
    finally:
        unpause.set()
    wait_until(window.root, lambda: not window.busy)
    assert window.status_text.get() == "USB接続待ち"
    assert window.latest_text.get().endswith("JST")
    assert "USBを接続してください" in window.detail_text.get()
    assert window.backups[window.resume_choice.current()].backup_id == ARCHIVE
    assert window.resume_button.instate(["disabled"])
    assert calls == ["identity", "acquire", "identity"]
    assert (setup.folder / ARCHIVE).is_file()

    plugged_in = True
    wait_until(window.root, lambda: window.usb_ready)
    assert window.usb_text.get() == "接続済み"
    assert window.resume_button.instate(["!disabled"])
    window.resume_button.invoke()
    wait_until(window.root, lambda: not window.busy)
    assert window.status_text.get() == "バックアップ完了"
    assert window.step.get() == 4
    assert calls == ["identity", "acquire", "identity", "verify"]
    assert (setup.destination / ARCHIVE).is_file()


def test_choosing_config_refreshes_approval_without_contacting_db(setup, window, tmp_path, monkeypatch):
    approve(setup)
    monkeypatch.setattr(recovery, "run", lambda *args, **kwargs: pytest.fail("unexpected database call"))
    approve_bytes = setup.settings.approval.read_bytes()
    other = tmp_path / "other"
    other.mkdir(mode=0o700)
    monkeypatch.setattr(recovery_gui.filedialog, "askdirectory", lambda **kwargs: str(other))
    window.choose_button.invoke()
    assert window.config_text.get() == str(other)
    assert window.source_text.get() == "未承認・要確認"
    assert window.backup_button.instate(["disabled"])
    assert "approve-source" in window.detail_text.get()
    assert not list(other.iterdir())
    monkeypatch.setattr(recovery_gui.filedialog, "askdirectory", lambda **kwargs: str(setup.settings.config))
    window.choose_button.invoke()
    assert window.source_text.get() == f"bakery_test（{SERVICE}）"
    assert window.backup_button.instate(["!disabled"])
    assert setup.settings.approval.read_bytes() == approve_bytes


def test_restore_requires_confirmation_and_reports_legacy_scope(setup, window, monkeypatch):
    approve(setup)
    fake_tools(setup, monkeypatch)
    recovery.run_backup(setup.settings)
    setup.settings.approval.unlink()
    window.refresh()
    assert window.connection_text.get() == "未確認"
    assert window.restore_button.instate(["!disabled"])
    calls = []

    def restore(settings, backup_id, *, confirmed, notify):
        calls.append((settings, backup_id, confirmed))
        notify("restore_checked", backup_id)
        return recovery_restore.RestoreResult(backup_id, "validated")

    monkeypatch.setattr(recovery_restore, "restore_backup", restore)
    monkeypatch.setattr(recovery_gui.messagebox, "askokcancel", lambda *args, **kwargs: False)
    window.restore_button.invoke()
    assert not window.busy and not calls
    monkeypatch.setattr(recovery_gui.messagebox, "askokcancel", lambda *args, **kwargs: True)
    window.restore_button.invoke()
    wait_until(window.root, lambda: not window.busy)
    assert calls == [(setup.settings, ARCHIVE, True)]
    assert window.status_text.get() == "隔離復元検証完了"
    assert "取得時点の比較記録はありません" in window.detail_text.get()


def test_next_database_selection_persists_and_preserves_the_previous_archive(setup, window, tmp_path, monkeypatch):
    old_source = approve(setup)
    calls = fake_tools(setup, monkeypatch)
    recovery.run_backup(setup.settings)
    folder = setup.folder
    archive, receipt, record = recovery.existing(folder, ARCHIVE)
    recovery.save_operation(folder, record, recovery.RESTORE_SUFFIX, {"status": "matched"})
    old_files = {path: path.read_bytes() for path in (setup.service, setup.settings.approval, archive, receipt)}

    selected = replace(setup.settings, config=tmp_path / "next-database")
    selected.config.mkdir(mode=0o700)
    service = selected.config / "pg_service.conf"
    service.write_bytes(setup.service.read_bytes().replace(b"bakery_test", b"bakery_next")
                        .replace(b"dpg-synthetic-a", b"dpg-next-a"))
    service.chmod(0o600)
    (selected.config / "pgpass").touch(mode=0o600)
    base = replace(setup.settings, config=tmp_path / "desktop-base")
    monkeypatch.setattr(recovery.Settings, "for_g580",
                        lambda config=None: selected if config else base)
    monkeypatch.setattr(recovery_gui.filedialog, "askdirectory", lambda **kwargs: str(selected.config))
    window.choose_button.invoke()
    assert window.source_text.get() == "未承認・要確認"
    assert window.backup_button.instate(["disabled"])
    assert "承認済み" in window.detail_text.get()

    new_source = recovery.inspect_source(selected, SERVICE)
    recovery.approve_source(selected, new_source, new_source.database)
    window.refresh()
    monkeypatch.setattr(recovery_gui.messagebox, "askokcancel", lambda *args, **kwargs: True)
    window.remember_button.invoke()
    assert window.status_text.get() == "次回の設定を保存しました"
    assert recovery.desktop_selection(base) == (selected, new_source)

    reopened = recovery_gui.RecoveryWindow(recovery_gui.tk.Toplevel(window.root), *recovery.desktop_selection(base))
    try:
        assert reopened.source_text.get() == f"bakery_next（{SERVICE}）"
        assert reopened.latest_text.get().endswith("JST") and reopened.usb_at_text.get().endswith("JST")
        assert reopened.archive_text.get() == "取得済み ／ USB保存済み ／ 隔離復元・取得時点照合済み"
        service.write_bytes(service.read_bytes().replace(b"dpg-next-a", b"dpg-newer-a"))
        updated = recovery.inspect_source(selected, SERVICE)
        recovery.approve_source(selected, updated, updated.database)
        reopened.refresh(interactive=True)
        assert reopened.backup_button.instate(["disabled"])
        assert "前回保存した取得元から承認情報が変わりました" in reopened.detail_text.get()
    finally:
        reopened.close()
    assert calls == ["identity", "acquire", "identity", "verify"]
    assert recovery.approved_source(setup.settings) == old_source
    assert {path: path.read_bytes() for path in old_files} == old_files
