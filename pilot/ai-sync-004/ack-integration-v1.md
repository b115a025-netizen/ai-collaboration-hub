# ai-sync-004 統合試作v1 ack（あんこ主導、2027-01-01）

ローカル実装のみ。GitHub書き込みなし、費用0円、既存ファイル変更なし。
自己テスト合格は採用・正式承認ではない。独立レビュー待ち。

## 構成
薄い統合層 `integration_v1.py` が未改変の部品をつなぐ:
検知（monitor rev4）→ イベント鎖検証（validator v5 rev2、root/claimed/submitted）
→ supervisor許可（発行＋原子消費）→ 提出記録（レビュー待ち）。
異常時はどの段階でもdenyで停止し、記録は作らない。実際のGitHub書き込みは
行わず、レビューや人間承認を捏造しない。記録は
`submitted_awaiting_review` / 人間最終承認は独立レビュー後。

束縛（fail-closed）: 成果物は1ファイルのみでscope.pathと一致、
permitted_pathsは{scope.path}のみ、expected_commit=head=base_commit、
observation ref=scope.ref、成果物パスがheadに既存ならdeny、
認証済みactorは信頼できる呼び出し側文脈から受け取りイベント自己申告で代用しない。

## ファイルとSHA256
| file | bytes | sha256 |
|---|---:|---|
| integration_v1.py | 11376 | 6e3e79e71275f922dd84fe64df88484f1fbf84e11dc8ed0c01fac1ea844d80ac |
| test_integration_v1.py | 9467 | 4980aef310bb13d52dbca3198ed1fa200b98f66fa9d65a1c8b7a69d0724c9438 |
| monitor_reliability_rev4.py（コピー同梱） | 26531 | a855b9d434272eb32eea82c077a2d624816f2f09739b4015eff137aa7c5f1578 |
| supervisor_p1_rev2.py（コピー同梱） | 17676 | ca2ad4f0576597c4b29c93eb75decd78c21f09cde048790657ac57526698339a |
| validator_v5_rev2.py（コピー同梱） | 20144 | 3b9c113c9788821602a0d77f58ab38e6cf3e7e4f8791c6541ca8551d2e0e303c |

## テスト
`python3 -m unittest test_integration_v1` — 13件全件合格。
正常系、取得失敗（429でdeny＋supervisorラッチ）、検証失敗（改変バイト、
許可は消費されない）、attestationなしで許可なし、重複提出（逐次・並行8件で
記録1件のみ）、unchangedはno_work、認証actor不一致、scope束縛、
記録sink失敗（許可は消費済み・再試行不可）、不正型、ref不一致、既存パス。
不正入力fuzz 500件で例外なし・記録なし。

## 人間介入回数
合成正常系の実行中は0回。残る人間ゲートは独立レビュー後の最終承認1回と、
実提出時の提出承認。attestationのverifier/replay storeは信頼できる外部注入が前提。

## 自己攻撃（1回実施、修正済み）
再現した穴3件を修正し回帰テスト追加:
1. event_idがlistだと重複判定でTypeErrorで落ちる → 文字列の場合のみ判定。
2. observation refがscope.refと違っても記録される → 束縛追加。
3. 成果物パスがheadに既存でもcreate_new_fileとして記録される → deny追加。

## 残る限界（閉じたと主張しない）
- TOCTOU: 許可消費から実書き込みまでの間にheadが動く可能性。実配備では
  書き込み時のhead再確認か条件付き書き込み（create-only）が必要。
- 検証失敗時は検知スナップショットが消費され、同一headでは再試行が
  unchangedで止まる。回復は次の変更検知か新しいheadでの再実行。
- 取得失敗はsupervisorをラッチするため、回復には再attestationが必要
  （一時的失敗でも同様。可用性よりfail-closedを優先したv1判断）。
- 成果物1ファイル限定。複数ファイル提出はscope/attestationの拡張が必要。
- verifier・replay store・認証済みactor文脈・記録sinkの信頼性は外部前提。
- 部品自体の限界（monitor二重永続化失敗時のsupervisor契約等）は従来どおり。
