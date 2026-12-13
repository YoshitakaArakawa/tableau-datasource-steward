---
name: datasource-inspector
description: Published Data Source のスキーマとメタデータを読み取り、整備状況（説明あり/なしの列、role、既存 calculated field、grain）を把握する読取専用 Skill。Metadata API (GraphQL) 1 クエリで列・calc・grain を一括棚卸しし、論理テーブル由来の擬似列の除外と説明対象外（hidden・定数 calc 等）の skip 候補分類まで行う。あわせて、構造を見直す候補（表示されたままの ID・重複名・型や既定集計の不整合）と、認証・品質警告・extract の鮮度も拾う。データソースの現状を棚卸ししたい、どの列に説明が無いか調べたい、calc を追加する前に既存定義を確認したい、フィールドの名前・型・既定集計に問題が無いか、認証済みかを調べたいときに使う。出力は describer / augmenter の入力になる。
---

# datasource-inspector

対象 Published Data Source (PDS) の現状を読み取り、メタデータ整備のための棚卸しレポートを作る読取専用 Skill。副作用なし。

## 読取経路

- **主経路は Metadata API (GraphQL)**。`read_schema.py` が列（name / dataType / role / 既定集計 / フォルダ / isHidden / description / upstream 1:1）・既存 calc（formula / description）・grain（datasource description）・信頼の目印（認証・品質警告・extract）を 1 クエリで返す。バッチで安定し、per-PDS の往復が無い。
- **MCP `get-datasource-metadata` は補完**。GraphQL に無い属性が必要なときだけ呼ぶ。並列呼び出しで断続的に 401 を返すことがあるため、バッチの主経路にしない。
- GraphQL は論理テーブル自体を ColumnField として数える（名前が upstream テーブル名と一致し upstream 列を持たない擬似列）。`read_schema.py` が除外して `pseudo_table_fields_excluded` に記録する。

## ワークフロー

進捗:
- [ ] `uv run ${CLAUDE_PLUGIN_ROOT}/scripts/tableau_auth.py status` で cached session を確認（`no cached session` なら先にサインインを依頼）
- [ ] 対象 PDS の LUID を確認（無ければ `list-datasources` で名前から特定）
- [ ] `read_schema.py --pds-luid <luid> --out schema.json` を実行
- [ ] 棚卸しレポートを書く：grain の現在値、説明あり/なしの列（既存 desc は**全文**）、role、既存 calc 一覧、skip 候補
- [ ] メタデータ欠落（`gap`: description 未設定の列・calc、grain 未設定）を明示
- [ ] `structure_signals[]` を目印の種類ごとに件数と該当フィールドで示し、`trust`（認証・品質警告・extract の最終更新）を添える

## 出力

`read_schema.py` の `schema.json` に以下が含まれる:

- **`datasource_description`（grain）の現在値**（None/空 = 未設定）
- `columns[]`：name / dataType / role / aggregation（既定集計）/ folderName / isHidden / **description（全文）** / upstream_1to1（source 列経路が使えるかの目印）
- `calcs[]`：name / formula / aggregation / folderName / **description（全文）**
- `trust`：`is_certified` / `has_active_warning` / `has_extracts` / `extract_last_refresh_time`
- `structure_signals[]`：構造を見直す**候補**（下表）。各要素は `signal` / `fields[]` / `reason`。対象は hidden でないフィールド
- `pseudo_table_fields_excluded[]`：分母から除外した論理テーブル擬似列
- `skip_candidates[]`：説明対象外の**候補**（hidden フィールド・定数 calc・単純エイリアス calc）。理由付き。採否は describer / ユーザーが判断する
- `gap`：description 未設定の列・calc（skip 候補は除く）、grain 未設定

| `signal` | 拾う条件 |
|---|---|
| `key_visible` | ID / key らしい名前（`order_id`、`Customer Key`、`顧客ID` 等）が表示されている |
| `key_as_measure` | ID / key らしい名前が measure になっている |
| `date_as_string` | 日付・時刻らしい名前が文字列型。語 `date` / `time` / `timestamp` / `datetime` を含む、末尾の語が `at` / `day`（`created_at`）、`日付`・`日時`・`年月`・`時刻` を含む、`日` で終わる（`曜日`・`休日`・`平日`・`祝日`・`土日` で終わるものは除く）、区切りの無い 1 語が `date` / `datetime` / `timestamp` で終わる（`ORDERDATE`。`update`・`candidate` などの英単語は除く） |
| `nonadditive_sum` | 率・単価・平均らしい名前の既定集計が Sum。語 `rate` / `ratio` / `percent` / `pct` / `avg` / `average` / `mean` / `median`、`unit price`、`%`、`率`・`割合`・`単価`・`平均` を含む |
| `technical_name` | データベースの列名そのままの snake_case（すべて小文字かすべて大文字で、`_` を 1 つ以上含み、英字を含む語が 2 つ以上ある。`FY_24` は当たらない） |
| `duplicate_name` | NFKC で互換文字をそろえ、空白・`_`・`-` を除いて大文字小文字を無視すると同名のフィールドがある |
| `duplicate_formula` | 空白と大文字小文字を除くと formula が同一の calc がある |

名前の照合は、前後の空白を除き NFKC で互換文字（全角英数・半角カナ等）をそろえてから行う（出力の `fields[]` は元の名前のまま）。英語は単語単位で照合し、区切りは空白・`_`・`-`・`.`、camelCase の境目（`conversionRate`・`SKUDate`）、日本語と英字の境目（`受注Date`）とする。語の末尾の数字は無視し（`date1`）、率・平均の語は複数形も拾う（`Rates`）。区切りの無い全大文字（`ORDERDATE`）は語に分けられないので拾わない。日本語は部分一致で照合する。`discount`・`margin` は率と金額の両方がありうるので拾わない。

`structure_signals[]` は名前の規則による目印で、誤検出を含む。inspector は拾うだけで、直すべきかは判定しない。

既存 desc・grain を**全文**で出すのは、`datasource-describer` が「未設定を埋める」だけでなく「**既存 desc が現データに対して適切か検証する**」ためにも本レポートを使うため。inspector は事実（現在値）を提示するだけで、内容の妥当性判定はしない（判定は describer）。READ 層に推論を持ち込まない。

このレポートは `datasource-describer`（説明草案・既存 desc の検証）と `datasource-augmenter`（注入）の入力になる。

## 認証 / 依存

- 主経路: OAuth（`scripts/tableau_auth.py`）+ `scripts/metadata_api.py`。依存 `tableauserverclient` / `python-dotenv` / `requests`。
- 補完: Tableau MCP。接続は環境側で用意された MCP サーバーを前提（接続の詳細は `${CLAUDE_PLUGIN_ROOT}/skills/steward/references/policies.md` の「認証と MCP」を正とする）。

## Scripts

同梱スクリプトは `uv run ${CLAUDE_SKILL_DIR}/scripts/<ファイル>` で実行する（依存はスクリプト冒頭の inline metadata から入る）。出力先（`--out` / `--out-dir`）は、呼び出し時に指定された置き場か、無ければ作業ディレクトリの `work/<yyyymmdd>_<tag>/` の下を渡す。

| スクリプト | 役割 |
|---|---|
| `scripts/read_schema.py` | Metadata API 1 クエリで列・既存 calc・grain・信頼の目印を棚卸しし、擬似列の除外、skip 候補の分類、構造の目印の列挙まで行って `schema.json` に出力 |
