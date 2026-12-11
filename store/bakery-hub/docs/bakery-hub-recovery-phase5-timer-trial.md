# G580での合成タイマー試験

## 試験の境界

前半は試験用ユニットの作成・構文検査です。後半の登録・起動、実機の電源停止を含む試験には別途承認が必要です。試験用サービスは承認済みコミットを保持する既存の試験用worktreeから、モックを使うpytestだけを呼び出します。運用用のサービス、実DBの設定、実USB、実バックアップ原本を使いません。

試験サービスは起動ごとに `WorkingDirectory`、コミット、Git作業ツリーを再照合します。pytestの設定や外部プラグインの自動読み込みを避け、専用の一時ホームで試験を実行します。試験ユニットはUnixソケットを許可し、LANやインターネット用のアドレスファミリーを制限します。ユニット名は試験専用で、通常のユニット名と区別します。

## 1. 準備と照合

G580の通常のLinuxユーザーと既存の試験用Python環境を使います。試験対象のアプリディレクトリを `bakery_app`、合成試験済みの40桁コミットを `bakery_commit` として設定します。 `bakery_helper` は今回レビューする `ops/phase5_synthetic_trial.py` の絶対パスです。ヘルパーの取得を目的に、検証済みworktreeを別のコミットへ切り替える必要はありません。

ヘルパーを取得する場合は、`bakery_repo` に既存リポジトリの絶対パス、`bakery_review` に承認済みの手順・ヘルパーの40桁コミットを設定します。ヘルパーのコミットと、試験対象のアプリのコミットは別々に照合します。

```bash
test -n "$bakery_review" &&
  { git -C "$bakery_repo" fetch --no-tags --no-write-fetch-head origin "$bakery_review" ||
    git -C "$bakery_repo" fetch --no-tags --no-write-fetch-head origin "${bakery_review_ref:-refs/pull/174/head}"; } &&
  test "$(git -C "$bakery_repo" rev-parse --verify "${bakery_review}^{commit}")" = "$bakery_review" &&
  bakery_helper="$(mktemp)" &&
  git -C "$bakery_repo" show "${bakery_review}:store/bakery-hub/ops/phase5_synthetic_trial.py" > "$bakery_helper"
```

直接取得が拒否された場合はPR参照からオブジェクトを取得します。別のPRやmainから取得する場合は対応するGit参照を `bakery_review_ref` に設定します。承認済みコミットを照合・指定した書き出しに成功してから進みます。既存worktreeのブランチやHEADを変更する操作はありません。

```bash
git -C "$bakery_app" status --short --branch &&
  test -n "$bakery_commit" && test "$(git -C "$bakery_app" rev-parse --verify HEAD)" = "$bakery_commit" &&
  git -C "$bakery_app" worktree list &&
  swapon --show &&
  free -h
```

値を個人用記録に残します。Gitの差分がある、コミットが違う、スワップや試験前に照合する既存アイコンの状態が想定と違う場合は、登録へ進まず差分を確認します。設定や既存worktreeを変更して帳尻を合わせる作業は試験に含めません。

```bash
bakery_stage="$(python3 "$bakery_helper" prepare --directory "$bakery_app" --commit "$bakery_commit" --python "$(command -v python3)")" &&
  test -n "$bakery_stage" && test -d "$bakery_stage" &&
  bakery_name="${bakery_stage##*/}" &&
  systemd-analyze --user verify "$bakery_stage/$bakery_name.service" "$bakery_stage/$bakery_name.timer" &&
  grep -E '^(WorkingDirectory|ExecStart|RestrictAddressFamilies)=' "$bakery_stage/$bakery_name.service"
```

エラー表示なし、`WorkingDirectory` が対象コミットのアプリディレクトリ、`ExecStart` が試験ヘルパーであることを確認します。この段階でユニットは未登録です。

## 2. 承認後に試験用ユニットを登録する

生成されたディレクトリは後片付けまで保管します。通常のユニットのファイル名は使いません。

```bash
bakery_units="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
mkdir -p -- "$bakery_units"
ln -s -- "$bakery_stage/$bakery_name.service" "$bakery_units/$bakery_name.service" && ln -s -- "$bakery_stage/$bakery_name.timer" "$bakery_units/$bakery_name.timer"
systemctl --user daemon-reload
systemctl --user cat "$bakery_name.service" "$bakery_name.timer"
```

配置を変更せずに同じ設定を参照でき、同名ファイルが存在すれば `ln` が停止します。一方だけ登録された場合も、下記の解除手順で生成した参照だけを外せます。

```bash
bakery_trial_start="$(date --iso-8601=seconds)"
systemctl --user start "$bakery_name.timer"
systemctl --user list-timers --all "$bakery_name.timer"
journalctl --user -u "$bakery_name.service" --since "$bakery_trial_start" --no-pager
```

試験タイマーの予定は毎分の先頭です。次の予定時刻から数秒の範囲で、同じサービスに `TRIAL_SYNTHETIC_PASSED` が1回記録されることを確認します。初回の時計照合でまだ時刻に達していなければ、予定の分を過ぎてから同じジャーナルを読み取ります。 `TRIAL_NOTIFICATION_SENT` は通知コマンドの成功です。実際に画面で確認した時点も別に記録します。 `TRIAL_NOTIFICATION_UNAVAILABLE` は通知のみ要確認として扱い、改訂版のヘルパーではタイムアウト・コマンドなし・非ゼロ終了・ローカルエラーの分類が付きます。分類はデスクトップ側の原因を確定するものではありません。

