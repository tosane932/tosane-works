"""Bakery Hub Recovery の日本語コマンドライン。"""

import argparse
import json
import sys

import recovery
import recovery_restore


def show_progress(stage, backup_id):
    suffix = f"（{backup_id}）" if backup_id else ""
    print(recovery.PROGRESS[stage] + suffix, flush=True)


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
    args = parser.parse_args(argv)
    try:
        settings = recovery.Settings.for_g580(args.config_dir)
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
