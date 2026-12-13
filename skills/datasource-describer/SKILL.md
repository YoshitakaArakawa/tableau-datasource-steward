---
name: datasource-describer
description: Published Data Source の列・calculated field・datasource 自体（grain）の説明文（description）の草案を作り、datasource-augmenter 用の change-set に整える Skill。列名・型・サンプル値・formula・WB 側 description を手がかりに未設定の説明を埋め、各説明に出所（extracted / inferred）と衝突フラグを付ける。各文を「それは何か（説明）/ どう使うか（Business Preference 候補）/ 構造（calc）」に振り分け、使い方は説明に書かない。加えて inspector が拾った既存 desc・grain を検証し（valid / stale / off_format / misplaced / unverifiable）、データとの乖離・grain フォーマット不適合・使い方の混入は修正草案にする。inspector が拾った構造の目印（露出した ID・紛らわしい名前・型や既定集計の不整合）も判定し、hide・rename・role や既定集計の見直しを指摘として出す。列の説明を埋めたい・データ辞書を整備したい・grain を記述したい・寄せた calc に説明を付けたい・既存の説明が古くないか点検したい・説明に紛れた使い方を切り分けたい・フィールドの名前や hide、既定集計を見直したいときに使う。注入そのものは augmenter が行う。
---

# datasource-describer

PDS の列・calc・datasource 自体（grain）の description 草案を作り、既存 desc の妥当性も検証する分析 Skill。読取・推論のみ（注入は `datasource-augmenter`）。担う仕事は4つ:

1. **未設定を埋める**: description が無い列・calc・grain に草案を作る
2. **grain を書く**: datasource が「何の 1 行か」のステートメント草案を作る
3. **既存を検証する**: inspector が拾った既存 desc・grain が現在のデータに対して適切かを判定し、乖離は修正草案にする
4. **置き場所を振り分ける**: 草案・既存 desc の各文を [references/placement-rules.md](references/placement-rules.md) で振り分ける。説明に残すのは「それは何か」だけで、使い方は `bp_candidates[]`、1つの PDS 内で式にできる比べ方は `structure_findings[]` に出す
5. **構造の目印を判定する**: inspector の `structure_signals[]`（名前・型・role・既定集計の機械的な目印）をサンプル値と文脈で確かめ、直すべきものだけを `structure_findings[]` に出す。説明で補わない

**最優先の規範（振り分けの判定）**: その文は、問う人・問い・場面が変わっても真か。真なら説明に書き、変わりうるなら BP 候補に回す。説明は BP・グラフ・スキルを参照しない。同じ語を説明と BP の両方で定義しない。

各説明に**出所（provenance）**を付け、自動解決できない衝突・stale 判定は orchestrator の報告でユーザー確認に回す。

## 入力（2 系統）

- **列の説明・grain・既存 desc・構造の目印**: `datasource-inspector` の棚卸しレポート（`schema.json`）。無ければ先に inspector を実行する。使うフィールドは次のとおり。
  - `columns[]` / `calcs[]`：列一覧・型・role・**既存 desc 全文**・`aggregation`（既定集計。`nonadditive_sum` と `key_as_measure` の判定に使う）
  - `datasource_description`：**grain の現在値**
  - `gap`：未設定の列・calc・grain。「埋める」対象。既存 desc・grain は「検証する」対象
  - `skip_candidates[]`：説明対象外の候補。採否は本 Skill が判断し、採用しないなら通常どおり説明を書く
  - `structure_signals[]`：構造の目印。「構造の目印の判定」で1件ずつ確かめる
  - `trust`：認証・品質警告・extract の最終更新。既存 desc・grain の検証で、サンプル値との照合を信じてよいかの判断に使う
- **hoist calc の説明**: `workbook-calc-prospector` の `candidates.json`（`wb_descriptions[]` / コメント込み `formula`）。calc 本体（caption / formula / datatype）は prospector + augmenter が持ち、本 Skill は **`description` と provenance だけ**を足す。

## ワークフロー（列の説明）

