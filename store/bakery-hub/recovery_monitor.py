"""期限照会、警告判定、デスクトップ通知。Renderへの通信は固定GETだけ。"""

from datetime import timedelta
import json
import math
import os
import re
import ssl
import subprocess
from urllib import error, request

import production_backup_guard as guard
import recovery
import recovery_schedule as schedule


MAX_BODY = 128 * 1024
REFRESH = timedelta(hours=1)
EXPIRY_BANDS = (
    (0, "expired", "緊急", "有効期限を経過しています。稼働状態を確認してください"),
    (1, "day1", "緊急", "DB期限が迫っています。移行準備を確認してください"),
    (3, "day3", "重要", "最新原本・USB・隔離復元結果を確認してください"),
    (7, "day7", "警告", "次回DB更新の準備をしてください"),
    (14, "day14", "注意", "最新バックアップを確認してください"),
    (30, "day30", "注意", "DBの有効期限を確認してください"),
)
UNKNOWN = ("unknown", "要確認", "DBの期限情報を確認できません")
NORMAL = ("normal", "通常", "有効期限・残り日数を確認できます")
NOTIFICATIONS = {
    "saved": ("保存完了", "暗号化原本とUSBの独立照合が完了しました"),
    "usb_resumed": ("USB保存完了", "取得済みの原本から検証と保存を再開しました"),
    "usb_wait": ("USB保存待ち", schedule.STEPS["usb_wait"]),
    "failed": ("バックアップ失敗", schedule.STEPS["failed"]),
    "stopped": ("バックアップ安全停止", schedule.STEPS["stopped"]),
    "interrupted": ("定期処理の異常終了", schedule.STEPS["interrupted"]),
}
GET_ERRORS = (OSError, ValueError, KeyError, TypeError, error.URLError)


class RejectRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def fetch(source, token_path):
    token_path = guard.private_file(token_path)
    if token_path.stat().st_size > 512:
        raise ValueError("Invalid credential")
    token = token_path.read_text(encoding="ascii").strip()
    if not re.fullmatch(r"[A-Za-z0-9._~-]{8,512}", token):
        raise ValueError("Invalid credential")
    if not re.fullmatch(r"dpg-[a-z0-9]+-[a-z0-9]+", source.render_id):
        raise ValueError("Invalid Render resource ID")
    opener = request.build_opener(request.ProxyHandler({}), RejectRedirect(),
                                  request.HTTPSHandler(context=ssl.create_default_context()))
    query = request.Request(f"https://api.render.com/v1/postgres/{source.render_id}", method="GET",
                            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
    with opener.open(query, timeout=5) as response:
        body = response.read(MAX_BODY + 1)
        if len(body) > MAX_BODY:
            raise ValueError("Unexpected response size")
    return json.loads(body)


def metadata(source, payload, now):
    if payload["id"] != source.render_id or payload["databaseName"] != source.database:
        raise ValueError("Render returned a different DB")
    status, version = payload["status"], str(payload["version"])
    if (not isinstance(status, str) or not re.fullmatch(r"[a-z][a-z0-9_ -]{0,35}", status)
            or not re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{1,3}){0,2}", version)):
        raise ValueError("Invalid Render metadata")
    expires = payload.get("expiresAt")
    return {"expires": schedule.timestamp(expires).isoformat() if expires is not None else None,
            "status": status, "postgres_version": version, "checked_at": now.isoformat(), "source": "api"}


def manual(store, selected, expires, *, now=None):
    now = now or schedule.moment()
    source = recovery.approved_source(selected)
    expiry = schedule.timestamp(expires)
    with store.lock():
        config = store.config()
        if not config["enabled"]:
            store.put("config", config | {"config_path": str(selected.config), "source": vars(source)})
        inventory = store.get("expiry", {"version": 1, "databases": {}})
        row = inventory["databases"].setdefault(source.render_id, {})
        row["manual"] = {"expires": expiry.isoformat(), "source": "dashboard", "checked_at": now.isoformat()}
        store.put("expiry", inventory)
        store.event("expiry_manual", now, render_id=source.render_id, expires=expiry.isoformat())


def assessment(expires, now, *, bands=EXPIRY_BANDS):
    if not expires:
        return (*UNKNOWN, None)
    delta = schedule.timestamp(expires) - now
    remaining = math.ceil(delta.total_seconds() / 86400)
    for days, code, level, label in bands:
        if delta <= timedelta(days=days):
            return code, level, label, max(0, remaining)
    return (*NORMAL, remaining)


def status(store, source, *, now=None):
    now = now or schedule.moment()
    inventory = store.get("expiry", {"version": 1, "databases": {}})
    row = inventory["databases"].get(source.render_id, {})
    api = row.get("api", {})
    problem = row.get("problem")
    if api and now - schedule.timestamp(api["checked_at"]) >= timedelta(days=1):
        problem = problem or "api_stale"
    if api.get("expires") and not problem:
        expiry = api
    else:
        expiry = row.get("manual", {})
    code, level, label, days = assessment(expiry.get("expires"), now)
    return {"database": source.database, "render_id": source.render_id, "postgres_version": api.get("postgres_version"),
            "running": api.get("status") if problem in {None, "api_deadline_missing"} else None,
            "last_api_attempt": row.get("last_attempt"),
            "expires": expiry.get("expires"), "origin": expiry.get("source"), "checked_at": expiry.get("checked_at"),
            "api_problem": problem, "band": code, "level": level, "message": label, "days": days}


def desktop(title, message, urgent):
    subprocess.run(["notify-send", "--app-name=Bakery Hub Recovery",
                    "--urgency=critical" if urgent else "--urgency=normal", title, message],
                   check=True, timeout=5, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def delivery_failure(error):
    if isinstance(error, FileNotFoundError):
        return "command_missing"
    if isinstance(error, subprocess.TimeoutExpired):
        return "timeout"
    if isinstance(error, subprocess.CalledProcessError):
        return "nonzero_exit"
    return "local_error"


def notification_journal(store):
    return store.get("notifications", {"version": 1, "subjects": {}})


def open_alerts(store, render_id):
    alerts = notification_journal(store)["subjects"]
    return [alerts[subject] for prefix in ("backup-alert", "expiry", "expiry-api")
            if (subject := f"{prefix}:{render_id}") in alerts and alerts[subject].get("title")]


def clear_notice(store, subject, *, key=None):
    journal = notification_journal(store)
    existing = journal["subjects"].get(subject)
    if existing and (key is None or existing["key"] == key):
        del journal["subjects"][subject]
        store.put("notifications", journal)


def notify(store, key, subject, title, message, now, *, urgent=False, send=desktop):
    """Record one attempt per active event. A failed delivery remains visible locally."""
    journal = notification_journal(store)
    previous = journal["subjects"].get(subject)
    if previous and previous["key"] == key:
        if "title" not in previous:
            # Existing journals did not distinguish accepted and failed delivery.
            previous.update(title=title, message=message, delivery="unknown")
            store.put("notifications", journal)
        return
    item = {"key": key, "at": now.isoformat(), "title": title, "message": message, "delivery": "unknown"}
    journal["subjects"][subject] = item
    store.put("notifications", journal)
    try:
        send(title, message, urgent)
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        item.update(delivery="unavailable", reason=delivery_failure(error))
        store.put("notifications", journal)
        store.event("notification_failed", now, subject=subject, reason=item["reason"])
    else:
        item["delivery"] = "accepted"
        store.put("notifications", journal)
        store.event("notification_sent", now, subject=subject)


def refresh(store, source, now, *, force=False, reader=fetch):
    token_file = store.directory / "render-read-token"
    if not os.path.lexists(token_file):
        return
    inventory = store.get("expiry", {"version": 1, "databases": {}})
    row = inventory["databases"].setdefault(source.render_id, {})
    if not force and "last_attempt" in row and now - schedule.timestamp(row["last_attempt"]) < REFRESH:
        return
    row["last_attempt"] = now.isoformat()
    try:
        row["api"] = metadata(source, reader(source, token_file), now)
        row["problem"] = None if row["api"]["expires"] else "api_deadline_missing"
    except GET_ERRORS:
        row["problem"] = "api_unavailable"
    store.put("expiry", inventory)
    store.event("expiry_check", now, result=row["problem"] or "ok")


def cycle(store, *, now=None, reader=fetch, send=desktop):
    outcome, observed_id = schedule.tick(store, now=now)
    now = now or schedule.moment()
    with store.lock():
        config = store.config()
        profile = config.get("source")
        if not profile:
            return outcome
        expected = recovery.Source(**profile)
        alert_subject = f"backup-alert:{expected.render_id}"
        state = store.get("state", schedule.state_default())
        previous = notification_journal(store)["subjects"].get(alert_subject, {})
        if previous.get("key", "").startswith("usb_wait:"):
            archive = previous["key"].split(":", 2)[-1]
            if archive not in state["pending"]:
                clear_notice(store, alert_subject, key=previous["key"])
        if outcome in NOTIFICATIONS and observed_id == expected.render_id:
            job = state["jobs"].get(expected.render_id, {})
            group = "backup-success" if outcome in {"saved", "usb_resumed"} else "backup-alert"
            title, message = NOTIFICATIONS[outcome]
            if group == "backup-success":
                key = f"{outcome}:{job.get('backup_id')}"
                if outcome == "saved":
                    clear_notice(store, alert_subject)
            else:
                key = f"{outcome}:{job.get('reason')}:{job.get('backup_id') or job.get('slot')}"
            notify(store, key, f"{group}:{expected.render_id}", title, message, now,
                   urgent=outcome in {"failed", "stopped", "interrupted"}, send=send)
        try:
            _, source = schedule.bound_source(store, config)
        except recovery.RecoveryError:
            return outcome
        refresh(store, source, now, reader=reader)
        info = status(store, source, now=now)
        if info["band"] != "normal":
            key = f"{info['band']}:{info['expires']}:{info['api_problem']}"
            message = info["message"]
            if info["band"] == "unknown" and info["api_problem"]:
                message += "。Render APIの期限情報を取得できませんでした。"
            notify(store, key, f"expiry:{source.render_id}", info["level"], message, now,
                   urgent=info["level"] in {"緊急", "重要"}, send=send)
        else:
            clear_notice(store, f"expiry:{source.render_id}")
        if info["api_problem"] and info["origin"] == "dashboard":
            notify(store, info["api_problem"], f"expiry-api:{source.render_id}", "期限取得を要確認",
                   "Renderの自動期限確認に失敗しました。表示中の期限はDashboardで確認した手動値です。",
                   now, send=send)
        else:
            clear_notice(store, f"expiry-api:{source.render_id}")
    return outcome
