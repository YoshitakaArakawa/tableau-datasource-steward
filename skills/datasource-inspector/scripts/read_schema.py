# /// script
# requires-python = ">=3.10"
# dependencies = [
#     "tableauserverclient>=0.40",
#     "python-dotenv>=1.0",
#     "requests>=2.31",
# ]
# ///
"""PDS のスキーマ棚卸しを Metadata API (GraphQL) 1 クエリで取得する。

列（name / dataType / role / aggregation（既定集計）/ folderName / isHidden /
description / upstream 1:1）・既存 calc（formula / description）・datasource
description（grain）・trust（認証・品質警告・extract の最終更新）・擬似列の除外・
skip 候補の分類・構造の目印（structure_signals）までを一括で行う。既定集計も
GraphQL の aggregation で読む。MCP get-datasource-metadata は並列呼び出しで不安定
（断続 401）なため、サンプル値の補完に限定する。

usage:
    python read_schema.py --pds-luid <luid> [--out schema.json]
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import unicodedata
from pathlib import Path

# Windows コンソール (cp932) の文字化け対策。列名照合はファイル経由が正。
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")


def _find_repo_scripts() -> Path:
    cur = Path(__file__).resolve()
    for _ in range(8):
        cur = cur.parent
        if (cur / "scripts" / "tableau_auth.py").exists():
            return cur / "scripts"
    raise RuntimeError("plugin-root scripts/ (with tableau_auth.py) not found")


sys.path.insert(0, str(_find_repo_scripts()))
from tableau_auth import signed_in_server  # noqa: E402  (OAuth or PAT)
from metadata_api import graphql  # noqa: E402

Q = """
query($l:String!){
  publishedDatasources(filter:{luid:$l}){
    name luid description
    isCertified hasActiveWarning hasExtracts extractLastRefreshTime
    upstreamTables{ name }
    fields{
      name __typename description isHidden folderName
      ... on ColumnField{
        dataType role aggregation
        upstreamColumns{ luid table{ __typename name ... on DatabaseTable { luid } } }
      }
      ... on CalculatedField{ formula dataType role aggregation }
    }
  }
}
"""

# 定数だけの formula（"1", "1.0" 等）。`Number of Records` 相当の legacy calc の目印
_CONST_FORMULA = re.compile(r"^\s*-?\d+(\.\d+)?\s*$")
# 単一フィールド参照だけの formula（"[x]"）。Prep 由来の単純エイリアス calc の目印
_ALIAS_FORMULA = re.compile(r"^\s*\[[^\]]+\]\s*$")


def classify_skip(field: dict) -> str | None:
    """説明対象から外す候補の分類。判定はしない（理由付きでフラグするだけ）。"""
    if field.get("isHidden"):
        return "hidden フィールド（consumer に見えない）"
    formula = field.get("formula")
    if formula is not None:
        if _CONST_FORMULA.match(formula):
            return f"定数 calc（formula={formula.strip()!r}。Number of Records 相当の legacy）"
        if _ALIAS_FORMULA.match(formula):
            return f"単純エイリアス calc（formula={formula.strip()!r}。派生元の列で説明すべき）"
    return None


# --- 構造の目印（structure_signals） -------------------------------------------
# 名前・型・role・既定集計から機械的に拾える「構造を見直す候補」。判定はしない。
# 末尾が ID / key を示す語（order_id, Customer Key, userId, 顧客ID 等）
_KEY_NAME_CAMEL = re.compile(r"[a-z0-9]I[Dd]$|[^\x00-\x7f]ID$")
_KEY_NAME_WORD = re.compile(r"(?:^|[\s_\-])(?:id|key|sk|pk|fk|guid|uuid|luid)$", re.I)
# 英語の語は単語単位で照合する。区切りは空白・`_`・`-`・`.` と camelCase の境目
# （conversionRate → conversion rate）。部分一致にすると Generated・Corporate・
# Sentiment・Runtime 等で誤検出する。日本語は部分一致のまま。
_CAMEL_BOUNDARY = re.compile(
    r"(?<=[a-z0-9])(?=[A-Z])"            # orderDate → order Date
    r"|(?<=[A-Z])(?=[A-Z][a-z])"         # SKUDate → SKU Date
    r"|(?<=[^\x00-\x7f])(?=[A-Za-z])"    # 受注Date → 受注 Date
    r"|(?<=[A-Za-z0-9])(?=[^\x00-\x7f])")
_TRAILING_DIGITS = re.compile(r"\d+$")
_WORD_SEP = re.compile(r"[\s_\-.]+")
# 日付・時刻を示す名前。語 date / time / timestamp / datetime を含むか、末尾の語が
# at / day（created_at, Order Day）。on・month・year は文字列でも正当なので拾わない
_DATE_WORDS = {"date", "time", "timestamp", "datetime"}
_DATE_LAST_WORDS = {"at", "day"}
_DATE_NAME_JA = re.compile(r"日付|日時|年月|時刻")
# 「日」で終わるが日付ではない名前（区分・フラグ）。末尾一致の例外にする
_NOT_DATE_SUFFIX_JA = ("曜日", "休日", "平日", "祝日", "土日")
# 区切りの無い 1 語（ORDERDATE / orderdate）の末尾。time は Runtime・Lifetime と
# 紛れるので入れない。date で終わる普通の英単語は除く
_DATE_SOLID_SUFFIX = re.compile(r"[a-z](?:date|datetime|timestamp)$")
_NOT_DATE_SOLID = {"update", "validate", "candidate", "mandate", "consolidate",
                   "accommodate", "liquidate", "invalidate", "outdate"}
# 合計に意味が無い measure を示す名前（率・単価・平均）。price は unit price だけ
# （Total Price・Extended Price は金額）。discount・margin は率と金額の両方があるので拾わない
_NONADDITIVE_WORDS = {"rate", "ratio", "percent", "percentage", "pct", "avg", "average",
                      "mean", "median"}
# 複数形で拾う語（means は「手段」と紛れるので入れない）
_NONADDITIVE_PLURALS = {"rates", "ratios", "percentages", "averages"}
_NONADDITIVE_NAME_JA = re.compile(r"率|割合|単価|平均")
# データベースの列名そのままの snake_case（order_date / ORDER_DATE）。英字を含む語が
# 2 つ以上あるものに限る（FY_24・Q1_2024 は略語 + 番号で、列名そのままとは言えない）
_SNAKE_NAME = re.compile(r"^(?:[a-z0-9]+(?:_[a-z0-9]+)+|[A-Z0-9]+(?:_[A-Z0-9]+)+)$")


def _is_snake_name(name: str) -> bool:
    if not _SNAKE_NAME.match(name):
        return False
    return sum(1 for seg in name.split("_") if re.search(r"[A-Za-z]", seg)) >= 2


def _match_name(name: str) -> str:
    """照合用の名前。前後の空白を除き、NFKC で全角英数を半角にそろえる。"""
    return unicodedata.normalize("NFKC", name).strip()


def _words(name: str) -> list[str]:
    """名前を小文字の語に分ける。語の末尾の数字は落とす（date1 → date）。"""
    parts = _WORD_SEP.split(_CAMEL_BOUNDARY.sub(" ", name).casefold())
    return [w for w in (_TRAILING_DIGITS.sub("", p) for p in parts) if w]


def _is_key_name(name: str) -> bool:
    return bool(_KEY_NAME_WORD.search(name) or _KEY_NAME_CAMEL.search(name))


def _is_date_name(name: str) -> bool:
    if _DATE_NAME_JA.search(name) or (
            name.endswith("日") and not name.endswith(_NOT_DATE_SUFFIX_JA)):
        return True
    words = _words(name)
    if _DATE_WORDS.intersection(words) or (words and words[-1] in _DATE_LAST_WORDS):
        return True
    return any(_DATE_SOLID_SUFFIX.search(w) and w not in _NOT_DATE_SOLID for w in words)


def _is_nonadditive_name(name: str) -> bool:
    if "%" in name or _NONADDITIVE_NAME_JA.search(name):
        return True
    words = _words(name)
    if (_NONADDITIVE_WORDS.intersection(words) or _NONADDITIVE_PLURALS.intersection(words)
            or "unitprice" in words):
        return True
    return any(a == "unit" and b == "price" for a, b in zip(words, words[1:]))


def _norm_name(name: str) -> str:
    return re.sub(r"[\s_\-]+", "", _match_name(name)).casefold()


def _norm_formula(formula: str) -> str:
    return re.sub(r"\s+", "", formula).casefold()


def structure_signals(fields: list[dict]) -> list[dict]:
    """構造を見直す候補を、理由付きで列挙する。判定はしない。

    対象は consumer に見えるフィールド（hidden を除く）。名前の規則による目印なので
    誤検出を含む。採否はサンプル値と文脈を見られる側が決める。
    """
    visible = [f for f in fields if not f.get("isHidden")]
    out: list[dict] = []

    by_name: dict[str, list[str]] = {}
    for f in visible:
        by_name.setdefault(_norm_name(f["name"]), []).append(f["name"])
    for names in by_name.values():
        if len(names) > 1:
            out.append({"signal": "duplicate_name", "fields": sorted(names),
                        "reason": "全角英数を半角にそろえ、空白・_・- を除いて大文字小文字を無視すると同名"})

    by_formula: dict[str, list[str]] = {}
    for f in visible:
        if f.get("formula"):
            by_formula.setdefault(_norm_formula(f["formula"]), []).append(f["name"])
    for names in by_formula.values():
        if len(names) > 1:
            out.append({"signal": "duplicate_formula", "fields": sorted(names),
                        "reason": "空白と大文字小文字を除くと formula が同一"})

    for f in visible:
        name, role = f["name"], (f.get("role") or "").upper()
        dtype = (f.get("dataType") or "").upper()
        agg = (f.get("aggregation") or "").casefold()
        key = _match_name(name)  # 照合用。出力の fields は元の名前のまま
        if _is_key_name(key):
            if role == "MEASURE":
                out.append({"signal": "key_as_measure", "fields": [name],
                            "reason": f"ID / key らしい名前が measure（既定集計 {f.get('aggregation')!r}）"})
            else:
                out.append({"signal": "key_visible", "fields": [name],
                            "reason": "ID / key らしい名前が表示されている"})
        if dtype == "STRING" and _is_date_name(key):
            out.append({"signal": "date_as_string", "fields": [name],
                        "reason": "日付・時刻らしい名前が文字列型"})
        if role == "MEASURE" and agg == "sum" and _is_nonadditive_name(key):
            out.append({"signal": "nonadditive_sum", "fields": [name],
                        "reason": "率・単価・平均らしい名前の既定集計が Sum"})
        if _is_snake_name(key):
            out.append({"signal": "technical_name", "fields": [name],
                        "reason": "データベースの列名そのままの snake_case（小文字か大文字）"})
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--pds-luid", required=True)
    ap.add_argument("--out")
    args = ap.parse_args()

    with signed_in_server() as server:
        res = graphql(server, Q, {"l": args.pds_luid})["publishedDatasources"]
    if not res:
        raise SystemExit(f"PDS not found: {args.pds_luid}")
    ds = res[0]
    table_names = {t["name"] for t in ds.get("upstreamTables") or []}

    columns, calcs, pseudo, skip_candidates = [], [], [], []
    for f in ds["fields"]:
        # GraphQL は論理テーブル自体を ColumnField として数える。dataType=TABLE が
        # 確定的な目印（Custom SQL は upstreamTables が空で名前一致が効かない）。
        # 名前一致 + upstream 列なしは従来規則のフォールバック。実列ではないので除外。
        ups = f.get("upstreamColumns")
        if (f["__typename"] == "ColumnField" and not ups
                and (f.get("dataType") == "TABLE" or f["name"] in table_names)):
            pseudo.append(f["name"])
            continue
        skip = classify_skip(f)
        if skip:
            skip_candidates.append({"name": f["name"], "type": f["__typename"],
                                    "reason": skip})
        entry = {"name": f["name"], "dataType": f.get("dataType"),
                 "role": f.get("role"), "isHidden": f.get("isHidden"),
                 "aggregation": f.get("aggregation"),
                 "folderName": f.get("folderName") or None,
                 "description": f.get("description") or None}
        if f["__typename"] == "CalculatedField":
            calcs.append({**entry, "formula": f.get("formula")})
        elif f["__typename"] == "ColumnField":
            one = (ups or [None])[0] if len(ups or []) == 1 else None
            t = (one or {}).get("table") or {}
            columns.append({**entry, "upstream_1to1": bool(one),
                            "upstream_table": t.get("name")})
        else:  # SetField / GroupField / HierarchyField / BinField 等
            columns.append({**entry, "field_type": f["__typename"]})

    skip_names = {s["name"] for s in skip_candidates}
    gap = {
        "grain_missing": not (ds.get("description") or "").strip(),
        "undescribed_columns": sorted(c["name"] for c in columns
                                      if not c["description"] and c["name"] not in skip_names),
        "undescribed_calcs": sorted(c["name"] for c in calcs
                                    if not c["description"] and c["name"] not in skip_names),
    }
    out = {
        "pds_name": ds["name"], "pds_luid": ds["luid"],
        "datasource_description": ds.get("description"),  # grain（None/空 = 未設定）
        "column_count": len(columns), "calc_count": len(calcs),
        "columns": columns, "calcs": calcs,
        "pseudo_table_fields_excluded": pseudo,
        "skip_candidates": skip_candidates,
        "gap": gap,
        # 信頼の目印（事実のみ）。認証・品質警告・extract の鮮度
        "trust": {
            "is_certified": ds.get("isCertified"),
            "has_active_warning": ds.get("hasActiveWarning"),
            "has_extracts": ds.get("hasExtracts"),
            "extract_last_refresh_time": ds.get("extractLastRefreshTime"),
        },
        "structure_signals": structure_signals(columns + calcs),
    }
    if args.out:
        p = Path(args.out)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(out, indent=2, ensure_ascii=False), encoding="utf-8")
    summary = {k: out[k] for k in ("pds_name", "column_count", "calc_count")}
    summary["undescribed"] = (len(gap["undescribed_columns"]), len(gap["undescribed_calcs"]))
    summary["grain_missing"] = gap["grain_missing"]
    summary["structure_signals"] = len(out["structure_signals"])
    summary["is_certified"] = out["trust"]["is_certified"]
    print("RESULT_JSON:", json.dumps(summary, ensure_ascii=False))


if __name__ == "__main__":
    main()