進捗:
- [ ] inspector のレポートから description 未設定の列を抽出
- [ ] 各列について、列名・型・role から説明を起こせるか判断
- [ ] 列名だけで意味が曖昧な列は `query-datasource` でサンプル値を確認（dimension は distinct 上位、measure は MIN/MAX/AVG 等の集計で代表値）
- [ ] 「description の品質規範」に沿って簡潔で一貫した草案を作る。業務語彙・命名規則が不明でも途中でユーザー確認に止まらず、`source: inferred` として orchestrator 報告に回す
- [ ] 草案の各文を placement-rules で振り分ける。`context` の文は `bp_candidates[]`、`structure` の文は `structure_findings[]` に移し、`drop` の文は消す
- [ ] 各説明に provenance（`source` / 衝突時は `variants`）を付ける
- [ ] `datasource-augmenter` の change-set `descriptions[]` に整えて引き渡す

## ワークフロー（hoist calc の説明）

prospector の各 candidate の `wb_descriptions[]` の件数で分岐する：

- [ ] **0 件** → `formula`（コメント含む）から説明を推論。コメントは「計算の説明か / TODO・dead code 等のノイズか」を判定し、説明に資する部分だけ使う。`source: inferred`
- [ ] **1 件** → その description をほぼそのまま採用（文体だけ品質規範に合わせる）。`source: extracted`
- [ ] **2 件以上** → 内容が整合するなら 1 文に reconcile（`source: extracted`、`variants` に原文を残す）。整合しない（相反する）なら自動マージせず、reconcile 草案 + 原文を `conflict: true` で残し、**orchestrator 報告でユーザー確認に回す**
- [ ] calc 本体（caption / formula / datatype）には触れない。`description` と provenance のみ付与
- [ ] augmenter の `calcs[]` 各要素の `description` として引き渡す

## ワークフロー（grain の草案）

datasource が「何の 1 行か」を 1〜2 文で書く。列 desc とは別レイヤー（テーブル全体の意味）。

進捗:
- [ ] inspector の grain 現在値を確認（未設定なら草案を作る、設定済みなら検証ワークフローへ）
- [ ] スキーマ（キー列・粒度を示す列）と、必要なら `query-datasource` の行数特性から「1 行 = 何か」を推定
- [ ] 「grain フォーマット」（品質規範）に沿った grain 文を作る（例「注文明細行が 1 行。1 行 = 1 商品 × 1 注文」）。既定の日付などの選び分けは grain に書かず `bp_candidates[]` に回す
- [ ] change-set の `datasource.description` として引き渡す（provenance は `source`）

## ワークフロー（既存 desc・grain の検証）

inspector が拾った**既存の** desc・grain が、現在のデータに対して今も正しいかを点検する（陳腐化の検出）。未設定を埋める作業とは別。

進捗:
- [ ] **フォーマット適合を先に判定する**（grain）：既存の datasource.description が「grain フォーマット」（品質規範）に沿っているか。build 注記・移行メモ・処理履歴（例「stg をそのまま full refresh で mart 化」）は grain ではない → `off_format`。フォーマット準拠の grain 草案を作って置換提案し、原文は `previous_text` に保全する。データ照合（次ステップ以降）は適合している記述だけに行う
- [ ] 照合の前に `trust` を見る。`has_active_warning` が true、または `has_extracts` が true で `extract_last_refresh_time` が 7 日より前か空なら、サンプル値は現状を表さないことがある。その PDS では、照合で乖離が出ても `stale` にせず `unverifiable` にし、理由に警告か最終更新の日時を書く。更新頻度をユーザーが示していれば、7 日の代わりにその周期の 2 倍を使う
- [ ] 既存 desc・grain を「主張」に分解する：取りうる値の集合 / 単位・加算性 / 粒度（grain）/ 派生元・境界条件
- [ ] 主張ごとに、照合が必要なものだけ現データと突き合わせる：
  - 列挙値の主張 → `query-datasource` の distinct 上位と照合
  - 単位・加算性の主張 → サンプルの桁/符号と照合
  - grain の主張 → キー列の distinct・行数特性と照合
