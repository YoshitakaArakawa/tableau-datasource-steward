# /// script
# requires-python = ">=3.10"
# dependencies = [
#     "tableauserverclient>=0.40",
#     "python-dotenv>=1.0",
#     "requests>=2.31",
# ]
# ///
"""Augment a Published Data Source: inject field descriptions and calculated fields,
then publish (CreateNew by default) and verify via round-trip.

Reads a change-set spec (JSON), downloads the source PDS, edits its .tds XML
(newline-agnostic; .tds may use CRLF), republishes, re-downloads and checks that
the edits survived. Publishing defaults to CreateNew (a new datasource); Overwrite
is destructive and must be requested explicitly.

usage:
    python augment_datasource.py --spec spec.json --out-dir <dir>
    # field_properties を含む Overwrite。フラグなしの実行が止まって result.json の
    # approval.required_hash に出すハッシュを、承認を得た後に渡す
    python augment_datasource.py --spec spec.json --out-dir <dir> --approve-field-properties <sha256>
    # out-dir の original.tdsx で元 PDS を巻き戻す
    python augment_datasource.py --spec spec.json --out-dir <dir> --rollback

Auth: OAuth or PAT (scripts/tableau_auth.py, signed_in_server()). Spec format:
    references/change-set-format.md
XML edit format:
    references/tds-edit-format.md
"""
from __future__ import annotations

import argparse
import difflib
import hashlib
import html
import json
import re
import sys
import time
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

# Windows コンソール (cp932) は日本語フィールド名を化けさせ、RESULT_JSON の照合を壊す。
# フィールド名の照合はファイル経由が正だが、stdout/stderr も UTF-8 に固定する。
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")


# --- locate shared modules in the plugin-root scripts/ directory -----------------
def _find_repo_scripts() -> Path:
    cur = Path(__file__).resolve()
    for _ in range(8):
        cur = cur.parent
        cand = cur / "scripts" / "tableau_auth.py"
        if cand.exists():
            return cand.parent
    raise RuntimeError("plugin-root scripts/ (with tableau_auth.py) not found")


sys.path.insert(0, str(_find_repo_scripts()))
import requests  # noqa: E402
import tableauserverclient as TSC  # noqa: E402
from tableau_auth import signed_in_server  # noqa: E402  (OAuth or PAT)
from metadata_api import graphql  # noqa: E402
from rest_api import rest_get_all  # noqa: E402

# Tableau Desktop の慣例に合わせた calc の opaque id プレフィックス
CALC_NAME_PREFIX = "[Calculation_steward_"


# --- .tdsx / .tds io -----------------------------------------------------------
def read_tds(tdsx: Path):
    z = zipfile.ZipFile(tdsx)
    tds_name = next(n for n in z.namelist() if n.endswith(".tds"))
    return tds_name, z.read(tds_name).decode("utf-8"), z


def write_tdsx(src_zip, tds_name: str, new_txt: str, out_path: Path):
    with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as zo:
        for item in src_zip.infolist():
            data = src_zip.read(item.filename)
            if item.filename == tds_name:
                data = new_txt.encode("utf-8")
            zo.writestr(item, data)


# --- XML edits (newline-agnostic) ----------------------------------------------
def _xml_escape(text: str) -> str:
    # XML attribute / text escaping incl. single quote (attrs use single quotes)
    return (text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                .replace("'", "&apos;").replace('"', "&quot;"))


def _xml_attr_escape(text: str) -> str:
    """属性値用の escape。改行とタブを文字参照にする。

    XML パーサは属性値の生の改行・タブを空白に正規化する。複数行の formula を
    そのまま属性に入れると 1 行につながり、`//` コメントが後続の式まで飲み込む。
    文字参照（&#10; 等）にすれば正規化されず、改行のまま読まれる。
    """
    return (_xml_escape(text).replace("\r", "&#13;").replace("\n", "&#10;")
            .replace("\t", "&#9;"))


def _desc_block(text: str, indent: str = "  ") -> str:
    return (f"\n{indent}  <desc>\n{indent}    <formatted-text>\n"
            f"{indent}      <run>{_xml_escape(text)}</run>\n"
            f"{indent}    </formatted-text>\n{indent}  </desc>\n{indent}")


def _column_attr_pattern(field_name: str) -> str:
    """Match a datasource-level <column> by display name.

    A column carries `caption='X'` only when its display name differs from its
    internal `name`; when they are equal, only `name='[X]'` is present. Match either.
    """
    esc = re.escape(_xml_escape(field_name))
    return rf"<column\b[^>]*\b(?:caption='{esc}'|name='\[{esc}\]')[^>]*?"


# datatype（属性） / role / type は datatype から導出
# <column> を合成してよい型。これ以外（spatial・table・未知の型）は既定の role / type を
# 確かめていないので、合成しない
_SYNTH_DATATYPES = ("string", "boolean", "integer", "real", "date", "datetime")


def _column_default_role_type(datatype: str) -> tuple[str, str]:
    """datasource 直下に <column> を持たない列の、role / type の既定値。

    desc を載せるために <column> を合成するとき、この値で書く。既定と違う値を書くと、
    説明を足しただけのつもりで列の分類を変えてしまう。date / datetime の既定は
    ordinal（サイト全体の Metadata API の dataCategory で 20261213 実測）。
    _SYNTH_DATATYPES の型にだけ使う。
    """
    if datatype in ("integer", "real"):
        return "measure", "quantitative"
    if datatype in ("date", "datetime"):
        return "dimension", "ordinal"
    return "dimension", "nominal"


def _role_type(datatype: str) -> tuple[str, str]:
    """calc の role / type を spec が省いたときの導出（数値 → measure / quantitative）。"""
    if datatype in ("integer", "real"):
        return "measure", "quantitative"
    return "dimension", "nominal"


# 合成した <column> が持ってよい属性（desc を載せる殻）
_SYNTH_ATTRS = {"caption", "datatype", "name", "role", "type"}


def _metadata_columns(txt: str) -> list[dict]:
    """metadata-records（class='column'）を出現順に読む。名前は XML escape を戻した値。

    local_id は local-name から外側の [] を外したもの。列の表示名でもある
    （datasource 直下に caption 付きの <column> が無い限り）。
    """
    out = []
    for m in re.finditer(r"<metadata-record class='column'>(.*?)</metadata-record>", txt, re.S):
        body = m.group(1)
        rn = re.search(r"<remote-name>(.*?)</remote-name>", body, re.S)
        ln = re.search(r"<local-name>\[(.*?)\]</local-name>", body, re.S)
        lt = re.search(r"<local-type>(.*?)</local-type>", body, re.S)
        ag = re.search(r"<aggregation>(.*?)</aggregation>", body, re.S)
        out.append({"remote": html.unescape(rn.group(1)) if rn else None,
                    "local_id": html.unescape(ln.group(1)) if ln else None,
                    "datatype": lt.group(1).strip() if lt else None,
                    "aggregation": ag.group(1).strip() if ag else None})
    return out


def _lookup_metadata_record(txt: str, field: str) -> dict | None:
    """metadata-records から、表示名（local-name）が field に一致する列メタを引く。

    datasource-level <column> が無い列に説明を付けるとき、ここから内部名と型を取り
    新規 <column> を合成する。同じ local-name が複数あれば最初の 1 件を使う（ゲートも
    同じ規則で照合する）。remote-name では引かない: remote-name だけが一致する列に
    caption=field を付けると、その列の表示名を書き換えてしまう。
    """
    for rec in _metadata_columns(txt):
        if rec["local_id"] is not None and rec["local_id"] == field:
            return rec
    return None


def _remote_only_matches(txt: str, field: str) -> list[str]:
    """remote-name だけが field に一致する列の表示名（エラーの案内用）。"""
    return [r["local_id"] for r in _metadata_columns(txt)
            if r["remote"] == field and r["local_id"] not in (None, field)]


def _insert_at_datasource_level(txt: str, block: str) -> str:
    """<aliases .../> 直後（無ければ </connection> 直後）に block を挿入（改行非依存）。"""
    anchor = "<aliases enabled='yes' />"
    if anchor in txt:
        return txt.replace(anchor, anchor + "\n" + block, 1)
    m = re.search(r"</connection>", txt)
    if not m:
        raise ValueError("no <aliases> nor </connection> anchor for insertion")
    return txt[:m.end()] + "\n" + block + txt[m.end():]


