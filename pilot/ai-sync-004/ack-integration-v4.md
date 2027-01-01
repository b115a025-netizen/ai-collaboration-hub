# ai-sync-004 統合v4 ack（あんこ主導、2027-01-01）

ローカル実装のみ。GitHub書き込みなし、費用0円、既存ファイル変更なし、
新規ファイルのみ。自己テスト合格は採用・正式承認ではない。独立レビュー待ち。
基準: 統合v3提出済みコミット 41f43d3。

## 1. 外部アンカー運用（v3限界への対応）
`anchor_path`を必須化した。台帳への追記が確定するたび、アンカー
ファイルへ (seq, head) を原子的に記録する（temp + fsync + os.replace +
ディレクトリfsync、`anchor_v4.py`）。起動時・トランザクション開始時に
台帳とアンカーの**完全一致**を要求し、以下はすべてdenied(ledger)で
停止する。自動修復・無言の再アンカーはしない。人間の外部照合が必要。

- 台帳ファイル全体の削除
- 有効prefixへの切戻し
- 非空台帳に対するアンカー削除
- アンカー改変（mac不一致。`anchor_key`指定時はHMAC-SHA256、
  未指定時はSHA-256チェックサムで素朴な改変のみ検出）
- 台帳がアンカーより先行（2ファイル書き込み間のクラッシュ、
  またはアンカーを経由しない偽造追記）
- アンカー更新失敗（fail-closed。そのインスタンスはラッチし、
  再起動後も完全一致不一致でdenyし続ける）

信頼前提（閉じたと主張しない）: アンカーは、台帳の攻撃者・事故が
同時に書き換えられない場所（別ディレクトリ・別権限・別媒体等）に
保管して初めて意味を持つ。台帳とアンカーを**両方**削除・切戻し
すれば検出できない（テストで明示）。鍵なしでは知識のある攻撃者が
チェックサムを再計算できる。鍵の保管は外部前提。
`status()`に `anchor_state` を追加した。

## 2. 実データ読み取りドライラン
実データを使った。2027-01-01、GitHub読み取り専用
`get_file_contents`（`pilot/ai-sync-004`、ref `refs/heads/sandbox-v07`）で
コミット `41f43d3cca55424e36ac12bf99b4507d065e98ac` 時点の一覧
（path/size/blob sha）を取得し、`dryrun-input-41f43d3.json` に保存した。
ファイル本文は取得しておらず、tree shaも未取得である。
`dryrun_v4.py` はこの一覧に対し検知→検証の読み取り専用ドライランを
行い、書き込み・記録確定はしない（ネットワークも使わない）。

結果（数値）: ok=true、files=47、unique_paths=47、
total_bytes=396,015、内訳 ack=10 / doc=3 / request=5 / source=17 /
test=12、errors=0、writes_performed=0、records_committed=0、
contents_verified=false、tree_sha_obtained=false、
listing_fingerprint_sha256=
`042cb7bc73eda3a94b1be7fbfd7547e56494ee13ca4c2a25455968015b35b755`。
本文未取得のため内容検証やmonitorスナップショット検証は主張しない。

## ファイルとSHA256
| file | bytes | sha256 |
|---|---:|---|
| anchor_v4.py | 5438 | 95b8d9299612eda44ccbfcf9b391f96d4c7f5136c7d63dc9fd6146203e76093f |
| ledger_v4.py | 14014 | dbb782bec04b1353e50a8dd9db3c03f75bc34c351be1ee0ec8bb3a0313291327 |
| integration_v4.py | 29332 | cb3acb0666d37cda7fd52fe2d6e514f78145670681f285aaa0937bd37fee419a |
| scenario_v4.py | 10186 | 9b8f54f891ce650bad7c59a3a615dcc1bf1f475647fa02432aafca84586a5807 |
| dryrun_v4.py | 3887 | 10cdc2fe429c97d3484a6f5936de32cfe01375ed7c97490828bf468c89d67e6f |
| dryrun-input-41f43d3.json | 6604 | c5fba254c9232c1a255844af4db3f7270cc8313b6f09e2e2e8c840be2e907a4b |
| test_integration_v4.py | 32417 | 4b0143e5ee6dc1f1feeccee45e9845a50aa7af05773b366811a46c58dae138b2 |
| test_scenario_v4.py | 1669 | 45626ef17c2bcb42250df9bc01d33c28492dd1b04160fffed457d6995c9db56a |
| test_dryrun_v4.py | 1895 | 82bdd323e9d7c3b1e08c432e82390201d363d0f6e20170c706b273be910fdd8f |
| monitor_reliability_rev4.py（コピー） | 26531 | a855b9d434272eb32eea82c077a2d624816f2f09739b4015eff137aa7c5f1578 |
| supervisor_p1_rev2.py（コピー） | 17676 | ca2ad4f0576597c4b29c93eb75decd78c21f09cde048790657ac57526698339a |
| validator_v5_rev2.py（コピー） | 20144 | 3b9c113c9788821602a0d77f58ab38e6cf3e7e4f8791c6541ca8551d2e0e303c |
| ack-integration-v4.md | 本ファイル | （自己参照のため対象外） |

部品3点は未改変コピーで、SHA256はv3 ack申告値と一致を確認した。

## テスト（正確な実行結果）
`python3 -m unittest test_integration_v4 test_scenario_v4 test_dryrun_v4`
— **59件全件合格**（v3相当44件維持＋アンカー回帰9件＋
自己攻撃回帰3件＋ドライラン3件）。シナリオ測定はv3と同一
（ticks=6、recorded=2、人間介入tick内1回）。

## 自己攻撃（実施し確認・修正）
1. アンカーを経由せず台帳へ正しくチェーンした偽造エントリを
   追記する攻撃を再現。完全一致要求により検出してdenyすることを
   確認し回帰テストを追加した。
2. 空・不正JSON・型不正（seq=true）のアンカー、アンカー
   ディレクトリ欠落を再現。いずれも例外でなくdenied(ledger)に
   なることを確認し回帰テストを追加した。
3. 台帳とアンカー両方の削除は検出できないことを再現し、
   別保管前提の限界としてテストと本ackに明示した（直せていない）。

## 直せていない限界（閉じたと主張しない）
- 台帳＋アンカー両方の削除・切戻しは、アンカーの別保管なしでは
  検出不可。アンカー自体の信頼は外部前提。
- 鍵なしアンカー/台帳チェーンは知識のある攻撃者が再計算可能。
  HMAC鍵の保管・配布は外部前提。
- 2ファイル書き込み間のクラッシュでは台帳先行となり、以後の
  起動は人間の外部照合までdenyし続ける（fail-closedの代償）。
- flockは助言的・同一ローカルFS前提。台帳全書き換えO(n^2)。
- ドライランは一覧のみで本文・tree sha未取得。実GitHubへの
  書き込み経路、並行プロセス全体、ChatGPT実レスポンスは未実証。
- TOCTOU、成果物1ファイル限定、verifier/replay store/認証文脈/
  時計の外部信頼前提は従来どおり。