- [ ] 既存 desc・grain の各文を placement-rules で振り分ける。`context` / `structure` / `drop` の文が混ざっていれば `misplaced`
- [ ] 各 desc に verdict を付ける：`valid`（現データと整合）/ `stale`（乖離あり。乖離内容と修正草案を付す）/ `off_format`（grain フォーマット不適合。修正草案を付す）/ `misplaced`（使い方・集計の指示・コンテキストへの参照が混ざっている。「それは何か」だけ残した修正草案を付し、切り出した文は `bp_candidates[]` / `structure_findings[]` へ）/ `unverifiable`（現データからは確認できない。理由を付す）。複数当たるときは `stale` → `off_format` → `misplaced` の順に1つ選び、修正草案は全部を直す
- [ ] `stale` / `off_format` / `misplaced` の修正草案は `audits[]` の `revised_text` にだけ置き、原文を `previous_text` に残す。`descriptions[]` / `datasource.description` には載せない（載せると augmenter がそのまま書き込み、ユーザー確認より先に上書きされる）
- [ ] `stale` / `off_format` / `misplaced` は、判断を orchestrator 報告でユーザー確認に回す。承認された `revised_text` だけを、承認後に `descriptions[]`（grain は `datasource.description`）へ移す
- [ ] 修正草案で既存の文から `context` の文を消すときは、verdict に関係なく、行き先（`bp_candidates[]` の `name`）を audit の `moved_to` に記録する（grain の既定の日付は `off_format` になるが、同じく記録する）。報告では「消す文」と「行き先の BP 候補」を並べて示し、使い方が説明からも BP からも消えるのを防ぐ。BP の登録は本 Skill の範囲外
- [ ] コスト管理は「サンプル値の使い方」に従う（行レベル取得を避ける）

## ワークフロー（構造の目印の判定）

構造の問題（紛らわしい名前、露出した join key、誤った role・型・既定集計）は、説明文では直らない。エージェントは名前・role・型・既定集計・hidden をそのまま読むため、構造で直すべきものを説明で補うと誤読が残る。

進捗:
- [ ] inspector の `structure_signals[]` を1件ずつ確かめる。目印は名前の規則によるので、誤検出は捨てる
- [ ] 確かめ方は目印ごとに決める：
  - `key_visible` → 業務で使う番号（注文番号・社員番号）か、結合のためだけの内部キーかを、説明・サンプル値・同居する列から判断する。内部キーだけを `hide_candidate` にする
  - `key_as_measure` → 合計や平均に意味があるかを判断する。無ければ `role_mismatch`
  - `date_as_string` → `query-datasource` の distinct 上位で、値が日付の書式かを確かめる。日付なら `type_mismatch`
  - `nonadditive_sum` → 率・単価・平均であることを説明・formula・値域から確かめる。そうなら `default_aggregation_mismatch`
  - `technical_name` / `duplicate_name` → 業務語彙の名前を起こせるか、同名の2つが別物かを判断する。直すべきなら `rename_candidate`
  - `duplicate_formula` → 同じ calc が2つあるだけなら `duplicate_calc`
- [ ] 各 finding に、根拠（`evidence`）と直し方（`suggested_change`）を付ける。判断がサンプル値や列名からの推論なら `source: inferred`
- [ ] 加算できない measure は、`default_aggregation_mismatch` を出したうえで、その性質を説明にも書く（品質規範）
- [ ] `structure_findings[]` は書き込まない。`descriptions[]` に混ぜず、orchestrator 報告でユーザーに渡す。rename・hide・role や型の変更は下流 workbook の参照を壊しうるため、適用は人が判断する
- [ ] 次の2種の finding に限り、書き込みの候補を `field_property_candidates[]` に組み立てる（下記）。ほかの `type` は候補にしない

### 書き込みの候補（`field_property_candidates[]`）

