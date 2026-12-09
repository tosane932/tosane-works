"""Bakery Hub Recovery の日本語コマンドライン。"""

import argparse
import sys

import recovery


PROGRESS = {
    "source_checked": "取得元を確認しました。",
    "captured": "暗号化原本と取得元記録をG580に保存しました。",
    "verified": "SHA-256と完全復号を確認しました。",
    "copied": "USBへ保存し、原本と取得元記録の再読取照合が一致しました。",
}


def show_progress(stage, backup_id):
    suffix = f"（{backup_id}）" if backup_id else ""
    print(PROGRESS[stage] + suffix, flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Bakery Hub Recovery — 店長の困りごとを、シンプルに解決。")
    commands = parser.add_subparsers(dest="command", required=True)
    approve = commands.add_parser("approve-source", help="管理画面で照合した取得元を登録")
    approve.add_argument("service", help="既存pg_service.confのservice名")
    commands.add_parser("backup", help="暗号化取得・完全復号・USB保存を一括実行")
    resume = commands.add_parser("resume", help="G580の原本から完全復号とUSB保存を再開")
    resume.add_argument("backup_id", nargs="?", help="省略時は最新の記録から再開")
    args = parser.parse_args(argv)
    settings = recovery.Settings.for_g580()
    try:
        if args.command == "approve-source":
            source = recovery.inspect_source(settings, args.service)
            print(f"取得元候補　DB名 {source.database} ／ Render ID {source.render_id}")
            print("Render管理画面で、Webの接続先がこのDBであることと外部ホストが既存設定と一致することを照合してください。")
            print(f"外部ホスト　{source.host}")
            confirmation = input("照合できた場合はDB名を入力してください → ").strip()
            recovery.approve_source(settings, source, confirmation)
            print("この取得元をG580に登録しました。")
        else:
            result = recovery.run_backup(
                settings, resume=args.command == "resume",
                backup_id=getattr(args, "backup_id", None), notify=show_progress,
            )
            print(f"バックアップ完了（{result.backup_id}）")
    except recovery.RecoveryError as error:
        print(f"{error} {error.remedy}", file=sys.stderr)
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
