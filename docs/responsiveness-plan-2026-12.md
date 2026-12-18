# 大規模データでの軽快性改善（次のマイナー）— 実装仕様 2026-12-18

状態：範囲はユーザー合意済み（2026-12-18）。数値は合成データでの実測で、NAS上の実データは未計測。

## 目的と想定規模

- 想定：**1地点あたり5分録音 × 約1万件**（60万区間）、音声は**NAS上**にあることがある。
- 困りごと：種リスト・種ごとの結果の待ち時間が長い。待っている間に別画面へ移ると作業がやり直しになる
  （新規地点登録のフォルダ調査中に設定へ移ると戻れない）。
- 方針：既存の仕組み（`result_revision`、既存キャッシュ関数、ジョブチップ、`<script module>`）の再利用で直す。
  スキーマ変更・新しい依存・新しい設定項目は入れない。結果の数値・証拠・再現性は変えない。

## 実測（1地点・5分×1万件、内蔵SSD、Kinglet-Bのみ、キャッシュ温）

| 画面・操作 | 現状 |
|---|---|
| 種リストのページ（`overview` + `rollups`） | 約3.2秒 |
| 種のページ・初回 | 約20秒 |
| 種のページ・2回目以降 | 約2.2秒 |
| いる・いない候補・初回 | 約4.2秒 |
| 聞き取りのまとめ | 約1.5秒 |
| 音の地図：状態 / 各一覧 | 4.6秒 / 3.0〜3.9秒 |
| フォルダ調査（1万件、SSD） | 1.3〜2.0秒（NASでは未計測。1件あたりのファイルオープンが支配的） |

回答1件の保存（23 ms）で `workflow_cache` が32行→0行になり、次の種ページが再び20秒かかることを確認済み。

## A. サイドカー（`apps/sidecar`）

各項目は「同じ入力に対して返す内容が変わらない」ことが条件。既存テストを通し、非自明な変更には小さなテストを1つ足す。

### A1. 種ページ初回の二乗処理 — `reports.py` `detection()` 内 `batches()`
- `chosen = indexed_analysis == analysis['id']` を解析ごとに全窓へ評価している（15.4秒）。
- `indexed_analysis` を一度だけ安定ソート（または既に解析単位で連結済みならその順序を利用）し、
  `np.searchsorted` の左右で各解析の連続範囲を求めてスライスする。窓のない解析IDは空範囲。IDが連続でなくても正しいこと。
- Astraの試験：1種 12.3秒 → 2.7秒、返却オブジェクト全体が一致。レポート出力の初回にも同じ効果。

### A2. 同じ関数の窓ごとの日時変換
- 録音の最初と最後のローカル日付がともに期間内なら `window_in_scope` を省く（ほぼ全録音が該当）。
- ローカル時刻のISO文字列は、証拠として出力する窓（閾値以上）だけで作る。セルのキーは従来どおり全窓で必要。
- 同じ窓ループが `validation.model_windows`（いる・いない候補の初回）にもある。同じ考え方で、
  スコア降順に見て期間内の上位が必要数そろったら止める。

### A3. 回答保存でのキャッシュ全消去を絞る
- `results_workflow.cached()` のキーを `f"{key[0]}:{sha256}"` にする（先頭要素が種類名）。
- ヘルパーを1つ作り（例 `forget_answers(db)`）、ラベル・検証・検索・種AIの書き込みではこれを呼ぶ。
  消さない種類は **ラベルにも検索にも依存しないもの**だけ：`detection-site-*`、`presence-top-*`、`options-*`、`fingerprint-*`。
  旧形式のキー（接頭辞なし）は消える側に入るので移行処理は不要。
- `management.py` の全消去（地点の変更）は全消去のまま。
- 18か所すべてについて、残す種類がその書き込みに依存しないことを**キーの内容とビルド関数の読み取り先から確認**すること。
  依存が疑わしい箇所は全消去のまま残し、報告に書く。`detection()` がラベル表を読まないことの確認を含む。

### A4. 全ページ共通の前処理 — `results_workflow.context()` / `fingerprint()` / `management.location_status()`
- `location_status` と `analysis.pending_pairs` の `vectors JOIN segments GROUP BY` を
  `EXISTS(SELECT 1 FROM segments s WHERE s.analysis_id=a.id)` に置き換える（`search.compatible_analyses` と同じ形。
  返る行が同じであることを確認）。
