# 捨てブランチ競合試験 報告（2027-01-02）

ユーザー承認のもと、ai-collaboration-hub に捨てブランチ cas-test-20270102 を sandbox-v07（63181fc）から作成し、試験した。main・sandbox-v07本体には触れていない。費用0円。

## 確認できたこと
- create_branch で捨てブランチを作成できた（head 63181fc）。
- push_files で2ファイル（cas-test/a.txt、cas-test/b.txt）を1コミット（c125a85）で追加できた。複数ファイルの単一コミット性は実証された。

## 確認できなかったこと（重要）
- 利用可能なGitHub公式連携（MCP）ツール一覧に、GraphQL createCommitOnBranch を expectedHeadOid 指定で呼ぶ手段がない。push_files の入力にも expected head に相当する項目がない。
- したがって、headが動いた状態での条件付き拒否（CAS）は、現在の連携経路では実証も実行もできない。v6 executor の契約を実GitHubで満たすには、expectedHeadOid を指定できる経路（GraphQL直接呼び出し等）が別途必要であり、現在の承認・連携範囲では未確認。

## 結論
複数ファイル単一コミットは実証済み。CAS（条件付き拒否）は未実証・現経路では実行不可。自己テスト・本試験は採用・正式承認ではない。捨てブランチ cas-test-20270102 は残置（削除は別途承認）。
