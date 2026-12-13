---
purpose: datasource-augmenter の入力 change-set spec（JSON）の全フィールド仕様
note: describer / prospector が生成し augmenter が消費する契約。spec の網羅はここに集約する
---

# change-set spec フォーマット

`augment_datasource.py --spec <path>` に渡す JSON の全フィールド。

## 目次
- 1 サイクルの単位
- トップレベル
- `datasource.description`（grain）
- `connection_credentials`（OAuth 再 embed）
- `descriptions[]`
- `calcs[]`
- `field_properties[]`
- 出力
- hoist 由来 calc の注意

## 1 サイクルの単位

(source 1 PDS) + (datasource.description 任意) + (descriptions N 件) + (calcs M 件 または field_properties K 件) → (target PDS 1 個 publish)。
descriptions / calcs / field_properties / datasource.description のいずれかが非空なら実行する意味がある。すべて空なら no-op。

## トップレベル

| フィールド | 必須 | 説明 |
|---|---|---|
| `source_luid` | yes | 編集元 PDS の LUID |
| `mode` | no | `CreateNew`（既定）/ `Overwrite`。preflight は全モードで実行し、Overwrite は block で中止、CreateNew は warnings に出すだけで止めない。**`calcs` も `field_properties` も無い Overwrite は desc-only モード**として XML diff ゲートも自動適用され、通過時のみ publish する（準非破壊）。`calcs` か `field_properties` を含む Overwrite は承認ゲート対象 |
| `target.new_name` | CreateNew 時必須 | 出力 PDS 名。Overwrite では無視（元の名前を維持） |
| `target.project_id` | no | 出力先 project LUID。省略時は source PDS の project を継承（Overwrite の同一性判定は「名前 + プロジェクト」なので、継承しないと別 PDS を作ってしまう） |
| `datasource.description` | no | datasource レベルの説明（grain ステートメント等）。下記参照 |
| `descriptions` | no | field description の配列（下記） |
| `calcs` | no | calculated field の配列（下記） |
| `field_properties` | no | 数値列の既定集計・role の書き換えの配列（下記）。`calcs` と同じ spec には入れない。これを含む spec は desc-only ではなく、Overwrite には承認のハッシュ（`--approve-field-properties <sha256>`）が要る |
| `connection_credentials.oauth_username` | no | OAuth コネクタの embed 済み資格情報を republish 後も保持するための明示 opt-in。下記参照 |

## `datasource.description`（grain）

PDS オブジェクト自体の説明文。dbt の model description（「このテーブルは何の 1 行か」= grain）に相当する。列の `<desc>` と違い `.tds` XML ではなく **Tableau カタログ側の属性**で、REST では **publish 時のみ設定可能**（`Update Data Source` は description 非対応）。本 Skill は publish リクエストの description 属性として送り、publish 後に再 query して一致を検証する。

```json
{ "datasource": { "description": "受注明細データソース。粒度は注文明細行（1 行 = 1 商品 × 1 注文）。" } }
```

Overwrite でも publish 経路で送られるが、既定は CreateNew。空文字列は送らない（未設定扱い）。**Overwrite で `datasource.description` を省略した場合、スクリプトは既存 grain を読んで引き継ぐ**（消さない）。grain を意図的に変えたいときだけ明示指定する。

## `connection_credentials`（OAuth 再 embed）

republish は connection オブジェクトを作り直すため、embed 済み資格情報は引き継がれない前提で扱う。OAuth コネクタ（BigQuery / Google Drive / Snowflake 等）はこのフィールドで再 embed を明示すると、publish リクエストに `oauth=true / embed=true` の connectionCredentials が付き、**publish 実行ユーザーの「保存済み認証情報 (Saved Credentials)」がサーバー側で embed され直す**。生トークン・パスワードは API に流れない。

```json
{ "connection_credentials": { "oauth_username": "user@example.com" } }
```

成立条件（いずれか欠けると認証エラーになるため preflight / `embed_check` で検証する）:

