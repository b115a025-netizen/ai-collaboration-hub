# ai-sync-004 統合v10 ack（あんこ主導、2027-01-02夜）

読み取り調査のみ。GitHub書き込みなし、費用0円、既存ファイル
変更なし、新規ファイルのみ。自己テスト・調査結果は採用・
正式承認ではない。ChatGPT独立レビュー待ち。
基準: v9（b9e5f2d提出済み）。

## 結論
- list_commits（読み取り専用）では message・author・committer
  は取れるが、**parentsと変更ファイル一覧は取れない**（実測）。
- get_commit は読み取り専用セット外で、本調査では実行せず
  parents取得可否は**未確認**。
- get_file_contents（commit SHA固定）で直下エントリの
  path/size/blob SHA-1 とファイル本文は取れる（実測）。
  再帰走査・上限・バイナリは未確認。
- したがって現経路だけではv9事後検証のparent照合ができず、
  劣化運転は安全側に倒れて常にlatchする（運用不可）。
  接続設計に案A（get_commit承認付き実証）／案B（複合照合への
  再設計）を提示し、人間判断待ちとした。

## ファイル
- research-adapter-read-v10.md（調査報告、自己攻撃含む）
- design-postverify-adapter-v10.md（接続設計）
- ack-integration-v10.md（本ファイル）

提出候補は上記3ファイル（すべて新規）。提出はユーザー承認後、
メイン会話側で行う。次候補: 案A/Bの人間判断、または
ChatGPTレビュー取り込み。