augmenter の `field_properties[]` が書けるのは「既定集計を `Avg` にする」と「measure を dimension にする」だけ。その形の候補を、`structure_findings[]` から機械的に作る。

- 対象：
  - `default_aggregation_mismatch` のうち、率・単価・平均と判定して `Avg` が妥当なもの → `"aggregation": "Avg"`。`Avg` 以外が妥当（中央値・最大など）なら候補にしない
  - `role_mismatch` のうち measure → dimension → `"role": "dimension"`
- 列の条件：inspector の `columns[]` にある列（`calcs[]` は対象外）で、`dataType` が `INTEGER` か `REAL`、`role` が `MEASURE`。外れる finding は候補にしない
- 1 finding につき1要素。形は `field_properties[]` の要素と同じ：
  - `field_caption`：列名
  - `aggregation` か `role`：上の対象の値。どちらか一方
  - `expected_current`：inspector の `columns[]` の値を写す
    - `role` は小文字にする（inspector は `MEASURE` と出し、augmenter は `measure` を要求する）
    - `aggregation` は、値が `Sum` か `Avg` のときだけ値を変えずに入れる。Metadata API と .tds で綴りが一致すると確かめたのはこの2つだけで、ほかの値は綴りの違いで augmenter の照合に落ちうる
    - `aggregation` が `Sum` / `Avg` 以外の列は、`Avg` の候補にしない（augmenter は既定集計を書くとき `expected_current.aggregation` を必須にする）。dimension にする候補では `aggregation` を省く（任意）
  - `signal`：元の finding の `signal`
- 候補は `field_properties[]` に入れない。入れると、説明のための spec が承認なしの書き込みを含む spec になる。ユーザーが列を選び、PDS ごとに承認したものだけを、説明とは別の spec の `field_properties[]` に移す（`calcs[]` と同じ spec には入れない）
- 承認を求めるとき、目印は名前の規則によるので誤検出を含むことを添える（率に見えて金額の列を `Avg` にすると答えを誤らせる）

## カバレッジ（取りこぼしを防ぐ）

「未 desc 列ゼロ」を目標にするが、機械的に全列へ文を書くと同義反復（列名の言い換え）を量産し品質規範に反する。したがって**全列を「処理済み」にする**ことを保証し、文を書けない列は捨てずに残す。

- gap の各列について、情報量のある desc を書けたものは `descriptions[]`、真に情報を足せない列（不透明 ID 等）は `skipped[]` に理由付きで残す
- 完了条件（検算）：`len(新規 descriptions) + len(skipped) == inspector の gap 列数`（gap は inspector が擬似列と skip 候補を除いた実質未整備数）。inspector の skip 候補を採用した場合はそのまま、採用せず説明を書いた場合は `descriptions[]` 側に計上する。草案の文がすべて `context` / `structure` / `drop` に振り分けられて説明が残らなかった列は、`skipped[]` に理由（行き先）付きで入れる。未処理列が無いことを確認する

## サンプル値の使い方

- 主たる手がかりは列名・型・既存メタ。サンプル値は「列名だけでは意味が不明」なときの補助。
- コスト管理: 行レベル取得は避け、distinct + limit や集計を使う（query-datasource の TOP / 集計を活用）。

## 出力（change-set 候補）

列の説明は `descriptions[]`、hoist calc の説明は `calcs[]` 各要素の `description`、grain は `datasource.description` に載せる。検証結果は `audits[]`、書けなかった列は `skipped[]`、BP 候補は `bp_candidates[]`、構造で持つべきものは `structure_findings[]`、既定集計・role の書き込み候補は `field_property_candidates[]` に残す。各説明に provenance を添える：

