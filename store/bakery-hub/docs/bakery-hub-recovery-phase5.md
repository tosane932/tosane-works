# Bakery Hub Recovery Phase 5 定期バックアップ・DB期限監視

2026年12月10日 JST。開発起点はPhase 4統合済みの `51a1f0330d47f723db0404a9e6761f34e05cbb59`。DB5を継続運用します。実データの定期取得、実機のタイマー登録・有効化、Render API認証情報の登録は別途承認後に実施します。Phase 4の実Render DBへの復元と接続切り替えは未検証です。

## 定期バックアップの仕様

Recoveryの「定期バックアップ・DB期限」画面またはCLIの `schedule configure` で、日次時刻と有効・無効をローカルに保存します。初期値は無効、時刻は20:30 JSTです。設定で有効化した状態と、systemdユーザータイマーの実際の状態を区別して表示します。画面は「次回予定」と「最終実行」を分けて示します。

systemdユーザータイマーは毎分起動します。Recoveryが保存したJST時刻に取得を行い、時刻変更のたびにユニットを再登録する必要はありません。 `Persistent=true` と実行済みのJST日付を併用し、何日停止していても最新の未実行枠を1回だけ補完します。初回設定以前の枠は補完しません。時刻を同じ日に変更しても、その日に取得済みなら再取得しません。G580が電源停止中に端末外でバックアップを実行する方式ではありません。

- 設定時に承認済み取得元を固定します。設定や承認内容が変わった場合は安全停止します。元のバックアップ処理で読み取り専用・TLS・版・取得前後の識別を確認し、同一スナップショットの比較記録と暗号化原本を保存します。
- USBが使えない場合は「取得済み・USB保存待ち」です。次回の起動確認でUSBを認識し、既存原本から完全復号・SHA-256・独立保存を再開します。鍵の移動・複製・自動アンロックは行いません。同じ世代の再取得は発生しません。
- 手動取得・隔離復元・本番復元との競合は既存の共有ロックで防ぎます。手動操作が続いている場合、取得枠の自動試行は最大3回です。通信・復号・コピーに失敗した枠は履歴とGUIで確認できます。USB原本の内容が違う等の安全停止は、対象を確認してから手動で処理します。
- 強制中断時は次の起動で異常終了を記録します。同じ取得枠を自動再取得せず、G580原本があれば保存状態を確認します。異常停止で発生した暗号化原本と既存世代は保全します。保存完了と取得時点との隔離照合は別の状態です。隔離復元は運用者が必要に応じて行います。

## DBの期限・稼働状態

