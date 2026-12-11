"""G580の定期バックアップ。systemdは起動だけを担当し、取得は既存ガードを使う。"""

from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, time, timedelta
import fcntl
import os
from pathlib import Path
import re
import subprocess
from uuid import uuid4

import production_backup_guard as guard
import recovery


DEFAULT_TIME = "20:30"
STATUSES = {
    "disabled": "定期実行無効", "scheduled": "実行予定", "running": "処理中", "captured": "取得済み",
    "usb_wait": "取得済み・USB保存待ち", "saved": "保存完了", "failed": "失敗", "stopped": "安全停止",
    "busy": "実行待ち・手動操作中", "interrupted": "異常終了",
}
STEPS = {
    "disabled": "定期実行を使う場合は、有効化の承認後に設定してください。",
    "scheduled": "次の予定までお待ちください。", "running": "処理が終わるまでお待ちください。",
    "captured": "同じ原本を復号検証し、USBに保存します。",
    "usb_wait": "暗号化USBを接続・アンロックしてください。次の起動確認で既存原本から再開します。",
    "saved": "取得時点との隔離復元照合は、必要に応じて別途実行してください。",
    "busy": "手動操作の完了をお待ちください。",
    "interrupted": "原本を保全しました。取得とUSBの状態を確認してください。",
    "failed": "履歴で失敗理由を確認してください。保存待ちの復旧は必要に応じて手動で行います。",
    "stopped": "承認済み取得元の設定とPostgreSQLの対応バージョンを確認してください。",
}
REASONS = {
    "source_approval": "承認済み取得元を確認できません。", "source_changed": "承認した取得元設定が変わりました。",
    "source_config": "承認済み取得元の接続設定が無効です。", "source_connection": "取得元の読み取り接続を確認できません。",
    "source_unconfirmed": "取得前後の識別が一致しません。", "backup_client_version": "PostgreSQLツールの版を確認できません。",
    "backup_pg_attver": "取得元とpg_dumpに既知の非互換があります。", "busy": "別の手動操作が実行中です。",
    "usb_missing": "USB未接続・ロック中です。", "usb_status": "USBの接続状態を確認できません。",
    "usb_device": "USBを独立した媒体として確認できません。", "usb_copy": "USBのコピー・再読取照合に失敗しました。",
    "usb_record": "USBの保存記録を作成できません。", "copy_conflict": "USBに内容の異なる同名ファイルがあります。",
    "archive_verify": "原本のSHA-256または完全復号に失敗しました。", "dump": "暗号化取得の完了を確認できません。",
    "local_storage": "G580の保存先・権限・容量を確認してください。", "interrupted": "前回の処理が正常に終了しませんでした。",
}
SAFETY = {"source_approval", "source_changed", "source_config", "source_unconfirmed",
          "backup_client_version", "backup_pg_attver", "usb_device", "copy_conflict"}


def parse_time(value):
    if not isinstance(value, str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value):
        raise ValueError("実行時刻は24時間表記のHH:MMで入力してください。")
    return time.fromisoformat(value)


def timestamp(value):
    result = datetime.fromisoformat(value)
    if result.utcoffset() is None:
        raise ValueError("タイムゾーン付き日時が必要です。")
    return result.astimezone(recovery.JST)


def moment():
    return datetime.now(recovery.JST)


def dates(now, clock):
    now = now.astimezone(recovery.JST)
    today = datetime.combine(now.date(), parse_time(clock), recovery.JST)
    day = timedelta(days=1)
    return (today - day, today) if now < today else (today, today + day)


def state_default():
    return {"version": 1, "jobs": {}, "pending": {}}


