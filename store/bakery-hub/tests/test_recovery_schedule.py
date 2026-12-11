from datetime import timedelta
import json
from pathlib import Path
import subprocess
from urllib.error import URLError

import pytest

import recovery
import recovery_monitor as monitor
import recovery_schedule as schedule
from test_recovery import ARCHIVE, approve, fake_tools, setup


DAY = schedule.timestamp("2026-12-10T20:30:00+09:00")


@pytest.fixture
def configured(setup, monkeypatch):
    source = approve(setup)
    tools = fake_tools(setup, monkeypatch)
    store = schedule.Store(setup.settings)
    store.configure(setup.settings, "20:30", True, now=DAY - timedelta(hours=1))
    return setup, store, source, tools


def test_configurable_time_disable_and_one_missed_run(configured):
    setup, store, _, calls = configured
    assert schedule.tick(store, now=DAY - timedelta(seconds=1))[0] is None
    missed = DAY + timedelta(days=4, hours=1)
    assert schedule.tick(store, now=missed)[0] == "saved"
    assert calls.count("acquire") == 1
    assert schedule.tick(store, now=missed + timedelta(minutes=1))[0] is None
    store.configure(setup.settings, "23:00", True, now=missed + timedelta(minutes=2))
    assert schedule.tick(store, now=missed + timedelta(hours=2))[0] is None
    assert schedule.report(store, now=missed)["clock"] == "23:00"
    store.configure(setup.settings, "23:00", False, now=missed + timedelta(hours=3))
    assert schedule.tick(store, now=missed + timedelta(days=1, hours=3))[0] is None
    assert schedule.report(store, now=missed)["status"] == "disabled"
    assert calls.count("acquire") == 1


def test_usb_resume_from_existing_archive_without_db_access(configured, monkeypatch):
    setup, store, _, calls = configured
    mounted = recovery.mounted_usb

    def missing(*args):
        raise recovery.RecoveryError("usb_missing", "USB未接続", "")

    monkeypatch.setattr(recovery, "mounted_usb", missing)
    assert schedule.tick(store, now=DAY)[0] == "usb_wait"
    original = (setup.folder / ARCHIVE).read_bytes()
    assert schedule.tick(store, now=DAY + timedelta(minutes=1))[0] is None
    assert schedule.report(store, now=DAY)["status"] == "usb_wait"
    monkeypatch.setattr(recovery, "mounted_usb", mounted)
    assert schedule.tick(store, now=DAY + timedelta(minutes=2))[0] == "usb_resumed"
    assert (setup.destination / ARCHIVE).read_bytes() == original
    assert calls == ["identity", "acquire", "identity", "verify"]
    result = schedule.report(store, now=DAY)
    assert result["status"] == "saved"
    assert result["latest_isolated_verified"] is False
    assert result["verified_backup"] is None


def test_busy_conflict_is_limited_and_never_writes(configured):
    setup, store, _, calls = configured
    with recovery.exclusive_backup(setup.folder):
        assert schedule.tick(store, now=DAY)[0] == "busy"
        assert schedule.tick(store, now=DAY + timedelta(minutes=1))[0] == "busy"
        assert schedule.tick(store, now=DAY + timedelta(minutes=2))[0] == "failed"
    assert schedule.tick(store, now=DAY + timedelta(minutes=3))[0] is None
    assert calls == []
    assert not list(setup.folder.glob("*.age"))


def test_resume_near_calendar_boundary_claims_only_one_slot_after_reopen(configured, monkeypatch):
    _, store, _, calls = configured
    wake = DAY + timedelta(days=4, seconds=58)
    normal = wake + timedelta(seconds=9)
    run = recovery.run_backup

    def during_first_run(*args, **kwargs):
        # An overlapping invocation cannot acquire the scheduling lock.
        with pytest.raises(recovery.RecoveryError) as failure:
            schedule.tick(schedule.Store(store.base), now=normal)
        assert failure.value.code == "schedule_busy"
        # Persisting the slot precedes the actual archive work.
        recorded = schedule.Store(store.base).get("state", schedule.state_default())
        job, = recorded["jobs"].values()
        assert job["status"] == "running"
        assert schedule.timestamp(job["slot"]).date() == wake.date()
        return run(*args, **kwargs)

    monkeypatch.setattr(recovery, "run_backup", during_first_run)
    assert schedule.tick(store, now=wake)[0] == "saved"
    reopened = schedule.Store(store.base)
    assert schedule.tick(reopened, now=normal)[0] is None
    assert schedule.tick(reopened, now=normal + timedelta(minutes=1))[0] is None
    assert calls.count("acquire") == 1


def test_old_busy_retry_does_not_override_schedule_reactivation(configured):
    setup, store, _, calls = configured
    with recovery.exclusive_backup(setup.folder):
        assert schedule.tick(store, now=DAY)[0] == "busy"
    store.configure(setup.settings, "20:30", False, now=DAY + timedelta(seconds=10))
    store.configure(setup.settings, "20:30", True, now=DAY + timedelta(seconds=20))
    assert schedule.tick(schedule.Store(store.base), now=DAY + timedelta(minutes=1))[0] is None
    assert calls == []


