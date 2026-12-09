# Bakery Hub Recovery（Phase 3）

**店長の困りごとを、シンプルに解決。** G580で暗号化取得、取得元記録、完全復号、USBの独立コピーと再読取照合を1コマンドで実行します。CLIは `recovery_cli.py`、画面と独立した処理層は `recovery.py`。既存の `production_backup_guard.py` を取得と復号検証に使います。

G580用CLIとTkinter画面で、暗号化取得、USB保存、隔離復元検証を扱います。画面は取得済み、USB保存済み、隔離復元検証済みを区別します。起動アイコンと定期実行の設定例は導入承認後に利用します。

2026年12月9日 JST、利用者がPhase 2のPR #168／`5cebf1b6e6ff2a4ecb198cc9023f3efb0b5343a3` をG580の試験用worktreeで検証しました。GUIとアイコンの起動、承認済み設定の直接参照、取得と進捗・多重操作防止、USB未接続からの再開、完全復号、2世代の独立照合、取得前後の識別一致が合格しました。正式インストール、マージ、定期実行の有効化は未実施です。この実機報告はPhase 3の復元・同一スナップショット照合に先立つものです。

## 初回の準備

- Python 3.12、`psql`・`pg_dump`・`pg_restore` の18系とageを使います。既存の暗号化USBを接続し、アンロックして従来の鍵とバックアップ保管先を使います。
- 保護した既存の `pg_service.conf` と `pgpass` を使います。設定ディレクトリ700、設定ファイル600。接続先はRenderの外部ホスト、TLSは `sslmode=verify-full`。システムCAを既定とし、既存の `sslrootcert` があればそれを使います。
- G580の保存先と取得用公開鍵は既存ガードと同じ設定を使います。所有者だけがアクセスできる権限を維持します。
- USBを実際のマウントとして検査し、鍵とコピー先がそのUSB上にあることを確認します。ボリュームの暗号化設定とアンロックは利用者が管理します。コピー名の原子的な上書き拒否に対応しない媒体では処理を停止します。ファイルシステムの変更や初期化は別途判断してください。

実機への導入を承認した後、作業コピーのアプリのルートから接続を登録します。以下の `example_read_only` は架空のservice名です。実機では登録済みの名前を指定してください。

```bash
python3 recovery_cli.py --help
python3 recovery_cli.py approve-source example_read_only
```

Render管理画面でWebの接続先、外部ホスト、DB名を確認してからDB名を入力します。この操作は接続先の明示確認をローカルに記録します。次回DBが変わったときは、既存の接続設定へ新DBのserviceを登録し、当該serviceについて再確認します。同じservice名でも接続先などの変更を検出すると、取得前に止まります。

## 既存の接続設定を指定する

`--config-dir` をサブコマンドの前に付けると、別の既存ディレクトリにある `pg_service.conf`、`pgpass`、`recovery-source.json` をその場所で参照します。CLIの既定は `~/.config/bakeryhub/` です。既存の認証ファイルのコピー・編集は不要です。所有者と権限、実ファイル・実ディレクトリの検査、取得元の照合、読み取り専用設定とTLS証明書検証は共通です。

`example-existing` は実際に使用する設定ディレクトリ名に置き換えます。接続先の承認が既に有効なら取得元登録を省略できます。

```bash
python3 recovery_cli.py --config-dir "$HOME/.config/bakeryhub/example-existing" approve-source example_read_only
python3 recovery_cli.py --config-dir "$HOME/.config/bakeryhub/example-existing" backup
python3 recovery_gui.py --config-dir "$HOME/.config/bakeryhub/example-existing"
```

## デスクトップから使う

- Lubuntuの `python3-tk` が必要です。`python3 recovery_gui.py` またはデスクトップアイコンで起動します。`選ぶ…` で既存の設定ディレクトリを選び、対象DBを確認して `次回も使う` を押すと、所有者専用のデスクトップ設定に保存します。起動時に同じ承認と照合し、承認が変化していれば確認が済むまで対象を切り替えません。明示的な `--config-dir` が起動時の指定として優先されます。
- 承認済みのDB名、実際のDB接続の確認状態、USB接続、最新の取得完了日時、USB保存完了日時を確認します。日時はJSTです。USBの日時は暗号文と取得元記録の再読取照合後に初めて記録します。過去の照合日時を記録していない世代は、同じ世代の検証・保存を再開すると記録できます。
- `バックアップを実行` で暗号化取得、完全復号検証、USB保存へ進みます。USB未接続で取得した場合は、G580に原本を保全します。USBの接続後に対象世代を選び、`検証・保存を再開` を押せばDBへの再接続なしで再開できます。障害時は原因と対処を日本語で表示し、同じ操作の重複はバックアップ側と画面側の両方で防ぎます。
- 起動アイコンの設定例は `ops/desktop/bakeryhub-recovery.desktop` です。実機への導入を承認した後、`Exec` のスクリプトを実機の絶対パスに合わせ、必要なら `--config-dir` と設定ディレクトリの絶対パスを追加してから、デスクトップへ配置します。Lubuntu側が実行許可を求めた場合は内容を確認して許可します。アイコンの起動で自動取得や定期実行は始まりません。