- `oauth_username` = 対象接続の userName（REST connections の `userName`）。preflight は不一致を Overwrite では block し、CreateNew と `--rollback` では warning にする
- その username の Saved Credential が **publish 実行ユーザー本人**の Account Settings に登録済み（初回のみ UI 登録。REST からは登録できない）
- OAuth コネクタ以外（生パスワード embed の DB 接続）には使わない。この経路は Saved Credential 参照専用

指定時は publish 後に REST 直読で `embed_check`（`embed_password_all`）を検証し、`verified` の合否に含める。`--rollback` の再 publish にも同じ spec が使われ、embed し直す。巻き戻す前の PDS が資格情報を埋めていて embed し直せなかったとき（`oauth_username` が無い・不一致）は、巻き戻しは行うが `credentials_dropped: true` と exit code 2 を返す。`embed_check` が不合格のときも exit code 2。

## `descriptions[]`

| フィールド | 必須 | 説明 |
|---|---|---|
| `field_caption` | yes | 対象 field の display 名。`<column caption='X'>` または `name='[X]'` を特定する |
| `text` | yes | 設定する説明文。既存 description があれば置換する。XML escape はスクリプトが行う |

## `calcs[]`

| フィールド | 必須 | 説明 |
|---|---|---|
| `caption` | yes | calc の display 名 |
| `formula` | yes | Tableau Calc 構文の式（caller 提供必須）。XML escape はスクリプトが行う |
| `datatype` | yes | `real` / `integer` / `string` / `boolean` / `date` / `datetime` |
| `role` | no | `measure` / `dimension`。省略時は datatype から導出（数値→measure） |
| `type` | no | `quantitative` / `nominal` / `ordinal`。省略時は datatype から導出（数値→quantitative、それ以外→nominal）。`role` を指定しても `type` は role ではなく datatype から決まる |
| `description` | no | calc 自体の説明文。注入する `<column>` に `<desc>` として付与 |

## `field_properties[]`

数値（integer / real）の物理列の、既定集計か role を書き換える。1 要素につき、`aggregation` か `role` のどちらか一方を指定する。

| フィールド | 必須 | 説明 |
|---|---|---|
| `field_caption` | yes | 対象列の display 名。`descriptions[]` と同じ規則で特定する |
| `aggregation` | どちらか一方 | 新しい既定集計。`Avg` だけ（実物の .tds で綴りを確かめた値に限る） |
| `role` | どちらか一方 | `dimension` だけ（measure → dimension）。`type` はスクリプトが `ordinal` にする。spec に `type` は書かない |
| `expected_current.role` | yes | 棚卸し時点の role（`measure` / `dimension`）。現状と違えば書かない |
| `expected_current.aggregation` | `aggregation` を書くとき yes | 棚卸し時点の既定集計（例 `Sum`）。現状と違えば書かない（大文字小文字は無視）。`role` を書くときは任意 |
| `signal` | no | 根拠となった構造の目印（`nonadditive_sum` / `key_as_measure`）。報告用で、書き込みには使わない |

```json
{ "field_properties": [
    { "field_caption": "Discount", "aggregation": "Avg",
      "expected_current": { "role": "measure", "aggregation": "Sum" },
      "signal": "nonadditive_sum" },
    { "field_caption": "Customer Key", "role": "dimension",
      "expected_current": { "role": "measure", "aggregation": "Sum" },
      "signal": "key_as_measure" }
] }
```

書かないもの（spec の検査か適用の段階でエラーにして止める）:

- calc、数値以外の列、いま measure でない列
- `Avg` 以外の既定集計、dimension → measure、`type` の指定
- 同じ列の重複、`calcs` との同居
- 現状が `expected_current` と違う列（棚卸しの後に誰かが直した列を上書きしないため）

承認は、承認した内容のハッシュで spec に結びつける。

1. フラグなしで Overwrite を実行すると、publish せずに `aborted: field_properties_approval` で止まる。`result.json` の `approval.required_hash` に、この spec の承認のハッシュが出る。`downstream` に対象列を使う下流の件数が出る
2. 対象列・現在値・変更後の値・根拠の目印・下流の件数を示して承認を得る
3. `--approve-field-properties <approval.required_hash>` を付けて実行する

