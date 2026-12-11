"""Lubuntu向けの手動バックアップ画面。取得・検証・保存は recovery に委ねる。"""

import argparse
from dataclasses import replace
from queue import Empty, SimpleQueue
import sys
from threading import Thread


try:
    import tkinter as tk
    from tkinter import filedialog, font, messagebox, ttk
except ImportError:
    tk = None

import recovery
import recovery_restore


BACKGROUND = "#f5f2e9"
SURFACE = "#ffffff"
INK = "#24352c"
MUTED = "#4b5c52"
GREEN = "#205a43"
AMBER = "#78520d"
RED = "#9c372e"
STAGES = ("source_checked", "captured", "verified", "copied")
RESTORE_STAGES = ("archive_checked", "isolated_ready", "restored", "restore_checked")
NEXT_STAGE = {
    "source_checked": "同じスナップショットから表の照合記録とバックアップを取得しています。",
    "captured": "暗号文のSHA-256と完全復号を検証しています。",
    "verified": "USBへの保存と再読取照合を行っています。",
    "archive_checked": "ネットワークなしの隔離DBを準備しています。",
    "isolated_ready": "暗号文を復号しながら隔離DBへ復元しています。",
    "restored": "全表、データ指紋、参照整合性を検査しています。",
}


class RecoveryWindow:
    def __init__(self, root, settings, pinned_source=None):
        self.root = root
        self.settings = settings
        self.pinned_source = pinned_source
        self.source = None
        self.backups = []
        self.usb_ready = False
        self.busy = False
        self.events = SimpleQueue()
        self.config_text = tk.StringVar(root, str(settings.config))
        self.source_text = tk.StringVar(root)
        self.connection_text = tk.StringVar(root, "未確認")
        self.usb_text = tk.StringVar(root)
        self.latest_text = tk.StringVar(root)
        self.usb_at_text = tk.StringVar(root)
        self.archive_text = tk.StringVar(root)
        self.status_text = tk.StringVar(root, "操作を選んでください")
        self.detail_text = tk.StringVar(root)
        self.step = tk.IntVar(root, 0)

        root.title("Bakery Hub Recovery")
        root.configure(background=BACKGROUND)
        root.minsize(650, 510)
        root.protocol("WM_DELETE_WINDOW", self.close)
        self._layout()
        self.refresh()
        self.event_timer = root.after(80, self._drain_events)
        self.usb_timer = root.after(1500, self._poll_usb)

    def _layout(self):
        style = ttk.Style(self.root)
        style.theme_use("clam")
        families = set(font.families(self.root))
        self.font_family = next((name for name in ("Noto Sans CJK JP", "Noto Sans JP", "IPAGothic", "TakaoPGothic")
                                 if name in families), font.nametofont("TkDefaultFont", self.root).actual("family"))
        for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont"):
            font.nametofont(name, self.root).configure(family=self.font_family)
        style.configure("TButton", font=(self.font_family, 11), padding=(12, 7))
        style.configure("Primary.TButton", foreground=SURFACE, background=GREEN, padding=(16, 9))
        style.map("Primary.TButton", foreground=[("disabled", MUTED)],
                  background=[("disabled", "#e2e9e3"), ("active", "#174631")])
        style.configure("Recovery.Horizontal.TProgressbar", background=GREEN,
                        troughcolor="#e2e9e3", bordercolor="#e2e9e3")
        body = tk.Frame(self.root, background=BACKGROUND, padx=24, pady=20)
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=1, minsize=520)
        self._label(body, "Bakery Hub Recovery", canvas=BACKGROUND, size=22, bold=True).grid(
            row=0, column=0, sticky="w")
        self._label(body, "店長の困りごとを、シンプルに解決。", canvas=BACKGROUND, color=MUTED).grid(
            row=1, column=0, sticky="w", pady=(2, 14))

        overview = tk.Frame(body, background=SURFACE, padx=16, pady=12)
        overview.grid(row=2, column=0, sticky="ew")
        overview.columnconfigure(1, weight=1)
        self._label(overview, "接続設定").grid(row=0, column=0, sticky="w", padx=(0, 14))
        ttk.Entry(overview, textvariable=self.config_text, state="readonly", width=40).grid(
            row=0, column=1, sticky="ew")
        self.choose_button = ttk.Button(overview, text="選ぶ…", command=self.choose_config)
        self.choose_button.grid(row=0, column=2, padx=(8, 0))
        self.remember_button = ttk.Button(overview, text="次回も使う", command=self.remember_config)
        self.remember_button.grid(row=0, column=3, padx=(8, 0))
        for row, (label, var) in enumerate((
            ("承認済みのDB", self.source_text), ("実際のDB接続", self.connection_text),
            ("USB", self.usb_text), ("最新の取得完了日時", self.latest_text),
            ("USB保存完了日時", self.usb_at_text),
        ), 1):
            self._label(overview, label).grid(row=row, column=0, sticky="nw", padx=(0, 14), pady=(5, 0))
            value = self._label(overview, variable=var, bold=row == 3, wrap=420)
            value.grid(row=row, column=1, columnspan=3, sticky="w", pady=(5, 0))
            if row == 3:
                self.usb_label = value

        actions = tk.Frame(body, background=BACKGROUND)
        actions.grid(row=3, column=0, sticky="ew", pady=(14, 10))
        actions.columnconfigure(1, weight=1)
        self.backup_button = ttk.Button(actions, text="バックアップを実行", style="Primary.TButton",
                                        command=self.start_backup)
        self.backup_button.grid(row=0, column=0, sticky="w")
        self.refresh_button = ttk.Button(actions, text="表示を更新", command=lambda: self.refresh(interactive=True))
        self.refresh_button.grid(row=0, column=2, sticky="e")
        self._label(actions, "対象のバックアップ世代", canvas=BACKGROUND).grid(row=1, column=0, sticky="w", pady=(9, 0))
        self.resume_choice = ttk.Combobox(actions, state="readonly", width=37)
        self.resume_choice.grid(row=1, column=1, sticky="ew", padx=(4, 8), pady=(9, 0))
        self.resume_choice.bind("<<ComboboxSelected>>", lambda event: self._archive_status())
        self.resume_button = ttk.Button(actions, text="検証・保存を再開", command=self.start_resume)
        self.resume_button.grid(row=1, column=2, sticky="e", pady=(9, 0))
        self._label(actions, variable=self.archive_text, canvas=BACKGROUND, color=MUTED, wrap=560).grid(
            row=2, column=0, columnspan=2, sticky="w", pady=(8, 0))
        self.restore_button = ttk.Button(actions, text="隔離復元を検証", command=self.start_restore)
        self.restore_button.grid(row=2, column=2, sticky="e", pady=(8, 0))
        self.production_button = ttk.Button(actions, text="本番復元・切り替え…", command=self.open_production)
        self.production_button.grid(row=3, column=2, sticky="e", pady=(8, 0))
        self.schedule_button = ttk.Button(actions, text="定期バックアップ・DB期限…", command=self.open_schedule)
        self.schedule_button.grid(row=3, column=0, columnspan=2, sticky="w", pady=(8, 0))

        activity = tk.Frame(body, background=SURFACE, padx=16, pady=12)
        activity.grid(row=4, column=0, sticky="ew")
        activity.columnconfigure(0, weight=1)
        self.status_label = self._label(activity, variable=self.status_text, size=13, bold=True, wrap=500)
        self.status_label.grid(row=0, column=0, sticky="w")
        ttk.Progressbar(activity, style="Recovery.Horizontal.TProgressbar",
                        maximum=len(STAGES), variable=self.step).grid(row=1, column=0, sticky="ew", pady=8)
        detail = self._label(activity, variable=self.detail_text, color=MUTED, wrap=500)
        detail.grid(row=2, column=0, sticky="ew")
        detail.bind("<Configure>", lambda event: detail.configure(wraplength=event.width))

    def _label(self, parent, text="", *, variable=None, canvas=SURFACE, color=INK, size=11, bold=False, wrap=0):
        return tk.Label(parent, text=text, textvariable=variable, background=canvas, foreground=color,
                        font=(self.font_family, size, "bold" if bold else "normal"),
                        anchor="w", justify="left", wraplength=wrap)

    def refresh(self, preferred=None, *, interactive=False):
        selected = self.resume_choice.current()
        if preferred is None and 0 <= selected < len(self.backups):
            preferred = self.backups[selected].backup_id
        try:
            self.source = recovery.approved_source(self.settings)
            if self.pinned_source is not None and self.source != self.pinned_source:
                raise recovery.RecoveryError("source_changed", "前回保存した取得元から承認情報が変わりました。",
                                             "設定を選び直し、DBを確認してください。")
            self.source_text.set(f"{self.source.database}（{self.source.service}）")
            source_help = ""
        except recovery.RecoveryError as error:
            self.source = None
            self.connection_text.set("未確認")
            self.source_text.set("未承認・要確認")
            source_help = f"{error}\n{error.remedy}"

        try:
            self.backups = recovery.backup_catalog()
            latest = (self.backups[0].acquired_at.strftime("%Y/%m/%d %H:%M:%S JST")
                      if self.backups else "記録なし")
            self.latest_text.set(latest)
            usb_at = max((backup.usb_at for backup in self.backups if backup.usb_at), default=None)
            self.usb_at_text.set(usb_at.strftime("%Y/%m/%d %H:%M:%S JST") if usb_at else "記録なし")
            storage_help = ""
        except recovery.RecoveryError as error:
            self.backups = []
            self.latest_text.set("保存先を要確認")
            self.usb_at_text.set("保存先を要確認")
            storage_help = f"{error}\n{error.remedy}"
        self.resume_choice.configure(values=[
            f"{backup.acquired_at:%Y/%m/%d %H:%M:%S}   {backup.backup_id.removesuffix('.dump.age').rsplit('_', 1)[-1]}"
            for backup in self.backups
        ])
        if self.backups:
            index = next((i for i, backup in enumerate(self.backups) if backup.backup_id == preferred), 0)
            self.resume_choice.current(index)
        else:
            self.resume_choice.set("")
        self._archive_status()
        usb_help = self._refresh_usb()
        if interactive or self.status_text.get() == "操作を選んでください":
            self.step.set(0)
            self._status("操作を選んでください", source_help or storage_help or usb_help or
                         "処理を行う世代と、取得・USB保存・隔離復元の状態を確認できます。")

    def _archive_status(self):
        index = self.resume_choice.current()
        if not 0 <= index < len(self.backups):
            self.archive_text.set("取得済みの世代がありません")
            return
        backup = self.backups[index]
        verified = {"matched": "隔離復元・取得時点照合済み", "validated": "隔離復元済み（元データ比較なし）",
                    "failed": "隔離復元結果を要確認"}.get(backup.restore_status, "隔離復元未検証")
        usb = "USB保存済み" if backup.usb_at else "USB保存の記録なし"
        self.archive_text.set(f"取得済み ／ {usb} ／ {verified}")

    def _refresh_usb(self):
        help_text = ""
        try:
            recovery.check_usb(self.settings)
        except recovery.RecoveryError as error:
            self.usb_ready = False
            self.usb_text.set("未接続・ロック中" if error.code == "usb_missing" else "接続を要確認")
            self.usb_label.configure(foreground=AMBER)
            help_text = f"{error}\n{error.remedy}"
        else:
            self.usb_ready = True
            self.usb_text.set("接続済み")
            self.usb_label.configure(foreground=GREEN)
        self._buttons()
        return help_text

    def _poll_usb(self):
        self._refresh_usb()
        self.usb_timer = self.root.after(1500, self._poll_usb)

    def _buttons(self):
        self.choose_button.configure(state="disabled" if self.busy else "normal")
        self.remember_button.configure(state="normal" if not self.busy and self.source else "disabled")
        self.refresh_button.configure(state="disabled" if self.busy else "normal")
        self.backup_button.configure(state="normal" if not self.busy and self.source else "disabled")
        can_choose = not self.busy and bool(self.backups)
        self.resume_choice.configure(state="readonly" if can_choose else "disabled")
        self.resume_button.configure(state="normal" if can_choose and self.usb_ready else "disabled")
        self.restore_button.configure(state="normal" if can_choose and self.usb_ready else "disabled")
        self.production_button.configure(state="normal" if not self.busy and self.source else "disabled")
        self.schedule_button.configure(state="disabled" if self.busy else "normal")

    def open_schedule(self):
        if not self.busy:
            from recovery_schedule_gui import ScheduleWindow
            child = ScheduleWindow(self.root, recovery.Settings.for_g580(), self.settings)
            child.root.grab_set()
            self.root.wait_window(child.root)

    def open_production(self):
        if not self.busy and self.source:
            from recovery_phase4_gui import ProductionWindow
            child = ProductionWindow(self.root, self.settings, (INK, AMBER, RED))
            self.root.wait_window(child.root)

    def choose_config(self):
        if self.busy:
            return
        choice = filedialog.askdirectory(parent=self.root, title="既存の接続設定ディレクトリを選択",
                                         initialdir=str(self.settings.config), mustexist=True)
        if choice:
            self.settings = replace(self.settings, config=recovery.Settings.for_g580(choice).config)
            self.pinned_source = None
            self.connection_text.set("未確認")
            self.config_text.set(str(self.settings.config))
            self.refresh(interactive=True)

    def remember_config(self):
        if self.busy or self.source is None or not messagebox.askokcancel(
                "起動時の設定", f"次回から {self.source.database} の承認済み設定を開きますか。", parent=self.root):
            return
        try:
            recovery.remember_desktop_selection(recovery.Settings.for_g580(), self.settings, self.source)
        except recovery.RecoveryError as error:
            self._status(str(error), error.remedy, RED)
        else:
            self.pinned_source = self.source
            self._status("次回の設定を保存しました", "デスクトップアイコンから開いたときに使われます。", GREEN)

    def start_backup(self):
        if not self.busy and self.source is not None:
            self._start(backup_id=None, source=self.source)

    def start_resume(self):
        selected = self.resume_choice.current()
        if not self.busy and self.usb_ready and 0 <= selected < len(self.backups):
            self._start(backup_id=self.backups[selected].backup_id, source=None)

    def start_restore(self):
        selected = self.resume_choice.current()
        if self.busy or not self.usb_ready or not 0 <= selected < len(self.backups):
            return
        backup_id = self.backups[selected].backup_id
        if messagebox.askokcancel("隔離復元を確認", f"{backup_id}\n\n一時Docker DBに復元して検証しますか。",
                                  parent=self.root):
            self._start(backup_id=backup_id, source=None, restore=True)

    def _start(self, *, backup_id, source, restore=False):
        self.busy = True
        self._buttons()
        self.step.set(2 if backup_id and not restore else 0)
        if restore:
            self._status("取得元記録と暗号化原本を確認しています", backup_id)
        elif backup_id:
            self._status("検証・保存を再開しています", backup_id)
        else:
            self.connection_text.set("確認中")
            self._status("取得元のDBを確認しています",
                         "" if self.usb_ready else "USB接続前はG580に原本を保存し、検証・保存を保留します。")
        try:
            Thread(target=self._run, args=(self.settings, backup_id, source, restore)).start()
        except RuntimeError:
            self.busy = False
            self._buttons()
            self._status("処理を開始できませんでした", "アプリを開き直して再実行してください。", RED)

    def _run(self, settings, backup_id, source, restore):
        notify = lambda stage, archive: self.events.put(("progress", stage, archive))
        try:
            if restore:
                result = recovery_restore.restore_backup(settings, backup_id, confirmed=True, notify=notify)
            else:
                result = recovery.run_backup(settings, resume=backup_id is not None, backup_id=backup_id,
                                             expected_source=source, notify=notify)
        except recovery.RecoveryError as error:
            self.events.put(("error", error, backup_id, restore))
        except Exception:
            error = recovery.RecoveryError("unexpected", "処理中に予期しない問題が発生しました。",
                                           "保存先と接続状態を確認し、アプリを開き直してください。")
            self.events.put(("error", error, backup_id, restore))
        else:
            self.events.put(("done", result, restore))

    def _drain_events(self):
        try:
            while True:
                kind, *data = self.events.get_nowait()
                if kind == "progress":
                    stage, _ = data
                    stages = STAGES if stage in STAGES else RESTORE_STAGES
                    self.step.set(stages.index(stage) + 1)
                    if stage == "source_checked":
                        self.connection_text.set("接続確認済み（実行時）")
                    self._status(recovery.PROGRESS[stage], NEXT_STAGE.get(stage, ""))
                else:
                    self.busy = False
                    if kind == "done":
                        result, restored = data
                        if restored:
                            detail = ("取得時点の全表・構造と一致しました。" if result.status == "matched"
                                      else "内部整合性を確認しました。取得時点の比較記録はありません。")
                            self._status("隔離復元検証完了", detail + " 結果を .restore.json に保存しました。", GREEN)
                        else:
                            self._status("バックアップ完了", f"完全復号・USBの再読取照合が完了しました。\n{result.backup_id}", GREEN)
                        self.refresh(preferred=result.backup_id)
                    else:
                        error, backup_id, restored = data
                        if self.connection_text.get() == "確認中" or error.code == "source_connection":
                            self.connection_text.set("接続確認失敗" if error.code == "source_connection" else "未確認")
                        heading = "USB接続待ち" if error.code == "usb_missing" else "処理を完了できませんでした"
                        instruction = f"{error}\n{error.remedy}"
                        if error.backup_id and not restored:
                            instruction += "\nG580に原本があります。接続・保存先を確認後、「検証・保存を再開」を押してください。"
                        self._status(heading, instruction, AMBER if error.code == "usb_missing" else RED)
                        self.refresh(preferred=error.backup_id or backup_id)
        except Empty:
            self.event_timer = self.root.after(80, self._drain_events)

    def _status(self, title, detail, color=INK):
        self.status_text.set(title)
        self.status_label.configure(foreground=color)
        self.detail_text.set(detail)

    def close(self):
        if self.busy:
            self._status("処理中です", "処理が完了するまで画面を閉じずにお待ちください。", AMBER)
        else:
            self.root.after_cancel(self.event_timer)
            self.root.after_cancel(self.usb_timer)
            self.root.destroy()


def main(argv=None):
    parser = argparse.ArgumentParser(description="Bakery Hub Recovery のデスクトップアプリ")
    parser.add_argument("--config-dir", metavar="ディレクトリ", help="既存の接続設定・取得元承認の保存先")
    args = parser.parse_args(argv)
    if tk is None:
        print("Tkinterがありません。Lubuntuのpython3-tkを確認してください。", file=sys.stderr)
        return 1
    try:
        root = tk.Tk()
    except tk.TclError:
        print("画面を開けません。Lubuntuのデスクトップから起動してください。", file=sys.stderr)
        return 1
    try:
        base = recovery.Settings.for_g580(args.config_dir)
        settings, pinned = recovery.desktop_selection(base) if args.config_dir is None else (base, None)
    except recovery.RecoveryError as error:
        root.withdraw()
        messagebox.showerror("起動設定を確認してください", f"{error}\n{error.remedy}", parent=root)
        root.destroy()
        return 1
    RecoveryWindow(root, settings, pinned)
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
