# ai-sync-004 統合v2 ack（あんこ主導、2027-01-01）

ローカル実装のみ。GitHub書き込みなし、費用0円、既存ファイル変更なし、
新規ファイルのみ。自己テスト合格は採用・正式承認ではない。独立レビュー待ち。

## v1限界3件への対応
1. ラッチ中のchangedでスナップショット消費→同一headで回復不可:
   validate/permitでdenyされた変更を、marker（event_id+idempotency_key）と
   スナップショット指紋に束縛したpending retryとして記録する。再attestation後、
   monitorがunchangedでも同一head・同一スナップショットで再処理できる
   （recordのmonitor_statusは`unchanged_retry`）。再試行のたびに束縛・イベント鎖
   検証・新しいpermitを全てやり直す。試行回数はmarkerごとに累計し
   スナップショット往復でもリセットされず、上限（既定3回）到達後は
   スナップショットが変わっても同一markerは記録できない（新しい提出IDが必要）。
   成功・処理済み・上限到達・スナップショット不一致でpendingは消える。
2. 重複ゲートが検知より先で取得失敗がduplicateに隠れる:
   スナップショットを消費しないpeek（部品自身のparser/validator使用）で
   取得・parse・integrityエラーを重複判定より前に表面化する。エラー時は
   Monitor.processを実際に呼んで失敗記録・ラッチを行いdenied(detect)。
   正常な重複はduplicateを返し、スナップショットを消費しない。
3. unchanged tickでラッチが見えない:
   `status()`と全Result（`supervisor_latched`）でsupervisor/monitorの
   ラッチ・attested・pending retry・記録数を照会できる。照会は状態を変えない。

部品本体（monitor rev4、supervisor rev2、validator v5 rev2）は未改変で
コピー同梱し、SHA256はv1 ackの申告値と一致を確認した。

## ファイルとSHA256
| file | bytes | sha256 |
|---|---:|---|
| integration_v2.py | 20100 | 5fbddef58c2e910ad9ea47477580abbfd8b4d17283fa71632ebfd88136e2c8f4 |
| scenario_v2.py | 10027 | 7e7574fdf6ff83228b6cc0410daf0022665a8bb0276db63a925e193e87369190 |
| test_integration_v2.py | 15056 | 22046a619dc090c6499f8705287f25fa4b8fd31a2755118519a6f6c77a5b900c |
| test_scenario_v2.py | 1668 | a3ee43a8d1e772d60460f66e8eb5903266b75caf17c5805856babd9d65247a4d |
| monitor_reliability_rev4.py（コピー） | 26531 | a855b9d434272eb32eea82c077a2d624816f2f09739b4015eff137aa7c5f1578 |
| supervisor_p1_rev2.py（コピー） | 17676 | ca2ad4f0576597c4b29c93eb75decd78c21f09cde048790657ac57526698339a |
| validator_v5_rev2.py（コピー） | 20144 | 3b9c113c9788821602a0d77f58ab38e6cf3e7e4f8791c6541ca8551d2e0e303c |
| ack-integration-v2.md | 本ファイル | （自己参照のため対象外） |

## テスト（正確な実行結果）
`python3 -m unittest test_integration_v2 test_scenario_v2`
— 30件全件合格（v1相当13件＋v2回帰11件＋シナリオ6件）。
不正入力fuzz 500件で例外なし・記録は最大1件。
シナリオ: new_request recorded / duplicate_tick duplicate /
duplicate_fetch_failure denied(detect) / unchanged_latched no_work
（ラッチ可視）/ changed_while_latched denied(permit) /
recovery_same_head recorded / review_reply human_approval_pending /
forged_self_review rejected。ticks=6、recorded=2、records=2、
duplicate_prevented=1、no_work=1、denied={detect:1, permit:1}、
人間介入tick内1回（再attestationのみ）、setup別枠1、最終承認pending1。

## 自己攻撃（実施し修正済み）
上限到達後にスナップショットを変更しattestationすると同一markerが
記録できてしまう穴を再現した。試行上限をmarkerごとに絶対化し、
上限後はスナップショット変更でもdenied(retry)とする回帰テストを追加した。
他に並行pending再試行8件で記録1件、再試行時の改変成果物は
validate deny、重複+integrityエラーはdetect deny、status()の
戻り値改変が内部状態に影響しないことを確認した。

## 直せていない限界（閉じたと主張しない）
- pending retry・試行回数・処理済み集合はプロセス内メモリのみ。
  再起動で消えるため、再起動後は同一headのunchanged再処理はできず、
  重複防止も外部の永続台帳が前提になる。
- TOCTOU: 許可消費から実書き込みまでのhead移動。実配備では
  条件付き書き込み（create-only）か書き込み時head再確認が必要。
- 成果物1ファイル限定。verifier・replay store・認証済みactor文脈・
  記録sink・時計の信頼性は外部前提。pendingの実質期限はclaimの
  expires_atと信頼できるnowに依存する。
- status()はsupervisorの内部フィールドを読む。部品が変われば
  supervisor_latchedがNone（観測不可）になり得る。peekは
  Monitor.processのエラー分岐を写したもので、最終判定はprocess側。
- 合成データのみ。実GitHub・実head移動・並行プロセス・
  ChatGPT実レスポンス受領は未実証。人間介入1回は合成tick内の数え方。
- 部品自体の限界（二重永続化失敗時のsupervisor契約等）は従来どおり。
