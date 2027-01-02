# トレーラ保持試験 報告（2027-01-02）

ユーザー承認のもと、捨てブランチ cas-test-20270102 に複数行messageのコミットを1件作成し、読み取り専用経路（list_commits）で読み戻した。main・sandbox-v07本体には触れていない。費用0円。

- 作成コミット: 25af89a（cas-test/trailer.txt を追加）
- 書き込んだmessage: 1行目「cas trailer test」、空行、トレーラ「ai-sync-fingerprint: 0123...cdef」（64桁16進）
- 読み戻し結果: messageは改行を含め完全一致で保持されていた。

結論: v12複合照合のLeg C（fingerprintトレーラ厳密一致）は実経路で満たせる。ただしfingerprintは複写可能で認証ではない限界は変わらない。
自己テスト・本試験は採用・正式承認ではない。捨てブランチは残置（削除は別途承認）。