- **ファイル実在確認の頻度（ユーザー決定）**：録音ごとの `checked_source`（`fingerprint`）と解析ごとの
  `is_file(scores_path)`（`location_status`）は、読み取り画面では
  「`result_revision` が変わったとき、または前回の確認から30秒経ったとき」だけ行う。
  - プロセス内の小さな辞書で `(root, dataset/site)` ごとに `(確認時刻, result_revision, 結果)` を持つ。
  - **失敗（`source_missing` / `source_changed`）は覚えない**。次の呼び出しで必ず再確認する。
  - 書き出し・集計の実行経路（`detection()` 内の `checked_source`、`workflow_export`、検索、解析）の確認は**変えない**。
  - 30秒はコード上の定数1つ。設定項目にしない。
- `names_revision` は `SELECT id,names FROM species WHERE names<>'{}'` から作る（全14.8k行のハッシュをやめる）。
  既存の値と変わるのでキャッシュが一度作り直されるのは許容。
- `/sites/states` は上の修正で地点数に比例する全表走査がなくなることを確認。

### A5. 種リストの残り — `overview()` のキャッシュ命中後
- `analysis.pending_pairs` と `analysis.partial_analyses` の `json.loads(metadata)` を既存の
  `reports.analysis_metadata()`（lru）に替える。`SELECT a.*` は必要な列だけにする。

### A6. 科のまとめ — `rollups.scan()` / `region.usual_at()`
- `model_key(root)` を `scan()` の最初に1回だけ求め、`usual_at` に任意引数で渡す
  （現状は録音ごとに `models.json` を読み直している。1万回で約2秒）。
- `scan()` の最初の問い合わせは必要な列だけ取り、`metadata` は `todo` の行でだけ読む。
- `predictions.dense_rollups` → `taxa.display` は `top_k=0` のとき並べ替えをしない（Astra：145件で結果一致、1万件で約15秒）。

### A7. 聞き取りのまとめ — `custom_models._pieces()`
- ラベルのある録音だけを読む条件を足す（`label_recording` 索引あり）。`on_pieces` が見るのはラベルのある録音だけであること、
  `_pieces` の他の呼び出し元（readiness、テスト音、freeze）でも結果が変わらないことを確認。変わる呼び出し元があれば引数で分ける。

### A8. 種AIまわりの再計算
- `custom_models._digest` を `models.file_sha256`（パス・サイズ・mtimeでlru済み）に替える。`maxsize` は必要なら上げる。
- `custom_snapshot` の重い部分を `(fingerprint, 期間, モデルid, artifact_sha256, 閾値)` でキャッシュし、
  `attach_validation` はキャッシュの外で付ける（組み込みAIの経路と同じ形）。

### A9. 音の地図の表示（Astra調査の小修正）
- `explore._first_answers`：結合条件に `u.start_s BETWEEN s.start_s-0.001 AND s.start_s+0.001` を足す
  （既存の `ROUND` 条件は残す。主キーの時刻部分が使われる）。丸め境界を含む同値性テストを1つ。
- `map_entries._load`：`by_examples()` と `unsure()` では候補列の取得とJSONデコードをしない（種別と `detections()` では必要）。
- `explore._score_rows`：学名変換を候補の選択後に行う（145件で結果一致）。

### A10. フォルダ調査：進捗と二重調査の解消
- `storage.preview_folder` に任意の `progress(done,total)` を足す。対象ファイルの列挙を先に済ませて `total` を決め、
  1件ごとに `done` を進める。
- `server.py`：調査中の `{done,total}` をプロセス内に持ち、**既存の `GET /catalog` の返り値に `scan` として足す**
  （調査していないときは `null`。`/catalog` はロックを取らないので調査中も返る）。
- `POST /imports/preview` は最後の結果 `(解決済みフォルダ, タイムゾーン) → records` をプロセス内に1件だけ保持する。
- `POST /imports` は、同じフォルダ・タイムゾーンの保持結果があればそれを使い、各ファイルは `stat` だけで
  サイズと更新時刻を照合する。違っていたファイルだけ `inspect_audio` し直し、無くなったファイルは外す。
  登録済みパスの重複確認はDBで改めて行う。保持結果がなければ従来どおり全件調査。取り込み後に保持結果を捨てる。
- `preview` の「同じフォルダを選び直すと読み直す」挙動は変えない（保持結果を `preview` の返り値には使わない）。

### A11. 計測の再現
- `/Users/okamoto/Library/Application Support/orca/chat-scratch/d790af2ab01364c1b5c1c2dcd996f5f2/echoroo-perf/`
  の `build2.py` と `bench.py` を `scripts/bench_large_site.py` 1本にまとめて入れる（出力先・件数・録音長を引数に。
  1万件は約34 GB使うので既定は1,000件）。変更前後の数値を同じスクリプトで出して報告する。

## B. 画面（`apps/web`）

文言は必ず `workflow-messages.ts` 等のロケール別リソースに日英両方を足す。文言は大学1年生が読んで分かる表現にする。

