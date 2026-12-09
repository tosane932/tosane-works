"""Run with RECOVERY_DESKTOP_SYNTHETIC_TEST=1 in a disposable X display."""

from contextlib import contextmanager
import os
from threading import Event
import time

import pytest

import recovery
import recovery_gui
import recovery_restore
from test_recovery import ARCHIVE, SERVICE, approve, fake_tools, setup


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
