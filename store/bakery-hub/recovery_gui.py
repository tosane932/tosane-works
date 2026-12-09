"""Lubuntu向けの手動バックアップ画面。取得・検証・保存は recovery に委ねる。"""

import argparse
from dataclasses import replace
from queue import Empty, SimpleQueue
import sys
from threading import Thread


try:
    import tkinter as tk
    from tkinter import filedialog, font, ttk
except ImportError:
    tk = None

import recovery


BACKGROUND = "#f5f2e9"
SURFACE = "#ffffff"
INK = "#24352c"
MUTED = "#4b5c52"
GREEN = "#205a43"
AMBER = "#78520d"
RED = "#9c372e"
STAGES = ("source_checked", "captured", "verified", "copied")
NEXT_STAGE = {
    "source_checked": "暗号化バックアップを取得しています。",
    "captured": "暗号文のSHA-256と完全復号を検証しています。",
    "verified": "USBへの保存と再読取照合を行っています。",
}


class RecoveryWindow:
    def __init__(self, root, settings):
        self.root = root
        self.settings = settings
        self.source = None
        self.backups = []
        self.usb_ready = False
        self.busy = False
        self.events = SimpleQueue()
        self.config_text = tk.StringVar(root, str(settings.config))
        self.source_text = tk.StringVar(root)
        self.usb_text = tk.StringVar(root)
        self.latest_text = tk.StringVar(root)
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
        for row, (label, var) in enumerate((
            ("承認済みのDB", self.source_text), ("USB", self.usb_text),
            ("最新の取得日時", self.latest_text),
        ), 1):
            self._label(overview, label).grid(row=row, column=0, sticky="nw", padx=(0, 14), pady=(8, 0))
            value = self._label(overview, variable=var, bold=row == 2, wrap=385)
            value.grid(row=row, column=1, columnspan=2, sticky="w", pady=(8, 0))
            if row == 2:
                self.usb_label = value

        actions = tk.Frame(body, background=BACKGROUND)
        actions.grid(row=3, column=0, sticky="ew", pady=(14, 10))
        actions.columnconfigure(1, weight=1)
        self.backup_button = ttk.Button(actions, text="バックアップを実行", style="Primary.TButton",
                                        command=self.start_backup)
        self.backup_button.grid(row=0, column=0, sticky="w")
        self.refresh_button = ttk.Button(actions, text="表示を更新", command=lambda: self.refresh(interactive=True))
        self.refresh_button.grid(row=0, column=2, sticky="e")
        self._label(actions, "再開する世代", canvas=BACKGROUND).grid(row=1, column=0, sticky="w", pady=(9, 0))
        self.resume_choice = ttk.Combobox(actions, state="readonly", width=37)
        self.resume_choice.grid(row=1, column=1, sticky="ew", padx=(4, 8), pady=(9, 0))
        self.resume_button = ttk.Button(actions, text="検証・保存を再開", command=self.start_resume)
        self.resume_button.grid(row=1, column=2, sticky="e", pady=(9, 0))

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
            self.source_text.set(f"{self.source.database}（{self.source.service}）")
            source_help = ""
        except recovery.RecoveryError as error:
            self.source = None
            self.source_text.set("未承認・要確認")
            source_help = f"{error}\n{error.remedy}"

        try:
            self.backups = recovery.backup_catalog()
            latest = (self.backups[0].acquired_at.strftime("%Y/%m/%d %H:%M:%S JST")
                      if self.backups else "記録なし")
            self.latest_text.set(latest)
            storage_help = ""
        except recovery.RecoveryError as error:
            self.backups = []
            self.latest_text.set("保存先を要確認")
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
        usb_help = self._refresh_usb()
        if interactive or self.status_text.get() == "操作を選んでください":
            self.step.set(0)
            self._status("操作を選んでください", source_help or storage_help or usb_help or
                         "最新の取得日時はG580の原本の記録です。USB照合は処理結果で確認できます。")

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
        self.refresh_button.configure(state="disabled" if self.busy else "normal")
        self.backup_button.configure(state="normal" if not self.busy and self.source else "disabled")
        can_choose = not self.busy and bool(self.backups)
        self.resume_choice.configure(state="readonly" if can_choose else "disabled")
        self.resume_button.configure(state="normal" if can_choose and self.usb_ready else "disabled")

    def choose_config(self):
        if self.busy:
            return
        choice = filedialog.askdirectory(parent=self.root, title="既存の接続設定ディレクトリを選択",
                                         initialdir=str(self.settings.config), mustexist=True)
        if choice:
            self.settings = replace(self.settings, config=recovery.Settings.for_g580(choice).config)
            self.config_text.set(str(self.settings.config))
            self.refresh(interactive=True)

    def start_backup(self):
        if not self.busy and self.source is not None:
            self._start(backup_id=None, source=self.source)

    def start_resume(self):
        selected = self.resume_choice.current()
        if not self.busy and self.usb_ready and 0 <= selected < len(self.backups):
            self._start(backup_id=self.backups[selected].backup_id, source=None)

    def _start(self, *, backup_id, source):
        self.busy = True
        self._buttons()
        self.step.set(2 if backup_id else 0)
        if backup_id:
            self._status("検証・保存を再開しています", backup_id)
        else:
            self._status("取得元のDBを確認しています",
                         "" if self.usb_ready else "USB接続前はG580に原本を保存し、検証・保存を保留します。")
        try:
            Thread(target=self._run, args=(self.settings, backup_id, source)).start()
        except RuntimeError:
            self.busy = False
            self._buttons()
            self._status("処理を開始できませんでした", "アプリを開き直して再実行してください。", RED)

    def _run(self, settings, backup_id, source):
        try:
            result = recovery.run_backup(
                settings, resume=backup_id is not None, backup_id=backup_id, expected_source=source,
                notify=lambda stage, archive: self.events.put(("progress", stage, archive)),
            )
        except recovery.RecoveryError as error:
            self.events.put(("error", error))
        except Exception:
            error = recovery.RecoveryError("unexpected", "処理中に予期しない問題が発生しました。",
                                           "保存先と接続状態を確認し、アプリを開き直してください。")
            self.events.put(("error", error))
        else:
            self.events.put(("done", result.backup_id))

    def _drain_events(self):
        try:
            while True:
                kind, *data = self.events.get_nowait()
                if kind == "progress":
                    stage, _ = data
                    self.step.set(STAGES.index(stage) + 1)
                    self._status(recovery.PROGRESS[stage], NEXT_STAGE.get(stage, ""))
                else:
                    self.busy = False
                    if kind == "done":
                        self._status("バックアップ完了", f"完全復号・USBの再読取照合が完了しました。\n{data[0]}", GREEN)
                        self.refresh(preferred=data[0])
                    else:
                        error = data[0]
                        heading = "USB接続待ち" if error.code == "usb_missing" else "処理を完了できませんでした"
                        instruction = f"{error}\n{error.remedy}"
                        if error.backup_id:
                            instruction += "\nG580に原本があります。接続・保存先を確認後、「検証・保存を再開」を押してください。"
                        self._status(heading, instruction, AMBER if error.code == "usb_missing" else RED)
                        self.refresh(preferred=error.backup_id)
        except Empty:
            self.event_timer = self.root.after(80, self._drain_events)

    def _status(self, title, detail, color=INK):
        self.status_text.set(title)
        self.status_label.configure(foreground=color)
        self.detail_text.set(detail)

    def close(self):
        if self.busy:
            self._status("処理中です", "バックアップが完了するまで画面を閉じずにお待ちください。", AMBER)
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
        settings = recovery.Settings.for_g580(args.config_dir)
        root = tk.Tk()
    except recovery.RecoveryError as error:
        print(f"{error} {error.remedy}", file=sys.stderr)
        return 1
    except tk.TclError:
        print("画面を開けません。Lubuntuのデスクトップから起動してください。", file=sys.stderr)
        return 1
    RecoveryWindow(root, settings)
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
