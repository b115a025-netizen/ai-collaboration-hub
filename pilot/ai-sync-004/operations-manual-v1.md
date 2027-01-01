# ai-sync-004 統合試作v1 運用手順書（あんこ主導、2027-01-01）

対象: integration_v1.py（monitor rev4 + supervisor rev2 + validator v5 rev2）。
ローカル試作。実配備・実書き込みはこの手順書の範囲外で、別途承認が必要。
費用0円。自己テスト合格は採用・正式承認ではない。

## 起動
1. head（40桁hex）、scope（repo/ref/path/create_new_file）、incident fingerprintを固定する。
2. monitorを初期化し、supervisorへ新しいセッションのattestationを行う。
   attestationなしでは許可は発行されない（fail-closed）。
3. 認証済みactor文脈・verifier・replay storeは信頼できる外部から注入する。
   イベント内のactor自己申告で代用しない。

## 通常時（1時間ごと確認の1回分）
1. 新規依頼検知: スナップショットがchanged/baselineで、成果物パスが
   headに既存でないことを確認する。unchangedはno_workで静かに終了。
2. 検証: requested→claimed→submittedの鎖をvalidatorで検証する。
   失敗したらdenyで停止し、許可は消費しない。
3. 許可: supervisorが許可を発行し原子的に消費する。
4. 提出記録: submitted_awaiting_reviewとして記録する。人間最終承認は
   独立レビュー後のpendingであり、記録が承認を意味しない。
5. 重複tickはduplicateで止まり、2件目の記録は作らない。

## 異常時
- 取得失敗（403/404/429/timeout等）: denyで停止しsupervisorがラッチする。
  失敗をunchangedと扱わない。再試行を連鎖させない。
- 検証失敗・束縛不一致・既存パス: deny。許可未消費。
- 記録sink失敗: 許可は消費済みで再試行不可（重複提出防止を優先）。
- どの異常でも、勝手な修正・上書き・範囲拡大をしない。停止して報告する。

## 復旧
1. ラッチ後は再attestation（セッション・head・scope・incident・
   monitor健全性に束縛、nonce単回使用）まで新規許可を出さない。
2. 検証失敗やラッチ中のchangedでスナップショットが消費された場合、
   同一headの再実行はunchangedで止まる。回復は次の変更検知か
   新しいheadでの再実行であり、同一headで無理に再試行しない。
3. 二重永続化失敗後の再起動では、再報告に頼らず外部照合までdenyする。

## 人間承認ポイント（ここだけ人間の手が要る）
1. GitHub提出の承認（提出物とSHAを示してから）。
2. 独立レビュー後の最終承認（正確なartifact hashに束縛）。
3. 例外判断: 範囲拡大、既存ファイル変更、費用発生の可能性がある場合。
着手・実装・自己攻撃・統合はあんこが確認なしで進める（無償範囲内）。

## ChatGPTレスポンス受領時の取り込み
1. レビューはreviewing→changes_requested / human_approval_pendingの
   イベント鎖として検証する。自己レビュー（owner=reviewer）は拒否。
2. changes_requestedなら修理ラウンドを1つ進め（最大3）、指摘を
   新規バージョンとして実装・自己攻撃・テストし、提出承認を求める。
3. human_approval_pendingなら人間最終承認ゲートへ進める。
4. レスポンスが来ないことは停止理由にしない。あんこ主導で次工程を
   進め、来た時点で差分として取り込む。レビューの有無と採用判定を
   混ぜず、未受領は未受領と報告する。
