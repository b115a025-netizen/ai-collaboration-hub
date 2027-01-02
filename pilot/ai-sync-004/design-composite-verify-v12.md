# ai-sync-004 統合v12 設計（案B: 複合照合による事後検証）

ローカル実装・シミュレーションのみ。実GitHub書き込みなし、費用0円、
既存ファイル変更なし。自己テスト合格は採用・正式承認ではない。
ChatGPT独立レビュー待ち。
基準: v9劣化運転（b9e5f2d）/ v10読み取り調査（83a4260）/
v11 get_commit実証（案Aでもparentsは返らない）。

## 1. 前提（実測済み、推測で補わない）

現在のGitHub公式連携（MCP）経路で取得できるのは次のみ。
- list_commits: sha・message・author/committer（新しい順）。
  parents・変更ファイル・tree SHAは含まれない。
- get_commit（detail=stats）: sha・message・author/committer・
  files（filename/status/行数）。parentsは含まれない（v11実証）。
- get_file_contents（commit SHA固定）: 直下エントリの
  type/path/size/blob SHA-1、ファイル本文。再帰走査の上限・
  バイナリ扱い・複数行メッセージのトレーラ保持は未確認。
- author/committerは全コミット同一アカウント名義で、AI間の
  区別にならない。帰属証拠には使わない。

v9は事後検証に parent == expected_head を必須としたため、現経路
では常にlatchし運用不可だった。v12は事後検証だけを、観測可能な
情報の複合照合に置き換える。parent不在を推定で補うことはしない。
系列の隣接（下記Leg B）は「証拠」であってparentの証明ではない。

## 2. プロトコル（composite_executor_v12.py）

1. 入力検証: create-newのみ、path厳密検証（NFC・絶対/トラバーサル/
   バックスラッシュ/制御文字拒否）、件数・サイズ上限、
   expected_headは40桁小文字hex、submitter≠approver。
   plan fingerprint = SHA256(expected_head＋マニフェスト
   （path/size/SHA256）正準JSON)。
2. latch確認: 開いていれば全実行deny。latch状態ファイルが
   破損・読取不可ならdeny（fail-closed）。輸送層がCAS対応を
   名乗る（supports_cas が厳密にFalseでない）場合は劣化運転を
   拒否しv6へ回す。
3. ゲート観測: 系列（直近5件）先頭==expected_head、expected_head
   固定tree、対象path不在。tree読取後に系列を再読し不変を確認
   （混成スナップショット防止）。
4. 書き込み直前の再観測: 系列・tree・系列再読が全てゲート時と
   完全一致しなければ書き込み0件でdeny（latchしない。新plan＋
   新承認が必要）。残存TOCTOU窓はこの再観測完了〜書き込み完了。
5. 無条件書き込みを最大1回。メッセージ末尾に
   `Plan-Fingerprint: <sha256>` トレーラを付ける。輸送例外は
   結果不明としてlatch。自動リトライ・自動巻き戻しはしない。
6. 複合事後検証（全Leg必須、1つでも不一致・取得不可ならlatch）:
   - Leg A: 返却head == 系列先頭head、expected_headと異なる。
   - Leg B: 系列[1] == expected_head、かつその下の観測尾部
     （ゲート時系列5件）が完全一致。系列は6件読む。
   - Leg C: 先頭コミットmessage末尾のトレーラが厳密に1件だけ
     存在しfingerprintと完全一致（CRLF・末尾空白・複数件・
     途中出現は拒否）。authorは参照しない。
   - Leg D: get_commit filesの集合がマニフェストと完全一致し
     全てstatus=added。完全性フラグ files_complete が厳密に
     Trueでなければ検証不能（ページング未完了を一致とみなさない。
     アダプタは全ページ取得後にのみTrueを立てる契約）。
   - Leg E: tree差分（expected_head固定tree→新head固定tree）が
     マニフェスト追加のみで、size・SHA256（本文から自前計算）が
     完全一致。削除・改変・余分な追加はlatch。blob SHA-1は
     SHA256の代用にしない（sha256欠落treeは検証不能）。
   - Leg F: 検証読取の後に系列を再読し不変を確認。
7. latch解除は対象latch_id・fingerprint束縛、期限24時間以内、
   提出者本人不可、attestation id再利用不可、verifier厳密True、
   余分キー不可の人間attestationのみ。解除してもlatchしたplanは
   終端のままで、再開するのは将来の新規planだけ。

## 3. parent照合より弱い点（限界として明記）

- 系列隣接はparent関係の証明ではない。マージコミット、履歴
  書き換え、コミット時刻順の並びでは、系列[1]==expected_head
  でも実際のparentがexpected_headでない場合がありうる。逆に
  正当なコミットでも並びが崩れればlatchする（安全側）。
- 競合コミットが偶然（または意図的に）同一の変更集合・同一内容・
  同一fingerprintトレーラを持つ場合、観測可能な状態は自分の
  コミットと区別できない。fingerprintは複写可能な文字列であり
  認証ではない。同一アカウント名義のためauthorでも区別できない。
  自己攻撃プローブで再現し、閉じられない限界として記録した。
- 観測窓（系列5件）の外の履歴書き換えは検出できない。
- 残存TOCTOU窓は閉じていない。窓内の競合は防げず、事後検出して
  latchするだけ。競合コミットと自分のコミットは両方残り、解決は
  人間判断（自動巻き戻しなし）。
- 輸送層が全観測で一貫して嘘をつく場合は検出できない
  （スナップショット真正性は外部前提）。headが動いて同一oid・
  同一treeに戻る場合も区別できない。
- latch状態ファイルの削除は内部では検出できない（v4の
  台帳＋アンカー同時削除と同種）。破損はdenyするが、削除は
  「latchなし」と区別できない。永続化失敗時はin-memory latchを
  維持するが再起動で失われる。
- 実アダプタ未実装。files_complete契約、tree再帰走査上限、
  バイナリ本文取得、複数行トレーラ保持は未実証で、実書き込みは
  別途承認。取得できない項目がある実環境では検証不能として
  latchする（安全側だが運用不可になりうる）。
- 承認者・attestation発行・verifier・時計の真正性は外部前提。

## 4. 検出できること

窓内の競合（無関係ファイル追加、同一内容の対象ファイル先行作成、
自分の書き込み後の競合）、余分/欠落ファイル、無関係ファイルの
削除・改変、変更集合の不一致・status偽装、帰属トレーラ欠落・
不一致・複数件、系列尾部の書き換え（窓内）、検証中のhead移動、
輸送例外（前後問わず）、不正な返却head、取得不可・不正形式の
観測（型偽装含む）。