ハッシュ（sha256）は、spec が書き込む内容のすべてから作る。報告用の注記（`signal`・provenance・`audits[]` など）と列の順は含めない。含めるキーは次のとおり。

- `source_luid` / `mode` / `target` / `datasource.description` / `connection_credentials.oauth_username`
- `descriptions[]`（`field_caption` / `text`）
- `field_properties[]`（各要素の `field_caption` / `aggregation` / `role` / `expected_current`）

承認の後に、`field_properties` に限らず説明や grain が変わっても一致せず、publish の前に `approval.status: "mismatch"` で止まる。止まる条件はモードによらない。`field_properties` の無い spec にフラグを渡したときも、取り違えとして止まる（`no_field_properties`）。

CreateNew はフラグ無しで draft を作る。どちらのモードも XML diff ゲートを通す。

集計済みの extract（表示中のディメンションで集計したもの）では既定集計を変えない。スクリプトはこれを検出しない（.tds のどこに現れるかを確かめていない）ので、承認の前に人が確かめる。

## 出力

- Tableau に新規（または上書き）PDS が publish される
- `<out-dir>/`: `original.tdsx` と `rollback.json`（rollback 用。`rollback.json` は編集前の grain を `description` に控える。grain は .tds に無いため。同じ out-dir に再実行しても、控えは最初の実行のものを保ち、その回の編集元は `source_current.tdsx` に取得して、結果に `rollback_backup_reused: true` を出す。このとき `--rollback` は最初の実行より前の状態まで戻し、`original.tds` はその回の編集元の写しになる。失敗のやり直しではない新しい変更は out-dir を分ける。`rollback.json` を持たない旧版の out-dir も `original.tdsx` を保つ。別の PDS の控えがある out-dir は拒否する）/ `original.tds` / `edited.tds` / `edited.tdsx` / `verified.tdsx` / `verified.tds` / `result.json`
- `result.json` / stdout `RESULT_JSON`:
  - `published_luid` / `published_name` / `mode` / `desc_only`
  - `luid_preserved`: Overwrite で LUID が維持されたか（false なら `verified` も false）
  - `preflight`: 全モードで非 null。`ok` / `enforced`（Overwrite は true、CreateNew は false）/ `blocks` / `warnings` / `connections`（`embed_password` に埋め込み資格情報を持つ接続 ID）。Overwrite では加えて `upstream_flows` / `next_scheduled_run`、OAuth 再 embed が成立する場合は `reembed`。CreateNew では block 条件が `warnings` に入り、`ok` は常に true
  - `diff_gate`: desc-only モードと、`field_properties` を含む spec の判定内容（他は null）。`ok` / `synthesized_desc_columns` / `synthesized_mismatch`（合成した殻が既定値と違う）/ `property_columns` / `property_mismatch`（指定した列・属性以外が変わった、または値が spec と違う）/ `diff_head`（それ以外の差分の先頭）
  - `field_properties`: 書き換えた列ごとの編集前の値（`had_column` / `role` / `type` / `aggregation` / `effective_aggregation`）と書いた属性（`set`）。Overwrite では publish の後に、同じ内容を `rollback.json` の `field_properties_before` に控える（同じ out-dir への再実行では列ごとに足し、最初の値を保つ）
  - `field_properties_graphql`: Metadata API から見た反映（`role` / `aggregation` / `match`）。索引の遅延に左右されるので `verified` には含めない
  - `downstream`（`field_properties` があるときだけ）: 対象列を使う元 PDS の下流の件数。`fields.<field_caption>` に列ごとの `sheets` / `workbooks` / `dashboards`、`total` に重複を除いた合計。publish の前に Metadata API で数える。CreateNew でも元 PDS の件数（Overwrite したときの影響）を出す。読めない・索引に無い列は `_note` を出し、止めない。`verified` には含めない
  - `approval_hash`: 照合した承認のハッシュ（`field_properties` を承認付きで実行したときだけ）
  - 中止した場合は `aborted` に理由が入り exit code 2。値は `preflight` / `diff_gate` / `field_properties`（spec の不正、または現状が `expected_current` と違う。`error` に詳細）/ `field_properties_approval`（承認のハッシュが無い Overwrite、ハッシュが spec と一致しない、`field_properties` の無い spec に承認を渡した。`approval.status` が `missing` / `mismatch` / `no_field_properties`、`approval.required_hash` が渡すべきハッシュ。`field_properties` があれば `downstream` も出す）
  - `roundtrip_checks`（desc・calc の survive。publish 前の編集結果と再 DL した `.tds` の両方に同じ判定をかける）/ `calc_registered_graphql`（GraphQL での calc 登録確認）
    - `desc:<field_caption>`: 対象列（`caption='X'`、無ければ caption の無い `name='[X]'`）の直下の `<desc>` が期待文を含むか。別の列に同じ文があっても合格にしない
    - `prop:<field_caption>`: 対象列の属性が spec の値（`aggregation`、または `role='dimension'` と `type='ordinal'`）になっているか
    - `calc:<caption>`: caption が一致する `<column>` が `<calculation>` 子を持ち、formula が期待式と一致するか（改行コードの差だけを無視する。空白や改行の有無が違えば不合格）
  - `coverage`（物理列の desc カバレッジ：`regular_columns` / `described` / `undescribed` / `undescribed_columns` / `pseudo_table_fields_excluded`。論理テーブル由来の擬似列は分母から除外済み）
  - `datasource_description_check`（grain の再 query 一致）/ `embed_check`（OAuth 再 embed 指定時のみ。`embed_password_all` が false なら `verified` も false）/ `verified`
