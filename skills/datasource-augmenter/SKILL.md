---
name: datasource-augmenter
description: Published Data Source のメタデータを書き込む write エンジン。書き込み経路は 2 つ — (1) source 列の Catalog description を REST Update Column で in-place 更新（PDS を作らず全下流に継承）、(2) .tds XML 編集 + republish で field description・grain（datasource 説明）・calculated field を注入し、数値列の既定集計と role（measure → dimension）を書き換える。desc のみの Overwrite は preflight + XML diff ゲート付きの準非破壊モードとして自走でき、calc 注入は CreateNew で draft を作り、既定集計・role の書き換えは承認を得てから行う。列の説明を埋めたい、grain を書きたい、calc を PDS に追加・集約したい、率や単価の既定集計を Sum から直したい、ID が measure になっているのを dimension にしたい、draft PDS を掃除したい、書き込みを巻き戻したいときに使う。describer / prospector が出した change-set を反映する最終段。
---

# datasource-augmenter

Published Data Source (PDS) のメタデータを書き込む write エンジン。describer / prospector（読取・提案）が出した change-set を受け取り反映する最終段。

## 書き込み経路の使い分け（最重要）

| 書きたいもの | 経路 | スクリプト | PDS への影響 |
|---|---|---|---|
| source 列の説明（PDS フィールドと 1:1 の実テーブル列） | Catalog in-place（REST Update Column） | `update_source_column_descs.py` | **PDS を作らない・触らない**。全下流 PDS に `descriptionInherited` として継承 |
| PDS フィールドの description・grain | .tds republish（**desc-only Overwrite**） | `augment_datasource.py` | LUID 維持の準非破壊（ゲート付き、下記） |
| calculated field の注入 | .tds republish（**CreateNew** → 承認 → promote） | `augment_datasource.py` | 別名 draft PDS を新規作成 |
| 数値列の既定集計・role（measure → dimension） | .tds republish（**承認付き Overwrite**） | `augment_datasource.py` | LUID 維持。既存シートの表示は変わらない。新しく列を置いたときの集計と、エージェントが読む既定集計・role が変わる |

経路選択の根拠となる制約:
- PDS フィールドの description スロット（`.tds` の `<desc>`）を直接書く API は無い。republish が唯一の経路で、extract を参照する PDS は **.tdsx（extract 込み）往復が必須**（定義のみの publish はサーバーが拒否する）。
- source 列の Catalog description は別スロット。REST が認識する実テーブル（live / cloudfile 接続元）にのみ書け、hyper extract の内部テーブルは対象外。継承は Prep フローを跨いで下流 PDS に届き、`get-datasource-metadata` では `descriptionInherited` 属性として露出する。
- 1 フィールドが複数の upstream 列を持つ派生フィールドに source 列経路は使わない（`resolve` が ineligible に落とす）。それらは republish 経路で書く。

## publish ポリシー

- **preflight は全モードで自動実行する**。判定内容は次の 2 つ。
  - 接続: `embedPassword=true` の接続があれば block（republish は connection を作り直し、埋め込み資格情報を失うと extract を更新できない）。例外は spec の `connection_credentials.oauth_username` で OAuth 再 embed を明示した場合で、接続の userName 一致を検証して続行する。
  - upstream flow: 実行中の run があれば block（データ巻き戻り防止）。次回スケジュール実行が近ければ warning。
  - Overwrite（desc-only・calc 込みとも）は block で中止する。CreateNew は元 PDS を書き換えないため、接続の判定だけを warnings に出して止めない（draft は資格情報を embed し直さない限りリフレッシュできない）。`--rollback` は壊れた状態からの出口なので止めず、同じ判定の結果を warnings に出して続行する。資格情報を embed し直せなかった巻き戻しは `credentials_dropped: true` と exit code 2 を返すので、接続の資格情報を設定し直すよう報告する。warnings に実行中の flow が出たら、巻き戻しの報告に必ず含める。
