---
purpose: steward の横断ポリシー（メタデータとコンテキストの分離、書き込み方式と承認、認証と MCP の前提）
note: 承認ゲートの要点は SKILL.md の「最優先の規範」、置き場所の判定表は datasource-describer の references/placement-rules.md を正とする。この文書はその背景と対応表を持つ
---

# 横断ポリシー

## 目次
- メタデータとコンテキストを分ける
- 書き込み方式と承認
- 認証と MCP

## メタデータとコンテキストを分ける

| 層 | 答える問い | 置き場 |
|---|---|---|
| メタデータ層 | それは何か | PDS の構造（calc・名前・関係）と説明（列・calc・grain） |
| コンテキスト層 | どう使うか | 組織で共有する決まりは Tableau Knowledge の Business Preference（BP）。データに依らないエージェントの作法はスキル |

1. **判定**: その文は、問う人・問い・場面が変わっても真か。真ならメタデータ、変わりうるならコンテキスト。
2. **依存は一方向**: コンテキストはメタデータを名前で参照してよい。メタデータはコンテキストを参照しない。
3. **一か所で定義する**: 同じ語を両方の層で定義しない。

置き場所の優先順は **構造 → 説明 → 例 → 文の指示（BP）**。この規範は Tableau 公式（説明に典型的な使い方も書く）より厳しい。説明だけを読むエージェントに使い方が届かない代償は、構造を先にすることで小さくする。

構造のうち書き込むのは、calc と、数値の物理列の 2 つの属性（既定集計を `Avg` にする、measure を dimension にする）だけ。後者は PDS ごとに承認を得てから書く（下表）。名前・hide・型・dimension → measure・それ以外の既定集計は書き込まない。rename・hide・型の変更は、下流 workbook の参照を壊しうるため。ただしエージェントはこれらをそのまま読む（VizQL Data Service の read-metadata は、名前・role・型・既定集計・説明を返し、hidden のフィールドは既定で返さない）。そのため、誤りは監査で指摘する（inspector の `structure_signals[]` → describer の `structure_findings[]`）。書き込まない種類の適用は、人が Tableau Desktop か Web 編集で行う。監査は下流 workbook での使用を確かめないので、報告でそのことを明記し、適用の前に下流 workbook を確かめるよう伝える。

既定集計と role を書き換えても、既存の workbook のシートは変わらない（シートは pill ごとに集計を持ち、workbook は列の定義を自分の中に複製して持つ）。変わるのは、新しく列を置いたときの集計と、エージェントが読む既定集計・role。名前の規則による目印は誤検出を含むので、指摘を機械的に全件書かない。ユーザーが列ごとに選んだものだけを書く。加算できない measure は、既定集計を指摘したうえで、その性質を説明にも書く。

## 書き込み方式と承認

前提は経路ごとに違う。source 列の説明（REST Update Column）は Data Management が要る。.tds 編集 + republish は Data Management を要しない。ただし、どの経路も読取と検証に Metadata API を使うので、Tableau Cloud では Data Management、Tableau Server では管理者による Metadata API の有効化が要る。

| 対象 | 方式 | 承認 |
|---|---|---|
| source 列の説明 | Catalog in-place（REST Update Column）。PDS を作らない・触らない。全下流に `descriptionInherited` として継承 | 自走可（バッチ宣言に含める）。rollback は元値の逆適用 |
| PDS の field desc・grain | **desc-only Overwrite**（`calcs` も `field_properties` も含まない spec のみ。preflight + XML diff ゲート + LUID 検証を通過したときだけ publish） | **バッチ宣言 1 回**で自走可。per-PDS の事前確認は置かない。rollback は `--rollback` |
| calc 注入 | `CreateNew` で別名 draft（例 `…__augmented`）を作る。draft の preflight は止めずに warnings を返す（埋め込み資格情報を引き継がない等） | draft 作成は自走可。warnings は事後報告に含める。本番反映（promote）は承認必須で、承認後も preflight の block で機械的に止まる |
| 数値列の既定集計・role（`field_properties`） | Overwrite。preflight + XML diff ゲート（指定した列の指定した属性だけの変更を証明）+ `expected_current` の照合 + LUID 検証 | **PDS ごとに承認必須**。対象列・現在値・変更後の値・根拠の目印・対象列を使う下流のシートと workbook の件数を示す。承認は spec の内容のハッシュで結びつける: フラグなしの実行が止まって出すハッシュ（`approval.required_hash`）を、承認後に `--approve-field-properties <hash>` で渡す。無い・承認の後に spec が変わった（不一致）ときはスクリプトが publish の前に止める。下流の件数は止める条件にしない（読めなければ未確認と報告する）。集計済みの extract は検出しないので、extract の PDS は承認の前に人が確かめる。バッチでは自走しない。`CreateNew` の draft は自走可だが、下流は draft を見ないので効果の確認用。rollback は `--rollback` |
| 内容変更を伴う Overwrite（promote 含む） | 破壊的（下流 workbook を巻き込みうる） | **明示要求 + 影響の提示 + ユーザー承認** |
| workbook（rewirer） | 既定 `CreateNew`（rewired 版）。本番 WB の Overwrite は破壊的 | draft 作成は自走可。本番 Overwrite は承認必須 |
| Knowledge の BP | Tableau MCP `manage-knowledge-context` のみ。draft は無く、書いた時点で全員に効く | create / update はバッチ宣言 1 回で自走可。ただし点検（参照切れ）で error / unknown が 0 件の項目に限る（機械ゲート）。書き込み前のスナップショットを取り消しの基準として保存し、事後報告に contextId と取り消し手順を載せる。delete は対象を示して承認必須 |