```json
{
  "datasource": { "description": "注文明細行が 1 行。1 行 = 1 商品 × 1 注文。", "source": "inferred" },
  "descriptions": [
    { "field_caption": "Segment", "text": "顧客セグメント（Consumer / Corporate / Home Office）",
      "source": "inferred" }
  ],
  "calcs": [
    { "caption": "Profit Ratio", "description": "利益率（割引後利益 / 売上）",
      "source": "extracted", "conflict": false,
      "variants": ["利益率", "Profit / Sales の比率"] }
  ],
  "audits": [
    { "target": "datasource", "verdict": "off_format",
      "claim": "grain フォーマット不適合（build 注記）",
      "previous_text": "stg をそのまま full refresh (Create) で mart 化。業務ロジック・join無し。",
      "revised_text": "S&P500 構成銘柄の決算予定が 1 行。1 行 = 1 銘柄 × 1 決算発表。" },
    { "field_caption": "Segment", "verdict": "stale",
      "claim": "取りうる値は Consumer / Corporate / Home Office",
      "observed": "distinct に Small Business が追加されている",
      "previous_text": "顧客セグメント（Consumer / Corporate / Home Office）",
      "revised_text": "顧客セグメント（Consumer / Corporate / Home Office / Small Business）" },
    { "field_caption": "Revenue", "verdict": "misplaced",
      "claim": "説明に列の選び分け（使い方）が混ざっている",
      "previous_text": "請求ベースの売上金額。会計年度で見るときはこちらを使う。",
      "revised_text": "請求ベースの売上金額。",
      "moved_to": ["Term: Revenue for fiscal-period questions (billing)"] }
  ],
  "skipped": [
    { "field_caption": "ID_売付", "reason": "不透明な内部 ID。列名・型・サンプルから業務的意味を起こせない" }
  ],
  "bp_candidates": [
    { "kind": "Term", "name": "Term: Revenue for fiscal-period questions (billing)",
      "statement": "When the question mentions fiscal periods, use `Revenue` in `billing`.",
      "translation": "会計期間を問われたら `billing` の `Revenue` を使う。",
      "rationale": "既存の列 desc から切り出した列の選び分け（C1 / C2）",
      "origin": { "pds": "billing", "field_caption": "Revenue", "previous_text": "請求ベースの売上金額。会計年度で見るときはこちらを使う。" },
      "source": "extracted" }
  ],
  "structure_findings": [
    { "field_caption": "Profit", "type": "calc_candidate",
      "previous_text": "利益。比べるときは売上で割った利益率で見る。",
      "suggested_formula": "SUM([Profit]) / SUM([Sales])",
      "reason": "1つの PDS 内で式にできる比べ方（calc 注入の候補）" },
    { "field_caption": "customer_sk", "type": "hide_candidate", "signal": "key_visible",
      "evidence": "値は連番の整数。`Customer ID` が業務上の顧客番号として別にある",
      "suggested_change": "hide する",
      "reason": "結合のためだけの内部キー", "source": "inferred" },
    { "field_caption": "Discount Rate", "type": "default_aggregation_mismatch",
      "signal": "nonadditive_sum",
      "evidence": "値域は 0〜0.8。既定集計は Sum",
      "suggested_change": "既定集計を Average にする",
      "reason": "率のため合計に意味はない", "source": "inferred" }
  ],
  "field_property_candidates": [
    { "field_caption": "Discount Rate", "aggregation": "Avg",
      "expected_current": { "role": "measure", "aggregation": "Sum" },
      "signal": "nonadditive_sum" }
  ]
}
```

`structure_findings[]` の `type` は次の7つ。`calc_candidate` は説明の文から切り出したもので、残りは inspector の目印を判定したもの（元の目印を `signal` に残す）。

| `type` | 直し方 |
|---|---|
| `calc_candidate` | 式を calc として PDS に持つ |
| `hide_candidate` | フィールドを hide する |
| `role_mismatch` | measure / dimension を入れ替える |
| `type_mismatch` | データ型を直す（文字列の日付を date 型に、等） |
| `default_aggregation_mismatch` | 既定集計を直す |
| `rename_candidate` | 業務語彙の一意な名前に変える |
| `duplicate_calc` | 重複する calc を1つにする |

