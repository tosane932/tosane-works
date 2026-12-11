"""Bakery Hub Recovery の日本語コマンドライン。"""

import argparse
import json
import sys

import recovery
import recovery_monitor
import recovery_phase4
import recovery_restore
import recovery_schedule


def show_progress(stage, backup_id):
    suffix = f"（{backup_id}）" if backup_id else ""
    print(recovery.PROGRESS[stage] + suffix, flush=True)


def production_commands(commands):
    production = commands.add_parser("production", help="将来の新規DBへの本番復元と切り替え")
    actions = production.add_subparsers(dest="action", required=True)
    register = actions.add_parser("register", help="復元先候補DBの専用設定を登録")
    register.add_argument("directory")
    register.add_argument("service")
    prepare = actions.add_parser("prepare", help="候補DBと選んだ世代を読み取り検査")
    prepare.add_argument("candidate_id")
    prepare.add_argument("backup_id")
    prepare.add_argument("--running-id", required=True, help="Dashboardで確認した現在のDBのRender ID")
    prepare.add_argument("--mode", choices=("planned", "disaster"), required=True)
    prepare.add_argument("--freeze-at", help="計画切り替えの書き込み停止開始時刻（タイムゾーン付きISO形式）")
    for name, label in (("restore", "候補DBへの書き込みを明示承認"),
                        ("resume", "復元結果を読み取りで確認"), ("status", "操作の進行状況を表示"),
                        ("cutover", "Webサービスの接続変更・デプロイを別々に確認")):
        action = actions.add_parser(name, help=label)
        action.add_argument("operation_id")
        if name == "cutover":
            action.add_argument("step", choices=recovery_phase4.CUTOVER)
            action.add_argument("--web-service")
            action.add_argument("--commit")


def production_main(settings, args):
    def show(row):
        for field, value in recovery_phase4.public_status(row).items():
            if value is not None:
                print(f"{field}　{value}")

    def notify(stage):
        print(recovery_phase4.PROGRESS[stage], flush=True)

    if args.action == "register":
        directory, candidate = recovery_phase4.candidate_preview(args.directory, args.service)
        print(f"復元先候補　{candidate.database} ／ {candidate.host} ／ {candidate.render_id}")
        print("Render Dashboardで新規DBのID・外部ホストを照合し、稼働中のDBと別であることを確認してください。")
        recovery_phase4.register(settings, directory, candidate, confirmed_id=input("確認した候補のRender ID → ").strip())
        print("候補の設定を登録しました。次は世代を選び、prepareで事前検査を行います。")
        return 0
    if args.action == "prepare":
        row = recovery_phase4.prepare(settings, args.candidate_id, args.backup_id, running_id=args.running_id,
                                      mode=args.mode, freeze_at=args.freeze_at, notify=notify)
    elif args.action == "resume":
        row = recovery_phase4.resume(args.operation_id, notify=notify)
    else:
        row = recovery_phase4.status(args.operation_id)
        if args.action == "restore":
            show(row)
            print("続行すると表示した候補DBに書き込みます。候補の空状態と専用状態が保たれていることを確認してください。")
            confirmation = recovery_phase4.confirm_restore_text(row)
            entered = input(f"承認する場合は次の文字列を入力 → {confirmation}\n> ").strip()
            row = recovery_phase4.execute(settings, args.operation_id, entered, notify=notify)
        elif args.action == "cutover":
            show(row)
            print(recovery_phase4.CUTOVER_CHECK[args.step])
            confirmation, _ = recovery_phase4.cutover_confirmation(row, args.step, args.web_service, args.commit)
            entered = input(f"確認した場合は次の文字列を入力 → {confirmation}\n> ").strip()
            row = recovery_phase4.cutover(settings, args.operation_id, args.step, entered,
                                         service=args.web_service, commit=args.commit)
    show(row)
    return 1 if row["stage"] in {"mismatch", "restore_started", "restore_uncertain"} else 0


def schedule_commands(commands):
    scheduled = commands.add_parser("schedule", help="定期バックアップとDB期限を管理")
    actions = scheduled.add_subparsers(dest="action", required=True)
    config = actions.add_parser("configure", help="ローカルの定期設定を保存")
    config.add_argument("--time", default=recovery_schedule.DEFAULT_TIME, metavar="HH:MM")
    toggle = config.add_mutually_exclusive_group(required=True)
    toggle.add_argument("--enable", action="store_true")
    toggle.add_argument("--disable", action="store_true")
    actions.add_parser("status", help="定期実行と期限の保存状況を表示")
    actions.add_parser("history", help="直近20件のローカル実行履歴を表示")
    actions.add_parser("tick", help="systemdから呼ぶ時刻判定と定期処理")
    manual = actions.add_parser("expiry-manual", help="Dashboardで確認した日時を登録")
    manual.add_argument("expires", metavar="有効期限（ISO日時・時差付き）")
    actions.add_parser("check-expiry", help="承認済み取得元の期限を読み取り専用で再確認")


