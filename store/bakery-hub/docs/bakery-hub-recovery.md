# Bakery Hub Recovery（Phase 3）

Phase 3のG580実機試験は2026年12月10日 JSTに完了しました。実機の検証コミットとCI結果は[Phase 3の完了記録](#phase-3完了記録)を参照してください。

**店長の困りごとを、シンプルに解決。** G580で暗号化取得、取得元記録、完全復号、USBの独立コピーと再読取照合を1コマンドで実行します。CLIは `recovery_cli.py`、画面と独立した処理層は `recovery.py`。既存の `production_backup_guard.py` を取得と復号検証に使います。

G580用CLIとTkinter画面で、暗号化取得、USB保存、隔離復元検証を扱います。画面は取得済み、USB保存済み、隔離復元検証済みを区別します。起動アイコンと定期実行の設定例は導入承認後に利用します。

2026年12月9日 JST、利用者がPhase 2のPR #168／`5cebf1b6e6ff2a4ecb198cc9023f3efb0b5343a3` をG580の試験用worktreeで検証しました。GUIとアイコンの起動、承認済み設定の直接参照、取得と進捗・多重操作防止、USB未接続からの再開、完全復号、2世代の独立照合、取得前後の識別一致が合格しました。正式インストール、マージ、定期実行の有効化は未実施です。この実機報告はPhase 3の復元・同一スナップショット照合に先立つものです。

2026年12月10日 JST追補。旧世代の隔離復元はG580で合格済みです。版の互換性対策と後半の試験手順は[PR #170](https://github.com/tosane932/tosane-works/pull/170) で管理します。旧世代の実機基準は `f8f3d74e23697b467c365c07bc6745b5f8f93245` です。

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

新しい取得元記録の `before` と `after` には `postgres_version` と `read_only`、`tools` にはG580の `psql`・`pg_dump`・`pg_restore` のリリース番号が入ります。確認にはサーバーの `server_version_num` を使います。復号時にアーカイブの取得元・取得ツールの版と記録を照合します。旧世代は既存の記録とアーカイブヘッダーを照合して扱います。

実マイグレーションを適用した合成DBでは、復元時に意味が同じチェック制約の括弧や文字列配列のキャスト表現が変わり、初回CIで定義の指紋が一致しませんでした。新しい比較方式では、PostgreSQLの優先順位に沿った出力を使い、確認できた文字列リテラル配列のキャスト形式を揃えます。条件やリテラルの値が変わる場合は不一致になります。新規取得は `pg18-record-sha256-v2` を使い、従来の `v1` 記録があればその世代と同じ計算方法で照合します。

PostgreSQL 18.7以降の18系を `pg_dump` 18.6以前の18系で取得する組み合わせは、内部の列オプションがダンプに入る既知の問題があるため、新規取得を開始する前に止めます。既存の該当世代は18.7以降の18系を隔離復元先に用意します。この組み合わせ以外は修正版の違いだけで拒否せず、復元と整合性照合を行います。現行の取得・復元は18系が対象です。自動更新は行わず、利用者が更新する版を選びます。 [pg_dumpの公式仕様](https://www.postgresql.org/docs/18/app-pgdump.html)

## 隔離復元を検証する

実データを使う試験は個別承認後に行います。USBを接続し、世代を選んで `隔離復元を検証` を押します。CLIは `verify-restore` に同じ世代IDを引数と `--confirm-backup-id` の両方で指定します。元DBの認証や現在の接続設定は不要です。取得元識別記録とSHA-256、完全復号が確認できた場合だけ一時DBを作成します。

- 復元先はローカルDockerの `postgres:18.7`。ネットワーク・公開ポート・ホストのファイル共有なし、DBのデータ領域は512MiBのtmpfsです。初期化用と復元用のUnixソケット番号を分け、本起動したDBだけを確認します。スワップを止める前に `docker --host unix:///var/run/docker.sock pull postgres:18.7` でイメージを用意します。実行前に空きRAM768MiB以上とスワップ停止を確認します。アプリはスワップ設定やDocker設定を変えません。
- アーカイブヘッダー、G580の `pg_restore`、空の一時DBの実サーバー版とコンテナ内の `pg_restore` を確認します。既知の非互換に該当する場合は復元SQLを送る前に止め、運用者向けの対処を表示します。結果の `archive_versions` と `restore_versions` に検証できた版と隔離イメージのIDを残します。対象を動的に検出し、各表の行数・多重集合としてのデータSHA-256、制約、インデックス、トリガー、シーケンス、Alembic、外部キーとDatasetの孤児を検証します。外部テーブル、large object、時間範囲外部キーは照合できないため停止します。
- `隔離復元・取得時点照合済み` は新方式の取得時点と対象の全表・検証対象の構造が一致した状態です。旧世代の `隔離復元済み（元データ比較なし）` は内部整合性の結果です。シーケンスの可変値はMVCCによる取得時点照合の対象外です。シーケンス定義を照合し、復元後の可変値を記録します。所有者・権限・関数本体・DB外のファイルは比較対象外です。
- GUIの結果と世代ごとの `.restore.json` を確認します。通常終了と異常終了の両方で今回のコンテナだけを後処理し、強制中断に備えて40分で停止する構成です。後処理を確認できなければエラーとなるため、既存のG580隔離復元手順でコンテナ停止・削除を確認してからスワップを戻してください。
- 失敗時の `diagnostic` には `stage`（工程）、`category`（固定分類）、`commands`（ツール・終了コード・分類）を保存します。終了コードを得られないタイムアウトなどは `null` です。復元専用のPostgreSQL接続から対応するSQLSTATEを取り出せたときは、該当ツールに `sqlstate` を併記します。例として `extension_unavailable` は拡張機能の不足、`setting_unrecognized` は未対応の設定名、`foreign_key_violation` は外部キー制約違反を示します。分類できない場合は `sql_error` が残ることがあります。
- 復元と後処理がともに失敗したときは `previous_failure` に先に失敗した工程も残します。標準エラーの原文、SQL、行データ、コマンド引数は診断記録に含めません。試験報告には診断欄だけを使い、検証ファイル全体はG580に保管します。
- 自動検証の対象はRecovery形式の取得元識別記録がある世代です。それ以前の手動保存記録は[既存のオフライン復元手順](offline-encrypted-restore.md)を使用します。

### 旧世代の障害調査とG580合格記録

G580の旧世代の復元は `restore_stream / pg_restore / 1 / 22023` で停止しました。診断版 `c5e263e1e5d6d49610737dffb0493aaa9a1a03a0` でテーブル定義（目次219番）に絞り込み、定義だけを実機内で読み取りました。PostgreSQL 18.7の取得元から `pg_dump 18.6` で取得した暗号化原本に、内部列オプション `pg_attver` が含まれていました。18.6はこれを拒否します。隔離先を18.7に切り替え、CIでは同じ合成暗号化原本の18.6での失敗と18.7での復元・整合性検証の成功を再現しました。 [改修時のCI](https://github.com/tosane932/tosane-works/actions/runs/48316840170)

利用者の実機報告（2026年12月9日 23:01:08 JST、PR #170、`f8f3d74e23697b467c365c07bc6745b5f8f93245`）では、対象の `bakeryhub_20261209_145255_10e3decf33b5.dump.age` を変更せず復元しました。SHA-256、完全復号および29表の内部整合性が合格し、`status: validated`、`comparison: unavailable`、`problems: []` と記録されました。隔離コンテナの残留なし、スワップの再有効化、利用可能RAM 11GiBも確認済みです。29表はこの世代の実測値です。取得時点の元DBとの比較記録はこの世代にありません。

### 隔離復元の失敗を診断する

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

## Phase 3後半のG580試験

### Gitとデスクトップアイコンを読み取り確認する

現在の作業ディレクトリで、ブランチ・コミット・未保存の変更・登録済みworktreeを確認します。`## HEAD (no branch)` はブランチから離れて特定コミットを使っている状態です。アイコンは `Exec` に記載された絶対パスのコードを起動します。リポジトリの起動例は `~/tosane-works/store/bakery-hub/recovery_gui.py` を参照します。既存アイコンの実際の参照先はG580で確認します。

```bash
git status --short --branch
git log -1 --format='%H %s'
git worktree list
git rev-list --left-right --count main...f8f3d74e23697b467c365c07bc6745b5f8f93245
find "$HOME/.local/share/applications" "$(xdg-user-dir DESKTOP)" -maxdepth 1 -iname '*bakery*.desktop' -print -exec grep -E '^(Exec|Path|TryExec)=' {} \;
```

2026年12月10日 JSTのGitHub確認では #167（取得）、#168（GUI）、#169（隔離復元・取得時点照合）がその順で `main` に入っています。#170はこれらを土台にした修正のドラフトです。G580のローカル `main`、登録済みworktree、アイコンは上記の出力で別途確認します。

試験には作業コピーとは別の未使用パスを使います。以下の `FETCH_HEAD` が報告された検証コミットと一致し、`trial` が未使用のときだけ最後の行を実行します。既存のブランチ、未コミット差分、アイコンの起動先を触る必要はありません。

```bash
repo="$HOME/tosane-works"
trial="$HOME/tosane-works-recovery-phase3-compat"
git -C "$repo" fetch origin refs/pull/170/head
git -C "$repo" rev-parse FETCH_HEAD
git -C "$repo" worktree add --detach "$trial" FETCH_HEAD
```

### PostgreSQL 18.7クライアントの確認と更新

まず実行中の3クライアントと、APTパッケージの導入元・候補を読み取ります。旧世代の記録から分かるのは取得当時の `pg_dump 18.6` です。現在のツールと導入元は実機の出力で確認します。 [Ubuntu向けPostgreSQL公式案内](https://www.postgresql.org/download/linux/ubuntu/)

```bash
psql --version
pg_dump --version
pg_restore --version
dpkg-query -W postgresql-client-18 postgresql-client-common libpq5
apt-cache policy postgresql-client-18 postgresql-client-common libpq5
```

既存の承認済みパッケージ配布元でLubuntu 24.04（noble）用18.7の完全なパッケージ版を確認し、更新をシミュレーションします。配布元が不明、18.7の候補がない、パッケージの削除・サーバーパッケージの追加や変更が出る場合は保留します。`libpq5` や `postgresql-client-common` の変更が必要な場合は、他の既存クライアントへの影響も含め承認時に確認します。

```bash
apt-cache madison postgresql-client-18
read -r -p '確認した18.7の完全なパッケージ版: ' pg_client_release
apt-get --simulate --no-install-recommends --no-remove install "postgresql-client-18=$pg_client_release"
```

パッケージ更新を明示承認した後、同じ端末でシミュレーションした版を指定します。導入後は実体の3バイナリを照合します。作業中のCLIでは承認済み18系のディレクトリをPATHの先頭で明示できます。

```bash
sudo apt-get --no-install-recommends --no-remove install "postgresql-client-18=$pg_client_release"
/usr/lib/postgresql/18/bin/psql --version
/usr/lib/postgresql/18/bin/pg_dump --version
/usr/lib/postgresql/18/bin/pg_restore --version
```

### 承認後にDB5を取得し、取得時点と照合する

実データの新規取得・隔離復元の個別承認後に実行します。DB5の承認済み設定ディレクトリを既存の場所から参照し、USBをアンロックします。取得の開始時と終了時にDB名、読み取り専用、TLS、版、Alembicを照合します。全表の比較記録と暗号化取得は同じスナップショットを使います。取得直後にG580原本と取得元記録を保全し、完全復号・SHA-256・USBの独立コピーと再読取照合まで確認します。

```bash
cd "$HOME/tosane-works-recovery-phase3-compat/store/bakery-hub"
export PATH="/usr/lib/postgresql/18/bin:$PATH"
read -r -p '既存のDB5承認済み設定ディレクトリ: ' db5_config
python3 recovery_cli.py --config-dir "$db5_config" backup
```

出力の「バックアップ完了」と今回の世代IDを保存します。復元対象はそのIDを指定します。隔離イメージがローカルにないときは、運用者が事前に `docker --host unix:///var/run/docker.sock pull postgres:18.7` を実行します。先に利用可能RAMを確認し、スワップを止めてから隔離復元します。

```bash
read -r -p '今回取得したバックアップID: ' backup_id
free -h
sudo swapoff /swap.img
swapon --show
python3 recovery_cli.py verify-restore "$backup_id" --confirm-backup-id "$backup_id" --report-diagnostic
```

`/swap.img` がすでに停止中なら `swapoff` の行は省略します。`swapon --show` が空であることを確認してから復元を実行します。成功基準は `status: matched`、`comparison: matched`、`problems: []` です。復元結果のテーブル数は実際の構造から求めます。個別データや記録ファイル全体の代わりに、以下の集約結果を共有できます。

```bash
python3 - "$backup_id" <<'PY'
import json
import sys
import production_backup_guard as guard
import recovery

folder = guard.backup_directory()
_, _, record = recovery.existing(folder, sys.argv[1])
saved = recovery.operation_record(folder, record, recovery.RESTORE_SUFFIX)
if saved is None:
    sys.exit("この世代の隔離復元記録を確認できません。")
print(json.dumps({
    "status": saved["status"],
    "comparison": saved.get("comparison"),
    "problems": saved.get("problems", []),
    "tables": len(saved.get("isolated", {}).get("tables", [])),
    "usb_verified": recovery.operation_record(folder, record, recovery.USB_SUFFIX) is not None,
}, ensure_ascii=False))
PY
docker --host unix:///var/run/docker.sock ps -a --filter label=bakeryhub.recovery
```

コンテナの一覧に見出しだけが表示されたら、`sudo swapon /swap.img` で戻し、`swapon --show` を確認します。比較の対象は動的に検出した全表の指紋・行数、実装で検証する列・制約・インデックス・トリガー・シーケンス定義、および参照整合性です。照合結果の対象外はシーケンスの取得時点の可変値、所有者・権限、外部ファイル、未対応のDBオブジェクトです。未対応の表や参照構造を検出した場合は運用ガイドの隔離条件に従い停止します。

### GUIと別DB設定の検証

合成データ用のCIでは、旧設定と旧バックアップを保全しながら別の合成設定を選べることを確認します。承認前の取得ボタンの無効化、承認後の起動設定の保存・再起動、再承認による変更検知、取得・USB保存・取得時点照合の表示、日本語案内と多重操作防止を確認します。G580の再試験では使い捨てXディスプレイと合成設定を使います。

```bash
RECOVERY_DESKTOP_SYNTHETIC_TEST=1 xvfb-run -a python -m pytest -q tests/test_recovery_gui.py
```

定期実行は `ops/systemd/` のユーザー用設定例を使います。毎日20:30 JST。実機での設定と有効化には別途承認が必要です。停止中の予定はユーザータイマーの再起動時に拾います。USBが使えない日はG580側へ取得し、検証とUSB照合は保留します。鍵をUSBから移動したりアンロックを自動化したりする設定は必要ありません。

## 既存手順と承認

取得元の照合方法は [G580暗号化取得手順](g580-encrypted-db-backup.md)、隔離復元は [G580復元検証](g580-restore-verification.md) と [期限後の復元手順](offline-encrypted-restore.md) を参照してください。取得を行った後の復元、Render設定の変更、デプロイは個別の承認が必要です。

## Phase 3完了記録

利用者実機報告（2026年12月10日 JST）。対象はドラフトPR #170の `84a387fb603c26c2a2c60bc16c717b40f7f60b57`、Lenovo G580 / Lubuntu 24.04 LTS、試験用worktree `~/bakery-recovery-phase3-trial`。

| 工程 | G580での合格記録 |
| --- | --- |
| 1. 試験環境 | 専用worktreeで検証コミットを使用 |
| 2. クライアント更新・互換性 | APTの事前シミュレーション後、`postgresql-client-18` と `libpq5` の2件を更新。新規インストール・削除は0件。`postgresql-client-common` は293のまま。取得元、`psql`、`pg_dump`、`pg_restore`、`libpq5` は18.7。隔離先は `postgres:18.7` |
| 3. DB5の取得前後の照合 | `bakery_db_5` への読み取り専用接続とTLS、および取得前後のDB識別情報の一致を確認 |
| 4. 新方式の取得 | `bakeryhub_20261210_154753_1bc163b5508f.dump.age` を同一スナップショットで取得。取得完了は15:48:08 JST。比較方式は `pg18-record-sha256-v2`。29表を動的に検出し、比較記録の妥当性を確認 |
| 5. USBへの独立保存 | 保存完了は15:48:08 JST。G580とUSBの暗号化原本のSHA-256および取得元記録が一致。USB保存完了記録も確認 |
| 6. 隔離復元 | 完全復号とDocker隔離DBへの復元に合格 |
| 7. 取得時点照合・後処理 | `.restore.json` の独立読取で `status: matched`、`comparison: matched`、`problems: []`、`tables: 29`、`usb_verified: true`。全表と検証対象構造・制約・参照整合性に合格。残留コンテナ0件、4GiBのスワップ再有効化、利用可能RAM 11GiB |
| 8. GUI・DB設定切り替え | G580の使い捨てXディスプレイで合成試験4件合格（3.07秒）。USB未接続からの再開、多重操作防止、未承認DBへの取得操作防止、隔離復元の確認操作、新設定の選択・永続化、変更検知、旧設定と旧世代の保全を確認 |

旧世代は12月9日 JSTに `validated / unavailable / []` で合格しました。これは取得時点の比較記録を持たない世代の復元・内部整合性合格です。12月10日の新世代では、取得時点の記録があり、対応する全表の行数・データ指紋、検証対象の列定義・制約・インデックス・トリガー・シーケンス定義・Alembic revisionおよび参照整合性まで確認しました。両世代で29表だったのは実測結果です。所有者・権限・関数本体・DB外のファイル・取得時点のシーケンス可変値は照合対象外です。G580の設定切り替え試験には合成設定を使用しました。別のRender DBへの実接続切り替えと復元は次の工程です。

### 検証コミットのGitHub Actions

同じ `84a387fb603c26c2a2c60bc16c717b40f7f60b57` に対するCIは合成環境で実施しました。通常pytestは1,568件合格・82件スキップ。別ジョブではバックアップ・診断77件、PostgreSQL・Docker 9件、Tkinter 4件が合格し、管理者セッションのPostgreSQL試験も合格しました。これらは上表の実機結果と別の実行です。 [Bakery Hub Tests](https://github.com/tosane932/tosane-works/actions/runs/48440463613) · [Admin session operations](https://github.com/tosane932/tosane-works/actions/runs/48440463728)

統合の判定と次工程の仕様・試験基準は [Phase 4開発計画](bakery-hub-recovery-phase4-plan.md)に記載します。

## Phase 4の操作

DB5の継続利用中はこれまでどおり取得と隔離検証を使います。Phase 4の本番作業は、DB更新が必要になった時点で別途承認を得て行います。合成環境での試験は [Phase 4の運用・試験手順](bakery-hub-recovery-phase4.md)を参照してください。
