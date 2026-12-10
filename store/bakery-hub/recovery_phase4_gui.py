"""Recoveryの本番復元用ウィンドウ。復元判断と書き込みはCLIと同じ処理を使う。"""

from queue import Empty, SimpleQueue
from threading import Thread
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk

import recovery
import recovery_phase4 as production


class ProductionWindow:
    def __init__(self, parent, settings, colors):
        self.settings = settings
        self.root = tk.Toplevel(parent)
        self.root.title("Bakery Hub Recovery｜本番復元")
        self.root.minsize(650, 510)
        self.root.transient(parent)
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.events = SimpleQueue()
        self.busy = False
        self.row = None
        self.sources = []
        self.ink, self.notice, self.danger = colors
        self.running = tk.StringVar(self.root, "未確認")
        self.candidate = tk.StringVar(self.root)
        self.backup = tk.StringVar(self.root, "未選択")
        self.mode = tk.StringVar(self.root, "計画切り替え")
        self.detail = tk.StringVar(self.root, "候補DBを登録し、隔離照合済みの世代を選んでください。")
        self.result = tk.StringVar(self.root)

        panel = ttk.Frame(self.root, padding=18)
        panel.pack(fill="both", expand=True)
        panel.columnconfigure(1, weight=1)
        ttk.Label(panel, text="将来の新規DBへの本番復元", foreground=self.danger,
                  font=("TkDefaultFont", 15, "bold")).grid(row=0, column=0, columnspan=3, sticky="w")
        for index, (label, value) in enumerate((("稼働中として照合するDB", self.running),
                                                ("復元先候補のRender ID", self.candidate)), 1):
            ttk.Label(panel, text=label).grid(row=index, column=0, sticky="w", padx=(0, 10), pady=5)
            if index == 1:
                ttk.Label(panel, textvariable=value).grid(row=index, column=1, columnspan=2, sticky="w")
            else:
                self.candidate_entry = ttk.Entry(panel, textvariable=value, width=26)
                self.candidate_entry.grid(row=index, column=1, sticky="ew")
        self.register_button = ttk.Button(panel, text="候補を登録…", command=self.register)
        self.register_button.grid(row=2, column=2, padx=(6, 0))
        ttk.Label(panel, text="取得完了日時・隔離照合").grid(row=3, column=0, sticky="w")
        self.selection = ttk.Combobox(panel, state="readonly", width=33)
        self.selection.grid(row=3, column=1, columnspan=2, sticky="ew", pady=5)
        self.selection.bind("<<ComboboxSelected>>", self.show_selection)
        ttk.Label(panel, textvariable=self.backup, wraplength=510).grid(row=4, column=1, columnspan=2, sticky="w")
        ttk.Label(panel, text="復旧方法").grid(row=5, column=0, sticky="w")
        self.mode_entry = ttk.Combobox(panel, state="readonly", values=("計画切り替え", "旧DBが利用できない"),
                                       textvariable=self.mode)
        self.mode_entry.grid(row=5, column=1, columnspan=2, sticky="ew", pady=5)

        buttons = ttk.Frame(panel)
        buttons.grid(row=6, column=0, columnspan=3, sticky="w", pady=(12, 6))
        self.prepare_button = ttk.Button(buttons, text="事前検査", command=self.prepare)
        self.restore_button = ttk.Button(buttons, text="本番復元を承認…", command=self.restore)
        self.open_button = ttk.Button(buttons, text="操作IDを開く…", command=self.reopen)
        self.next_button = ttk.Button(buttons, text="次の確認…", command=self.advance)
        for button in (self.prepare_button, self.restore_button, self.open_button, self.next_button):
            button.pack(side="left", padx=(0, 6))
        self.result_label = ttk.Label(panel, textvariable=self.result, justify="left", wraplength=590)
        self.result_label.grid(row=7, column=0, columnspan=3, sticky="w", pady=7)
        self.detail_label = ttk.Label(panel, textvariable=self.detail, justify="left", wraplength=590,
                                      foreground=self.notice)
        self.detail_label.grid(row=8, column=0, columnspan=3, sticky="w")
        self.root.grab_set()
        self.timer = self.root.after(100, self.drain)
        self.start(self.inventory, self.show_inventory)

    def inventory(self):
        running = recovery.approved_source(self.settings)
        backups = [item for item in recovery.backup_catalog() if item.restore_status == "matched" and item.usb_at]
        return running, backups

    def show_inventory(self, inventory):
        source, self.sources = inventory
        self.running.set(f"{source.database} ／ {source.render_id}（設定。実接続は事前検査）")
        self.selection.configure(values=[f"{item.acquired_at:%Y-%m-%d %H:%M:%S %Z} ／ 照合済み ／ {item.backup_id}"
                                         for item in self.sources])
        if self.sources:
            self.selection.current(0)
        self.show_selection()
        self.detail.set("候補の登録と世代選択の後、事前検査を実行してください。")

    def show_selection(self, event=None):
        index = self.selection.current()
        self.backup.set(self.sources[index].backup_id if 0 <= index < len(self.sources) else "対象の世代がありません")
        self.set_buttons()

    def ask(self, title, prompt):
        answer = simpledialog.askstring(title, prompt, parent=self.root)
        return answer.strip() if answer else None

    def register(self):
        folder = filedialog.askdirectory(parent=self.root, title="候補DB専用の設定ディレクトリ", mustexist=True)
        if not folder:
            return
        service = self.ask("候補DBの設定", "pg_service.confのservice名を入力してください。")
        if service is None:
            return

        def confirm(preview):
            directory, candidate = preview
            entered = self.ask("復元先候補の登録",
                               f"復元先　{candidate.database}\n外部ホスト　{candidate.host}\n"
                               f"Dashboardで照合した候補のIDを入力してください。\n{candidate.render_id}")
            if entered is not None:
                self.start(lambda: production.register(self.settings, directory, candidate, confirmed_id=entered),
                           self.registered)

        self.start(lambda: production.candidate_preview(folder, service), confirm)

    def registered(self, candidate):
        self.candidate.set(candidate.render_id)
        self.detail.set("候補を登録しました。対象の世代を確認し、事前検査を実行してください。")

    def prepare(self):
        index = self.selection.current()
        if self.busy or not 0 <= index < len(self.sources):
            return
        running = self.ask("稼働中のDBを照合", "Render DashboardでWebサービスに設定されているDBのRender IDを入力してください。")
        if running is None:
            return
        mode = "planned" if self.mode.get() == "計画切り替え" else "disaster"
        freeze_at = None
        if mode == "planned":
            freeze_at = self.ask("書き込み停止の確認",
                                 "Webとジョブの書き込みを止めた時刻を入力してください。\n例 2026-12-10T15:00:00+09:00")
            if freeze_at is None:
                return
        else:
            confirmed = messagebox.askyesno("旧DBの利用不能を確認",
                                            "Dashboardで旧DBが利用不能と確認し、この世代の取得後の期間を確認しましたか。",
                                            parent=self.root)
            if not confirmed:
                return
        candidate, backup = self.candidate.get().strip(), self.sources[index].backup_id
        self.start(lambda: production.prepare(self.settings, candidate, backup, running_id=running, mode=mode,
                                               freeze_at=freeze_at, notify=self.notify), self.show_operation)

    def restore(self):
        row = self.row
        if self.busy or row is None or row["stage"] != "prepared":
            return
        confirm = self.ask("最後の承認｜候補DBに書き込む",
                           f"新しい候補DB {row['target']['database']} に復元します。\n対象の情報を入力してください。\n"
                           + production.confirm_restore_text(row))
        if confirm is not None:
            self.start(lambda: production.execute(self.settings, row["id"], confirm, notify=self.notify),
                       self.show_operation)

    def reopen(self):
        operation_id = self.ask("操作IDを開く", "保存された操作IDを入力してください。")
        if operation_id is not None:
            self.start(lambda: production.status(operation_id), self.show_operation)

    def advance(self):
        if self.busy or not self.row:
            return
        row = self.row
        if row["stage"] in {"restore_started", "restore_uncertain", "restored", "mismatch"}:
            self.start(lambda: production.resume(row["id"], notify=self.notify), self.show_operation)
            return
        action = next((name for name, (stage, _) in production.CUTOVER.items() if stage == row["stage"]), None)
        if action is None:
            return
        service = commit = None
        if action == "approve-environment":
            service = self.ask("対象のWebサービス", "Render Dashboardで確認したサービスIDを入力してください。")
            if service is None:
                return
            commit = self.ask("指定するデプロイコミット", "公開するコードの40桁コミットを入力してください。")
            if commit is None:
                return
        try:
            confirmation, _ = production.cutover_confirmation(row, action, service, commit)
        except recovery.RecoveryError as error:
            self.show_error(error)
            return
        entered = self.ask("接続変更・デプロイの工程を確認", f"{production.CUTOVER_CHECK[action]}\n\n{confirmation}")
        if entered is not None:
            self.start(lambda: production.cutover(self.settings, row["id"], action, entered,
                                                  service=service, commit=commit), self.show_operation)

    def show_operation(self, row):
        self.row = row
        summary = production.public_status(row)
        fields = ("操作ID", "稼働中として確認したDB", "復元先候補", "バックアップ取得元", "取得完了", "復元後の比較")
        self.result.set("\n".join(f"{key}　{summary[key]}" for key in fields if summary[key] is not None))
        self.result_label.configure(foreground=self.danger if row["stage"] == "mismatch" else self.ink)
        self.detail.set(production.STAGES[row["stage"]])

    def show_error(self, error):
        self.detail.set(f"{error}\n{error.remedy}")
        self.detail_label.configure(foreground=self.danger)

    def set_buttons(self):
        stage = self.row["stage"] if self.row else None
        can_advance = stage in {first for first, _ in production.CUTOVER.values()} | {
            "restore_started", "restore_uncertain", "restored", "mismatch",
        }
        for button, available in ((self.register_button, True), (self.open_button, True),
                                  (self.prepare_button, bool(self.sources)), (self.restore_button, stage == "prepared"),
                                  (self.next_button, can_advance)):
            button.configure(state="normal" if available and not self.busy else "disabled")
        self.selection.configure(state="disabled" if self.busy else "readonly")
        self.mode_entry.configure(state="disabled" if self.busy else "readonly")
        self.candidate_entry.configure(state="disabled" if self.busy else "normal")

    def notify(self, stage):
        self.events.put(("progress", production.PROGRESS[stage], None))

    def start(self, work, done):
        if self.busy:
            return
        self.busy = True
        self.set_buttons()
        self.detail_label.configure(foreground=self.notice)
        self.detail.set("確認しています…")

        def worker():
            try:
                value = work()
            except recovery.RecoveryError as error:
                self.events.put(("error", error, None))
            except Exception:
                error = production.fail("unexpected", "操作が停止しました。", "先に操作IDの状態を読み取り確認してください。")
                self.events.put(("error", error, None))
            else:
                self.events.put(("done", value, done))

        Thread(target=worker).start()

    def drain(self):
        try:
            while True:
                kind, value, done = self.events.get_nowait()
                if kind == "progress":
                    self.detail.set(value)
                    continue
                self.busy = False
                if kind == "done":
                    done(value)
                else:
                    # 復元開始後に止まった可能性があるため古い承認ボタンを出さない。
                    self.row = None
                    self.show_error(value)
                self.set_buttons()
        except Empty:
            self.timer = self.root.after(100, self.drain)

    def close(self):
        if self.busy:
            self.detail.set("処理中です。結果が出るまで画面を開いたままにしてください。")
            return
        self.root.after_cancel(self.timer)
        self.root.destroy()