class Store:
    def __init__(self, base):
        self.base = base
        self.directory = base.config / "recovery-schedule"

    def get(self, name, default):
        path = self.directory / (name + ".json")
        if not os.path.lexists(path):
            return default
        guard.private_directory(self.directory)
        value = recovery.read_private_json(path, max_size=1024 * 1024)
        if not isinstance(value, dict) or value.get("version") != 1:
            raise ValueError("定期バックアップの記録を確認できません。")
        return value

    def put(self, name, value, *, replace=True):
        path = self.directory / (name + ".json")
        if os.path.lexists(path):
            guard.private_file(path)
        recovery.save_private_json(path, value, replace=replace)

    @contextmanager
    def lock(self):
        guard.private_directory(self.base.config)
        self.directory.mkdir(mode=0o700, exist_ok=True)
        guard.private_directory(self.directory)
        path = self.directory / ".lock"
        with open(path, "a", opener=lambda name, flags:
                  os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)) as lock:
            guard.private_file(path)
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise recovery.RecoveryError("schedule_busy", "定期処理を実行中です。",
                                             "処理の完了を待ってください。") from None
            yield

    def event(self, kind, now, **facts):
        self.put(f"event-{now:%Y%m%d%H%M%S%f}-{uuid4().hex}",
                 {"version": 1, "kind": kind, "at": now.isoformat(), **facts}, replace=False)

    def history(self):
        return [self.get(path.stem, {}) for path in sorted(self.directory.glob("event-*.json"), reverse=True)[:20]]

    def config(self):
        value = self.get("config", {"version": 1, "enabled": False, "clock": DEFAULT_TIME})
        if type(value.get("enabled")) is not bool:
            raise ValueError("定期実行の有効・無効を確認できません。")
        parse_time(value.get("clock"))
        if value["enabled"]:
            if not Path(value.get("config_path", "")).is_absolute() or not isinstance(value.get("source"), dict):
                raise ValueError("定期実行の取得元設定を確認できません。")
            if not isinstance(value.get("effective_at"), str):
                raise ValueError("定期実行の設定開始時刻を確認できません。")
            timestamp(value["effective_at"])
        return value

    def configure(self, selected, clock, enabled, *, now=None):
        parse_time(clock)
        now = now or moment()
        with self.lock():
            if enabled:
                source = recovery.approved_source(selected)
                profile = {"config_path": str(selected.config), "source": asdict(source)}
            else:
                previous = self.config()
                profile = {key: previous[key] for key in ("config_path", "source") if key in previous}
                try:
                    source = recovery.approved_source(selected)
                except recovery.RecoveryError:
                    pass
                else:
                    profile = {"config_path": str(selected.config), "source": asdict(source)}
            current = {"version": 1, "enabled": enabled, "clock": clock, **profile}
            previous = self.config()
            if current == {key: value for key, value in previous.items() if key != "effective_at"}:
                return previous
            current["effective_at"] = now.isoformat()
            self.put("config", current)
            self.event("config", now, enabled=enabled, clock=clock)
            return current


def bound_source(store, config):
    settings = recovery.Settings(Path(config["config_path"]), store.base.usb)
    expected = recovery.Source(**config["source"])
    if recovery.approved_source(settings) != expected:
        raise recovery.RecoveryError("source_changed", REASONS["source_changed"],
                                     "取得元を照合し、定期設定を保存し直してください。")
    return settings, expected


def pending_id(state, source):
    return next((backup_id for backup_id, item in sorted(state["pending"].items())
                 if item["render_id"] == source.render_id and not item.get("blocked")), None)


def timer_status():
    try:
        result = subprocess.run(["systemctl", "--user", "show", "--property=ActiveState", "--value",
                                 "bakeryhub-backup.timer"], capture_output=True, text=True, timeout=2)
    except (OSError, subprocess.SubprocessError):
        return "未確認"
    if result.returncode != 0:
        return "未確認"
    return {"active": "起動中", "inactive": "停止中", "failed": "異常停止"}.get(result.stdout.strip(), "未確認")


def inspect_archives(render_id):
    try:
        folder = guard.backup_directory()
    except FileNotFoundError:
        return
    for item in recovery.backup_catalog():
        _, _, receipt = recovery.existing(folder, item.backup_id)
        if receipt.get("render_id") == render_id:
            yield item, receipt


def report(store, *, now=None, render_id=None):
    now = now or moment()
    config = store.config()
    state = store.get("state", state_default())
    configured = config.get("source", {})
    render_id = render_id or configured.get("render_id")
    job = state["jobs"].get(render_id, {})
    archives = list(inspect_archives(render_id)) if render_id else []
    latest = archives[0][0] if archives else None
    capture_version = archives[0][1]["before"].get("postgres_version") if archives else None
    verified = next((item.backup_id for item, _ in archives if item.restore_status == "matched"), None)
    usb_at = max((item.usb_at for item, _ in archives if item.usb_at), default=None)
    enabled = config["enabled"]
    status = job.get("status", "scheduled") if enabled else "disabled"
    return {"enabled": enabled, "clock": config["clock"],
            "scheduled_db": configured.get("database"),
            "next_run": dates(now, config["clock"])[1].isoformat() if enabled else None,
            "last_run": job.get("last_run"), "status": status,
            "reason": REASONS.get(job.get("reason")), "next_action": STEPS[status],
            "acquired": latest.acquired_at.isoformat() if latest else None,
            "capture_version": capture_version,
            "usb_saved": usb_at.isoformat() if usb_at else None,
            "verified_backup": verified, "latest_isolated_verified": bool(latest and latest.restore_status == "matched")}