def inject_description(txt: str, field_caption: str, text: str) -> str:
    """Set the <desc> on a datasource-level <column> identified by display name.

    Matches by caption='X' or name='[X]'. Handles self-closing columns and
    open columns (existing <desc> is replaced). If no datasource-level <column>
    exists for the field (common in extract-based .tds), synthesize one from the
    matching metadata-record.
    """
    base = _column_attr_pattern(field_caption)
    # self-closing: <column ... />
    m = re.search(base + r"/>", txt)
    if m:
        col = m.group(0)
        opened = col[:-2].rstrip() + ">"  # drop '/>'
        return txt.replace(col, opened + _desc_block(text) + "</column>", 1)
    # open form: <column ...> ... </column>
    m = re.search("(" + base + r">)(.*?)(</column>)", txt, re.S)
    if not m:
        # no datasource-level <column>: synthesize from metadata-record
        meta = _lookup_metadata_record(txt, field_caption)
        if not meta:
            hint = _remote_only_matches(txt, field_caption)
            raise ValueError(
                f"field not found (no <column> nor metadata-record): {field_caption!r}"
                + (f"。remote-name だけが一致する列がある。表示名で指定する: {hint}" if hint else ""))
        if meta["datatype"] not in _SYNTH_DATATYPES:
            raise ValueError(
                f"cannot synthesize <column> for {field_caption!r}: datatype "
                f"{meta['datatype']!r} は既定の role / type を確かめていない。"
                "この列の説明を spec から外す")
        role, type_ = _column_default_role_type(meta["datatype"])
        col = (f"  <column caption='{_xml_escape(field_caption)}' datatype='{meta['datatype']}' "
               f"name='[{_xml_escape(meta['local_id'])}]' role='{role}' type='{type_}'>"
               f"{_desc_block(text)}\n  </column>\n")
        return _insert_at_datasource_level(txt, col)
    open_tag, body, close = m.group(1), m.group(2), m.group(3)
    body = re.sub(r"\s*<desc>.*?</desc>", "", body, flags=re.S)  # drop existing desc
    return txt[:m.start()] + open_tag + _desc_block(text) + body.strip() + "\n  " + close + txt[m.end():]


# --- 既定集計と role（field_properties） ----------------------------------------
# 書けるのは 2 つだけ: 既定集計の変更と、measure → dimension。対象は数値の物理列。
# 既定集計の値は実物の .tds で綴りを確かめたものに限る（20261213）。
ALLOWED_AGGREGATIONS = ("Avg",)
_NUMERIC_DATATYPES = ("integer", "real")


class FieldPropertyError(ValueError):
    """field_properties の spec が不正、または対象列の現状が spec の前提と違う。"""


def validate_field_properties(spec: dict) -> list[dict]:
    """spec の field_properties を検査して返す（無ければ空）。"""
    props = spec.get("field_properties") or []
    if not props:
        return []
    if not isinstance(props, list) or not all(isinstance(p, dict) for p in props):
        raise FieldPropertyError("field_properties はオブジェクトの配列で書く")
    if spec.get("calcs"):
        raise FieldPropertyError("field_properties と calcs は同じ spec に入れない（別の spec に分ける）")
    seen: set[str] = set()
    for p in props:
        cap = p.get("field_caption")
        if not cap or not isinstance(cap, str):
            raise FieldPropertyError(f"field_properties: field_caption が無い: {p!r}")
        if cap in seen:
            raise FieldPropertyError(f"field_properties: {cap!r} が重複している")
        seen.add(cap)
        agg, role = p.get("aggregation"), p.get("role")
        if (agg is None) == (role is None):
            raise FieldPropertyError(
                f"field_properties[{cap!r}]: aggregation か role のどちらか一方だけを指定する")
        if agg is not None and agg not in ALLOWED_AGGREGATIONS:
            raise FieldPropertyError(
                f"field_properties[{cap!r}]: aggregation は {ALLOWED_AGGREGATIONS} のいずれか（{agg!r}）")
        if role is not None and role != "dimension":
            raise FieldPropertyError(
                f"field_properties[{cap!r}]: role は 'dimension' だけ（measure → dimension）")
        if "type" in p:
            raise FieldPropertyError(
                f"field_properties[{cap!r}]: type は指定しない（role に合わせてスクリプトが決める）")
        exp = p.get("expected_current")
        if not isinstance(exp, dict) or exp.get("role") not in ("measure", "dimension"):
            raise FieldPropertyError(
                f"field_properties[{cap!r}]: expected_current.role（measure / dimension）が要る")
        exp_agg = exp.get("aggregation")
        if exp_agg is not None and not isinstance(exp_agg, str):
            raise FieldPropertyError(
                f"field_properties[{cap!r}]: expected_current.aggregation は文字列で書く")
        if agg is not None and not exp_agg:
            # 既定集計を上書きするときは、上書きされる値を必ず照合する（Median や Max を
            # 意図して付けた列を、黙って Avg にしないため）
            raise FieldPropertyError(
                f"field_properties[{cap!r}]: aggregation を書くときは "
                "expected_current.aggregation（棚卸し時点の既定集計）が要る")
    return props


