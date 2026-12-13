---
purpose: datasource-augmenter が .tds XML を編集する際の構造仕様（field description と calculated field の注入形）
sources:
  - https://help.tableau.com/current/api/rest_api/en-us/REST/rest_api_ref_data_sources.htm
note: 注入する XML 形と配置・escape・検証点を定義する。rename / hide / cast / default-agg / folder は現行スコープ外
---

# TDS XML 編集フォーマット

## 目次
- 改行コード（CRLF 注意）
- field の特定（caption と name）
- field description（`<desc>`）の注入
- calculated field の注入
- 既定集計と role（`<column>` の属性）
- .tds の層構造（どの層が consumer に効くか）
- 検証点（round-trip）

## 改行コード（CRLF 注意）

`.tds` は LF とは限らず **CRLF のことがある**。改行に依存した anchor（`/>\n` のような）は CRLF で一致せず編集が無言で抜ける。**改行非依存**で挿入する（タグ文字列を anchor にして直後に挿入）。

## field の特定（caption と name）

datasource 直下の `<column>` は、display 名と内部 `name` が異なるときだけ `caption='X'` を持つ。等しい場合は `caption` が省略され `name='[X]'` のみになる。よって display 名で特定するには **`caption='X'` または `name='[X]'` の両方**を試す。

## field description（`<desc>`）の注入

`<column>` の子に置く。中身は `<formatted-text><run>` のリッチテキストコンテナ。

```xml
<column datatype='string' name='[Category]' role='dimension' type='nominal'>
  <desc>
    <formatted-text>
      <run>Top-level product grouping</run>
    </formatted-text>
  </desc>
</column>
```

- 対象列が self-closing（`<column ... />`）なら open タグ + `<desc>` + `</column>` に展開する
- datasource 直下に `<column>` が無い列は、metadata-record の型から `<column>` を合成して `<desc>` を載せる。`role` / `type` はその型の既定値で書く（integer / real は `measure` / `quantitative`、date / datetime は `dimension` / `ordinal`、それ以外は `dimension` / `nominal`）。既定と違う値を書くと、説明を足すだけで列の分類が変わる
  - 列は表示名（metadata-record の local-name から `[]` を外したもの）で引く。remote-name だけが一致する列は合成しない（`caption` を付けると表示名を書き換えるため）
  - 合成するのは string / boolean / integer / real / date / datetime の列だけ。それ以外の型（spatial など）は既定値を確かめていないので、エラーにして止める
- 既存 `<desc>` があれば置換する（重複させない）
- `<run>` のテキストは XML escape（`& < > ' "`）する

PDS フィールドの description スロットを直接書く REST / Metadata API は無いため、この XML 注入 + republish が唯一の汎用経路。**calc field の説明もこの経路でのみ付与できる**（calc には継承元の上流列が無い）。source 列の Catalog description（`descriptionInherited` として継承される別スロット）は `update_source_column_descs.py` の担当で、本ファイルの範囲外。

## calculated field の注入

`<datasource>` 直下、`<aliases .../>` の直後に、他 `<column>` の sibling として置く。

```xml
<aliases enabled='yes' />
<column caption='Profit Ratio' datatype='real' name='[Calculation_steward_1]'
        role='measure' type='quantitative'>
  <calculation class='tableau' formula='SUM([Profit])/SUM([Sales])' />
  <desc>
    <formatted-text><run>利益率</run></formatted-text>
  </desc>
</column>
```

| 属性 / 子 | 値 |
|---|---|
| `caption` | display 名 |
| `name` | XML 内 ID。`[Calculation_<id>]` 形式。複数注入時は連番で衝突回避 |
| `datatype` | `real` / `integer` / `string` / `boolean` / `date` / `datetime` |
| `role` / `type` | `measure`+`quantitative` / `dimension`+`nominal` 等 |
| `<calculation>` | `class='tableau'`、`formula` は XML escape 済みの Tableau Calc 式。属性値なので、改行とタブは文字参照（`&#10;` / `&#13;` / `&#9;`）で書く。生の改行はパーサが空白に読み替え、`//` コメントが後続の式を飲み込む |
| `<desc>`（任意） | calc 自体の説明 |

formula 内の `'` は `&apos;`、`<` は `&lt;` 等にエスケープする。日本語列名・式はそのまま UTF-8 で書ける。

## 既定集計と role（`<column>` の属性）

既定集計と role は、datasource 直下の `<column>` の属性で表す。metadata-record は触らない。

| 属性 | 値 |
|---|---|
| `aggregation` | 既定集計。実物の .tds で確かめた綴りは `Sum` / `Avg` / `Max` / `Count`。書き込むのは `Avg` だけ |
| `role` | `measure` / `dimension` |
| `type` | `quantitative` / `ordinal` / `nominal`。数値を dimension にするときは `ordinal` |

- `aggregation` 属性が無い列の既定集計は、metadata-record の `<aggregation>`（型から決まる: integer / real は `Sum`）が効く。
- `<column>` がある列は、属性だけを書き換える。`default-type`・`semantic-role` など、名前が似た別の属性には触れない。
- `<column>` が無い列は、型の既定値の殻を合成し、指定の属性だけを上書きする。

```xml
<column aggregation='Avg' datatype='real' name='[Discount]' role='measure' type='quantitative' />
<column datatype='integer' name='[Customer Key]' role='dimension' type='ordinal' />
```

- measure → dimension では `role` と `type` を同時に変える。`aggregation` 属性は残してよい（Tableau Desktop が dimension にした列にも残る）。
- この 2 つの形は、合成して Overwrite で publish し、再 DL した .tds に残ることと、Metadata API の読み取りに反映されることを確かめてある（20261213）。VizQL Data Service は、同じ属性を持つ既存の列で `defaultAggregation: AVG` と `fieldRole: DIMENSION` が読めることを確かめた。
- 下流 workbook は PDS の列をローカルに複製して持つ。PDS 側を書き換えても、サーバーに保存された workbook の定義と既存シートの表示は変わらない。

## .tds の層構造（どの層が consumer に効くか）

| 層 | consumer への効き |
|---|---|
| `<column caption>` | 全 consumer（VizQL / Workbook） |
| `<column>` 子 `<desc>` | 通常列は `get-datasource-metadata` の `description` に露出、全層で説明として見える |
| `<column>` 子 `<calculation>` | 新規 field として全層に露出（GraphQL で CalculatedField として確認可） |
| `<column datatype>` 単独変更 | Desktop UI のみの cosmetic（VizQL に届かない）→ 本 Skill では使わない |
| `<metadata-records>` | source-of-truth。サーバーが上書きするため触らない |

## 検証点（round-trip）

publish 後に再 DL した `.tds` で確認する:

1. 注入した `<desc>` の `<run>` 本文が残る（通常列・calc 列とも）
2. 注入した calc の `<column>` と `<calculation formula>` が残る
3. 書き換えた `aggregation` / `role` / `type` の属性が残る
4. `<formatted-text>/<run>` 構造が保持される

calc の登録確認は GraphQL Metadata API（`fields{ ... on CalculatedField{ name formula } }`）で行う。`get-datasource-metadata` も calc を formula / description 付きで列挙するが、カタログのインデックス反映後にしか見えないため即時検証には使わない。
