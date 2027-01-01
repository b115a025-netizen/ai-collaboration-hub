# ai-sync-004 統合v3 ack（あんこ主導、2027-01-01）

ローカル実装のみ。GitHub書き込みなし、費用0円、既存ファイル変更なし、
新規ファイルのみ。自己テスト合格は採用・正式承認ではない。独立レビュー待ち。

## v2限界「プロセス内メモリのみ」への対応
pending retry・試行回数（上限絶対）・処理済み集合・seen id/key・記録を、
追記方式の永続台帳（`ledger_v3.py`）に保存する。再起動（新インスタンス、
同じ台帳パス）後も、重複記録・同一head pending回復・試行上限リセットなし
をテストで確認した。Supervisorは再起動ごとに新しいセッションのため
再attestationが必要（部品の設計どおり）。

台帳の設計:
- 1エントリ=1行JSON、ハッシュチェーン
  （hash = H(prev || canonical(seq,type,data))）。
  信頼できる`ledger_key`指定時はHMAC-SHA256、未指定時はSHA-256。
- 書き込みは原子的に行う（同一ディレクトリtemp + fsync + os.replace +
  ディレクトリfsync）。途中で落ちても旧・新どちらかの完全なファイルが残る。
- トランザクション全体でflock（`<path>.lock`）を保持し、開始時に
  ディスクから再読込する。同一ローカルファイルシステム上の並行
  プロセス/インスタンスは直列化され、互いの確定エントリが見える。
  ロックファイルが差し替えられた場合のinode不一致も検出して再試行する。
- 破損・改変（JSON不正、チェーン断絶、seq不正、未知type、末尾切断、
  アンカー不一致）は検出してdenied(ledger)。台帳を修復・上書きしない。
- 書き込み失敗はfail-closedでdenied(ledger)。記録したことにせず、
  sinkも呼ばない。そのインスタンスはbrokenとしてラッチし、ストレージが
  回復しても同一プロセス内では再開しない（上限リセット悪用防止）。
- 記録はsink通知より先に台帳へ確定する。sink失敗時はdenied(record)だが
  記録自体は台帳に残り、再試行はduplicateで二重記録にならない。
  （v2との意味変更: 台帳が記録の正本、sinkは通知。）
- `status()`とResultで台帳の健全性・エントリ数・headを確認できる。

部品本体（monitor rev4、supervisor rev2、validator v5 rev2）は未改変で
コピー同梱し、SHA256はv2 ackの申告値と一致を確認した。

## ファイルとSHA256
| file | bytes | sha256 |
|---|---:|---|
| integration_v3.py | 28331 | 033c77f15fd4659f6ba9e0322cf2b8d879ef88da084aa71810f00e57c1b89171 |
| ledger_v3.py | 11185 | 6f7ea28ded1f9b456ab28be321077d05448952a27cb844ce7278772bbdcf6ca2 |
| scenario_v3.py | 10107 | 9d343f0ef31a7817add533ec328208fffcfd277e495cf788b906933321fc337f |
| test_integration_v3.py | 25873 | 1c36e2fa2cb13542d512ad2644dfc5da9aaada7fef8d8e01e21364fb53177947 |
| test_scenario_v3.py | 1669 | 2cc66f42dd1def09a1421417a4f238f63f27246b43bf35c2e70b30f20b3604db |
| monitor_reliability_rev4.py（コピー） | 26531 | a855b9d434272eb32eea82c077a2d624816f2f09739b4015eff137aa7c5f1578 |
| supervisor_p1_rev2.py（コピー） | 17676 | ca2ad4f0576597c4b29c93eb75decd78c21f09cde048790657ac57526698339a |
| validator_v5_rev2.py（コピー） | 20144 | 3b9c113c9788821602a0d77f58ab38e6cf3e7e4f8791c6541ca8551d2e0e303c |
| ack-integration-v3.md | 本ファイル | （自己参照のため対象外） |

## テスト（正確な実行結果）
`python3 -m unittest test_integration_v3 test_scenario_v3`
— 44件全件合格（v2相当30件＋v3台帳回帰14件）。
v3回帰: 再起動後duplicate・pending同一head回復・試行上限絶対、
台帳改変/末尾切断でdenyし上書きしない、削除とprefix切断は
アンカー（expected_head / expected_min_seq）で検出、HMAC指定時は
チェーン再計算した偽造もdeny、書き込み失敗fail-closed
（pending登録失敗・記録失敗とも）、並行インスタンス8件で記録1件、
実プロセス4件×5追記でseq連続・チェーン正常、sink失敗後も
再起動で記録保持、台帳ディレクトリ欠落で例外でなくdeny。
シナリオ測定はv2と同一（ticks=6、recorded=2、人間介入tick内1回）。

## 自己攻撃（実施し修正済み）
1. 台帳ディレクトリが無い場合に生のFileNotFoundErrorが漏れる穴を再現。
   ロック取得・原子書き込みのOSErrorをLedgerCorrupt/LedgerWriteFailureに
   包み、denied(ledger)になるよう修正し回帰テストを追加した。
2. 台帳を過去の有効prefixへ切り戻すと、ファイル単体では検出できず
   2件目の記録が再実行できることを再現した。外部アンカー
   （expected_min_seq / expected_head）を信頼できる場所に保持する
   前提で検出できるようにし、回帰テストを追加した。アンカーなしでは
   直せていない（下記限界）。
3. ロックファイル差し替え時のinode不一致、書き込み失敗後の
   インスタンス内ラッチ、改変台帳を上書きしないことを確認した。

## 直せていない限界（閉じたと主張しない）
- 台帳ファイル全体の削除・有効prefixへの切戻しは、外部アンカー
  （head/min_seqを信頼できる別場所に保持し更新する運用）なしでは
  検出できない。アンカー更新自体の運用は未実装。
- ハッシュチェーンは、鍵なしでは書き込み権限のある攻撃者が
  再計算できてしまう。HMAC鍵の保管・配布は外部前提。
- flockは助言的ロックで、同一ローカルファイルシステム前提。
  ロックを無視する書き手や一部のネットワークFSでは防げない。
  monitor/supervisor自体の状態はプロセスごとであり、並行プロセスで
  パイプライン全体を回す実証はしていない（台帳単体の並行追記のみ実証）。
- 書き込み失敗＋再起動の組み合わせでは、その回の試行回数増加が
  台帳に残らない。失敗自体を外部supervisorがdeny latchとして扱う
  契約が前提（従来の二重永続化失敗の契約と同種）。
- 台帳は毎回全書き換えのため、エントリ数に対してO(n^2)。
  大規模化にはチェックポイント/圧縮が別途必要。
- TOCTOU、成果物1ファイル限定、verifier/replay store/認証文脈/時計の
  外部信頼前提、合成データのみで実GitHub未実証、は従来どおり。