def test_config_change_after_pin_is_blocked_before_connecting(configured):
    setup, store, _, calls = configured
    setup.service.write_text(setup.service.read_text().replace("test_reader", "changed_reader"))
    assert schedule.tick(store, now=DAY)[0] == "stopped"
    assert schedule.tick(store, now=DAY + timedelta(minutes=1))[0] is None
    assert calls == []


def test_corrupted_disabled_setting_is_never_treated_as_enabled(configured):
    _, store, _, calls = configured
    with store.lock():
        store.put("config", store.config() | {"enabled": "false"})
    with pytest.raises(ValueError, match="有効・無効"):
        schedule.tick(store, now=DAY)
    assert calls == []


def test_known_dump_incompatibility_is_a_safe_stop(configured, monkeypatch):
    setup, store, _, _ = configured
    calls = fake_tools(setup, monkeypatch, dump_version="18.6")
    assert schedule.tick(store, now=DAY)[0] == "stopped"
    assert calls == ["identity"]
    assert "非互換" in schedule.report(store, now=DAY)["reason"]
    assert not list(setup.folder.glob("*.age"))


def test_killed_process_is_recorded_without_replaying_slot(configured, monkeypatch):
    _, store, _, calls = configured
    run = recovery.run_backup

    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(recovery, "run_backup", interrupted)
    with pytest.raises(KeyboardInterrupt):
        schedule.tick(store, now=DAY)
    monkeypatch.setattr(recovery, "run_backup", run)
    assert schedule.tick(store, now=DAY + timedelta(minutes=1))[0] == "interrupted"
    assert schedule.tick(store, now=DAY + timedelta(minutes=2))[0] is None
    assert calls == []
    assert any(row["kind"] == "interrupted" for row in store.history())


@pytest.mark.parametrize(("days", "band"), [(31, "normal"), (30, "day30"), (14, "day14"), (7, "day7"),
                                             (3, "day3"), (1, "day1"), (0, "expired"), (-1, "expired")])
def test_expiry_boundaries_are_exact(days, band):
    assert monitor.assessment((DAY + timedelta(days=days)).isoformat(), DAY)[0] == band


def test_expiry_one_second_after_boundary_and_utc_conversion():
    assert monitor.assessment("2026-12-11T11:30:01Z", DAY)[0] == "day3"
    assert monitor.assessment("2026-12-11T11:30:00Z", DAY)[0] == "day1"
    assert monitor.assessment(None, DAY)[0] == "unknown"
    with pytest.raises(ValueError):
        schedule.timestamp("2026-12-11T11:30:00")


def payload(source, date):
    return {"id": source.render_id, "databaseName": source.database, "expiresAt": date.isoformat(),
            "status": "available", "version": "18", "credentials": "private-fixture-marker"}


def test_api_failure_and_wrong_database_keep_only_verified_manual_deadline(configured):
    setup, store, source, _ = configured
    path = store.directory / "render-read-token"
    path.write_text("fixture-read-token")
    path.chmod(0o600)
    date = DAY + timedelta(days=7)
    monitor.manual(store, setup.settings, date.isoformat(), now=DAY)

    def offline(*args):
        raise URLError("private-fixture-marker")

    with store.lock():
        monitor.refresh(store, source, DAY, reader=offline)
    absent = monitor.status(store, source, now=DAY)
    assert absent["api_problem"] == "api_unavailable"
    assert absent["running"] is None and absent["origin"] == "dashboard"
    with store.lock():
        monitor.refresh(store, source, DAY, force=True,
                        reader=lambda *_: payload(source, date) | {"id": "dpg-other-fixture"})
    assert monitor.status(store, source, now=DAY)["origin"] == "dashboard"
    with store.lock():
        monitor.refresh(store, source, DAY, force=True, reader=lambda *_: payload(source, date))
    current = monitor.status(store, source, now=DAY)
    assert current["origin"] == "api" and current["running"] == "available"
    assert current["band"] == "day7" and current["postgres_version"] == "18"
    assert "private-fixture-marker" not in json.dumps(store.history())
    assert "private-fixture-marker" not in (store.directory / "expiry.json").read_text()


def test_read_api_uses_fixed_https_get_and_exposes_no_timeout_details(configured, monkeypatch):
    _, store, source, _ = configured
    token = store.directory / "render-read-token"
    token.write_text("synthetic-bearer-only")
    token.chmod(0o600)

    class HTTPSFixture:
        def open(self, req, *, timeout):
            assert req.full_url == f"https://api.render.com/v1/postgres/{source.render_id}"
            assert req.get_method() == "GET"
            assert req.get_header("Authorization") == "Bearer synthetic-bearer-only"
            assert timeout == 5
            raise TimeoutError("private-fixture-network")

    monkeypatch.setattr(monitor.request, "build_opener", lambda *handlers: HTTPSFixture())
    with store.lock():
        monitor.refresh(store, source, DAY)
    assert monitor.status(store, source, now=DAY)["band"] == "unknown"
    assert "private-fixture-network" not in str(store.history())


