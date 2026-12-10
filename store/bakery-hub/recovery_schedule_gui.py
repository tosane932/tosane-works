"""定期バックアップとDB期限を表示するRecovery画面。"""

from queue import Empty, Queue
from threading import Thread
import tkinter as tk
from tkinter import messagebox, simpledialog, ttk

import recovery
import recovery_monitor as monitor
import recovery_schedule as schedule


COLORS = {"normal": "#205a43", "waiting": "#245e80", "checking": "#78520d",
          "warning": "#a24417", "danger": "#9c372e"}
BACKUP_MARKS = {
    "disabled": ("○", "checking"), "scheduled": ("○", "waiting"), "running": ("●", "waiting"),
    "captured": ("✓", "waiting"), "usb_wait": ("!", "checking"), "saved": ("✓", "normal"),
    "failed": ("×", "danger"), "stopped": ("×", "danger"), "busy": ("○", "waiting"),
    "interrupted": ("×", "danger"),
}
DEADLINE_MARKS = {
    "通常": ("✓", "normal"), "要確認": ("?", "checking"), "注意": ("!", "checking"),
    "警告": ("!", "warning"), "重要": ("!", "warning"), "緊急": ("×", "danger"),
}


def displayed_time(value):
    return schedule.timestamp(value).strftime("%Y-%m-%d %H:%M JST") if value else "記録なし"