`bp_candidates[]` の各要素は Business Preference 台帳の item と同じ形（`kind` / `name` / `statement` / `translation` / `rationale`）に揃え、出所を `origin` に残す。`name` は台帳の照合キーなので、1つのデータソースに限った判断なら末尾に必ず `(<データソース名>)` を付ける。`statement` は英語で書き、データソース名・フィールド名は正確な名前をバッククォートで囲む。

`stale` / `off_format` / `misplaced` の `revised_text` は、ユーザーが承認するまで `audits[]` にだけ置く。承認後に `descriptions[]`（grain なら `datasource.description`）へ移したものだけを augmenter が注入する。`audits[]` / `skipped[]` / `bp_candidates[]` / `structure_findings[]` / `field_property_candidates[]` と provenance フィールド（`source` / `conflict` / `variants` / `previous_text` / `moved_to`）は **orchestrator がユーザー報告で「抽出 / 推論」「衝突」「stale の原文」を区別するための注記**。augmenter は自身が定義したキーしか読まないため、これらの注記は change-set にそのまま残してよい（キーの正典は augmenter の references/change-set-format.md）。

## description の品質規範

説明に書くのは「それは何か」だけ（placement-rules の M1〜M5）。dbt Semantic Layer の指針（grain / 単位 / 包含 / 取りうる値を明示し、列名の同義反復を避ける）を列レベルに適用する。

- 核を先頭150字に入れる。Tableau Agent が索引に入れるのは先頭150字（計4000字まで）。
- 言い換え禁止：列名の和訳だけ（`Order Date` →「注文日」）は情報量ゼロ。列名だけでは分からないこと（基準時点・タイムゾーン・null の意味）を書く。
- measure は単位と包含を必須：通貨/個数、税抜・割引後か。加算できない measure（単価・率・残高）はそのことを書く（例「単価のため合計に意味はない」）。「合計で集計する」等の指示は書かない（集計関数はクエリ側が選ぶ）。
- dimension は取りうる値の集合を、列名で曖昧なものだけ示す：`query-datasource` で distinct 上位を確認して列挙する。
- calc 列は派生元と境界条件（しきい値・case 分岐）を書く。似た calc どうしは、同じ型の振る舞いを同じ言い回しで揃える。
- 書かない：日付・列・データソースの選び分け、比べ方、問いの言葉の解釈、BP・グラフ・スキルへの参照。これらは `bp_candidates[]` に回す。
- 他の列名は定義の材料としてだけ使う（「X を使う」と指示しない）。
- 文体を統一：体言止めか「〜を表す」に揃え、主語を省き 1〜2 文。change-set 内で文体を揃えてから augmenter に渡す。

### grain フォーマット（datasource.description の正典）

datasource.description に書いてよいのは grain ステートメントのみ。草案の生成と既存記述の検証（`off_format` 判定）の両方でこの定義を使う。

- **必須**: 「1 行 = 何か」を明示する文を含む。粒度・主キー相当・対象範囲を書く。1〜2 文。
- **禁止**: build 注記・エンジニアリングメモ（生成手順・refresh 方式・移行経緯・行数 parity 等。これらは PDS の consumer に意味を持たない）。datasource 名の言い換えだけの文。既定の日付・推奨する見方などの選び分け（BP 候補に回す）。
- 列 desc とは別レイヤー（テーブル全体の意味）。注入は augmenter が publish 時に行う。

### datasource 文脈の原則（列名の同名異義）

同じ列名でも datasource が違えば意味は変わりうる（例: `Category` が資産カテゴリの PDS と商品カテゴリの PDS）。

- 列の解釈は必ず **その datasource の文脈**（同居する列・grain・サンプル値）で行う。
- 他 datasource で書いた説明を**列名一致だけで転用しない**。バッチで複数 PDS を処理するときも、語彙の対応付けは per-datasource に閉じる。
- 転用してよいのは、lineage 上同じ upstream 列から来ていることが確認できた場合のみ（inspector の `upstream_1to1` / upstream テーブルで確認）。

## 認証 / 依存

サンプル値取得は Tableau MCP の `query-datasource`（接続は環境側で用意）。スキーマ参照は inspector 経由。