def test_api_without_deadline_keeps_runtime_separate(configured):
    _, store, source, _ = configured
    token = store.directory / "render-read-token"
    token.touch(mode=0o600)
    with store.lock():
        monitor.refresh(store, source, DAY, reader=lambda *_: payload(source, DAY) | {"expiresAt": None})
    current = monitor.status(store, source, now=DAY)
    assert current["running"] == "available"
    assert current["band"] == "unknown"
    assert current["api_problem"] == "api_deadline_missing"


def test_notifications_deduplicate_and_send_again_when_deadline_or_band_changes(configured):
    setup, store, source, _ = configured
    schedule_at = DAY - timedelta(minutes=15)
    date = schedule_at + timedelta(days=7)
    monitor.manual(store, setup.settings, date.isoformat(), now=schedule_at)
    sent = []
    send = lambda *args: sent.append(args)
    monitor.cycle(store, now=schedule_at, send=send)
    monitor.cycle(store, now=schedule_at + timedelta(minutes=1), send=send)
    assert len(sent) == 1 and sent[-1][0] == "警告"
    early = schedule_at + timedelta(minutes=3)
    monitor.manual(store, setup.settings, (date - timedelta(minutes=1)).isoformat(), now=early)
    monitor.cycle(store, now=early, send=send)
    assert len(sent) == 2
    monitor.manual(store, setup.settings, (early + timedelta(days=3)).isoformat(), now=early)
    monitor.cycle(store, now=early, send=send)
    assert len(sent) == 3 and sent[-1][0] == "重要"
    assert monitor.status(store, source, now=early)["level"] == "重要"


def test_desktop_failure_does_not_turn_success_into_backup_failure(configured):
    _, store, _, calls = configured

    def timeout(*args):
        raise subprocess.TimeoutExpired("synthetic", 5)

    assert monitor.cycle(store, now=DAY, send=timeout) == "saved"
    assert schedule.report(store, now=DAY)["status"] == "saved"
    assert calls.count("acquire") == 1
    assert any(row["kind"] == "notification_failed" for row in store.history())


def test_failed_expiry_notice_stays_visible_without_repeated_attempts(configured):
    setup, store, source, _ = configured
    start = DAY - timedelta(minutes=15)
    monitor.manual(store, setup.settings, (start + timedelta(days=25)).isoformat(), now=start)
    sent = []

    def unavailable(title, *args):
        if title == "注意":
            sent.append(title)
        raise subprocess.TimeoutExpired("mock-private-output", 5)

    monitor.cycle(store, now=start, send=unavailable)
    # Same warning on a reopened state, even after the previous cooldown.
    reopened = schedule.Store(store.base)
    monitor.cycle(reopened, now=start + timedelta(minutes=1), send=unavailable)
    monitor.cycle(reopened, now=start + timedelta(days=1), send=unavailable)
    assert sent == ["注意"]
    notice, = monitor.open_alerts(reopened, source.render_id)
    assert notice["delivery"] == "unavailable" and notice["reason"] == "timeout"
    assert "mock-private-output" not in json.dumps(reopened.history())
    monitor.manual(store, setup.settings, (start + timedelta(days=60)).isoformat(), now=start + timedelta(days=1))
    monitor.cycle(reopened, now=start + timedelta(days=1, minutes=1), send=unavailable)
    assert monitor.open_alerts(reopened, source.render_id) == []


def test_unrelated_usb_resume_preserves_latest_failed_alert(configured, monkeypatch):
    _, store, source, _ = configured
    outcomes = iter(("failed", "usb_resumed"))
    monkeypatch.setattr(schedule, "tick", lambda *args, **kwargs: (next(outcomes), source.render_id))
    monitor.cycle(store, now=DAY, send=lambda *args: None)
    monitor.cycle(store, now=DAY + timedelta(seconds=9), send=lambda *args: None)
    assert any(notice["title"] == "バックアップ失敗" for notice in monitor.open_alerts(store, source.render_id))


def test_user_units_validate_without_registration():
    import shutil
    if shutil.which("systemd-analyze") is None:
        pytest.skip("systemd-analyze unavailable")
    ops = Path(__file__).resolve().parents[1] / "ops/systemd"
    subprocess.run(["systemd-analyze", "verify", str(ops / "bakeryhub-backup.timer"),
                    str(ops / "bakeryhub-backup.service")], check=True, capture_output=True)
    assert "Persistent=true" in (ops / "bakeryhub-backup.timer").read_text()
    cmd = (ops / "bakeryhub-backup.service").read_text()
    assert "recovery_cli.py schedule tick" in cmd and "production" not in cmd
