# ai-sync-004 統合v9 ack（あんこ主導、2027-01-02夜）

ローカル実装のみ。GitHub書き込みなし、費用0円、既存ファイル
変更なし、新規ファイルのみ。自己テスト合格は採用・正式承認
ではない。ChatGPT独立レビュー待ち。
基準: v5（1c7d5de）/ v6（6930768）/ v7（63181fc）/ v8競合試験
（65849e2）。v8で現MCP経路ではexpectedHeadOid指定不可・CAS
未実証と判明したため、主題は「CAS経路が使えない現状での劣化
運転（degraded mode）」。設計詳細は `design-degraded-mode-v9.md`。

## 内容（degraded_executor_v9.py）
注入式の無条件書き込み輸送層に対する劣化運転executor。同梱
輸送層はpush_files相当を模したインメモリ・シミュレーション
（`SimulatedDegradedRepo`）のみで、実GitHub書き込みはない。

- plan再構築・実行台帳（v4 Ledger＋アンカー、v5/v6とは別
  ファイル）での冪等性、トークン流用deny、open intentの盲目
  リトライ禁止はv6と同規律。台帳再生は全contentの列
  （intent→outcome、試行番号、トークン一致、plan一意性）と
  latch開閉を厳密検証し、意味的破損ではdenyして追記しない。
- (1) 書き込み直前の再観測: v5ゲート＋intent記録後に2回目の
  新スナップショットを取り、head == expected_head完全一致・
  全ファイル状態がゲート時と完全一致・対象path不在・鮮度内を
  全て要求。不一致なら書き込み0件で終端outcomeを記録
  （新plan＋新承認が必要、latchはしない）。
- (2) 無条件書き込み後の事後検証: 返却head・parent ==
  expected_head・plan fingerprint帰属・マニフェスト完全一致
  （path/size/SHA256）・全ファイル状態が想定後状態と完全一致
  （余分/欠落/無関係ファイル削除・改変を含む）を新
  スナップショットで確認して初めて committed_degraded。
- (3) 事後検証不一致・輸送例外・不正返却headはfail-closedで
  latch。自動リトライ・自動巻き戻しはせず、latch中は台帳全体の
  degraded実行をdenyして人間判断待ちとする。解除は対象
  latch_id/content束縛・期限内・提出者本人不可・id再利用不可・
  verifier厳密True・余分キー不可の人間attestationのみで、
  latchしたplanは解除後も終端のまま。
- (4) 残存TOCTOU窓（再観測完了→書き込み完了）を定義し、実測
  値residual_window_msをoutcomeに記録。`assess_cas_readiness`
  がCAS切替条件（expectedHeadOid経路・原子拒否の競合試験実証・
  複数ファイル単一コミット・帰属・証拠コミット・人間レビュー）
  を厳密な型で判定し、全て揃うまで stay_degraded_or_stop。
  輸送層がCAS対応を名乗る場合v9は実行を拒否する。
- reconcile()はopen intentを新スナップショットのみで分類し、
  分類不能はunknown_escalatedとしてlatchする。輸送層へ書かない。

再利用: manifest_v5 / conditional_write_v5 / ledger_v4 /
anchor_v4 を未改変コピーしてimport（SHA256は提出済み版と一致、
下表）。executor_v6は台帳kind・記録形・CAS契約が非互換で
内部ヘルパーがprivateのためimportせず、スナップショット/
マニフェスト検証の小部品のみ同規律で再実装した。

