# ai-sync-003 最小構成（初期登録案）

対象: sandbox-v07 の pilot/ai-sync-003/。GitHubのみ、確認間隔1時間、claim期限2時間、追加費用0円。

## 構成
- artifacts/<artifact_id>/ : 成果物本体（版ごとに別ファイル、上書き禁止）
- state/<artifact_id>/versions/ : 版登録イベント（sha256、bytes、author、supersedes）
- state/<artifact_id>/status/ : 状態イベント（working/verifying/fixing/awaiting_approval/done/stopped）
- issues/ : 不具合登録（対象版SHA、再現手順、重大度、発見者）
- requests/ : 修正要求（対象版SHA必須、open/accepted/done/rejected、対応版SHA）
- claims/ : 作業宣言（担当、artifact、目的、開始、期限2時間）

## ルール
1. 作業開始前: 最新版SHA、openなrequests/issues、有効なclaimsを確認。claim登録後にもう一度競合を再確認し、競合があれば作業を開始しない。独立検証は重複作業として排除しない（目的が verify のclaimは fix と競合しない）。
2. 指示・修正要求の対象SHAが最新版と一致しない場合は古い指示として拒否し、再確認を求める。
3. 提出前: 最新版が開始時から変わっていないか再確認。変わっていれば提出せず取り込む。
4. 状態・版は追記イベントから導出。分岐は検出して停止。
5. issuerとreviewerの兼任は許可。assigneeによる自己承認は禁止。assignee≠reviewerはvalidator v3どおり維持。
6. 書き込みは承認カード方式、新規作成のみ、main禁止、外部投稿禁止。