## 日常の操作

手動取得はアプリのルートから次の1コマンドです。

```bash
python3 recovery_cli.py backup
```

USBをアンロックしていれば完全復号とUSBの照合まで進みます。ロック中・未接続でもG580に暗号化原本と取得元記録を作り、USB照合を保留します。接続後に次を使えば、DBへ接続せず最新世代から検証とコピーを再開できます。世代指定はエラーに表示されたIDを `resume` の後に付けます。

```bash
python3 recovery_cli.py resume
```

暗号化アーカイブと取得元記録を再読取で確認した後、G580に世代ごとの `.usb.json` を記録します。同じ内容なら既存コピーを再利用し、内容が異なる場合は上書きせず停止します。Phase 3の取得元記録は前後のDB識別・Alembicに加え、`pg_export_snapshot()` を保持しながら同じスナップショットで求めた比較記録を含みます。実バックアップ、識別記録、鍵、認証情報はGitHubへ置きません。

## 隔離復元を検証する

実データを使う試験は個別承認後に行います。USBを接続し、世代を選んで `隔離復元を検証` を押します。CLIは `verify-restore` に同じ世代IDを引数と `--confirm-backup-id` の両方で指定します。元DBの認証や現在の接続設定は不要です。取得元識別記録とSHA-256、完全復号が確認できた場合だけ一時DBを作成します。

- 復元先はローカルDockerの `postgres:18.7`。ネットワーク・公開ポート・ホストのファイル共有なし、DBのデータ領域は512MiBのtmpfsです。初期化用と復元用のUnixソケット番号を分け、本起動したDBだけを確認します。スワップを止める前に `docker --host unix:///var/run/docker.sock pull postgres:18.7` でイメージを用意します。実行前に空きRAM768MiB以上とスワップ停止を確認します。アプリはスワップ設定やDocker設定を変えません。
- 元DBと同じ18系を確認し、空の一時DBへ復号ストリームを流します。対象を動的に検出し、各表の行数・多重集合としてのデータSHA-256、制約、インデックス、トリガー、シーケンス、Alembic、外部キーとDatasetの孤児を検証します。外部テーブル、large object、時間範囲外部キーは照合できないため停止します。
- `隔離復元・取得時点照合済み` は新方式の取得時点と対象の全表・検証対象の構造が一致した状態です。旧世代の `隔離復元済み（元データ比較なし）` は内部整合性の結果です。シーケンスの動くカウンタはMVCCの対象外なので、復元した値を記録し、定義を比べます。権限・所有者、DB外のファイル、全PostgreSQLオブジェクトを完全比較したという意味ではありません。
- GUIの結果と世代ごとの `.restore.json` を確認します。通常終了と異常終了の両方で今回のコンテナだけを後処理し、強制中断に備えて40分で停止する構成です。後処理を確認できなければエラーとなるため、既存のG580隔離復元手順でコンテナ停止・削除を確認してからスワップを戻してください。
- 失敗時の `diagnostic` には `stage`（工程）、`category`（固定分類）、`commands`（ツール・終了コード・分類）を保存します。終了コードを得られないタイムアウトなどは `null` です。復元専用のPostgreSQL接続から対応するSQLSTATEを取り出せたときは、該当ツールに `sqlstate` を併記します。例として `extension_unavailable` は拡張機能の不足、`setting_unrecognized` は未対応の設定名、`foreign_key_violation` は外部キー制約違反を示します。分類できない場合は `sql_error` が残ることがあります。
- 復元と後処理がともに失敗したときは `previous_failure` に先に失敗した工程も残します。標準エラーの原文、SQL、行データ、コマンド引数は診断記録に含めません。試験報告には診断欄だけを使い、検証ファイル全体はG580に保管します。
- 自動検証の対象はRecovery形式の取得元識別記録がある世代です。それ以前の手動保存記録は[既存のオフライン復元手順](offline-encrypted-restore.md)を使用します。

### SQLSTATE 22023の追加診断を1回で取得する

2026年12月9日 JST、G580の旧世代の復元は `restore_stream / pg_restore / 1 / 22023` で停止しました。診断版 `c5e263e1e5d6d49610737dffb0493aaa9a1a03a0` で、PostgreSQL 18.7の取得元から `pg_dump 18.6` で取得した原本の目次219番に、内部の列オプション `pg_attver` が入っていることを読み取りで確認しました。18.6はこのオプションを拒否し、18.7は同じダンプを受理します。隔離復元先を18.7へ更新し、暗号化原本をそのまま再検証します。

今後18.7から新たにバックアップを取る前に、G580で `pg_dump --version` を確認して18.7のクライアントを使います。アーカイブには取得時に使った `pg_dump` の版が残るため、クライアント更新後も既存世代の診断に使えます。