def _record(store, state, job, status, now, **facts):
    job.update(status=status, **facts)
    store.put("state", state)
    store.event(status, now, **facts)


def _interrupt(store, state, job, now, render_id):
    if job.get("status") not in {"running", "captured"}:
        return None
    began = timestamp(job["last_run"])
    for item, receipt in inspect_archives(render_id):
        if item.usb_at is None and timestamp(receipt["started_at"]) >= began:
            state["pending"].setdefault(item.backup_id, {"render_id": render_id})
    _record(store, state, job, "interrupted", now, reason="interrupted")
    return "interrupted"


def tick(store, *, now=None):
    """At most one logical backup slot or one USB resume per invocation."""
    observed = moment if now is None else lambda: now
    now = now or moment()
    with store.lock():
        config = store.config()
        if not config["enabled"]:
            return None, config.get("source", {}).get("render_id")
        state = store.get("state", state_default())
        identifier = config["source"]["render_id"]
        job = state["jobs"].setdefault(identifier, {})
        interruption = _interrupt(store, state, job, now, identifier)
        if interruption:
            return interruption, identifier
        saved_slot = job.get("slot")
        recent, _ = dates(now, config["clock"])
        slot = recent.isoformat()
        # Monotonic civil slots prevent clock rewind or a same-day time edit from repeating an acquisition.
        due = (recent >= timestamp(config["effective_at"])
               and (not saved_slot or timestamp(saved_slot).date() < recent.date()))
        if (job.get("status") == "busy" and job.get("retry_slot") == saved_slot == slot
                and recent >= timestamp(config["effective_at"])):
            due = True
        try:
            settings, source = bound_source(store, config)
        except recovery.RecoveryError as error:
            if job.get("status") != "stopped" or job.get("reason") != error.code:
                _record(store, state, job, "stopped", now, reason=error.code)
                return "stopped", identifier
            return None, identifier

        resume = None
        if not due:
            resume = pending_id(state, source)
            if resume:
                folder = guard.backup_directory()
                try:
                    _, _, receipt = recovery.existing(folder, resume)
                except recovery.RecoveryError as error:
                    state["pending"][resume]["blocked"] = True
                    _record(store, state, job, "stopped", now, reason=error.code, backup_id=resume)
                    return "stopped", identifier
                if receipt.get("render_id") != identifier:
                    state["pending"][resume]["blocked"] = True
                    _record(store, state, job, "stopped", now, reason="source_changed", backup_id=resume)
                    return "stopped", identifier
                if recovery.operation_record(folder, receipt, recovery.USB_SUFFIX):
                    state["pending"].pop(resume)
                    store.put("state", state)
                    return interruption, identifier
                try:
                    recovery.check_usb(settings)
                except recovery.RecoveryError as error:
                    if error.code == "usb_missing":
                        return interruption, identifier
                    state["pending"][resume]["blocked"] = True
                    _record(store, state, job, "stopped", now, reason=error.code, backup_id=resume)
                    return "stopped", identifier
        if not due and not resume:
            return interruption, identifier
        if due:
            if saved_slot != slot:
                job["retries"] = 0
            job["slot"] = slot
        job.pop("retry_slot", None)
        _record(store, state, job, "running", now, last_run=now.isoformat(), reason=None, backup_id=resume)

        def progress(stage, backup_id):
            if stage == "captured":
                state["pending"][backup_id] = {"render_id": identifier}
                _record(store, state, job, "captured", observed(), backup_id=backup_id)

        try:
            result = recovery.run_backup(settings, resume=resume is not None, backup_id=resume, notify=progress,
                                         expected_source=source)
        except recovery.RecoveryError as error:
            backup_id = error.backup_id or resume or job.get("backup_id")
            if error.code == "usb_missing" and backup_id:
                final = "usb_wait"
            elif error.code == "busy":
                final = "busy"
                if due:
                    count = job.get("retries", 0) + 1
                    job["retries"] = count
                    if count < 3:
                        job["retry_slot"] = slot
                    else:
                        final = "failed"
            else:
                final = "stopped" if error.code in SAFETY else "failed"
                if backup_id in state["pending"]:
                    state["pending"][backup_id]["blocked"] = True
            if final != "busy":
                job["retries"] = 0
            _record(store, state, job, final, observed(), reason=error.code, backup_id=backup_id)
            return final, identifier
        state["pending"].pop(result.backup_id, None)
        job["retries"] = 0
        _record(store, state, job, "saved", observed(), backup_id=result.backup_id, resumed=bool(resume))
        return "usb_resumed" if resume else "saved", identifier