class ScheduleWindow:
    def __init__(self, parent, base, selected):
        self.store = schedule.Store(base)
        self.selected = selected
        self.root = tk.Toplevel(parent)
        self.root.title("Bakery Hub Recovery｜定期バックアップ・DB期限")
        self.root.transient(parent)
        self.root.minsize(690, 510)
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.events = Queue()
        self.busy = False
        self.loaded = False
        self.enabled = tk.BooleanVar(self.root)
        self.clock = tk.StringVar(self.root, schedule.DEFAULT_TIME)
        self.action = tk.StringVar(self.root, "保存済みの状態を確認しています。")
        self.backup = tk.StringVar(self.root)
        self.expiry = tk.StringVar(self.root)
        self.backup_text = tk.StringVar(self.root)
        self.expiry_text = tk.StringVar(self.root)
        self.notice_text = tk.StringVar(self.root)

        panel = ttk.Frame(self.root, padding=18)
        panel.pack(fill="both", expand=True)
        panel.columnconfigure(0, weight=1)
        panel.columnconfigure(1, weight=1)
        self.backup_label = ttk.Label(panel, textvariable=self.backup, font=("TkDefaultFont", 14, "bold"))
        self.expiry_label = ttk.Label(panel, textvariable=self.expiry, font=("TkDefaultFont", 14, "bold"))
        for column, (label, variable) in enumerate(((self.backup_label, self.backup_text),
                                                  (self.expiry_label, self.expiry_text))):
            label.grid(row=0, column=column, sticky="w", padx=7, pady=(0, 8))
            ttk.Label(panel, textvariable=variable, justify="left", wraplength=330).grid(
                row=1, column=column, sticky="nw", padx=7)
        controls = ttk.Frame(panel)
        controls.grid(row=2, column=0, sticky="w", pady=13)
        self.toggle = ttk.Checkbutton(controls, text="定期実行", variable=self.enabled)
        self.toggle.pack(side="left")
        self.time_entry = ttk.Entry(controls, textvariable=self.clock, width=6)
        self.time_entry.pack(side="left", padx=5)
        ttk.Label(controls, text="JST").pack(side="left")
        self.save_button = ttk.Button(controls, text="設定を保存", command=self.save)
        self.save_button.pack(side="left", padx=5)
        monitor_controls = ttk.Frame(panel)
        monitor_controls.grid(row=2, column=1, sticky="w", pady=13)
        self.manual_button = ttk.Button(monitor_controls, text="期限を手動登録…", command=self.manual)
        self.manual_button.pack(side="left")
        self.refresh_button = ttk.Button(monitor_controls, text="期限を確認", command=self.refresh_expiry)
        self.refresh_button.pack(side="left", padx=5)
        ttk.Label(panel, textvariable=self.action, justify="left", wraplength=620).grid(
            row=3, column=0, columnspan=2, sticky="w", padx=7, pady=5)
        ttk.Label(panel, textvariable=self.notice_text, justify="left", wraplength=620,
                  foreground=COLORS["checking"]).grid(row=4, column=0, columnspan=2, sticky="w", padx=7, pady=5)
        self.watch = self.root.after(100, self.drain)
        self.poll = self.root.after(15000, self.poll_status)
        self.start(self.snapshot)

    def snapshot(self):
        try:
            source = recovery.approved_source(self.selected)
        except recovery.RecoveryError:
            source = None
        backup = schedule.report(self.store) # 定期実行に固定したDBの記録。
        scoped = schedule.report(self.store, render_id=source.render_id) if source else None
        configured = self.store.config().get("source", {})
        identifiers = dict.fromkeys((configured.get("render_id"), source.render_id if source else None))
        alerts = [alert for identifier in identifiers if identifier
                  for alert in monitor.open_alerts(self.store, identifier)]
        return backup, monitor.status(self.store, source) if source else None, scoped, schedule.timer_status(), alerts

    def fill(self, result):
        backup, expiry, scoped, timer, alerts = result
        delivery = {"accepted": "通知サービス受付", "unavailable": "デスクトップ通知失敗",
                    "unknown": "デスクトップ通知の結果未確認"}
        self.notice_text.set("\n".join(["要確認の通知", *(
            f"{alert['title']}（{delivery.get(alert.get('delivery'), delivery['unknown'])}）\n{alert['message']}"
            for alert in alerts
        )]) if alerts else "")
        if not self.loaded:
            self.enabled.set(backup["enabled"])
            self.clock.set(backup["clock"])
            self.loaded = True
        key = backup["status"]
        icon, color = BACKUP_MARKS[key]
        self.backup.set(f"{icon} {schedule.STATUSES[key]}")
        self.backup_label.configure(foreground=COLORS[color])
        isolated = "隔離復元検証済み" if backup["latest_isolated_verified"] else "隔離復元未検証"
        self.backup_text.set(
            f"定期実行　{'有効' if backup['enabled'] else '無効'} ／ {backup['clock']} JST\n"
            f"ユーザータイマー　{timer}\n予定のDB　{backup['scheduled_db'] or '未設定'}\n"
            f"次回予定　{displayed_time(backup['next_run'])}\n最終実行　{displayed_time(backup['last_run'])}\n"
            f"最終取得　{displayed_time(backup['acquired'])}\n最終USB保存　{displayed_time(backup['usb_saved'])}\n"
            f"最新世代の照合　{isolated}\n{backup['reason'] or ''}")
        self.action.set(backup["next_action"])
        if expiry is None:
            self.expiry.set("? 要確認")
            self.expiry_text.set("承認済み取得元を確認してください。")
            self.expiry_label.configure(foreground=COLORS["checking"])
            return
        icon, color = DEADLINE_MARKS[expiry["level"]]
        self.expiry.set(f"{icon} 期限監視　{expiry['level']}")
        self.expiry_label.configure(foreground=COLORS[color])
        origin = {None: "未確認", "api": "Render API", "dashboard": "Dashboardの手動登録"}[expiry["origin"]]
        remaining = f"{expiry['days']}日" if expiry["days"] is not None else "未確認"
        api_note = "\nAPIの期限情報は要確認" if expiry["api_problem"] else ""
        version = expiry["postgres_version"] or scoped["capture_version"] or "未確認"
        version_note = "（API）" if expiry["postgres_version"] else "（最新取得記録）" if scoped["capture_version"] else ""
        self.expiry_text.set(
            f"現在の承認済みDB　{expiry['database']}\n"
            f"Render ID　{expiry['render_id']}\nPostgreSQL　{version}{version_note}\n"
            f"稼働状態　{expiry['running'] or '未確認'}\n有効期限　{displayed_time(expiry['expires'])}\n"
            f"残り　{remaining}\n出所　{origin}\n最終確認　{displayed_time(expiry['checked_at'])}{api_note}\n"
            f"{expiry['message']}\n最新の取得時点一致世代\n{scoped['verified_backup'] or '記録なし'}")

    def save(self):
        clock, enabled = self.clock.get().strip(), self.enabled.get()
        try:
            schedule.parse_time(clock)
        except ValueError as exc:
            self.action.set(str(exc))
            return
        if enabled and not messagebox.askyesno(
                "定期バックアップ設定", "この承認済みDBを定期取得先として保存しますか。タイマーの登録は別の手順です。",
                parent=self.root):
            return

        def work():
            self.store.configure(self.selected, clock, enabled)
            return self.snapshot()

        self.loaded = False
        self.start(work)

    def manual(self):
        value = simpledialog.askstring("Render DBの期限",
                                       "Dashboardで確認した有効期限（時差付きISO日時）を入力してください。",
                                       parent=self.root)
        if value is not None:
            try:
                schedule.timestamp(value)
            except ValueError:
                self.action.set("有効期限はタイムゾーン付きISO形式で入力してください。")
                return

            def work():
                monitor.manual(self.store, self.selected, value)
                return self.snapshot()

            self.start(work)

    def refresh_expiry(self):
        def work():
            source = recovery.approved_source(self.selected)
            with self.store.lock():
                monitor.refresh(self.store, source, schedule.moment(), force=True)
            return self.snapshot()

        self.start(work)

    def set_controls(self):
        state = "disabled" if self.busy else "normal"
        for widget in (self.toggle, self.time_entry, self.save_button, self.manual_button, self.refresh_button):
            widget.configure(state=state)

    def start(self, work):
        if self.busy:
            return
        self.busy = True
        self.set_controls()

        def worker():
            try:
                self.events.put((True, work()))
            except recovery.RecoveryError as exc:
                self.events.put((False, f"{exc} {exc.remedy}"))
            except Exception:
                self.events.put((False, "定期設定を確認できません。承認済み取得元とローカル記録を確認してください。"))

        Thread(target=worker, daemon=True).start()

    def drain(self):
        try:
            ok, value = self.events.get_nowait()
        except Empty:
            pass
        else:
            self.busy = False
            self.set_controls()
            if ok:
                self.fill(value)
            else:
                self.action.set(value)
        self.watch = self.root.after(100, self.drain)

    def poll_status(self):
        self.start(self.snapshot)
        self.poll = self.root.after(15000, self.poll_status)

    def close(self):
        if self.busy:
            self.action.set("状態の読み込みが完了するまでお待ちください。")
            return
        self.root.after_cancel(self.watch)
        self.root.after_cancel(self.poll)
        self.root.destroy()