Renderの `GET /v1/postgres/{postgresId}` には `id`、`databaseName`、`version`、`status` があり、`expiresAt` は無料DBの期限に適用されます。IDとDB名の両方を照合し、許可した項目だけを保存します。稼働状態はAPI応答に基づく表示で、期限の経過だけから停止を判定しません。 [Render API公式仕様](https://api-docs.render.com/reference/retrieve-postgres.md)

手動方式は、Dashboardで確認した期限を時差付きISO日時で登録する方法です。画面とCLIで手動登録とAPI取得を区別し、それぞれの確認時刻を表示します。APIがエラーまたは期限を返さないときは「要確認」とし、確認済みの手動値があればその出所を表示します。タイムゾーン付きの期限日時に対して日本時間で表示・判定し、30日・14日・7日・3日・1日・期限経過の境界を使用します。

API連携は、後日承認された認証情報がすでに使えるときに選択できます。最小の権限で利用できる手段を優先し、権限が広すぎる場合は手動方式を選びます。所有者のみアクセス可能な `~/.config/bakeryhub/recovery-schedule/render-read-token` を参照します。APIクライアントは固定のHTTPS GETだけを使用し、リダイレクトと環境のプロキシ設定を使いません。期限確認は1時間間隔で、タイムアウトやAPI応答の原文、トークンを履歴に書きません。API連携を設定していない場合はネットワーク照会が発生しません。

バックアップの成功、USB待ち・再開完了、取得失敗・安全停止・異常終了、期限情報の異常をGUIとローカル記録で区別します。Lubuntuで通知が利用できる場合は `notify-send` を使用します。同じ警告は24時間抑制し、期限や区分が変わったときは通知し直します。デスクトップ通知に失敗した場合もバックアップ結果は保持し、通知失敗だけを記録します。通知を閉じた後も未解決の状態はGUIで確認できます。

## ローカルの設定と記録

設定と履歴は保護された `~/.config/bakeryhub/recovery-schedule/` に保存します。 `schedule status` で状態、`schedule history` で直近20件を参照できます。履歴ファイルに時刻・工程・安全な分類・世代IDを保存します。仕様にある「取得済み」「USB保存待ち」「保存完了」「安全停止」などは結果として表示し、「隔離復元検証済み」は同じ世代に `matched` の記録がある場合のみ表示します。

## G580の合成試験

2026年12月10日 JST、利用者が `f4a2532e71727b5dee88d06c9e88b7ea113dba5f` で下記の合成試験を実施しました。機能・回帰71件（4.06秒）、GUI6件（3.95秒）の計77件が合格し、失敗・スキップはいずれも0件でした。systemdユニットの構文検査にエラー表示はなく、試験用のGit作業ツリーと既存デスクトップアイコンを保全しました。ユニット・タイマーの登録はともに0件でした。

事後確認では、別の試験用worktreeの参照先とスワップの状態に変化が見つかりました。原因とPhase 5試験との因果関係は未特定です。利用者が原状復帰し、両試験用worktreeと各検証コミットの保全、スワップ4GiB有効・使用量0B、利用可能RAM 11GiBを確認しました。既存worktree、スワップ、デスクトップアイコンは、次の試験でも作業の前後で照合します。

報告の77件は合成試験です。実機タイマーが予定時刻に起動すること、電源停止からの補完、実デスクトップ通知、実USB、実DB接続の合格を示すものではありません。[G580の合成タイマー試験手順](bakery-hub-recovery-phase5-timer-trial.md)

レビュー報告のPR番号とコミットを使い、新規の試験用worktreeを作ります。既存のworktreeやデスクトップアイコンはそのまま使えます。開始前に同名ディレクトリがないことと検証コミットを確認してください。

```bash
git -C "$HOME/tosane-works" status --short --branch
git -C "$HOME/tosane-works" worktree list
git -C "$HOME/tosane-works" fetch --no-tags origin "refs/pull/$bakery_pr/head"
git -C "$HOME/tosane-works" rev-parse FETCH_HEAD
test "$(git -C "$HOME/tosane-works" rev-parse FETCH_HEAD)" = "$bakery_commit" && git -C "$HOME/tosane-works" worktree add --detach "$HOME/bakery-recovery-phase5-trial" FETCH_HEAD
```

`bakery_pr` と `bakery_commit` は事前に報告の値を指定します。次のコマンドは一時ディレクトリとモックを使う試験です。systemdの単体検証は登録・起動を行いません。

```bash
cd "$HOME/bakery-recovery-phase5-trial/store/bakery-hub"
python3 -m pytest -q tests/test_recovery_schedule.py tests/test_recovery.py tests/test_recovery_restore.py tests/test_recovery_phase4.py
RECOVERY_DESKTOP_SYNTHETIC_TEST=1 xvfb-run -a python3 -m pytest -q tests/test_recovery_gui.py
systemd-analyze verify ops/systemd/bakeryhub-backup.service ops/systemd/bakeryhub-backup.timer
```

合格基準は失敗0件です。定期時刻の変更、停止期間の補完が1枠であること、手動ロックとの競合、原本の再利用、期限境界・APIタイムアウト・通知重複防止、GUIでの状態区別を確認します。PostgreSQL、Docker、TLSの合成統合試験は専用CI環境で実行します。

実機の有効化に進む際は別途承認後、承認済みのG580作業パスと取得元を照合し、運用用のsystemdユーザーユニットを登録します。実データ取得を伴う試験、電源停止後の実機補完、実USBでの保存、Render API認証、実際のデスクトップ通知は、合成試験と別に確認結果を記録します。

復旧を学ぶ際は、実機固有の設定を除いた [公開用運用ガイド](bakery-hub-recovery-public.md) と [教科書の公開用追補原稿](system-guide/recovery-public-supplement.md) を参照してください。