## 3. 承認後に補完実行を確認する

最初は端末を停止せず、タイマーを停止した状態で分境界を2回以上通過させます。直前の合成処理が完了してから試験タイマーだけを停止してください。再起動を記録する時刻は、次の通常起動と判別できるよう、秒が10〜40の間を選びます。

```bash
systemctl --user stop "$bakery_name.timer"
systemctl --user list-timers --all "$bakery_name.timer"
date --iso-8601=seconds
```

分の境界を2回以上過ぎた後に続けます。

```bash
bakery_restart="$(date --iso-8601=seconds)"
systemctl --user start "$bakery_name.timer"
journalctl --user -u "$bakery_name.service" --since "$bakery_restart" --no-pager
systemctl --user list-timers --all "$bakery_name.timer"
```

再起動直後から次の分境界より前に補完が1回、次回予定には通常の分境界が表示されることを確認します。ジャーナルでサービスの起動と `TRIAL_SYNTHETIC_PASSED` を数えます。補完が続けて複数回出る、予定より前に何度も実行される、作業ディレクトリの照合で停止した場合は試験を中断します。

電源停止を含む追加試験は、その操作も承認されてから実施します。試験用タイマーだけを `systemctl --user enable "$bakery_name.timer"` でログイン時に有効にし、直前の試験完了を確認してから通常のデスクトップ操作で電源を落とします。2枠以上を過ぎて再起動・ログインし、最初の分境界より前に補完が1回、その後は通常の予定に戻ることをジャーナルで照合します。実機での電源停止を避けた場合は「タイマー停止・再開で確認」と記録します。

スリープからの補完処理が次の分境界を越えると、通常枠がその処理の直後に始まることがあります。復帰後は各回の開始・終了時刻と通知コマンド結果を確認します。時刻保護の合否は、日次取得の模擬時計試験で同じ枠の取得が1回かどうかを見ます。

## 4. 個別の合否を確認する

| 項目 | 合成試験で見る結果 |
| --- | --- |
| 日次指定・電源停止後の補完 | 模擬時計の指定時刻前は取得なし。複数日相当の停止後も取得は1回、その枠での再取得なし |
| 手動操作との競合 | 共有ロック中の取得は0回。最大3回で停止し、解除後も同じ枠で勝手に再取得しない |
| USB未接続・再接続 | 一時領域の合成原本を保全。受け渡し先を再び使えるようにした後に同じ暗号文を保存し、取得の呼び出しは増えない |
| 期限の手動登録 | 模擬期限に対する警告が出る。期限が変わると再通知し、同じ警告の連続通知を抑制する |
| 実行履歴 | systemdジャーナルに試験結果と通知の結果が残る。GUI試験では保存結果と隔離復元結果を区別できる |

内部の状態遷移を再度見る場合は、承認済みworktreeのアプリディレクトリで次を実行します。

```bash
(
  cd -- "$bakery_app" &&
  test -n "$bakery_commit" && test "$(git rev-parse --verify HEAD)" = "$bakery_commit" &&
  python3 -m pytest -q tests/test_recovery_schedule.py &&
  RECOVERY_DESKTOP_SYNTHETIC_TEST=1 xvfb-run -a python3 -m pytest -q tests/test_recovery_gui.py
)
```

合成試験のUSB接続状態はモックで切り替えます。実USBを取り外した取得、実USBへの保存、実データを伴う取得は別の試験です。

## 5. 試験用ユニットを解除し、元の状態を照合する

記録を保存してから、試験用の名前だけを解除します。 `bakery_name` が生成した `bakeryhub-phase5-trial-` で始まり、登録されたリンクが試験ディレクトリを指していることを確認してから実行します。片方だけが登録された場合は、登録済みのものだけを対象にします。

```bash
systemctl --user stop "$bakery_name.timer" "$bakery_name.service"
systemctl --user clean --what=state "$bakery_name.timer"
systemctl --user disable "$bakery_name.timer"
test ! -L "$bakery_units/$bakery_name.timer" || { test "$(readlink "$bakery_units/$bakery_name.timer")" = "$bakery_stage/$bakery_name.timer" && unlink "$bakery_units/$bakery_name.timer"; }
test ! -L "$bakery_units/$bakery_name.service" || { test "$(readlink "$bakery_units/$bakery_name.service")" = "$bakery_stage/$bakery_name.service" && unlink "$bakery_units/$bakery_name.service"; }
```

参照先が一致しないファイルは解除せず、変更経緯を確認します。登録した試験用ユニットの解除後に再読み込みを行います。

```bash
systemctl --user daemon-reload
systemctl --user list-unit-files "$bakery_name.*"
git -C "$bakery_app" status --short --branch
git -C "$bakery_app" worktree list
swapon --show
```

試験用ユニットは0件、対象コミットと他のworktree・スワップ状態・既存アイコンは試験前と一致することが終了条件です。試験で使用した準備ディレクトリは、作成されたユニットと根拠を照合できるよう残します。 [systemd.timer公式仕様](https://www.freedesktop.org/software/systemd/man/latest/systemd.timer.html)