## ファイルとSHA256
| file | bytes | sha256 |
|---|---:|---|
| degraded_executor_v9.py | 53976 | b8da780004b0c942bac6e829bebb7b5fe26dc63b111bab41d4f1ff03061fcf36 |
| test_degraded_executor_v9.py | 25732 | cc14f5667d6ba5bc2fab970330bc370e31aff5a379264a8d02e963a2c7145f97 |
| design-degraded-mode-v9.md | 6024 | 5333d413cfbcb715554854c82c9a3ad4c62bf3f542fc264255cc6e9b1c6fc281 |
| ack-integration-v9.md | 本ファイル | （自己参照のため対象外） |
| manifest_v5.py（未改変コピー） | 9049 | 6be8279b5576395a3ad376cf3d0bcf64cefc55f1e6f1e32629c5711d452faab8 |
| conditional_write_v5.py（未改変コピー） | 25329 | 17994b91846fdbb2f29f72211ff60adc4d0b1d8722cefb9ebcdb6f1a94757acd |
| ledger_v4.py（未改変コピー） | 14014 | dbb782bec04b1353e50a8dd9db3c03f75bc34c351be1ee0ec8bb3a0313291327 |
| anchor_v4.py（未改変コピー） | 5438 | 95b8d9299612eda44ccbfcf9b391f96d4c7f5136c7d63dc9fd6146203e76093f |

依存4点は提出済みのため提出候補に含めない。

## テスト（正確な実行結果）
`python3 -m unittest test_degraded_executor_v9` —
**42件全件合格**（通常・latch解除攻撃・reconcile・CAS切替判定・
自己攻撃回帰3件を含む。うちfuzz 1件が不正入力2,000件で
例外漏れなし・書き込みは最大1件（正当な組み合わせのみ）を
確認）。

## 自己攻撃（実施し確認・修正）
初版42件相当のテスト合格後に攻撃スクリプトで7系統を試し、
再現した穴3件を修正して回帰テストを追加した。
1. attestationに余分キー（`admin: true`）を足すとlatch解除が
   素通り → attestationのキー集合を厳密一致に修正。
2. 台帳へチェーン自体は正しい偽latch_clear（content不一致）を
   直接追記すると、対象外contentの列検証がなく再生で素通り
   する余地 → 台帳再生を全contentの列・plan一意性・latch開閉
   まで厳密化し、偽記録はjournal corruptでdenyに修正。
3. 別インスタンスがlatchを解除しても、latchした側の
   in-memory latchが残り正当な実行まで止め続けた →
   台帳でopen latch/open intentが無いことが証明できた場合のみ
   local latchを解除するよう修正（fail-closedは維持）。
あわせて、窓内で競合相手が同一内容の対象ファイルを先行作成
してもparent不一致でlatchすること、再観測headの大文字化は
書き込み0件でdenyすること、supports_casプロパティが例外を
投げても書き込み0件でdenyすること、latch解除の真値偽装
（1/"yes"）・期限切れ・未来発行・長期TTL・提出者本人・
attestation再利用・対象latch/content不一致が全てdenyされる
ことを確認した。

## 直せていない限界（閉じたと主張しない）
- 残存TOCTOU窓は閉じていない。再観測から書き込み完了までの
  競合は防げず、事後検出してlatchするだけである。競合コミット
  と自分のコミットは両方残り、解決は人間判断（巻き戻し含め
  自動では行わない）。
- 輸送層が全スナップショットで一貫して嘘をつく場合は検出
  できない（スナップショット真正性は外部前提）。headが動いて
  同一oid・同一treeに戻る場合も区別できない。
- 実アダプタ未実装。push_files相当経路でparent/帰属トレーラを
  取得できるかは未検証で、帰属が取れない輸送層では事後検証が
  常にlatchする（安全側だが運用不可）。実書き込みは別途承認。
- 承認トークン/attestation発行・verifier・時計、台帳＋アンカー
  同時削除、鍵なしチェーン再計算は従来どおり外部前提／限界。
  outcome記録失敗時のin-memory latchは再起動で失われる
  （open intentが当該contentは止めるが、他contentは止まらない）。
- スナップショット全pathがv5 path検証（ASCII等）を通る前提。

## 提出候補
上記4ファイル（ack含む）すべて新規ファイル。提出はユーザー
承認後、メイン会話側で行う。次候補: 実アダプタのparent/帰属
取得可否の読み取り調査か、ChatGPTレビュー取り込み。
