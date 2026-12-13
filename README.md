# tableau-datasource-steward

Tableau Server / Tableau Cloud の **Published Data Source (PDS)** を、組織のセマンティックレイヤーとして継続メンテナンスするための Claude Code プラグインです。列の説明・粒度（grain）・計算フィールドといったメタデータの整備を、プラグインの Skill 群が Tableau API 経由で肩代わりします。どのプロジェクトからでも、インストールすれば同じ Skill を呼べます。

できることは大きく 3 つです。

- **メタデータ整備バッチ**: 説明の無い列や、現データと合わなくなった既存説明を検出し、草案を生成して PDS に一括反映する。反映後は、ライブカタログを読み直した HTML レポートで「実際に何が入ったか」を網羅確認できる
- **計算フィールドの集約（hoist）**: 複数 workbook に重複するローカル計算フィールドを検出して PDS へ寄せ、説明も付けた上で、下流 workbook を書き換えて前後の view 描画を並置比較する
- **Tableau Knowledge の整備と点検**: 「どう使うか」の決まり（Business Preference）を台帳で管理して Knowledge に同期し、データソースの改名・削除で BP の参照が切れていないかを点検する

## 背景

Tableau の Published Data Source は、実質的に組織のセマンティックレイヤーとして機能します。次を保持するためです。

- 指標（計算フィールド）の定義
- Dimension / Measure の区別
- 各列の意味（説明・デフォルト集計などのメタデータ）

