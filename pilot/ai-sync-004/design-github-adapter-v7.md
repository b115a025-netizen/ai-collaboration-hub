# 実GitHubアダプタ設計 v7（設計のみ、実書き込みなし）

自己テスト・調査結果は採用・正式承認ではない。

## 方式
GraphQL `createCommitOnBranch` を第一候補とする。
`expectedHeadOid=plan.expected_head`、`fileChanges.additions` に
マニフェスト全ファイル（path、base64 contents）、message本文に
plan fingerprintを含める。deletionsは使わない（create-only）。

## 手順
1. 事前読取: headがexpected_headと一致し、マニフェストの全pathが
   head treeに存在しないことを確認。1件でも存在すればdeny
   （additionsの上書き挙動が未確認なため）。
2. v6台帳にintent記録（既存の冪等・上限・トークン束縛を維持）。
3. mutation1回のみ。自動リトライなし。
4. 成功応答: 新headの親・tree全path・blob SHAを再読検証してから
   committed記録。検証失敗はUNKNOWN。
5. 競合エラー: head再読。headがexpectedから動いていれば終端拒否
   （新plan＋新承認）。エラー形式だけで分類しない。
6. 結果不明: v6 reconcile。親=expected_head、treeマニフェスト
   完全一致、message fingerprint一致の全てで帰属判定。1つでも
   欠ければunknown_escalated。

## 自己攻撃
1. additionsが既存ファイルを上書きし、create-onlyが破れる恐れ
   → 事前存在確認でdenyし、事後tree検証でも検出する。
2. 他者が同じfingerprintのコミットを作り帰属を偽装する恐れ
   → 親・tree完全一致まで要求するが、完全な帰属証明には
   ならない。限界として明記し、unknown寄りに倒す。
3. GraphQL原子性が公式未明記で、部分適用がありうる恐れ
   → 事後tree検証で部分適用を検出しUNKNOWNにする。実証試験
   （捨てブランチ競合）なしに本番採用しない。
4. 大容量・実行可能ビット・非ASCII pathで失敗する恐れ
   → plan段階でサイズ・path形式を制限し、対象外はdeny。

## 残る前提
実書き込み試験は別途承認。承認トークン発行・verifier・時計・
台帳アンカー分離は従来どおり外部前提。