- `--rollback` 指定時は publish せず、`original.tdsx` を元 PDS へ Overwrite 再 publish する。再 publish の前に preflight をかけるが、巻き戻しは壊れた状態からの出口なので止めない。block に当たる条件（上流 flow の実行中、資格情報の不足など）は `preflight.warnings` に出して続行する。grain は `rollback.json` の編集前の値に戻す。元が未設定なら description を渡さずに publish し、消えたかどうかを読み直して `grain_restored` に出す。出力は `preflight` / `credentials_dropped` / `luid_preserved` / `grain_source` / `grain_restored` / `field_properties_restored`（既定集計・role を書き換えていた場合の、戻した先の値。属性そのものは `original.tdsx` で戻る）。`luid_preserved` か `grain_restored` が false、または `credentials_dropped` が true なら exit code 2。`rollback.json` が無い旧 out-dir では grain を現在値のまま保ち、`grain_source: "current"` / `grain_restored: null` と `warnings` を返す

## hoist 由来 calc の注意

`workbook-calc-prospector` が出した hoist 候補をそのまま calcs に流す場合、**table calc（WINDOW_*, INDEX, LOOKUP, RUNNING_* 等）は PDS 側 calc としては意味が変わりうる**ため、prospector 側で除外・警告済みであることを前提とする。operand が source PDS に存在しない calc は publish 時に formula エラーになる。

`datasource-describer` が付ける provenance フィールド（`source` = `extracted` | `inferred`、`conflict`、`variants`、`previous_text`、`moved_to`）や、トップレベルの `audits[]` / `skipped[]` / `bp_candidates[]` / `structure_findings[]` / `field_property_candidates[]`（既存 desc の検証結果・記述をスキップした列・Business Preference の候補・構造で持つべきものの記録・既定集計と role の書き込み候補）が change-set に含まれることがある。これらは orchestrator 報告用の注記で、**augmenter は上記の定義済みキーのみ参照しスキップする**ため、change-set にそのまま残してよい。`field_property_candidates[]` は `field_properties[]` と同じ形だが書き込まれない。ユーザーが選び、PDS ごとに承認した要素だけを、別の spec の `field_properties[]` に移す。
