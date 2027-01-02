# 実GitHubアダプタ原子性調査 v7（2027-01-02）

読み取り調査のみ。実書き込みなし、費用0円。自己テスト・調査結果は
採用・正式承認ではない。独立レビュー待ち。
基準: 統合v6 executor（head条件付きCAS書き込みAPIを前提）。

## 結論
v6契約（expected_headと一致する場合のみ複数ファイルを原子的に
書き込み、headが動いていれば書き込み0件で拒否）に最も近いのは
GraphQL `createCommitOnBranch` の `expectedHeadOid` である。
REST Git Data API の ref更新 `force=false` は fast-forward 検査で
あり、厳密な expected_head 一致検査ではない。Contents API は
1ファイル1コミットで複数ファイル原子性を満たさない。

## 事実（公式ドキュメント）
1. GraphQL `CreateCommitOnBranchInput.expectedHeadOid` は必須
   （`GitObjectID!`）で「コミット前のブランチheadに期待される
   git commit oid」と定義される。`fileChanges` で複数ファイルの
   追加・削除を1コミットに含められる。
   出典: https://docs.github.com/en/graphql/reference/input-objects?dummy=20260526
2. REST ref更新 PATCH /repos/{owner}/{repo}/git/refs/{ref} は
   `sha` 必須、`force` 省略/false で fast-forward 更新を保証し
   「作業を上書きしない」。エラーは 200/409/422。
   出典: https://docs.github.com/en/rest/git/refs
3. Git Data API の手順は blob→tree→commit（親=現在コミット）→
   ref更新。tree/commitオブジェクト作成自体はブランチを動かさない。
   出典: https://docs.github.com/api/article?pathname=/en/enterprise-server@3.16/rest/guides/using-the-rest-api-to-interact-with-your-git-database
4. Contents API PUT は1ファイルの作成/置換。既存ファイル更新には
   現在のblob `sha` が必要（公式ドキュメントのパラメータ定義）。
   出典: https://docs.github.com/api/article?pathname=/zh/enterprise-server@3.15/rest/repos/contents

## 推論（公式明記なし、要実証）
- GraphQL: expectedHeadOid不一致でmutation全体が失敗し、部分
  書き込みはないと推論できる（単一mutation・単一コミットのため）。
  ただし公式ドキュメントは原子性を明言していない。実証には
  捨てブランチでの競合試験が別途必要。
- REST force=false: 新コミットの親をexpected_headに固定すれば、
  headが先へ進んだ場合は非fast-forwardで拒否される。しかし
  headがexpected_headの祖先へ巻き戻っていた場合はfast-forward
  として成功しうる。つまり厳密CASではない。
- 競合時エラー: RESTは422「Update is not a fast forward」という
  第三者報告があるが公式は409/422の区別を明記していない。
  エラー種別だけで競合と断定せず、head再読で分類すべき。
- 結果不明時（タイムアウト等）: 盲目リトライせず、head再読で
  親=expected_head・treeのマニフェスト一致・コミットメッセージ内
  plan fingerprint一致を確認して照合する（v6 reconcileと同じ）。
  GraphQLでもRESTでも、書けたコミットはheadから辿れる。
- clientMutationIdは相関用IDであり冪等キーではないと推論する
  （公式は「mutationを実行するクライアントの一意ID」とのみ定義）。

## 比較
| 方式 | head条件 | 複数ファイル原子性 | 判定 |
|---|---|---|---|
| GraphQL createCommitOnBranch | expectedHeadOid必須・厳密一致（推論含む） | 1コミット | 第一候補 |
| REST Git Data + force=false | fast-forwardのみ（巻き戻し穴） | ref移動で原子 | 代替、厳密CASでない |
| Contents API | ファイルblob shaのみ | なし（1件ずつ） | 不採用 |

## 未確認
- GraphQL fileChanges のサイズ上限、実行可能ビット、空コミット、
  既存パスへのadditionsの上書き挙動は公式確認できていない。
- ブランチ保護・署名要件との相互作用。
- 実競合時の正確なエラー形式。いずれも実書き込み試験の承認後に
  捨てブランチで確認する項目であり、本調査では断定しない。