- **desc-only Overwrite（spec に `calcs` が無い Overwrite）は準非破壊**。スクリプトが自動で次の安全装置を適用し、すべて通過したときだけ publish する。per-PDS の人間承認は不要（承認は**バッチ単位で 1 回**、事後報告に集約）。
  - preflight（上記）
  - XML diff ゲート: 編集差分が `<desc>`（と desc を載せるための合成 `<column>` 殻）に限られることを canonical XML 比較で publish 前に機械証明。合成した殻は別に確かめる: datasource 直下にあり、caption が表示名を書き換えず、属性が元の型とその既定の role / type（date / datetime は `dimension` / `ordinal`）に一致すること。違えば結果の `diff_gate.synthesized_mismatch` に理由が出る。それ以外の差分が 1 つでもあれば publish せず中止。
  - LUID 検証: Overwrite は「名前 + プロジェクト」一致で LUID を保持する。別 LUID になったら失敗として扱う（`luid_preserved`）。
- **既定集計・role の書き換え（spec の `field_properties`）は、PDS ごとの承認が要る**。意味が変わる変更で、正否を機械的に証明できないため。
  - 書けるのは 2 つだけ: 既定集計を `Avg` にする、measure を dimension にする。対象は数値（integer / real）の物理列。calc・hide・rename・型の変更は書かない。
  - 承認は spec の内容のハッシュで結びつける。まずフラグなしで実行すると、スクリプトは publish せずに `aborted: field_properties_approval` で止まり、`result.json` に渡すべきハッシュ（`approval.required_hash`）と対象列を使う下流の件数（`downstream`）を出す。対象列・現在値・変更後の値・根拠（監査の目印）・下流の件数を示して承認を得たら、`--approve-field-properties <approval.required_hash>` を付けて実行する。承認の後に spec が変わるとハッシュが一致せず、publish の前に止まる（`approval.status: "mismatch"`）。バッチはこのフラグを渡さない。
  - 承認を求めるときに伝えること: 既存の workbook のシートは変わらない（pill が集計を持つため）。変わるのは、新しく列を置いたときの集計と、エージェントが読む既定集計・role。名前の規則による目印は誤検出を含む（率に見えて金額の列を `Avg` にすると答えを誤らせる）。集計済みの extract（表示中のディメンションで集計したもの）では既定集計を変えない。スクリプトはこれを検出しないので、extract の PDS では承認の前に作成時の設定を確かめる。
  - 安全装置: spec の `expected_current`（棚卸し時点の role / 既定集計）が現状と違えば書かない。XML diff ゲートは、`<desc>` に加えて「指定した列の、指定した属性」の変更だけを許す（違えば `diff_gate.property_mismatch`）。
  - CreateNew は承認なしで draft を作れる。ただし下流 workbook は draft を見ないので、効果の確認にしか使えない。
- **CreateNew は calc 注入の既定**。別名 draft（例 `…__augmented`）を作り、元を壊さない。本番への反映（promote / calc 込み Overwrite）は**明示要求 + 下流影響の提示 + ユーザー承認**がそろったときのみ。
- **grain は publish 時にしか設定できない**。Overwrite で spec に `datasource.description` が無ければ既存 grain を読んで引き継ぐ（消さない）。
- **OAuth コネクタ（BigQuery / Google Drive 等）の republish は embed 済み資格情報を失う**。spec の `connection_credentials.oauth_username` を指定すると、publish 時に実行ユーザーの Saved Credential を embed し直し（生トークンは API に流れない）、publish 後に `embed_check` で維持を検証して `verified` の合否に含める。前提・制約は [references/change-set-format.md](references/change-set-format.md) を参照。
- **発行の経路は `publish_tdsx()` 1 か所に閉じる**。XML 編集・ゲート・検証はその外側に置く。公式 Tableau MCP の `publish-datasource` は使わない。grain（description）と接続の資格情報を渡す引数が無く、OAuth の Saved Credential を publish 時に embed し直せないため。
- **巻き戻し**: republish 経路は `--rollback`（保全済み `original.tdsx` を Overwrite 再 publish し、grain を `rollback.json` の編集前の値に戻す）、source 列経路は `rollback` サブコマンド（記録済みの元値へ逆適用）、CreateNew draft は `cleanup_drafts.py`（ガード付き削除）。