### B1. 2秒ごとの重い裏ポーリングを止める — `lib/UpgradeQuestion.svelte`
- `app.jobs` 配列そのものではなく、`$derived` の文字列（ジョブの状態の署名）に依存させる
  （`routes/datasets/+page.svelte` に同じ形がある）。

### B2. 戻ったときに前回の内容をすぐ出す
- `lib/api.svelte.ts` にモジュールレベルの `Map<path, payload>` と、それを読む小さな関数を1つ足す
  （GETのみ。取得成功時に入れる）。
- 地点の結果ページ（`datasets/[id]`）、種のページ、レポートのページは、マウント時にこのMapの内容で先に描画し、
  既存の静かな再読み込み（`load(true)` 相当）で更新する。スピナーが既に見えていた内容を置き換えないこと。
- 種のページは overview の自分の行をこのMapから読む。これで「overview が届くまで主ボタンが切り替わる」問題も
  リスト→詳細の経路では起きなくなる。種ページの図のキャッシュは `<script module>` に移す。
- 書き込み（回答・検索・取り込み等）の後に古い内容を見せ続けないこと：再読み込みは必ず走らせ、結果で置き換える。
- `{#key page.url.hash}` は今回は変えない。

### B3. 見えていないスペクトログラムを取りに行かない — `lib/AudioRegion.svelte`
- 最初の `navigate()` を、要素が見えたときまで遅らせる（ネイティブの `IntersectionObserver`。閉じた `<details>` の中は交差しない）。
- キーボード操作・自動再生など、見える前に再生を始める経路が壊れないことを確認。

### B4. 種ページの先読みをやめる
- 他のAIの結果をマウントごとに全部取りに行くループをやめ、図が見えるとき（そのAIのタブを開いたとき）に取る。

### B5. フォルダ調査が戻ってもやり直しにならない — `routes/datasets/new/+page.svelte`
- 進行中の調査を `<script module>` に `{key: folder|site|zone, promise}` として持つ。`scan()` はキーが同じなら
  その promise を再利用し、キーが違うとき・「選び直し」のときだけ中止して投げ直す。
- 調査中は `app` に載った `/catalog` の `scan` を使って **「12,000件中 3,400件を確認しました」** の形で件数を出す。
  中止ボタンはこのページにあるものをそのまま使う。
- 登録の続き（`goto` とトースト）は、ページを離れていたら実行しない（検索ページの `alive` と同じ形）。
  `lib/HeardBox.svelte` の `goto` にも同じガード。

### B6. 進行中の処理を上部に出す
- `app.operation = {label, href} | null` を1つ足し、フォルダ調査・取り込み・検索・種AIの作成・レポート出力の5つが
  try/finally で設定する。
- 既存の `.jobchip` の位置にリンクとして出す（押すとその画面へ戻る。調査中は件数つき）。チップは1つだけ出し、
  解析ジョブと重なったときは**操作中のものを優先**する。
- これらの処理を始めるボタンは、`app.operation` があるあいだ無効にする（既存の `disabled={!!activeJob()}` と同じ箇所）。
  戻ってきたときに同じボタンをもう一度押せてしまう問題（種AIの余分な1回、出力の重複）がこれで閉じる。
- 設定画面の `return=` の許可リストに `/datasets/new` を足す。

### B7. 小さな修正
- 聞き取りページ：まとめはマウント時と修正・取り込みの後だけ取る。「もっと見る」は既存の `offset` で追記する。
- 録音一覧：`records` を `$state.raw` にする。
- 地点の結果ページの `/rollups` 取得は、`result` オブジェクトではなく `scope` と `revision` の値に依存させる。

## 今回入れないもの

- 検索のベクトル取得の作り替え、同じ操作の中で重複するファイル確認の削減（NASで効くはずだが個別検証が必要）。
- 解析時に科のまとめも保存すること、検索・出力・集計の件数つき進捗、ベクトルやスコアの保存形式の変更。
- `SpiralPlot` のノード削減、モデルページの楽観的更新（計測してから判断）。

## 受け入れ確認

1. `scripts/bench_large_site.py` の変更前後の表（1,000件は必須、1万件は可能なら）。
2. サイドカーの既存テストがすべて通る。`npm run check` と `npm run build` が通る。
3. 手で確認する流れ（`docs/ux-checklist-2026-09.md` に沿って、日本語・英語の両方）：
   - 新規地点登録でフォルダ調査中に設定へ移り、戻ると同じ調査の続きが件数つきで見える。
   - 種リスト → 種 → 戻る で、前回の内容がすぐ出てから更新される。
   - 回答を1件保存したあと、既に開いた種のページが再び長く待たされない。
   - 音声フォルダを外した状態で、30秒以内に「音声が見つからない」表示になる。