def schedule_main(selected, args):
    store = recovery_schedule.Store(recovery.Settings.for_g580())
    if args.action == "tick":
        if args.config_dir is not None:
            print("定期実行は登録済みの設定を使用します。tickに --config-dir は指定できません。", file=sys.stderr)
            return 1
        outcome = recovery_monitor.cycle(store)
        if outcome is not None:
            print(recovery_schedule.STATUSES.get(outcome, "USB保存を再開・完了"))
        return int(outcome in {"failed", "interrupted", "stopped"})
    if args.action == "history":
        print(json.dumps(store.history(), ensure_ascii=False))
        return 0
    if args.action == "configure":
        try:
            recovery_schedule.parse_time(args.time)
        except ValueError:
            print("24時間表記のHH:MMを指定してください。", file=sys.stderr)
            return 1
        store.configure(selected, args.time, args.enable)
    if args.action in {"expiry-manual", "check-expiry"}:
        source = recovery.approved_source(selected)
        if args.action == "expiry-manual":
            try:
                recovery_monitor.manual(store, selected, args.expires)
            except ValueError:
                print("タイムゾーン付きの有効期限をISO形式で入力してください。", file=sys.stderr)
                return 1
        else:
            with store.lock():
                recovery_monitor.refresh(store, source, recovery_schedule.moment(), force=True)
        info = recovery_monitor.status(store, source)
        print(json.dumps(info, ensure_ascii=False))
        return int(info["band"] == "unknown" or bool(info["api_problem"]))
    plan = recovery_schedule.report(store)
    plan["systemd"] = recovery_schedule.timer_status()
    monitored = store.config().get("source")
    if monitored:
        plan["expiry"] = recovery_monitor.status(store, recovery.Source(**monitored))
    plan["status"] = recovery_schedule.STATUSES[plan["status"]]
    print(json.dumps(plan, ensure_ascii=False))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Bakery Hub Recovery — 店長の困りごとを、シンプルに解決。")
    parser.add_argument("--config-dir", metavar="ディレクトリ", help="既存の接続設定・取得元承認の保存先")
    commands = parser.add_subparsers(dest="command", required=True)
    approve = commands.add_parser("approve-source", help="管理画面で照合した取得元を登録")
    approve.add_argument("service", help="既存pg_service.confのservice名")
    commands.add_parser("backup", help="暗号化取得・完全復号・USB保存を一括実行")
    resume = commands.add_parser("resume", help="G580の原本から完全復号とUSB保存を再開")
    resume.add_argument("backup_id", nargs="?", help="省略時は最新の記録から再開")
    restore = commands.add_parser("verify-restore", help="選択世代を一時Docker DBに隔離復元して検証")
    restore.add_argument("backup_id")
    restore.add_argument("--confirm-backup-id", required=True, help="隔離復元を承認する世代ID")
    restore.add_argument("--report-diagnostic", action="store_true", help="失敗時に今回の安全な診断JSONを表示")
    production_commands(commands)
    schedule_commands(commands)
    args = parser.parse_args(argv)
    try:
        settings = recovery.Settings.for_g580(args.config_dir)
        if args.command == "production":
            return production_main(settings, args)
        if args.command == "schedule":
            if args.config_dir is None and args.action in {"configure", "expiry-manual", "check-expiry"}:
                settings, displayed = recovery.desktop_selection(settings)
                if displayed is not None and recovery.approved_source(settings) != displayed:
                    raise recovery.RecoveryError("source_changed", "保存後に承認済み取得元が変わりました。",
                                                 "設定を照合し直してください。")
            return schedule_main(settings, args)
        if args.command == "approve-source":
            source = recovery.inspect_source(settings, args.service)
            print(f"取得元候補　DB名 {source.database} ／ Render ID {source.render_id}")
            print("Render管理画面で、Webの接続先がこのDBであることと外部ホストが既存設定と一致することを照合してください。")
            print(f"外部ホスト　{source.host}")
            confirmation = input("照合できた場合はDB名を入力してください → ").strip()
            recovery.approve_source(settings, source, confirmation)
            print("この取得元をG580に登録しました。")
        elif args.command == "verify-restore":
            result = recovery_restore.restore_backup(settings, args.backup_id,
                                                     confirmed=args.backup_id == args.confirm_backup_id,
                                                     notify=show_progress)
            detail = ("取得時点の全表・構造と一致" if result.status == "matched"
                      else "内部整合性を確認（取得時点の比較記録なし）")
            print(f"隔離復元検証完了（{detail}）。結果を .restore.json に保存しました。")
        else:
            result = recovery.run_backup(
                settings, resume=args.command == "resume",
                backup_id=getattr(args, "backup_id", None), notify=show_progress,
            )
            print(f"バックアップ完了（{result.backup_id}）")
    except recovery.RecoveryError as error:
        print(f"{error} {error.remedy}", file=sys.stderr)
        if args.command == "verify-restore" and args.report_diagnostic:
            report = getattr(error, "restore_diagnostic", {"status": "failed", "error": error.code})
            print(json.dumps(report, sort_keys=True), file=sys.stderr)
        if error.backup_id:
            print(f"原本はG580に保存されています。再開 → python3 recovery_cli.py resume {error.backup_id}",
                  file=sys.stderr)
        return 2 if error.code == "usb_missing" else 1
    except (EOFError, KeyboardInterrupt):
        print("処理を中止しました。取得済みの原本はG580に保持されます。", file=sys.stderr)
        return 1
    except (OSError, ValueError):
        print("G580の設定または保存を確認できません。保存先の権限と空き容量を確認してください。", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