## スコープ

含む:
- source 列 Catalog description の更新（resolve / apply / rollback）
- field description の注入・更新（通常列・calc 列とも。republish 経路）
- datasource レベルの description（grain）の設定
- calculated field の注入（caption / formula / datatype / role、任意で description）
- 数値の物理列の既定集計（`Avg`）と role（measure → dimension）の書き換え（承認付き）
- 編集後の round-trip 検証（再 DL・GraphQL 登録確認・desc カバレッジ・grain 一致・LUID 維持）
- draft PDS のガード付き削除（dry-run 既定）

含まない:
- 既存 calc / 列の削除、列の rename / hide / cast（将来拡張）
- formula の推論・naming 規約の自動生成（caller が change-set で明示提供）
- calc の既定集計・role、dimension → measure、`Avg` 以外の既定集計、folder 構成
- workbook 側の編集

## 入力（change-set spec）

`augment_datasource.py --spec spec.json --out-dir <dir>` で実行する。spec の全フィールドは [references/change-set-format.md](references/change-set-format.md) を参照。最小例:

```json
{
  "source_luid": "LUID_PLACEHOLDER",
  "target": { "new_name": "my_datasource__augmented" },
  "mode": "CreateNew",
  "datasource": { "description": "受注明細データソース。粒度は注文明細行。" },
  "descriptions": [
    { "field_caption": "Sales", "text": "注文明細の売上金額" }
  ],
  "calcs": [
    { "caption": "Profit Ratio", "formula": "SUM([Profit])/SUM([Sales])",
      "datatype": "real", "description": "利益率" }
  ]
}
```

## ワークフロー

進捗:
- [ ] `uv run ${CLAUDE_PLUGIN_ROOT}/scripts/tableau_auth.py status` で cached session を確認（`no cached session` なら先にサインインを依頼。ブラウザ待ちのハングを防ぐ）
- [ ] spec を読み、経路を判定：source 列の説明だけなら in-place、それ以外は republish
- [ ] （source 列経路）`resolve` で 1:1 対応と addressable を確認 → `apply`。verify は REST 直読で即時確定
- [ ] （republish 経路）spec の `mode`・`source_luid`・`target.new_name`（CreateNew 時必須）を検証。**calc を含む Overwrite**は下流影響を提示し承認を取得。**`field_properties` を含む Overwrite**はフラグなしの実行で `approval.required_hash` と `downstream` を得て、対象列・変更内容・下流の件数を提示して承認を取得し、`--approve-field-properties <approval.required_hash>` を付ける
- [ ] `augment_datasource.py` を実行（preflight → download → 編集 → diff ゲート（desc-only の Overwrite と、`field_properties` を含む spec）→ publish → 再 DL 検証）。CreateNew では `preflight.warnings` を事後報告に含める
- [ ] `result.json` の `verified` / `luid_preserved` / `preflight` / `diff_gate` / `roundtrip_checks` / `coverage` / `datasource_description_check` を確認。`field_properties` を書いたときは `field_properties`（編集前の値）・`field_properties_graphql`・`downstream`（下流の件数。`_note` なら未確認と書く）も報告に含める
- [ ] 検証 NG なら out-dir の `edited.tds` / `verified.tds` を読み、原因（caption 不一致・formula 構文・survive せず）を切り分け。必要なら `--rollback` で巻き戻す

スクリプトは編集前の `original.tdsx` と `rollback.json`（編集前の grain）を必ず保存する（rollback 用）。

## XML 編集の要点

詳細は [references/tds-edit-format.md](references/tds-edit-format.md)。実装上の必須事項:

