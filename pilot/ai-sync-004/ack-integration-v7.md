# ai-sync-004 統合v7 ack（あんこ主導、2027-01-02午後）

実GitHubアダプタ原子性調査。読み取り・設計のみ、GitHub書き込み
なし、費用0円、既存ファイル変更なし、新規ファイルのみ。
自己テスト・調査結果は採用・正式承認ではない。独立レビュー待ち。

## 結論
GraphQL `createCommitOnBranch` の必須 `expectedHeadOid` がv6の
head条件付きCAS契約に最も近い。REST ref更新 `force=false` は
fast-forward検査で厳密CASではなく、head巻き戻し時に成功しうる
穴がある。Contents APIは1ファイル1コミットで不採用。
公式ドキュメントはGraphQL原子性を明言していないため、実証には
捨てブランチでの競合試験が別途承認のうえ必要。

## ファイル
| file | bytes | sha256 |
|---|---:|---|
| research-github-atomicity-v7.md | 4295 | eed5f405a5eac5bc2db4b164d8a6012421920fa0c3acdfcaf4725d2144cef84d |
| design-github-adapter-v7.md | 2243 | 3e8ee97b514f43a5dba8dc616ac858284803c880930591f9b32d32c95581f932 |
| adapter_sim_v7.py | 778 | 4aa3428c6ca00a2e35bde5fe7206737c12e7f2aba3ad3b9eb34ac10c54c1fa1d |
| test_adapter_sim_v7.py | 1103 | ffa9940262fa8db03fe0bef3c9a7aa1208bcda4c1bb381d12e3257d91c32d37a |
| ack-integration-v7.md | 本ファイル | 自己参照のため対象外 |

シミュレーション分類テスト1件（8ケース）合格。実書き込みコードは
実行していない。

## 自己攻撃
additionsの既存上書き、fingerprint帰属偽装、GraphQL原子性未明記、
容量・path制限の4点を設計に反映し、限界を明記した。

## 提出候補
上記5ファイルすべて新規。提出はユーザー承認後。
次候補: 捨てブランチ実証試験の計画（実施は別途承認）か
ChatGPTレビュー取り込み。