desc-only Overwrite が準非破壊と言えるのは、人間の目視承認を機械証明に置き換えているため。差分が `<desc>` に限られることを publish 前に XML 比較で証明し、LUID 維持・grain 継承・round-trip を事後検証する。ゲートを 1 つでも通らなければ publish しない。

削除は `skills/datasource-augmenter/scripts/cleanup_drafts.py`（name 接尾辞 ∧ project の二重ガード、dry-run 既定）を標準手段とする。自走時も draft と分かる命名（例 `…__augmented`、`…__rewired`）を使い、第三者が正式版と誤認しないようにする。

## 認証と MCP

- Tableau API は `scripts/tableau_auth.py` の `signed_in_server()` で叩く。`.env` は呼び出し側の作業ディレクトリから親へたどって探す。
- サインイン方式は `STEWARD_AUTH`（`oauth` | `pat`）で選ぶ。PAT は `STEWARD_AUTH=pat` のときだけ使い、未設定なら `STEWARD_PAT_NAME` / `STEWARD_PAT_VALUE` があっても `oauth` になる。どちらが効いているかは `tableau_auth.py status` の `mode:` で確かめる。
  - **OAuth（既定）**: PKCE のブラウザサインイン。REST API の文書化された方式ではなく、Tableau Server では未検証。セッションのキャッシュはユーザー単位のディレクトリ（Windows は `%LOCALAPPDATA%/tableau-datasource-steward`、それ以外は `~/.config/tableau-datasource-steward`、`STEWARD_AUTH_CACHE_DIR` で上書き可）に置く。
  - **PAT**: REST API の公式なサインイン方式。Tableau Server・非対話の実行・OAuth が動かないときに使う。実行ごとにサインインし、終了時にサインアウトする。トークンもセッションもキャッシュしない。`SERVER` が `https://` で始まらないと拒否する。
  - 変数名を Tableau MCP の `PAT_NAME` / `PAT_VALUE` と分けているのは、steward と MCP が同じトークンを取り違えて共有しないため。
  - 同じ PAT で再サインインすると前のセッションが無効になる。steward の PAT は Tableau MCP が使う PAT と別のトークンにする（同じだと互いのセッションを切り合う）。steward を並行実行するなら、実行ごとに別の PAT を使う。
  - JWT（Connected App / Unified Access Token）は未実装。
- PAT の値・セッショントークンを出力・ログ・成果物に書かない。
- 読取の主経路は Metadata API GraphQL（`scripts/metadata_api.py`）。列メタ・既存 calc・grain・lineage を一括で安定して読める。
- Tableau MCP はサンプル値取得（`query-datasource`）と、GraphQL に無い属性の補完に使う。並列呼び出しで断続 401 を返すため、バッチの主経路にしない。
- **Knowledge の読み書きは Tableau MCP だけで行う**（`inspect-knowledge-context` / `manage-knowledge-context` / `query-knowledge-context`。Tableau+ が要る）。
- MCP サーバーの用意（接続方式・認証）は利用者の Claude 環境側の責務。datasource 読取ツール（`get-datasource-metadata` / `query-datasource` / `list-datasources` 等）を提供する MCP サーバーが利用可能であることを前提にする。ツールはサーバー名 prefix ではなく tool 名（基底名）で参照する。