def field_properties_approval_hash(spec: dict, props: list[dict]) -> str:
    """承認の対象（この spec が書き込む内容のすべて）の sha256。

    承認した後に spec が変わったら、別の変更として承認し直させるために使う。
    書き込みを決めるキーだけを入れる: source_luid / mode / target / datasource.description /
    connection_credentials.oauth_username / descriptions / calcs / field_properties
    （field_caption / aggregation / role / expected_current）。報告用の注記（signal・
    provenance・audits など）は入れない。列の順は問わない（表示名で並べる）。
    """
    fp = sorted(
        ({"field_caption": p.get("field_caption"),
          "aggregation": p.get("aggregation"),
          "role": p.get("role"),
          "expected_current": {"role": (p.get("expected_current") or {}).get("role"),
                               "aggregation": (p.get("expected_current") or {}).get("aggregation")}}
         for p in props),
        key=lambda p: p["field_caption"])
    descs = sorted(({"field_caption": d.get("field_caption"), "text": d.get("text")}
                    for d in spec.get("descriptions") or []),
                   key=lambda d: (str(d["field_caption"]), str(d["text"])))
    calcs = sorted(({k: c.get(k) for k in ("caption", "formula", "datatype", "role", "type",
                                           "description")}
                    for c in spec.get("calcs") or []),
                   key=lambda c: str(c["caption"]))
    target = spec.get("target") or {}
    payload = json.dumps({
        "source_luid": spec.get("source_luid"),
        "mode": spec.get("mode", "CreateNew"),
        "target": {"new_name": target.get("new_name"), "project_id": target.get("project_id")},
        "datasource_description": (spec.get("datasource") or {}).get("description"),
        "oauth_username": (spec.get("connection_credentials") or {}).get("oauth_username"),
        "descriptions": descs,
        "calcs": calcs,
        "field_properties": fp,
    }, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def check_field_properties_approval(spec: dict, props: list[dict], mode: str,
                                    given: str | None) -> dict | None:
    """承認のハッシュを照合する。止めるべきなら理由を返す（通すなら None）。

    - Overwrite で field_properties を含むのに承認が無い → missing
    - 承認のハッシュが spec と一致しない → mismatch（モードによらない。承認した後に
      spec のどこか（field_properties に限らない）が変わった、または別の spec の
      承認を渡した）
    - field_properties が無いのに承認を渡した → no_field_properties（取り違え）
    """
    required = field_properties_approval_hash(spec, props) if props else None
    if given is not None:
        if not props:
            return {"status": "no_field_properties", "given": given, "required_hash": None}
        if given.strip().lower() != required:
            return {"status": "mismatch", "given": given, "required_hash": required}
        return None
    if props and mode == "Overwrite":
        return {"status": "missing", "given": None, "required_hash": required}
    return None


def downstream_usage(server, source_luid: str, captions: list[str]) -> dict:
    """対象列を使う下流のシート・workbook・ダッシュボードの件数を Metadata API で数える。

    報告用で、書き込みを止めない。読めない・索引に無いときは _note を返す。
    列は表示名（Metadata API の fields.name）で引く。合計は重複を除いた件数。
    """
    try:
        pubs = graphql(server,
                       "query($l:String!){publishedDatasources(filter:{luid:$l})"
                       "{fields{name downstreamSheets{luid workbook{luid}}"
                       "downstreamWorkbooks{luid} downstreamDashboards{luid}}}}",
                       {"l": source_luid}).get("publishedDatasources") or []
    except Exception as e:  # noqa: BLE001  報告用なので止めない
        return {"source_luid": source_luid,
                "_note": f"Metadata API で下流を読めなかった: {str(e)[:150]}"}
    if not pubs or not pubs[0].get("fields"):
        return {"source_luid": source_luid,
                "_note": "Metadata API の索引に無い（下流の件数は未確認）"}
    by_name: dict[str, list] = {}
    for f in pubs[0]["fields"]:
        by_name.setdefault(f.get("name"), []).append(f)
    out: dict = {"source_luid": source_luid, "fields": {}}
    sheets, wbs, dashes = set(), set(), set()
    for cap in captions:
        hits = by_name.get(cap) or []
        if len(hits) != 1:
            out["fields"][cap] = {"_note": ("Metadata API に同じ名前の列が無い" if not hits
                                            else f"同じ名前の列が {len(hits)} 件ある")}
            continue
        f = hits[0]
        s = {x["luid"] for x in f.get("downstreamSheets") or []}
        w = ({x["luid"] for x in f.get("downstreamWorkbooks") or []}
             | {(x.get("workbook") or {}).get("luid") for x in f.get("downstreamSheets") or []
                if (x.get("workbook") or {}).get("luid")})
        d = {x["luid"] for x in f.get("downstreamDashboards") or []}
        out["fields"][cap] = {"sheets": len(s), "workbooks": len(w), "dashboards": len(d)}
        sheets |= s
        wbs |= w
        dashes |= d
    out["total"] = {"sheets": len(sheets), "workbooks": len(wbs), "dashboards": len(dashes)}
    if any("_note" in v for v in out["fields"].values()):
        out["_note"] = "一部の列は下流の件数を数えられなかった（total はそれを含まない）"
    return out


def _set_attr(tag: str, key: str, value: str) -> str:
    """<column ...> の開始タグの属性を置き換える。無ければ先頭に足す。

    default-type・semantic-role のような「-key」で終わる別の属性には当てない。
    """
    pat = rf"(?<=\s){key}='[^']*'"
    if re.search(pat, tag):
        return re.sub(pat, f"{key}='{value}'", tag, count=1)
    return tag.replace("<column ", f"<column {key}='{value}' ", 1)


def _direct_columns_for(root, field: str) -> list:
    """_columns_for と同じ規則を、datasource 直下の <column> に限って当てる。"""
    cols = [c for c in root if c.tag == "column"]
    by_caption = [c for c in cols if c.get("caption") == field]
    if by_caption:
        return by_caption
    return [c for c in cols if c.get("caption") is None and c.get("name") == f"[{field}]"]


def apply_field_property(txt: str, prop: dict, orig_txt: str | None = None) -> tuple[str, dict]:
    """field_properties の 1 件を datasource 直下の <column> の属性に書く。

    <column> が無い列は、型の既定値の殻を合成して指定の属性だけを上書きする。
    戻り値は (編集後の .tds, 変更の記録)。記録は編集前の値（rollback の控え・報告用）と、
    書いた属性（set。ゲートと検証が使う）を持つ。現状が expected_current と違えば、
    監査の後に誰かが直した列なので書かない（FieldPropertyError）。
    """
    cap = prop["field_caption"]
    new = ({"aggregation": prop["aggregation"]} if prop.get("aggregation") is not None
           else {"role": "dimension", "type": "ordinal"})
    exp = prop["expected_current"]
    # 列は XML として読んで決める。datasource 直下の <column> に、検証（_columns_for）と
    # 同じ規則を当て、ちょうど 1 つに決まったときだけ、その内部名で開始タグを書き換える。
    # 表示名の文字列一致で最初の <column> を取ると、内部名が別の列の表示名と同じ
    # PDS（rename で入れ替えた列）で、指定していない列を書き換える。
    try:
        root = ET.fromstring(txt.lstrip("\ufeff"))
    except ET.ParseError as e:
        raise FieldPropertyError(f"field_properties[{cap!r}]: .tds を読めない: {e}") from e
    hits = _direct_columns_for(root, cap)
    if len(hits) > 1:
        raise FieldPropertyError(
            f"field_properties[{cap!r}]: 表示名が一致する <column> が {len(hits)} 件あり、1 つに決まらない")
    m = None
    if hits:
        col = hits[0]
        name = col.get("name") or ""
        if col.find("calculation") is not None:
            raise FieldPropertyError(f"field_properties[{cap!r}]: calc は対象外")
        tags = list(re.finditer(
            rf"<column\b[^>]*?(?<=\s)name='{re.escape(_xml_escape(name))}'[^>]*?(?=/?>)", txt))
        if len(tags) != 1:
            raise FieldPropertyError(
                f"field_properties[{cap!r}]: 内部名 {name} の <column> の開始タグが "
                f"{len(tags)} 件あり、書き換える場所が 1 つに決まらない")
        m = tags[0]
        tag = m.group(0)
        datatype, role, type_ = col.get("datatype"), col.get("role"), col.get("type")
        agg_attr = col.get("aggregation")
        # metadata-record は内部名で引く（rename した列は表示名では引けない）
        meta = next((r for r in _metadata_columns(txt) if r["local_id"] == name[1:-1]), None)
    else:
        meta = _lookup_metadata_record(txt, cap)
        if not meta:
            hint = _remote_only_matches(txt, cap)
            raise FieldPropertyError(
                f"field_properties[{cap!r}]: 列が見つからない（<column> も metadata-record も無い）"
                + (f"。remote-name だけが一致する列がある。表示名で指定する: {hint}" if hint else ""))
        datatype, agg_attr = meta["datatype"], None
        role, type_ = (_column_default_role_type(datatype)
                       if datatype in _SYNTH_DATATYPES else (None, None))
        name = f"[{meta['local_id']}]"
    if datatype not in _NUMERIC_DATATYPES:
        raise FieldPropertyError(
            f"field_properties[{cap!r}]: datatype {datatype!r} は対象外（integer / real だけ）")
    effective_agg = agg_attr or (meta or {}).get("aggregation")
    current = {"role": role, "aggregation": effective_agg}
    if exp["role"] != role or (exp.get("aggregation") is not None and effective_agg is not None
                               and exp["aggregation"].casefold() != effective_agg.casefold()):
        raise FieldPropertyError(
            f"field_properties[{cap!r}]: 現状 {current} が expected_current "
            f"{ {k: exp.get(k) for k in ('role', 'aggregation')} } と違う。棚卸しをやり直す")
    if role != "measure":
        raise FieldPropertyError(f"field_properties[{cap!r}]: measure の列だけが対象（現状 {role!r}）")
    had_column = bool(m)
    if m and orig_txt is not None:
        # 同じ実行で説明を載せるために合成した殻は「元には無かった列」として記録する
        had_column = any(c.get("name") == name for c in ET.fromstring(orig_txt.lstrip("\ufeff"))
                         if c.tag == "column")
    before = {"field_caption": cap, "name": name, "had_column": had_column, "datatype": datatype,
              "role": role, "type": type_, "aggregation": agg_attr,
              "effective_aggregation": effective_agg, "set": new}
    if m:
        new_tag = tag
        for k, v in new.items():
            new_tag = _set_attr(new_tag, k, v)
        return txt[:m.start()] + new_tag + txt[m.end():], before
    shell = {"datatype": datatype, "name": f"[{_xml_escape(meta['local_id'])}]",
             "role": role, "type": type_, **new}
    col = "  <column " + " ".join(f"{k}='{shell[k]}'" for k in sorted(shell)) + " />\n"
    return _insert_at_datasource_level(txt, col), before


def calc_block(idx: int, caption: str, formula: str, datatype: str,
               role: str, type_: str, description: str | None) -> str:
    desc = _desc_block(text=description) if description else ""
    name = f"{CALC_NAME_PREFIX}{idx}]"
    return (
        f"  <column caption='{_xml_escape(caption)}' datatype='{datatype}' "
        f"name='{name}' role='{role}' type='{type_}'>\n"
        f"    <calculation class='tableau' formula='{_xml_attr_escape(formula)}' />"
        f"{desc}\n  </column>\n"
    )


def _existing_display_names(txt: str) -> set[str]:
    """.tds 中の全 <column> の表示名を XML-escaped のまま集める。

    caption='X' があればそれが表示名。caption が無い列は name='[X]' が表示名を兼ねる
    （caption は display 名と内部名が違うときだけ存在する）。calc 列に限定しないのは、
    Tableau が同一 caption の列を区別できないため（通常列との衝突も注入不可）。
    """
    names: set[str] = set()
    for m in re.finditer(r"<column\b[^>]*>", txt):
        tag = m.group(0)
        cap = re.search(r"\bcaption='([^']*)'", tag)
        if cap:
            names.add(cap.group(1))
        else:
            name = re.search(r"\bname='\[([^']*)\]'", tag)
            if name:
                names.add(name.group(1))
    return names


def inject_calcs(txt: str, calcs: list[dict]) -> str:
    if not calcs:
        return txt
    # 冪等性ガード: promote 再実行や部分失敗後のリトライで同一 calc を重複注入しない。
    # 1 件でも衝突があれば、どの calc も注入せずに全体を止める（部分適用を作らない）。
    existing = _existing_display_names(txt)
    dup = [c["caption"] for c in calcs if _xml_escape(c["caption"]) in existing]
    if dup:
        raise SystemExit(
            "calc caption が既に PDS に存在する: "
            + ", ".join(repr(d) for d in dup)
            + "。promote / 注入済みでないか確認せよ。再実行なら該当 calc を spec から除外する。")
    # 内部名 [Calculation_steward_N] は既存最大 N の続番から振る（内部名の衝突回避）
    start = 1 + max(
        (int(n) for n in re.findall(re.escape(CALC_NAME_PREFIX) + r"(\d+)\]", txt)),
        default=0)
    blocks = ""
    for i, c in enumerate(calcs, start=start):
        role = c.get("role") or _role_type(c["datatype"])[0]
        type_ = c.get("type") or _role_type(c["datatype"])[1]
        blocks += calc_block(i, c["caption"], c["formula"], c["datatype"],
                             role, type_, c.get("description"))
    return _insert_at_datasource_level(txt, blocks)


# --- desc-only Overwrite の diff ゲートと、全モード共通の preflight ----------------
def desc_only_diff_gate(orig_txt: str, edited_txt: str,
                        property_edits: list[dict] | None = None) -> dict:
    """publish 前の機械証明: 編集差分が <desc> 関連に限られることを確認する。

    property_edits（apply_field_property の記録）を渡すと、その列の、その属性の変更
    だけを追加で許す。対象列ごとに「spec が指定した属性だけが、spec の値に変わった」
    ことを確かめたうえで、その属性を元に戻して全体を比べる（違えば property_mismatch）。
    元に <column> が無かった対象列は、型の既定値の殻に指定の属性を載せた形だけを許す。

    per-PDS の人間承認の代わりになる安全装置。両 XML から (a) すべての <desc> を除去し、
    (b) 除去後に空になった「元に存在しない <column>」（desc だけを載せるために
    metadata-record から合成した殻）を取り除いた上で、canonical XML の一致を要求する。
    一致しなければ desc 以外への変更が混入しており、publish してはならない。

    合成した殻は比較から外すので、殻そのものを別に確かめる（違えば synthesized_mismatch）:
    - datasource 直下にあること
    - 属性は caption / datatype / name / role / type だけであること
    - caption は無いか、name の表示形と同じであること（表示名を書き換えない）
    - datatype は元の metadata-record の型で、合成してよい型であること
    - role / type はその型の既定値（_column_default_role_type）であること
    """
    def _strip_desc(txt: str):
        root = ET.fromstring(txt)
        for parent in root.iter():
            for child in list(parent):
                if child.tag == "desc":
                    parent.remove(child)
        # desc 挿入は周囲の整形用空白（改行・インデント）も変える。意味を持たない
        # 空白のみのテキストノードは比較から外す（非空白テキストは厳密比較のまま）。
        for el in root.iter():
            if el.text is not None and not el.text.strip():
                el.text = None
            if el.tail is not None and not el.tail.strip():
                el.tail = None
        return root

    orig_root = _strip_desc(orig_txt)
    orig_cols = {c.get("name") for c in orig_root.iter("column")}
    edited_root = _strip_desc(edited_txt)
    synthesized = []
    mismatch = []
    local_types: dict[str, str | None] = {}
    for rec in _metadata_columns(orig_txt):  # 同名は最初の 1 件（_lookup_metadata_record と同じ）
        if rec["local_id"] is not None:
            local_types.setdefault(f"[{rec['local_id']}]", rec["datatype"])
    prop_cols, prop_mismatch = [], []
    for pe in property_edits or []:
        name, want = pe["name"], pe["set"]
        prop_cols.append(name)
        # 書き換えた列が、spec の表示名が指す列であることを元の .tds で確かめ直す
        o_hit = _direct_columns_for(orig_root, pe["field_caption"])
        o_rec = _lookup_metadata_record(orig_txt, pe["field_caption"])
        target = ([c.get("name") for c in o_hit] if o_hit
                  else [f"[{o_rec['local_id']}]"] if o_rec else [])
        if target != [name]:
            prop_mismatch.append(
                f"{name}: 表示名 {pe['field_caption']!r} が指す列 {target} と違う")
            continue
        e_cols = [c for c in edited_root if c.tag == "column" and c.get("name") == name]
        o_cols = [c for c in orig_root if c.tag == "column" and c.get("name") == name]
        if len(e_cols) != 1 or len(o_cols) > 1:
            prop_mismatch.append(f"{name}: datasource 直下の <column> が 1 つに決まらない")
            continue
        e_col = e_cols[0]
        if any(e_col.get(k) != v for k, v in want.items()):
            prop_mismatch.append(f"{name}: 属性が spec の値 {want} になっていない")
            continue
        if o_cols:
            # 指定の属性を元の値に戻す。ほかの属性・子要素の変更は、下の全体比較が拾う
            for k in want:
                if k in o_cols[0].attrib:
                    e_col.set(k, o_cols[0].get(k))
                else:
                    del e_col.attrib[k]
            continue
        dtype = local_types.get(name)
        shell = ({"datatype": dtype, "name": name, **dict(zip(("role", "type"),
                  _column_default_role_type(dtype))), **want}
                 if dtype in _NUMERIC_DATATYPES else None)
        attrs = {k: v for k, v in e_col.attrib.items() if k != "caption"}
        if shell is None:
            prop_mismatch.append(f"{name}: 元の metadata-record に数値の列として無い")
        elif len(e_col) or (e_col.text or "").strip():
            prop_mismatch.append(f"{name}: 合成した <column> に子要素がある")
        elif e_col.get("caption") not in (None, name[1:-1]):
            prop_mismatch.append(f"{name}: caption {e_col.get('caption')!r} が表示名を書き換える")
        elif attrs != shell:
            prop_mismatch.append(f"{name}: 合成した <column> の属性 {attrs} が {shell} と違う")
        edited_root.remove(e_col)

    for parent in edited_root.iter():
        for child in list(parent):
            if (child.tag == "column" and len(child) == 0
                    and not (child.text or "").strip()
                    and child.get("name") not in orig_cols):
                name = child.get("name")
                synthesized.append(name)
                dtype = local_types.get(name)
                extra = sorted(set(child.attrib) - _SYNTH_ATTRS)
                if name not in local_types:
                    mismatch.append(f"{name}: 元の metadata-record に無い列")
                elif parent is not edited_root:
                    mismatch.append(f"{name}: datasource 直下に無い")
                elif dtype not in _SYNTH_DATATYPES:
                    mismatch.append(f"{name}: datatype {dtype!r} は合成してよい型でない")
                elif extra:
                    mismatch.append(f"{name}: 余分な属性 {extra}")
                elif child.get("caption") not in (None, name[1:-1]):
                    mismatch.append(f"{name}: caption {child.get('caption')!r} が表示名を書き換える")
                elif (child.get("datatype"), child.get("role"), child.get("type")) != (
                        dtype, *_column_default_role_type(dtype)):
                    mismatch.append(
                        f"{name}: datatype/role/type が "
                        f"{(child.get('datatype'), child.get('role'), child.get('type'))}、"
                        f"既定は {(dtype, *_column_default_role_type(dtype))}")
                parent.remove(child)

    a = ET.canonicalize(ET.tostring(orig_root, encoding="unicode"))
    b = ET.canonicalize(ET.tostring(edited_root, encoding="unicode"))
    ok = a == b and not mismatch and not prop_mismatch
    gate = {"ok": ok, "synthesized_desc_columns": synthesized}
    if mismatch:
        gate["synthesized_mismatch"] = mismatch
    if property_edits:
        gate["property_columns"] = prop_cols
    if prop_mismatch:
        gate["property_mismatch"] = prop_mismatch
    if a != b:
        # 差分の先頭だけをヒントとして残す（全文 diff は out-dir の .tds を読む）
        delta = list(difflib.unified_diff(a.splitlines(), b.splitlines(), lineterm=""))
        gate["diff_head"] = [l for l in delta if l.startswith(("+", "-"))][:10]
    return gate


def _rest_get(server, path: str, params: dict | None = None):
    r = requests.get(
        f"{server.server_address}/api/{server.version}/sites/{server.site_id}/{path}",
        headers={"X-Tableau-Auth": server.auth_token, "Accept": "application/json"},
        params=params or {}, timeout=30)
    if r.status_code != 200:
        raise RuntimeError(f"REST GET {path}: HTTP {r.status_code} {r.text[:200]}")
    return r.json()


def preflight_republish(server, source_luid: str, oauth_username: str | None = None,
                        *, enforce: bool = True, check_flows: bool | None = None) -> dict:
    """source PDS を republish してよいかを機械判定する（全モード共通）。

    enforce=True（Overwrite・calc 込み Overwrite）: 下記の block 条件で
    ok=False にし、呼び出し側は publish せず中止する。
    enforce=False（CreateNew・--rollback）: block 条件は warnings に落とす（ok は常に True）。
    CreateNew は元 PDS を書き換えないので upstream flow は見ない。draft は資格情報を
    embed し直さない限りリフレッシュできない、という注意に使う。--rollback は
    check_flows=True で flow も見るが、巻き戻しは出口なので止めない。
    check_flows の既定は enforce と同じ。

    - connections: embedPassword=true の接続があれば block。republish は connection
      オブジェクトを作り直すため、埋め込み資格情報は失われうる（資格情報を埋めない
      PDS = extract / Published DS / 仮想接続入力なら影響なし）。例外は spec が
      `connection_credentials.oauth_username` で OAuth 再 embed を明示した場合:
      publish 時に実行ユーザーの Saved Credential を embed し直せるため、
      接続の userName が oauth_username と一致することを検証して続行する
      （不一致は block。実行ユーザーの Saved Credential では認証できない）。
    - upstream flow: 実行中 (InProgress / Pending) の flow run があれば block。
      download→publish の間に flow が完走するとデータが巻き戻るため。
      次回スケジュール実行 (nextRunAt) が近い場合は warning（block はしない。
      往復は通常数分で、実行と重なったケースは round-trip 検証と次回 flow 実行で
      自己回復する）。
    """
    pf: dict = {"ok": True, "enforced": enforce, "blocks": [], "warnings": []}

    def _fail(msg: str) -> None:
        if enforce:
            pf["ok"] = False
            pf["blocks"].append(msg)
        else:
            pf["warnings"].append(msg)

    try:
        conns = (_rest_get(server, f"datasources/{source_luid}/connections")
                 .get("connections", {}) or {}).get("connection", [])
    except Exception as e:
        if enforce:
            raise  # 書き換える側は確認できないまま進めない
        pf["warnings"].append(f"接続の確認に失敗: {str(e)[:150]}")
        return pf
    embedded = [c for c in conns if str(c.get("embedPassword")).lower() == "true"]
    pf["connections"] = {"n": len(conns), "embed_password": [c["id"] for c in embedded]}
    if embedded and not oauth_username:
        _fail(
            f"embedPassword=true の接続あり: {[c['id'] for c in embedded]}。"
            "republish 先の PDS は埋め込み資格情報を失い、extract を更新できなくなる。"
            "OAuth コネクタ（BigQuery / Google Drive 等）なら spec の"
            " connection_credentials.oauth_username（= 接続の userName）を指定すると"
            "実行ユーザーの Saved Credential を embed し直して republish できる。")
    elif embedded and oauth_username:
        mismatch = [c["id"] for c in embedded if c.get("userName") != oauth_username]
        if mismatch:
            _fail(
                f"oauth_username {oauth_username!r} が接続の userName と不一致: {mismatch}。"
                "実行ユーザーの Saved Credential では認証できない。")
        else:
            pf["reembed"] = {"oauth_username": oauth_username,
                             "connections": [c["id"] for c in embedded]}

    if not (enforce if check_flows is None else check_flows):
        return pf

    try:
        flows = (graphql(server,
                         "query($l:String!){publishedDatasources(filter:{luid:$l})"
                         "{upstreamFlows{luid name}}}", {"l": source_luid})
                 .get("publishedDatasources") or [{}])[0].get("upstreamFlows") or []
        pf["upstream_flows"] = [{"luid": f["luid"], "name": f["name"]} for f in flows]
        flow_luids = {f["luid"] for f in flows}
        if flow_luids:
            # flow run の一覧はページングされる。全ページ読まないと実行中の run を見落とす。
            # サイト全件は数千件になるので、upstream flow の run だけをサーバー側で絞る
            # （filter=flowId:eq / flowId:in。20261213 実測）。status の filter は flowId:in と
            # 併記すると解釈に失敗するので、status は手元で見る。
            ids = sorted(flow_luids)
            flt = f"flowId:eq:{ids[0]}" if len(ids) == 1 else f"flowId:in:[{','.join(ids)}]"
            try:
                runs = rest_get_all(server, "flows/runs", "flowRuns", "flowRuns",
                                    params={"filter": flt})
            except RuntimeError:
                # filter を受け付けないサーバーでは、全件を読んで手元で絞る
                runs = rest_get_all(server, "flows/runs", "flowRuns", "flowRuns")
            # run の status は Pending / InProgress / Success / Failed / Cancelled
            active = [r for r in runs
                      if r.get("flowId") in flow_luids
                      and r.get("status") in ("InProgress", "Pending")]
            if active:
                _fail(f"実行中の upstream flow run: {[r.get('id') for r in active]}")
            # tasks/runFlow はページングしない（pageSize を無視して全件を返す。20261213 実測）
            tasks = (_rest_get(server, "tasks/runFlow").get("tasks", {}) or {}).get("task", [])
            next_runs = [t.get("flowRun", {}).get("schedule", {}).get("nextRunAt")
                         for t in tasks
                         if (t.get("flowRun", {}).get("flow", {}) or {}).get("id") in flow_luids]
            next_runs = sorted(n for n in next_runs if n)
            pf["next_scheduled_run"] = next_runs[0] if next_runs else None
            if next_runs:
                pf["warnings"].append(
                    f"upstream flow の次回実行 {next_runs[0]}。往復と重なるなら後回しを検討")
    except Exception as e:  # flow 情報が取れない場合は warning に落とす（block しない）
        pf["warnings"].append(f"flow 状態の確認が不完全: {str(e)[:150]}")

    return pf


# --- verify --------------------------------------------------------------------
def _ws(s: str) -> str:
    """空白の連なりを 1 つに畳む。

    desc の照合が改行表現の差で落ちないよう、両辺をこれで揃える。formula には使わない。
    """
    return " ".join((s or "").split())


def _formula_norm(s: str | None) -> str:
    """formula の照合用。改行コード（CRLF / CR / LF）だけを揃え、空白は畳まない。

    formula の改行は意味を持つ（`//` コメントは行末まで）。空白を畳むと、改行が
    空白に化けて後続の式がコメントに飲まれた .tds も合格になってしまう。
    """
    return (s or "").replace("\r\n", "\n").replace("\r", "\n").strip()


def _columns_for(root, field: str) -> list:
    """inject_description と同じ規則で、表示名 field の <column> を探す。

    caption='X' を優先し、caption を持つ列が無ければ caption の無い name='[X]' を使う
    （caption は表示名と内部名が違うときだけ存在する）。
    """
    cols = list(root.iter("column"))
    by_caption = [c for c in cols if c.get("caption") == field]
    if by_caption:
        return by_caption
    return [c for c in cols if c.get("caption") is None and c.get("name") == f"[{field}]"]


def verify_tds(txt: str, spec: dict) -> dict:
    """編集が対象の列そのものに入っているかを ElementTree で確かめる。

    desc: 対象列の直下の <desc> のテキストが期待文を含むこと。別の列に同じ文が
    あっても合格にしない。calc: caption が一致する <column> が <calculation> 子を持ち、
    その formula が期待式と一致すること（改行コードだけを揃えて比較）。
    """
    checks = {}
    try:
        root = ET.fromstring(txt.lstrip("﻿"))
    except ET.ParseError as e:
        print(f"verify_tds: .tds を XML として読めない: {e}", file=sys.stderr)
        root = None
    for d in spec.get("descriptions", []):
        want = _ws(d["text"])
        ok = False
        if root is not None:
            for col in _columns_for(root, d["field_caption"]):
                for desc in col.findall("desc"):
                    if want in _ws("".join(desc.itertext())):
                        ok = True
        checks[f"desc:{d['field_caption']}"] = ok
    for p in spec.get("field_properties") or []:
        want_attrs = ({"aggregation": p["aggregation"]} if p.get("aggregation") is not None
                      else {"role": "dimension", "type": "ordinal"})
        cols = _columns_for(root, p["field_caption"]) if root is not None else []
        checks[f"prop:{p['field_caption']}"] = bool(cols) and all(
            col.get(k) == v for col in cols for k, v in want_attrs.items())
    for c in spec.get("calcs", []):
        want = _formula_norm(c["formula"])
        ok = False
        if root is not None:
            for col in root.iter("column"):
                if col.get("caption") != c["caption"]:
                    continue
                if any(_formula_norm(calc.get("formula")) == want
                       for calc in col.findall("calculation")):
                    ok = True
        checks[f"calc:{c['caption']}"] = ok
    return checks


def _props_graphql(fields: list[dict], props: list[dict]) -> dict:
    """Metadata API の fields から、field_properties の反映を読む（補助の確認）。"""
    by_name = {f["name"]: f for f in fields}
    out = {}
    for p in props:
        f = by_name.get(p["field_caption"]) or {}
        got = {"role": f.get("role"), "aggregation": f.get("aggregation")}
        match = (got["aggregation"] == p["aggregation"] if p.get("aggregation") is not None
                 else got["role"] == "DIMENSION")
        out[p["field_caption"]] = {**got, "match": match}
    return out


# --- OAuth saved-credential re-embed --------------------------------------------
def _oauth_credentials(spec: dict):
    """spec の connection_credentials.oauth_username から publish 用の資格情報を作る。

    OAuth コネクタ（BigQuery / Google Drive 等）の republish は connection を作り直す
    ため embed 済み資格情報が失われる。publish リクエストに oauth=True / embed=True の
    ConnectionCredentials を付けると、実行ユーザーの「保存済み認証情報 (Saved
    Credentials)」がサーバー側で embed され直す（生トークンは API に流れない）。
    前提: name = 接続の userName、かつその Saved Credential が実行ユーザー本人に
    登録済み（初回のみ Tableau の Account Settings で UI 登録）。
    """
    username = (spec.get("connection_credentials") or {}).get("oauth_username")
    if not username:
        return None
    return TSC.ConnectionCredentials(name=username, password="", embed=True, oauth=True)


def verify_embed(server, published_luid: str) -> dict:
    """publish 後に接続の embedPassword が維持されているかを REST 直読で検証する。"""
    conns = (_rest_get(server, f"datasources/{published_luid}/connections")
             .get("connections", {}) or {}).get("connection", [])
    embedded = [str(c.get("embedPassword")).lower() == "true" for c in conns]
    return {"connections": len(conns), "embed_password_all": bool(conns) and all(embedded)}


def publish_tdsx(server, item, tdsx_path: str, mode, creds):
    """編集済み .tdsx を発行する唯一の経路（運び手）。

    XML 編集・preflight・diff ゲート・事後検証はこの外側に置き、発行だけをここに
    閉じ込める。公式 Tableau MCP の publish-datasource は grain（description）と
    接続の資格情報を渡せないので使わない。同ツールが両方を渡せるようになったら、
    この関数だけを差し替える（ゲートと検証は残す）。
    戻り値は発行された DatasourceItem（.id = LUID）。
    """
    return server.datasources.publish(item, tdsx_path, mode=mode,
                                      connection_credentials=creds)


# --- main ----------------------------------------------------------------------
ROLLBACK_META = "rollback.json"


def write_rollback_meta(out_dir: Path, source_luid: str, description: str | None) -> None:
    """編集前の grain（datasource description）を out-dir に控える。

    grain は .tds に無くカタログ側の属性なので、original.tdsx だけでは復元できない。
    巻き戻し時に PDS から読むと書き換え後の値になるため、書き換える前にここで控える。
    """
    meta = {"source_luid": source_luid, "description": description or None}
    (out_dir / ROLLBACK_META).write_text(
        json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")


def has_rollback_backup(out_dir: Path, source_luid: str) -> bool:
    """out-dir に、巻き戻し用の控え（original.tdsx）が既にあるか。

    original.tdsx があれば控えとみなす。rollback.json を書かない旧版が作った out-dir は
    original.tdsx だけを持つ。それも保つ（grain の控えは無いままなので、巻き戻しは
    grain_source: "current" の警告経路になる）。取り直すと、前回の書き換え後の状態が
    「編集前」として残ってしまう。
    別の PDS の控えが残っている out-dir は取り違えなので止める。
    """
    if not (out_dir / "original.tdsx").exists():
        return False
    meta_path = out_dir / ROLLBACK_META
    if not meta_path.exists():
        return True
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    if meta.get("source_luid") != source_luid:
        raise SystemExit(
            f"{out_dir} には別の PDS（{meta.get('source_luid')!r}）の控えがある。"
            "out-dir を分ける。")
    return True


def record_field_properties_before(out_dir: Path, edits: list[dict]) -> None:
    """元 PDS に書いた既定集計・role の、編集前の値を rollback.json に控える。

    publish が済んでから呼ぶ（ゲートで止まった実行を「書き換えた」と残さない）。
    巻き戻しは original.tdsx で戻るので、これは何を何に戻したかの報告用。同じ out-dir
    への再実行では列ごとに足し、既にある列は最初の値（original.tdsx の状態）を保つ。
    """
    path = out_dir / ROLLBACK_META
    if not edits or not path.exists():
        return
    meta = json.loads(path.read_text(encoding="utf-8"))
    kept = meta.get("field_properties_before") or []
    seen = {e["name"] for e in kept}
    meta["field_properties_before"] = kept + [e for e in edits if e["name"] not in seen]
    path.write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")


def _rollback_field_properties(out_dir: Path) -> list | None:
    path = out_dir / ROLLBACK_META
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8")).get("field_properties_before")


def rollback_description(out_dir: Path, source_luid: str,
                         current: str | None) -> tuple[str | None, str]:
    """巻き戻しで publish に渡す grain と、その出所を返す。

    出所は "rollback_meta"（控えた編集前の値。None は「元は未設定」）か
    "current"（控えが無い旧 out-dir。現在値を保つことしかできず、grain は戻らない）。
    """
    path = out_dir / ROLLBACK_META
    if not path.exists():
        return (current or None), "current"
    meta = json.loads(path.read_text(encoding="utf-8"))
    if meta.get("source_luid") != source_luid:
        raise SystemExit(
            f"{ROLLBACK_META} の source_luid {meta.get('source_luid')!r} が "
            f"spec の {source_luid!r} と一致しない。out-dir の取り違えを確認せよ。")
    return (meta.get("description") or None), "rollback_meta"


def rollback(spec_path: str, out_dir: str) -> None:
    """out-dir に保全した original.tdsx を元 PDS へ Overwrite 再 publish して巻き戻す。"""
    spec = json.loads(Path(spec_path).read_text(encoding="utf-8"))
    orig = Path(out_dir) / "original.tdsx"
    if not orig.exists():
        raise SystemExit(f"original.tdsx not found in {out_dir}")
    creds = _oauth_credentials(spec)  # 巻き戻しも republish。embed を同様に保持する
    with signed_in_server() as server:
        # 巻き戻しは壊れた状態からの出口なので、preflight では止めない。同じ判定を
        # 回し、block に当たる条件（資格情報の不足・実行中の flow）は warnings に出す。
        preflight = preflight_republish(server, spec["source_luid"],
                                        creds.name if creds else None,
                                        enforce=False, check_flows=True)
        src_item = server.datasources.get_by_id(spec["source_luid"])
        item = TSC.DatasourceItem(src_item.project_id)
        item.name = src_item.name
        # grain は publish 時にしか設定できない。編集前の値を渡す。元が未設定なら
        # 渡さない。消えたかどうかは下の読み直し（grain_restored）で確かめる。
        desc, desc_source = rollback_description(
            Path(out_dir), spec["source_luid"], src_item.description)
        if desc:
            item.description = desc
        published = publish_tdsx(server, item, str(orig),
                                 TSC.Server.PublishMode.Overwrite, creds)
        got = server.datasources.get_by_id(published.id).description or None
        # 巻き戻す前の PDS が資格情報を埋めていて、embed し直せなかった（oauth_username が
        # 無い・不一致）なら、巻き戻した PDS は資格情報を失っている。止めはしないが、
        # 黙って成功にはしない。
        embedded_before = bool((preflight.get("connections") or {}).get("embed_password"))
        result = {"phase": "rollback",
                  "credentials_dropped": embedded_before and "reembed" not in preflight,
                  "published_luid": published.id,
                  "luid_preserved": published.id == spec["source_luid"],
                  "grain_source": desc_source,
                  # 既定集計・role を書き換えていた場合の、戻した先の値（original.tdsx で戻る）
                  "field_properties_restored": _rollback_field_properties(Path(out_dir)),
                  "preflight": preflight,
                  # 控えが無い旧 out-dir では元の grain が分からないので null（未検証）
                  "grain_restored": (got == desc) if desc_source == "rollback_meta" else None}
        if desc_source == "current":
            result["warnings"] = [
                f"{ROLLBACK_META} が無い out-dir。grain は現在値のまま保った"
                "（編集前の値には戻っていない）。"]
        if creds:
            result["embed_check"] = verify_embed(server, published.id)
        print("RESULT_JSON:", json.dumps(result, ensure_ascii=False))
        embed_lost = "embed_check" in result and not result["embed_check"]["embed_password_all"]
        if (not result["luid_preserved"] or result["grain_restored"] is False
                or result["credentials_dropped"] or embed_lost):
            raise SystemExit(2)


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--spec", required=True)
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--rollback", action="store_true",
                    help="out-dir の original.tdsx を元 PDS へ Overwrite 再 publish して巻き戻す")
    ap.add_argument("--approve-field-properties", metavar="SHA256", default=None,
                    help="field_properties を含む Overwrite を許す。値は承認した内容の"
                         "ハッシュ（承認なしで止まったときの result.json の"
                         " approval.required_hash）。対象列と変更内容をユーザーに示して"
                         "承認を得た後にだけ付ける。spec と一致しなければ publish 前に止める")
    args = ap.parse_args()

    if args.rollback:
        rollback(args.spec, args.out_dir)
        return

    spec = json.loads(Path(args.spec).read_text(encoding="utf-8"))
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)

    mode = spec.get("mode", "CreateNew")
    if mode not in ("CreateNew", "Overwrite"):
        raise SystemExit(f"invalid mode: {mode}")

    source_luid = spec["source_luid"]
    target = spec.get("target", {})
    new_name = target.get("new_name")
    if mode == "CreateNew" and not new_name:
        raise SystemExit("CreateNew requires target.new_name")

    # desc-only Overwrite: calcs を含まない Overwrite は「準非破壊」経路。
    # 人間の per-PDS 承認の代わりに preflight + diff ゲートで機械的に安全を証明する。
    out_abort = lambda result: (  # noqa: E731
        (out / "result.json").write_text(
            json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8"),
        print("RESULT_JSON:", json.dumps(result, ensure_ascii=False)))
    try:
        props = validate_field_properties(spec)
    except FieldPropertyError as e:
        out_abort({"mode": mode, "verified": False, "aborted": "field_properties",
                   "error": str(e)})
        raise SystemExit(2)
    # 既定集計と role は意味が変わる変更で、機械的に正否を証明できない。元 PDS を
    # 書き換える Overwrite は、承認した内容のハッシュが無ければ止める（バッチは
    # このフラグを渡さないので、自走で書き込まれない）。ハッシュが spec と違えば、
    # 承認の後に spec が変わったので、モードによらず止める。
    approval = check_field_properties_approval(spec, props, mode,
                                               args.approve_field_properties)
    if approval is not None:
        msg = {
            "missing": "field_properties を含む Overwrite は承認が要る。対象列・変更内容・"
                       "下流の件数を示して承認を得てから、--approve-field-properties "
                       "<approval.required_hash> を付ける",
            "mismatch": "--approve-field-properties のハッシュが spec と一致しない。承認の後に "
                        "spec の書き込む内容（field_properties・説明・grain・対象など）が変わった。"
                        "変更内容を示し直して承認を得る",
            "no_field_properties": "spec に field_properties が無いのに "
                                   "--approve-field-properties が渡された。spec の取り違えを確かめる",
        }[approval["status"]]
        result = {"mode": mode, "verified": False, "aborted": "field_properties_approval",
                  "approval": approval, "field_properties": props or None, "error": msg}
        if props:
            # 承認を求めるときに示す下流の件数。読めなくても止める理由は変わらない。
            # 止めるだけの実行なので、ブラウザのサインインは待たない（キャッシュが無ければ _note）
            try:
                with signed_in_server(interactive=False) as server:
                    result["downstream"] = downstream_usage(
                        server, source_luid, [p["field_caption"] for p in props])
            except (Exception, SystemExit) as e:  # noqa: BLE001  報告用。サインインの失敗も _note
                result["downstream"] = {"source_luid": source_luid,
                                        "_note": f"サインインできず下流を数えなかった: {str(e)[:150]}"}
        out_abort(result)
        raise SystemExit(2)
    desc_only = (mode == "Overwrite") and not spec.get("calcs") and not props
    # XML diff ゲートを掛ける経路: desc-only Overwrite と、field_properties を含む spec
    gated = not spec.get("calcs") and (mode == "Overwrite" or bool(props))

    oauth_creds = _oauth_credentials(spec)
    oauth_username = oauth_creds.name if oauth_creds else None

    with signed_in_server() as server:
        # preflight は全モードで実行する。Overwrite（desc-only・calc 込みとも）は
        # block 条件で中止し、CreateNew は元 PDS を書き換えないので warnings に留める。
        preflight = preflight_republish(server, source_luid, oauth_username,
                                        enforce=(mode == "Overwrite"))
        if not preflight["ok"]:
            result = {"mode": mode, "desc_only": desc_only, "preflight": preflight,
                      "verified": False, "aborted": "preflight"}
            (out / "result.json").write_text(
                json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
            print("RESULT_JSON:", json.dumps(result, ensure_ascii=False))
            raise SystemExit(2)

        # download source（filepath は拡張子抜きで渡す。TSC が正しい拡張子を付ける）
        src_item = server.datasources.get_by_id(source_luid)
        if has_rollback_backup(out, source_luid):
            # 同じ out-dir への再実行（resume 等）。控えは最初の実行のものを保つ。
            # ここで取り直すと、前回の実行が書き換えた後の状態が「編集前」として残り、
            # 巻き戻しても元に戻らなくなる。今回の編集元は別名で取得する。
            orig_tdsx = Path(server.datasources.download(
                source_luid, filepath=str(out / "source_current"), include_extract=True))
            print(f"[rollback] 既存の控え（original.tdsx / {ROLLBACK_META}）を保った")
            backup_reused = True
        else:
            backup_reused = False
            orig_tdsx = Path(server.datasources.download(
                source_luid, filepath=str(out / "original"), include_extract=True))
            # 巻き戻しメタは original.tdsx と対で残す。grain を書き換える前の値を控える。
            write_rollback_meta(out, source_luid, src_item.description)
        tds_name, txt, src_zip = read_tds(orig_tdsx)
        orig_txt = txt  # diff ゲートの比較元。ディスク経由にしない（下記 newline 注記）
        # evidence の .tds は newline='' で無変換書き出し。既定の write_text は Windows で
        # \n→\r\n 変換するため、CRLF の .tds が \r\r\n に化け、Custom SQL 等の複数行
        # text node を持つ PDS で読み戻しテキストが原本と一致しなくなる。
        (out / "original.tds").write_text(txt, encoding="utf-8", newline="")

        # edits
        for d in spec.get("descriptions", []):
            txt = inject_description(txt, d["field_caption"], d["text"])
        property_edits = []
        try:
            for fp in props:
                txt, edit = apply_field_property(txt, fp, orig_txt)
                property_edits.append(edit)
        except FieldPropertyError as e:
            out_abort({"mode": mode, "desc_only": desc_only, "preflight": preflight,
                       "verified": False, "aborted": "field_properties", "error": str(e)})
            raise SystemExit(2)
        txt = inject_calcs(txt, spec.get("calcs", []))
        (out / "edited.tds").write_text(txt, encoding="utf-8", newline="")
        pre = verify_tds(txt, spec)
        if not all(pre.values()):
            raise SystemExit(f"pre-publish edit incomplete: {pre}")

        diff_gate = None
        if gated:
            diff_gate = desc_only_diff_gate(orig_txt, txt, property_edits)
            if not diff_gate["ok"]:
                result = {"mode": mode, "desc_only": desc_only, "preflight": preflight,
                          "diff_gate": diff_gate, "verified": False, "aborted": "diff_gate"}
                (out / "result.json").write_text(
                    json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
                print("RESULT_JSON:", json.dumps(result, ensure_ascii=False))
                raise SystemExit(2)

        # 対象列を使う下流の件数（報告用。止めない）。元 PDS の下流を publish の前に数える。
        # CreateNew の draft には下流が無いので、元 PDS の件数（Overwrite したときの影響）を出す。
        downstream = (downstream_usage(server, source_luid, [p["field_caption"] for p in props])
                      if props else None)

        edited_tdsx = out / "edited.tdsx"
        write_tdsx(src_zip, tds_name, txt, edited_tdsx)

        # project resolution。Overwrite の同一性判定は「名前 + プロジェクト」なので、
        # project を継承しないと既定プロジェクトへ同名の別 PDS を新規作成してしまう。
        project_id = target.get("project_id") or src_item.project_id

        item = TSC.DatasourceItem(project_id)
        item.name = src_item.name if mode == "Overwrite" else new_name
        # datasource-level description (grain statement). REST exposes this only at
        # publish time: the publish request accepts a description attribute, while
        # Update Data Source does not. TSC's publish serializes item.description.
        ds_desc = (spec.get("datasource") or {}).get("description")
        if not ds_desc and mode == "Overwrite":
            # Overwrite re-publishes the whole datasource; grain lives in the catalog,
            # not the .tds, so an unset description here would silently CLEAR it.
            # Carry the existing grain forward when the spec doesn't override it.
            ds_desc = src_item.description or None
        if ds_desc:
            item.description = ds_desc
        pub_mode = (TSC.Server.PublishMode.CreateNew if mode == "CreateNew"
                    else TSC.Server.PublishMode.Overwrite)
        published = publish_tdsx(server, item, str(edited_tdsx), pub_mode, oauth_creds)
        if mode == "Overwrite":
            record_field_properties_before(out, property_edits)

        # verify round-trip
        ver_tdsx = Path(server.datasources.download(
            published.id, filepath=str(out / "verified"), include_extract=False))
        _, v_txt, _ = read_tds(ver_tdsx)
        (out / "verified.tds").write_text(v_txt, encoding="utf-8", newline="")
        post = verify_tds(v_txt, spec)

        # Supplementary GraphQL check (subject to Metadata API indexing lag): confirm
        # calc registration AND compute description coverage in a single fetch. A
        # freshly published PDS may not be indexed yet -> values become "_note"; this
        # never gates `verified` (calc/desc survival is proven by the .tds round-trip).
        # coverage.undescribed = physical (non-calc) columns still lacking a <desc>.
        calc_seen, coverage = {}, {}
        props_graphql: dict = {}
        fields = None
        try:
            # Metadata API indexes a fresh publish asynchronously; retry so the check
            # returns real numbers instead of "_note". ~15s x5 covers typical lag
            # without long stalls, and breaks early once the PDS is indexed.
            upstream_tables: set[str] = set()
            for _attempt in range(5):
                pubs = graphql(server,
                               "query($l:String!){publishedDatasources(filter:{luid:$l})"
                               "{upstreamTables{name}"
                               "fields{name description __typename "
                               "... on ColumnField{dataType role aggregation "
                               "upstreamColumns{luid}}}}}",
                               {"l": published.id}).get("publishedDatasources") or []
                if pubs and pubs[0]["fields"]:
                    fields = pubs[0]["fields"]
                    upstream_tables = {t["name"] for t in pubs[0].get("upstreamTables") or []}
                    # Overwrite では直前の値が索引に残る。field_properties があるときは、
                    # 新しい値が見えるまで（見えなければ最後まで）読み直す
                    props_graphql = _props_graphql(fields, props)
                    if all(v["match"] for v in props_graphql.values()):
                        break
                if _attempt < 4:
                    time.sleep(15)
        except Exception as e:  # transient: don't fail the run
            calc_seen = coverage = {"_note": f"graphql check skipped: {str(e)[:100]}"}
        if fields is not None:
            calc_names = {f["name"] for f in fields
                          if f["__typename"] == "CalculatedField"}
            for c in spec.get("calcs", []):
                calc_seen[c["caption"]] = c["caption"] in calc_names
            # GraphQL は論理テーブル自体を ColumnField として数える。dataType=TABLE が
            # 確定的な目印（Custom SQL は upstreamTables が空で名前一致が効かない）。
            # 実列ではないので分母から除外する。
            pseudo = sorted(f["name"] for f in fields
                            if f["__typename"] == "ColumnField"
                            and not (f.get("upstreamColumns") or [])
                            and (f.get("dataType") == "TABLE"
                                 or f["name"] in upstream_tables))
            cols = [f for f in fields
                    if f["__typename"] != "CalculatedField" and f["name"] not in pseudo]
            undescribed = sorted(f["name"] for f in cols
                                 if not (f.get("description") or "").strip())
            coverage = {"regular_columns": len(cols),
                        "described": len(cols) - len(undescribed),
                        "undescribed": len(undescribed),
                        "undescribed_columns": undescribed,
                        "pseudo_table_fields_excluded": pseudo}
        elif not calc_seen:  # not indexed within window, no exception
            note = {"_note": "not yet indexed by Metadata API (re-read to confirm)"}
            calc_seen = dict(note) if spec.get("calcs") else {}
            coverage = dict(note)

        # grain is a server-side catalog attribute (not in the .tds), so re-query it
        ds_desc_check = {}
        if ds_desc:
            got = server.datasources.get_by_id(published.id).description
            ds_desc_check["datasource.description"] = (got == ds_desc)

        # Overwrite は「名前 + プロジェクト」一致で LUID を保持する。別 LUID になったら
        # project 解決を誤って重複 PDS を作っている（下流参照が繋がらない）。
        luid_preserved = (published.id == source_luid) if mode == "Overwrite" else None

        # OAuth 再 embed を要求した publish は、embed が実際に維持されたかを REST 直読で
        # 検証し verified の合否に含める（embed 喪失 = 次回リフレッシュが認証エラー）。
        embed_check = None
        if oauth_creds:
            embed_check = verify_embed(server, published.id)

        result = {
            "published_luid": published.id,
            "published_name": published.name,
            "mode": mode,
            "desc_only": desc_only,
            # true: 同じ out-dir への再実行。巻き戻しは最初の実行より前の状態まで戻る
            "rollback_backup_reused": backup_reused,
            "luid_preserved": luid_preserved,
            "preflight": preflight,
            "diff_gate": diff_gate,
            "roundtrip_checks": post,
            # 編集前の値と書いた属性（field_properties があるときだけ）
            "field_properties": property_edits or None,
            # Metadata API から見た反映（索引の遅延に左右されるので verified には含めない）
            "field_properties_graphql": props_graphql or None,
            # 対象列を使う元 PDS の下流の件数（field_properties があるときだけ。verified に含めない）
            "downstream": downstream,
            # 照合した承認のハッシュ（承認付きで実行したときだけ）
            "approval_hash": args.approve_field_properties if props else None,
            "calc_registered_graphql": calc_seen,
            "coverage": coverage,
            "datasource_description_check": ds_desc_check,
            "embed_check": embed_check,
            # calc survival is covered by post (.tds round-trip); calc_registered_graphql
            # is supplementary (subject to indexing lag) and excluded from verified.
            "verified": (all(post.values()) and all(ds_desc_check.values() or [True])
                         and luid_preserved is not False
                         and (embed_check is None or embed_check["embed_password_all"])),
        }
        (out / "result.json").write_text(json.dumps(result, indent=2, ensure_ascii=False),
                                         encoding="utf-8")
        print("RESULT_JSON:", json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