- **改行非依存で編集する**。`.tds` は CRLF のことがあり、改行に依存した anchor は壊れる。
- field の特定は **caption='X' または name='[X]'** の両対応。caption は display 名と内部名が違うときだけ存在し、等しいと省略される。
- description は `<column>` 子の `<desc><formatted-text><run>テキスト</run></formatted-text></desc>`。既存 desc は置換する。
- calc は `<aliases .../>` 直後に `<column><calculation class='tableau' formula='...'/></column>` を sibling として注入。formula は XML escape する。
- calc 注入は冪等性ガード付き：spec の caption が既存 column の表示名と衝突したら 1 件も注入せず停止し（重複注入防止）、内部名 `[Calculation_steward_N]` は既存最大 N の続番を振る。

## 検証の注意

- 検証の失敗は握り潰さず result に出す。
- desc・calc の survive は再 DL した `.tds` の round-trip が正。照合は列単位で行う（desc は対象列の `<desc>`、calc は caption 一致の列の `<calculation>` formula）。GraphQL（calc 登録・coverage）はカタログのインデックス依存で 1 テンポ遅れることがあり、`verified` の合否には含めない。MCP `get-datasource-metadata` も calc を formula / description 付きで列挙するが、同じくインデックス反映後に見えるため即時検証には使わない。
- 既定集計・role の survive も `.tds` の round-trip が正（`roundtrip_checks` の `prop:<field_caption>`）。`field_properties_graphql` は Metadata API から見た反映で、索引の遅延に左右されるため `verified` には含めない（実測では publish の約 30 秒後に反映）。VizQL Data Service は利用上限があるので検証に使わない。
- **grain（datasource.description）は `.tds` に乗らない**カタログ属性。publish 後に `datasources.get_by_id(luid).description` を再 query して一致を検証する（`datasource_description_check`）。
- **カバレッジ**: GraphQL は論理テーブル自体を ColumnField として数える（名前が upstream テーブル名と一致し upstream 列を持たない擬似列）。coverage は擬似列を分母から除外し、除外分を `pseudo_table_fields_excluded` に出す。coverage は情報提供で `verified` の合否には含めない（部分整備は正当なユースケース）。
- source 列経路の verify は REST 直読で即時確定する。Catalog / MCP（`descriptionInherited`）への露出はインデックス反映後（目安 15〜60 秒）。

## 認証

OAuth 2.0 (Authorization Code + PKCE)。プラグイン直下の `${CLAUDE_PLUGIN_ROOT}/scripts/tableau_auth.py`（`signed_in_server()`）を共通モジュールとして import する。`SERVER` / `SITE_NAME` は呼び出し側プロジェクトの `.env` に置く（テンプレートは `${CLAUDE_PLUGIN_ROOT}/.env.template`）。

## 依存

`tableauserverclient` / `python-dotenv` / `requests`。

## Scripts

同梱スクリプトは `uv run ${CLAUDE_SKILL_DIR}/scripts/<ファイル>` で実行する（依存はスクリプト冒頭の inline metadata から入る）。出力先（`--out` / `--out-dir`）は、呼び出し時に指定された置き場か、無ければ作業ディレクトリの `work/<yyyymmdd>_<tag>/` の下を渡す。

| スクリプト | 役割 |
|---|---|
| `scripts/augment_datasource.py` | spec を読み download → XML 編集（desc / calc 注入、既定集計・role の書き換え）→ publish → 再 DL 検証を一気通貫実行。preflight は全モード（Overwrite は block、CreateNew と `--rollback` は warning のみ）、diff ゲートは desc-only Overwrite と `field_properties` を含む spec で自動適用。`field_properties` を含む Overwrite は承認のハッシュ（`--approve-field-properties <sha256>`）が要り、対象列を使う下流の件数を `downstream` に出す。`--rollback` で original.tdsx を再 publish。終了時に `RESULT_JSON` を emit し `result.json` を書く |
| `scripts/update_source_column_descs.py` | source 列の Catalog description を in-place 更新。`resolve`（1:1 対応と addressable の解決）/ `apply`（元値を記録して反映・REST 直読 verify）/ `rollback`（元値へ逆適用） |
| `scripts/cleanup_drafts.py` | CreateNew draft のガード付き削除。result.json の `published_luid` または LUID 指定を入力に、name 接尾辞 ∧ project の両ガードを通過したものだけ削除。既定 dry-run、実削除は `--execute` |
