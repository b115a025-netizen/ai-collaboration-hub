# 統合試作v1 実証シナリオ・運用手順書 ack（あんこ主導、2027-01-01）

ローカル作成のみ。GitHub書き込みなし、費用0円、既存ファイル変更なし、新規ファイルのみ。
自己テスト合格は採用・正式承認ではない。独立レビュー待ち。

## 成果物
- scenario_v1.py（合成実証シナリオ）
- test_scenario_v1.py（5件）
- operations-manual-v1.md（運用手順書1枚）
- 本ack

## 実証シナリオ結果（合成データ、正確な実行結果）
`python3 scenario_v1.py`:
new_request recorded / duplicate_tick duplicate / unchanged no_work /
fetch_failure denied(detect) / changed_while_latched denied(permit) /
recovery_changed recorded / review_reply human_approval_pending /
forged_self_review rejected

測定値: ticks=6、recorded=2、records=2、duplicate_prevented=1、
no_work=1、denied={detect:1, permit:1}、
human_interventions_during_ticks=1（復旧の再attestationのみ）、
setup_external_gates=1、human_gates_pending=1（最終承認、未実施）、
review_reply_accepted=1、forged_review_rejected=1。

テスト: `python3 -m unittest test_scenario_v1 test_integration_v1`
— 18件全件合格（シナリオ5件＋統合13件）。

## 自己攻撃（シナリオ自体の穴、限界として明記）
1. 数え方: 人間介入1回はtick内の再attestationのみ。setup attestationと
   未実施の最終承認は別枠で数えた。実環境では提出承認・attestation
   提供者の手配も人間の手であり、この1回は実環境の介入回数ではない。
2. 合成と実環境の差: verifierは常にTrue、時計は固定、単一プロセス、
   ネットワーク・GitHub・実head移動なし。レビュー返信も自作の合成
   イベントであり、ChatGPTの実レスポンス受領を実証したものではない。
3. 重複ゲートが検知より先にあるため、処理済みIDのtickでは取得失敗が
   duplicateに隠れる。シナリオでは新規鎖で回避したが、実運用では
   取得失敗の検知漏れとして残る。
4. unchanged tickではラッチ状態が見えない。ラッチはchanged tickで
   初めてpermit denyとして現れる。
5. ラッチ中のchangedでスナップショットが消費されるため、再attestation
   後も同一headでは回復できず、次の変更が必要だった（シナリオで再現）。
6. 処理時間・実受信箱の規模・並行プロセスは測定していない。
   並行は統合テストの8スレッド重複のみ。