> "A published data source is the closest equivalent Tableau has to a semantic layer or semantic model."
>
> — [Understanding Salesforce and Data Cloud Terms — Tableau Help](https://help.tableau.com/current/online/en-us/tableau_next_sf_datacloud_terms.htm)

しかし、このメタデータを人間が手作業で保守し続けるのは大変です。データソースが増え、列が増えるほど破綻します。そこを API で自動化・支援するのが本リポジトリのゴールです。

## ワークフロー

### メタデータ整備バッチ

対象範囲（project / PDS 名）を指定すると自走するバッチです。検索や AI エージェント（MCP / VizQL Data Service）が参照する description を整備し、データソースの発見性を上げます。

1. **コスト見積もり**: `scripts/batch_augment.py estimate` が対象範囲の作業量（in-place で埋まる数 / republish が必要な数 / extract 総量）を先に算出します。重すぎる場合は対象の絞り直しを促します
2. **棚卸しと草案生成**: 説明の無い列、stale な既存説明、grain 未記載を検出し、各説明に出所（抽出 / 推論）を付けた change-set を作ります
3. **書き込み**: source 列の説明は Catalog に in-place で反映します（PDS を作らない・触らない）。フィールド説明・grain はゲート付きの desc-only republish で反映します（`scripts/batch_augment.py run`。進捗 manifest 付きで再開可能）
4. **レビュー面生成**: `scripts/metadata_report.py` が反映後のライブカタログを読み直し、PDS ごとの grain + 全列 description + カバレッジ集計を自己完結 HTML 1 枚に出力します。書いた spec ではなく、読み直した実物を確認できます

### 計算フィールドの集約（hoist）

下流 workbook に散らばった共通計算を PDS に集約し、説明まで一度に付けるワークフローです。

1. 下流 workbook を辿って重複計算フィールドを検出し、PDS へ寄せられるか（table calc や LOD の view 文脈依存が無いか）を分類します
2. 各計算フィールドの説明を生成し、別名の draft PDS（`…__augmented`）に注入して publish します
3. 下流 workbook を rewired 版として publish し、書き換え前後の全 view を画像レンダリングして並置比較します
4. 結果レビューと承認を経て、本番 PDS / workbook へ反映します（承認ゲートはここです）

## 構成

中核ロジックは `skills/` 配下の 6 Skill に分かれ、ルーティングと横断ポリシーは入口 Skill `steward` が担います。データは「読取・提案（副作用なし）→ change-set → write」の一方向に流れます。write は PDS 向け・workbook 向け・Knowledge 向けの 3 Skill だけです。

| Skill | 系統 | 役割 |
|---|---|---|
| `steward` | 入口 | どの Skill をどの順で使うかの判断、複数 Skill をまたぐワークフロー、承認ゲート・出力先・報告の規範 |
| `datasource-inspector` | READ | PDS の現状棚卸し（列・既存 calc・grain・説明カバレッジ）、構造を見直す候補と認証・品質警告の検出 |
| `datasource-describer` | ANALYZE | 説明草案の生成、既存説明の検証（valid / stale / misplaced）、使い方の文を BP 候補へ振り分け、構造の指摘（hide・rename・role・型・既定集計） |
| `workbook-calc-prospector` | ANALYZE | 下流 workbook の重複 calc 検出 |
| `datasource-augmenter` | WRITE | change-set の注入・publish・round-trip 検証 |
| `workbook-rewirer` | WRITE | 下流 workbook の PDS 付け替え・calc 参照差し替え・view 描画検証 |
| `knowledge-curator` | WRITE | Knowledge の Business Preference の台帳管理・同期、参照切れと二重定義の点検 |

各 Skill の詳細な責務分担は [skills/steward/SKILL.md](skills/steward/SKILL.md) の Skill マップを正とします。

共通モジュールはプラグインのルート直下の `scripts/` に置いています。

| ファイル | 役割 |
|---|---|
| `scripts/tableau_auth.py` | サインイン（既定 OAuth (PKCE)、`STEWARD_AUTH=pat` で PAT）。`status` サブコマンドで接続前チェック |
| `scripts/metadata_api.py` | Metadata API (GraphQL) クライアント。読取の主経路 |
| `scripts/batch_augment.py` | 整備バッチの orchestrator（コスト見積もり / 一括実行・再開） |
| `scripts/metadata_report.py` | 反映結果のレビュー用 HTML レポート生成（読取専用） |

## 安全設計

書き込みは対象ごとに方式を分け、破壊的操作の前だけ承認ゲートを置きます。

| 対象 | 方式 |
|---|---|
| source 列の説明 | Catalog in-place 更新（REST Update Column）。PDS を作らない・触らない。下流に `descriptionInherited` として継承される |
| PDS のフィールド説明・grain | desc-only republish。差分が説明のみであることを publish 前に XML 比較で証明し、publish 後は ID (LUID) の維持と説明の読み戻し一致（round-trip）を検証。ゲートを 1 つでも通らなければ publish しない |
| 計算フィールドの注入 | `CreateNew` で別名 draft を作る。本番反映（promote = Overwrite）は承認必須 |
| workbook の書き換え | 既定 `CreateNew` で rewired 版を作る。本番 workbook の Overwrite は承認必須 |
| Knowledge の Business Preference | Tableau MCP の `manage-knowledge-context` で作成・更新。削除は承認必須 |

draft には `…__augmented` / `…__rewired` のような接尾辞を付け、正式版と誤認されないようにします。承認ゲートの範囲や自走時の報告義務など、詳細は [skills/steward/references/policies.md](skills/steward/references/policies.md) を正とします。

## セットアップ

### 前提

- Claude Code
- [uv](https://docs.astral.sh/uv/)（Python 3.10 以上）。同梱スクリプトは `uv run` で実行し、依存（`tableauserverclient` / `python-dotenv` / `requests`）は各スクリプト冒頭の inline metadata から自動で入ります
- Tableau Server / Tableau Cloud のサイトで、Metadata API が使えること。整備の起点になる読取（inspector など）が Metadata API を使うので、実質すべての Skill の前提です
  - Tableau Cloud: Metadata API 自体に Data Management が要ります（Tableau Cloud 2026 年 10 月リリース以降。それ以前から Data Management なしで使っているサイトは 2027 年 6 月まで継続可）。したがって Cloud では Data Management が全体の前提です
  - Tableau Server: Metadata API に Data Management は不要です。ただしサーバー管理者が `tsm maintenance metadata-services enable` で有効化しておく必要があります
  - source 列の説明の書き込み（REST の Update Column）は、Cloud / Server とも Data Management が必要です
  - 出典: [Metadata API の開始方法](https://help.tableau.com/current/api/metadata_api/en-us/docs/meta_api_start.html)、[REST API の Metadata メソッド](https://help.tableau.com/current/api/rest_api/en-us/REST/rest_api_ref_metadata.htm)（20261213 確認）

### 1. プラグインを入れる

このリポジトリ自体が marketplace です。Claude Code で次を実行します。

```text
/plugin marketplace add YoshitakaArakawa/tableau-datasource-steward
/plugin install tableau-datasource-steward@tableau-datasource-steward
```

Skill は `/tableau-datasource-steward:<skill 名>` で呼べます。通常は「この project の列説明を整備して」のように依頼すれば、入口 Skill `steward` が適切な Skill にルーティングします。

### 2. 呼び出す側のプロジェクトに `.env` を置く

接続先は、Skill を使うプロジェクトの作業ディレクトリ（またはその親）にある `.env` から読みます。[.env.template](.env.template) をコピーして `SERVER` / `SITE_NAME` を実値に差し替えてください。

`.env` はそのプロジェクトの `.gitignore` に入れます。あわせて、中間成果物の既定の置き場 `work/` も入れることを勧めます。ダウンロードした `.tdsx` / `.twbx` は接続情報を含みうるためです。

```gitignore
.env
work/
```

中間成果物の置き場は、依頼のときに指定できます（例:「出力は `tmp/steward/` に置いて」）。指定がなければ、作業ディレクトリの `work/<yyyymmdd>_<tag>/` に置きます。

### 3. サインインを確かめる

サインイン方式は 2 つあり、`.env`（または環境変数）の `STEWARD_AUTH` で選びます。

| 方式 | 選び方 | 特徴 |
|---|---|---|
| OAuth（既定） | `STEWARD_AUTH` 未設定、または `oauth` | ブラウザサインイン。静的トークンを持たない |
| PAT | `STEWARD_AUTH=pat` のときだけ | REST API の公式なサインイン方式。ブラウザ不要 |

`STEWARD_PAT_NAME` / `STEWARD_PAT_VALUE` があるだけでは PAT に切り替わりません。

**OAuth** は OAuth 2.0 (Authorization Code + PKCE) のブラウザサインインです。初回の Tableau API 呼び出しでブラウザが開きます。セッションはユーザー単位のディレクトリ（Windows は `%LOCALAPPDATA%/tableau-datasource-steward`、それ以外は `~/.config/tableau-datasource-steward`）にキャッシュされ、プロジェクトやプラグインのディレクトリには書かれません。置き場所は環境変数 `STEWARD_AUTH_CACHE_DIR` で変えられます。

この OAuth フローは、[REST API の認証ドキュメント](https://help.tableau.com/current/api/rest_api/en-us/REST/rest_api_concepts_auth.htm)に載っている方式ではありません。Tableau Server では動作を確かめていません。Tableau Server で使うとき、非対話で実行するとき、OAuth フローが動かなくなったときは PAT を使ってください。

**PAT**（Personal Access Token）は、Tableau のアカウント設定で発行したトークンの名前と値を `.env` の `STEWARD_PAT_NAME` / `STEWARD_PAT_VALUE` に入れ、`STEWARD_AUTH=pat` を設定して使います。スクリプトは実行のたびにサインインし、終了時にサインアウトします。トークンもセッションもディスクにキャッシュしません。

変数名を Tableau MCP の `PAT_NAME` / `PAT_VALUE` と分けているのは、steward と MCP が同じトークンを取り違えて共有しないためです。PAT モードでは `SERVER` が `https://` で始まっていないと拒否します（スキームなしも拒否します）。PAT の値を平文で送らないためです。

> [!CAUTION]
> 同じ PAT で再びサインインすると、Tableau は前のセッションを無効にします。
> - steward には、Tableau MCP が使う PAT とは**別のトークン**を発行して使ってください。同じトークンだと、steward と MCP が互いのセッションを切り合います。
> - steward を並行実行するときは、実行ごとに別の PAT を使ってください。

Connected App / Unified Access Token の JWT サインインは実装していません。

接続状態は、Claude に「steward の準備を確認して」と頼むと `tableau_auth.py status` で確かめます。出力の `mode:` が使われる方式です。PAT のときは実際にサインインとサインアウトをして確かめます。

### 4. Tableau MCP（読取系の一部で併用）

サンプル値の取得などで Tableau MCP を使います。MCP サーバーの接続設定は、利用者の Claude 環境側で用意してください（connector / user スコープ等）。project スコープで設定したい場合の例として、PAT/npx 版の `.mcp.json.template` を同梱しています（呼び出す側のプロジェクトに `.mcp.json` としてコピーして実値を差し替え、`.gitignore` に入れてください）。

Skill 側が前提にするのは、datasource 読取ツール（`get-datasource-metadata` / `query-datasource` / `list-datasources` 等）を提供する MCP サーバーが利用可能であることだけです。Knowledge の整備には、Knowledge ツール（`inspect-knowledge-context` / `manage-knowledge-context` / `query-knowledge-context`）と Tableau+ が要ります。ツールは基底名で参照するため、サーバー名には依存しません。

## 開発

このリポジトリを直して試すときは、ローカルのソースをプラグインとして読み込みます。

```sh
claude --plugin-dir .
```

開発時の規約（ディレクトリ構成、Skill の書き方、検証コマンド）は [.claude/CLAUDE.md](.claude/CLAUDE.md) にあります。

## スコープと命名

対象は Tableau Server / Tableau Cloud の Published Data Source です。古典的な Tableau Data Model（logical / physical layer を持つ `.tds` / `.tdsx` 系）が射程です。

Tableau Next / Data 360 の「Tableau Semantics」「Semantic Model」は対象外です。これは Salesforce のブランド製品名で、別系統の API・オブジェクトモデルを持ちます。リポジトリ名に semantic を使わず **datasource-steward**（datasource を継続して手入れする番人）としたのは、このブランド衝突を避けるためです。対象が Published Data Source であることが、名前だけで分かるようにする意図もあります。

## ライセンス

MIT
