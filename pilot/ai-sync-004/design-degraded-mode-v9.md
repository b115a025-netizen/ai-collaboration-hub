# ai-sync-004 統合v9 設計（CAS不可時の劣化運転）

ローカル実装・シミュレーションのみ。実GitHub書き込みなし、費用0円。
自己テスト合格は採用・正式承認ではない。ChatGPT独立レビュー待ち。
基準: v5（1c7d5de）/ v6（6930768）/ v7（63181fc）/ v8競合試験
（65849e2、push_filesで2ファイル1コミット実証、ただし現MCP経路では
expectedHeadOid指定不可でCAS未実証）。

## 1. 前提と位置づけ
v6 executorはhead条件付きCAS（conditional_create(expected_head)）
がある場合にのみTOCTOUを閉じる。v7/v8の結果、現在使える経路は
無条件書き込み（push_files相当）だけである。v9はその現実での
「劣化運転（degraded mode）」であり、TOCTOUを閉じたとは主張しない。
閉じられない窓を最小化し、競合に負けたことを事後に必ず検出して
止まるための仕組みである。CASが使えるようになったら劣化運転は
終了しv6へ切り替える（§5）。輸送層がCAS対応を名乗る場合、v9
executorは実行自体を拒否する。

## 2. プロトコル（degraded_executor_v9.py）
1. plan再構築（改変deny）、実行台帳（v4 Ledger＋アンカー、v5/v6
   とは別ファイル）で冪等性・トークン流用・終端・open intent・
   open latchを確認。latchが開いていれば他contentでもdeny。
2. 新スナップショット＋v5ゲート（承認トークン束縛・鮮度・
   create-new）。denyなら何も記録しない。
3. intentを台帳ロック内で記録。書き込み前の全ファイル状態と、
   許容できる書き込み後の全ファイル状態のフィンガープリントを束縛。
4. 書き込み直前の再観測（2回目の新スナップショット）:
   head == expected_head 完全一致、全ファイル状態がゲート時と
   完全一致、対象path不在、鮮度内、の全てが必須。不一致なら
   書き込み0件で終端outcome（pre_write_head_moved /
   pre_write_aborted）を記録し、新plan＋新承認が必要。latchは
   しない（自分は何も書いていないため）。
5. 無条件書き込み（unconditional_create）。head条件は存在しない。
6. 事後検証（3回目の新スナップショット）: 返却head一致、
   head≠expected、parent == expected_head、plan fingerprint帰属、
   マニフェスト完全一致（path/size/SHA256）、全ファイル状態が
   想定後状態と完全一致（余分なファイル・欠落・無関係ファイルの
   削除/改変を含む）。全て満たして初めて committed_degraded。
7. 事後検証不一致・輸送例外・不正な返却headは全て latch:
   latched outcomeを記録し、自動リトライも自動巻き戻しもしない
   （巻き戻し自体が無条件書き込みであり、競合相手と再度競合する）。
   latch中はこの台帳の全degraded実行をdenyし、人間判断待ちとする。
   解除は対象latch_idとcontentに束縛された人間attestation
   （decision=resume_degraded、期限24時間以内、提出者本人不可、
   attestation id再利用不可、verifierが厳密にTrue、余分キー不可）
   のみ。解除してもlatchしたplanは終端のままで、再開するのは
   将来の新規planだけである。
8. reconcile()はopen intentを新スナップショットのみで分類
   （v6と同規律）。分類不能はunknown_escalatedとしてlatchする。
   輸送層へは書かない。

## 3. 残存TOCTOU窓の定義
窓 = 手順4の再観測完了時刻から、手順5の書き込み完了
（輸送層が返却/例外を返した時刻）まで。この間に他者がheadを
動かすと、自分のコミットはその上に積まれる。事後検証の
parent一致・全状態一致がこれを検出してlatchするが、検出は
事後であり、競合コミット自体は防げない。窓の実測値
（residual_window_ms、clock注入時）はintent outcomeに記録され、
運用時に窓の大きさを監査できる。窓を0にはできない。許容するか
書かないかは、plan単位の人間承認に含まれる判断である。

## 4. 検出できること / できないこと
検出してlatch: 窓内の競合（無関係ファイル追加・同一内容の対象
ファイル先行作成を含む。parent不一致で検出）、余分/欠落ファイル、
無関係ファイル削除・改変、帰属なし、輸送例外（前後問わず）、
古い/不正な事後スナップショット。
検出できない: 輸送層が全スナップショットで一貫して嘘をつく場合
（スナップショット真正性は外部前提）、headが動いて同一oid・同一
treeに戻る場合（状態が同一なら実害も同一）、台帳＋アンカー同時
削除・鍵なしチェーン再計算（v4の限界）、承認トークン発行・
verifier・時計の真正性。

## 5. CAS切替条件（assess_cas_readiness）
以下全てが厳密な型（boolはTrueそのもの、"true"/1は不可）で
証明された場合のみ use_v6_cas_executor を返し、それ以外は
stay_degraded_or_stop:
- supports_expected_head_oid（expectedHeadOid指定可能な経路）
- atomic_reject_on_head_mismatch_proven（捨てブランチ競合試験で
  head不一致時に書き込み0件で拒否されることの実証）
- multi_file_single_commit_proven（v8で実証済み）
- attribution_trailer_supported（plan fingerprint帰属）
- competition_test_evidence_head（証拠コミット40hex）
- human_reviewed_switch（人間が切替をレビュー済み）
現MCP経路は最初の2点が欠けるため stay_degraded_or_stop が正しい
判定であり、v9はその間の劣化運転である。切替後はv9台帳のopen
latch/intentを人間が解決してからv6台帳へ移る（自動移行しない）。
