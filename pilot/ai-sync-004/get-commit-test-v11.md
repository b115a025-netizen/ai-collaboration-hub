# get_commit 実証報告（2027-01-02、案A）

ユーザー承認のもと、承認付き経路（call-tool）で get_commit を1回実行した。対象は sandbox-v07 最新 83a4260、detail=stats。書き込みなし、費用0円。

## 結果
- 取得できた: sha、message、author/committer（login含む）、stats、files（filename/status/additions/changes の3件）。
- 取得できなかった: parents フィールドは応答に含まれていなかった。

## 結論
案Aでも parent 照合はできない。変更ファイル一覧は取得できるため、v9事後検証は案B（head系列＋変更ファイル一覧＋tree差分＋fingerprintの複合照合）へ再設計する必要がある。parent不在を推定で補わない。
自己テスト・本実証は採用・正式承認ではない。