G580の試験用worktreeの `store/bakery-hub` で、USBをアンロックして実行します。空きRAMを確認し、既存手順でスワップ停止後、`swapon --show` に何も表示されない状態で最後の行を実行します。対象世代の確認と復元先の安全ガードはGUIと共通です。

```bash
swapon --show
docker --host unix:///var/run/docker.sock image inspect --format '{{.Id}}' postgres:18.7
backup_id=bakeryhub_20261209_145255_10e3decf33b5.dump.age
python3 recovery_cli.py verify-restore "$backup_id" --confirm-backup-id "$backup_id" --report-diagnostic
```

失敗時は今回の実行のJSON一行だけを共有できます。 `archive_versions` は取得元のPostgreSQL版と取得時のpg_dump版です。 `context` には認識できた項目だけを記録します。

| 項目 | 読み方 |
|---|---|
| `restore_phase` | 初期化、アーカイブ目次の処理、終了処理の区別 |
| `operation` と `reason` | 実行した処理の種類と、判別できた理由。例として `create_index` と `invalid_setting` が同時にあれば、索引の作成中に評価された処理が設定値で失敗したことを示します。 |
| `setting`・`function` | 許可リストにある設定名・組み込み関数名 |
| `toc_id`・`toc_kind` | 同じ世代のアーカイブ目次上の項目番号と種類 |
| `server_source` | 対応するPostgreSQLソースファイルのベース名と行番号 |

結果の記録後は、復元用コンテナが残っていないことを確認し、既存の手順でスワップを戻します。

### DBを起動せずに原本の構成を確認する

過去のG580手動試験は別世代で、ホストの18.6クライアントから内部ブリッジ、TCP 5432、`restore_operator` で18.6へ接続しました。Phase 3はネットワークなしの18.7コンテナ内で、Unixソケット5433と `postgres` を使います。両者とも単一トランザクションでエラー時に停止し、所有者・ACLの復元を省きます。

USBを接続して、G580の試験用worktreeの `store/bakery-hub` で次を実行します。原本のSHA-256、取得元記録、完全復号を照合し、取得元・取得ツールの版とアーカイブ目次の項目種別ごとの件数だけを表示します。DB接続・起動は不要です。設定値や拡張名、SQL、一覧原文は表示せず、制約の成否は隔離復元試験で確認します。

```bash
pg_restore --version
docker --host unix:///var/run/docker.sock image inspect --format '{{.Id}}' postgres:18.7
python3 - <<'PY'
from collections import Counter
import json
import re
import sys

import production_backup_guard as guard
import recovery
import recovery_diagnostics as diagnostics
import recovery_restore as restore

backup_id = "bakeryhub_20261209_145255_10e3decf33b5.dump.age"
listing = b""

def capture(producer, consumer, **kwargs):
    global listing
    result = diagnostics.restore_pipe(producer, consumer, env=restore.local_environment(), timeout=900, **kwargs)
    if kwargs.get("capture"):
        listing = result
    return result

try:
    folder = guard.backup_directory()
    archive, _, record = recovery.existing(folder, backup_id)
    restore.verify_source(record)
    with recovery.mounted_usb(recovery.Settings.for_g580().usb, folder) as usb, recovery.usb_identity(usb) as identity:
        guard.verify_encrypted_archive(archive, identity, record["sha256"], pipe=capture,
                                       expected_major=record["before"]["postgres_major"],
                                       expected_database=record["before"]["database"])
    versions = diagnostics.archive_versions(listing)
    kinds = re.findall(rb"(?m)^\d+; \d+ \d+ (EXTENSION|FK CONSTRAINT|CONSTRAINT|TRIGGER|INDEX|SEQUENCE) ", listing)
    if len(versions) != 2:
        sys.exit("未確認：アーカイブの版情報を判別できません。")
    print(json.dumps(versions | {"toc_entries": Counter(item.decode() for item in kinds)}, sort_keys=True))
except Exception:
    sys.exit("未確認：G580原本・USB鍵・PostgreSQL 18クライアントの組み合わせを確認してください。")
PY
```

次のDBでは、旧設定と世代を保持したまま新しい設定ディレクトリを登録し、CLIで取得元を照合・再承認してからGUIで選択します。期限や実稼働状態を表示する処理は、取得元の承認と実際の接続の表示に分けて拡張できます。本番復元、Render接続先の切り替え、期限照会は別工程です。

定期実行は `ops/systemd/` のユーザー用設定例を使います。毎日20:30 JST。実機での設定と有効化には別途承認が必要です。停止中の予定はユーザータイマーの再起動時に拾います。USBが使えない日はG580側へ取得し、検証とUSB照合は保留します。鍵をUSBから移動したりアンロックを自動化したりする設定は必要ありません。

## 既存手順と承認

取得元の照合方法は [G580暗号化取得手順](g580-encrypted-db-backup.md)、隔離復元は [G580復元検証](g580-restore-verification.md) と [期限後の復元手順](offline-encrypted-restore.md) を参照してください。取得を行った後の復元、Render設定の変更、デプロイは個別の承認が必要です。
