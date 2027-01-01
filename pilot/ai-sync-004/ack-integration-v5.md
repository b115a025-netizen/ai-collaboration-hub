# ai-sync-004 統合v5 ack（あんこ主導、2027-01-02）

ローカル実装のみ。GitHub書き込みなし、費用0円、既存ファイル変更なし
（v4ディレクトリのSHA256不変を確認）、新規ファイルのみ。
自己テスト合格は採用・正式承認ではない。独立レビュー待ち。
基準: 統合v4提出済みコミット 5b87ec2。次候補「成果物複数ファイル
対応と条件付き書き込みの設計」に対応。設計詳細は
`design-conditional-write-v5.md`。

## 1. 複数ファイル成果物マニフェスト（manifest_v5.py）
ファイルごとに (path, size, SHA256) を束縛し、path昇順正規化した
全体へドメイン分離付きフィンガープリントを計算（順序非依存）。
重複path・大文字小文字違い・prefix衝突・path traversal
（`../`、絶対パス、バックスラッシュ、コロン、制御文字、非ASCII、
`.git`セグメント等）・型不正（bool/float/文字列/intサブクラスの
size、bytearray内容）・件数/単体/合計サイズ上限超過はすべて
fail-closedで全体deny。部分許可なし。

## 2. 条件付き書き込み計画＋ドライランゲート（conditional_write_v5.py）
実GitHub書き込みは行わず、書き込み計画（plan: repo/ref/
create_new_filesのみ/expected head/マニフェスト/manifest・content・
plan各フィンガープリント/冪等キー）を生成する。permitted_pathsは
マニフェスト集合と完全一致を要求。ゲートは、plan改変なし・実バイト
一致・新しい観測でhead一致・既存pathなし（大文字小文字違い含む）・
人間承認トークンがplan/head/manifest/repo/refへ完全束縛され期限内
かつplan作成後に発行され承認者≠提出者で信頼verifierが厳密にTrue・
planが古くない、の全条件でのみ「実行可能（ドライラン）」と判定。
head不一致・manifest不一致・トークン欠落/期限切れ/対象不一致/
再利用はdeny。`writes_performed`は常に0。
冪等性: 実行可能な場合のみ未改変v4 Ledger（ハッシュチェーン＋
外部アンカー）へ「ドライラン受理・GitHub書き込みなし」を1件記録。
同一content・同一冪等キー・同一トークンIDは、キーだけ変えても
再起動後・並行実行でも二重記録しない。
v4記録からのアダプタ（length→size変換＋実バイト再検証）付き。

## ファイルとSHA256
| file | bytes | sha256 |
|---|---:|---|
| manifest_v5.py | 9049 | 6be8279b5576395a3ad376cf3d0bcf64cefc55f1e6f1e32629c5711d452faab8 |
| conditional_write_v5.py | 25329 | 17994b91846fdbb2f29f72211ff60adc4d0b1d8722cefb9ebcdb6f1a94757acd |
| design-conditional-write-v5.md | 5687 | ef9ba2a244211ad8eaeed37aa4902828b09770b08a2e485e8d33f72a2fc55c06 |
| test_manifest_v5.py | 5661 | c5856b3b76095f75df71af3a4b585e6ddfdce737cdf286b2db6ed16df23ebb32 |
| test_conditional_write_v5.py | 15739 | 1394a6bd1b4d4bb57ed7dedba0acc3df750d4f3cc6606113e5d9af050110deda |
| ledger_v4.py（未改変コピー） | 14014 | dbb782bec04b1353e50a8dd9db3c03f75bc34c351be1ee0ec8bb3a0313291327 |
| anchor_v4.py（未改変コピー） | 5438 | 95b8d9299612eda44ccbfcf9b391f96d4c7f5136c7d63dc9fd6146203e76093f |
| ack-integration-v5.md | 本ファイル | （自己参照のため対象外） |

部品2点は未改変コピーで、SHA256はv4 ack申告値と一致を確認した。
monitor/supervisor/validatorはv5単体では不要のため同梱していない。

## テスト（正確な実行結果）
`python3 -m unittest test_manifest_v5 test_conditional_write_v5`
— **33件全件合格**（マニフェスト12件＋plan/ゲート/記録/アダプタ
16件＋自己攻撃回帰5件。回帰内訳にランダム不正入力500件で
例外なし・全denyを含む）。

## 自己攻撃（実施し確認・修正）
初版実装後に攻撃スクリプトで探索し、再現した穴4件を修正して
回帰テストを追加した。
1. 大文字小文字だけ違う既存path（`pilot/x/new.py`既存に対し
   `pilot/X/New.py`）がcreate-new判定を素通り → 大文字小文字を
   区別しない既存判定に修正。
2. plan作成より23時間前に発行された承認トークン（期限内・束縛
   正しい）が素通り → 発行時刻がplan作成より前（許容skew60秒超）
   ならdenyに修正。
3. 台帳内に意味的に不正なv5記録（チェーン自体は正しい）があると
   重複・トークン再利用確認を素通りして新規記録できた →
   processed記録の厳密な形検証を追加し、不正なら
   ledger_semantic_corruptでdeny・追記なしに修正。
4. git refとして不正な `refs/heads/a.lock/b`・`refs/heads/x.` が
   planに通った → セグメント単位のref検証に修正。
あわせて、合計上限だけを締めた設定がbad_limitsになる不整合を
テストで発見し修正した。型すり抜け（bool/subclass/verifierの
真値返し）・重複path差し替え・順序操作・head差し替え・トークン
再利用/期限切れは初版時点でdenyを確認した。

## 直せていない限界（閉じたと主張しない）
- TOCTOU: ゲート確認から実書き込みまでのhead移動は閉じない。
  実実行器は書き込み直前の再観測＋ゲート再実行と、head条件付き
  APIが必須。使えない場合は残余競合の明示的受入か書き込み中止。
  最終的にはplan fingerprint単位の人間承認が必要。
- 承認トークン発行・verifier・時計・head/既存path観測の真正性は
  外部前提。台帳＋アンカー両削除、鍵なしチェーン再計算、flockの
  助言性などv4台帳の限界は残る。
- 実GitHub書き込み経路・並行プロセス全体・ChatGPT実レスポンスは
  未実証。v4パイプライン本体への組み込み（1ファイル束縛の置換）
  は未実施で、アダプタ接続まで。空ファイルは許可する。

## 提出候補
上記8ファイル（ack含む）すべて新規ファイル。提出はユーザー承認後。
