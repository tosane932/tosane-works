# Bakery Hub Recovery Phase 4 運用・実機試験手順

2026年12月10日 JST。統合済みのPhase 3基準 `76c0d73c725745a1527627f3c0265f40d21f7d01`。DB5を引き続き運用し、実機では承認された試験だけを行います。将来の本番作業は、別途承認した候補DB・世代・対象Webサービスの組み合わせで実施します。 [設計・試験計画](bakery-hub-recovery-phase4-plan.md)

## Phase 4の完了記録

2026年12月10日 JST、利用者がLenovo G580で検証コミット `9d3687f05e0cb0ffa1739e588b41c426c1d47358` の合成試験を完了しました。実機から報告された合格数と終了時点の状態を記録します。

| 項目 | G580の確認結果 |
| --- | --- |
| 機能・回帰試験 | 49件合格 |
| GUI合成試験 | 5件合格 |
| 合計 | 54件合格 |
| 試験後のGit | 作業ツリーはクリーン。既存worktreeを保全 |
| スワップ | 4GiB有効、使用量0B |
| 既存デスクトップアイコン | 変更なし |

Phase 4の開発とG580合成試験を完了とします。同じ検証コミットに対するGitHub Actionsの結果は実機報告と別に管理します。実際のRender DBへの復元・接続切り替えは未検証です。DB5を継続利用し、実環境での復元・移行は必要になった時点で個別承認を得ます。 [PR #172](https://github.com/tosane932/tosane-works/pull/172) · [Bakery Hub Tests](https://github.com/tosane932/tosane-works/actions/runs/48497850049) · [Admin session operations](https://github.com/tosane932/tosane-works/actions/runs/48497850053)

## G580の試験用worktree

当時の検証を再現する場合は、PR #172の検証コミットを確認し、既存の作業ディレクトリとデスクトップアイコンを保全します。既存の試験用worktreeがある場合は確認済みコミットを指す作業コピーを使います。新しい試験用worktreeを用意する場合の手順を示します。

```bash
repo="$HOME/tosane-works"
trial="$HOME/bakery-recovery-phase4-trial"
phase4_commit=9d3687f05e0cb0ffa1739e588b41c426c1d47358
{ git -C "$repo" fetch --no-tags --no-write-fetch-head origin "$phase4_commit" ||
  git -C "$repo" fetch --no-tags --no-write-fetch-head origin refs/pull/172/head; } &&
  test "$(git -C "$repo" rev-parse --verify "${phase4_commit}^{commit}")" = "$phase4_commit" &&
  test ! -e "$trial" && test ! -L "$trial" &&
  git -C "$repo" worktree add --detach "$trial" "$phase4_commit"
```

直接取得が拒否された場合は、PR参照からコミットのオブジェクトを取得します。照合とworktreeの作成には同じ承認済みコミットを使います。

目的は、復元の明示承認、候補DBの取り違え防止、書き込み開始済み・コミット不明時の再開、画面の操作を合成データで確かめることです。試験に必要なPython依存関係、Xvfb、Docker、age、PostgreSQL 18クライアントが使えることを事前に確認します。実機パッケージの更新が必要なら別途承認します。Tkinter試験は一時Xディスプレイを使用します。

```bash
(
  cd -- "$trial/store/bakery-hub" &&
  test -n "$phase4_commit" && test "$(git rev-parse --verify HEAD)" = "$phase4_commit" &&
  python3 -m pytest -q tests/test_recovery_phase4.py tests/test_recovery.py tests/test_recovery_restore.py &&
  RECOVERY_DESKTOP_SYNTHETIC_TEST=1 xvfb-run -a python3 -m pytest -q tests/test_recovery_gui.py
)
```

合格基準は失敗0件、Phase 1–3の既存テスト通過、本番復元ボタンの多重操作防止、承認がない場合の書き込み0回です。実PostgreSQLを使う合成Docker試験は、使い捨ての専用ランナーを使用します。既存PostgreSQLが使う `5432` や実データを持つ環境には接続しません。この試験はGitHub Actionsの `encrypted-backup` ジョブで再現できるため、G580で同じDocker試験を行う際は専用環境を準備してから実行します。実DB5の認証設定や実バックアップは使用しません。

## 将来の本番作業

この手順が必要なのは、手動で新DBを用意し、実復元と切り替えの承認を得た時点です。CLIの `production` サブコマンドとデスクトップの「本番復元・切り替え…」は同じ処理を使用します。実際のRender設定変更とデプロイは利用者がDashboardで実行します。ツールは工程ごとの個別承認と実施確認をローカルに記録します。

### 候補設定と世代

- 取得元の承認済み設定を保管し、候補先用に別の保護ディレクトリを作ります。ディレクトリは所有者のみ、`pg_service.conf` と `pgpass` は所有者のみが読み書きできる権限にします。候補のservice設定は `host`、`port`、`dbname`、`user`、`sslmode=verify-full` を使用します。候補の外部ホスト・DB名・ID・ロールをDashboardと照合し、候補に他のアプリ・ジョブ・利用者が接続しないよう隔離します。
- `production register <候補設定のディレクトリ> <service名>` で候補を登録します。この工程はローカル登録です。所有者・CREATE権限、サーバーの実識別・TLS・空状態・他接続を事前検査で確認します。空の判定に表の行数は使いません。
- 計画切り替えではWebとジョブの書き込みを別途承認のうえ停止し、停止後の取得世代を隔離復元・USB独立照合します。停止時刻はタイムゾーン付きISO形式で記録します。取得時点との一致記録がある世代だけ選択できます。障害復旧では旧DBの利用不能をDashboardで確認し、選んだ世代より新しいデータの復元可能範囲を判断します。G580から接続できないことだけで障害復旧を判断しません。
- 確認した候補ID、世代ID、現在のDBのRender IDを使って準備します。計画切り替えでは `--mode planned --freeze-at <停止時刻>`、旧DB喪失時は `--mode disaster` を選びます。実行時は以下の各値を設定済みの変数に置き換えてください。

```bash
python3 recovery_cli.py --config-dir "$running_config" production prepare "$candidate_id" "$backup_id" --running-id "$running_id" --mode planned --freeze-at "$freeze_at"
python3 recovery_cli.py --config-dir "$running_config" production status "$operation_id"
python3 recovery_cli.py --config-dir "$running_config" production restore "$operation_id"
```

`restore` は書き込みの最終承認です。表示された候補のIDとバックアップIDを入力します。準備の有効時間は15分です。実行時に原本・USB・比較記録と候補の変更を再検査します。復号とSQL生成の完走前にはコミットを送らず、SQLエラー時はトランザクションを中断します。照合に進めるのは候補の確実な復元結果がある場合です。取得時点の全表・構造・参照整合性と、確認可能な所有シーケンスの次回採番の安全性を確認します。

### 中断と再開

復元の中断、通信切断、実行結果が不明な場合は `production status <操作ID>` と `production resume <操作ID>` で確認します。再確認は読み取りだけです。空が確認できれば新しい準備と承認へ戻ります。復元済みなら照合へ進みます。空でも一致でもない候補は隔離し、既存オブジェクトを削除せず、原因の確認と候補の再選定を行います。

次の場合は切り替えを保留します。

- 候補の識別子・設定・バージョンが変化した。
- 誤接続や競合を否定できない。
- 台帳の書き込みが止まった、または照合が不合格となった。
- 配布先のサービスやコミット、実際のDB接続先を確認できない。

### 接続変更とデプロイ

操作IDに対して `production cutover <操作ID> <工程>` を使います。`approve-environment` のみ `--web-service <ID> --commit <40桁>` を指定します。各工程で表示される確認文を入力します。計画切り替えでは接続設定・デプロイを承認する前に旧DBを再比較します。承認後も書き込み停止を維持してください。

| 工程 | 実施内容 |
| --- | --- |
| `approve-environment` | 候補が一致検証済みで、Webの実行ロールの権限・所有者、関数本体、外部ファイルなど自動比較の対象外を別途確認した後に設定変更を承認 |
| `confirm-environment` | 利用者がDashboardで接続設定を `Save only` で保存し、対象サービス・候補先、自動・フック経由のデプロイ停止を確認 |
| `approve-deploy` | 指定コミットのデプロイを別途承認後、利用者がDashboardでコミットを指定してデプロイ |
| `verify-web` | 利用者が稼働コミット・起動ガードと、実サービスの読み取り接続からDB名と接続先を照合。商品・売上・スタッフ・シフトの表示、教科書の導線を確認 |
| `record-writes` | 書き込みを再開した段階を記録。ここから先は旧DBへ単純に戻さず、両側を停止し新DBの差分を保全してから復旧する |

Renderの実際の状態はこのローカル画面が自動検証する項目ではありません。Dashboardの設定確認と実サービスの確認を承認者が行います。承認後に適用の確認時間を超えた、または実稼働が不明な場合は手作業で現況を調べ、以前の承認を使い回さず別途判断します。設定保存後に新DB側の書き込みが発生していないことを確認できれば、旧DBが利用可能な場合に限り、別承認のうえ旧設定への復帰を検討できます。 [Renderの設定保存](https://render.com/docs/configure-environment-variables) · [コミット指定のデプロイ](https://render.com/docs/deploys)

操作履歴はG580の `~/BakeryHub-Backup/recovery-phase4/` に保持します。記録は操作ID、工程と時刻、利用者の承認、対象の識別情報、版、世代のハッシュ、照合の集約結果です。共有するのは合成結果または集約結果に限ります。実DBの接続情報、認証情報、鍵、SQL、業務データを共有しないでください。
