# /// script
# requires-python = ">=3.10"
# dependencies = [
#     "tableauserverclient>=0.40",
#     "python-dotenv>=1.0",
#     "requests>=2.31",
# ]
# ///
"""Tableau REST API の一覧取得（ページング込み）。

REST の一覧系エンドポイントは 1 リクエストで最大 pageSize 件しか返さない。
pageSize を大きくしても上限（1000）を超える件数は黙って切り捨てられるため、
応答の pagination.totalAvailable に達するまで pageNumber を進めて全件を読む。

Usage:
    from rest_api import rest_get_all
    tables = rest_get_all(server, "tables", "tables", "table")
"""
from __future__ import annotations

import requests

# REST 一覧の pageSize 上限
MAX_PAGE_SIZE = 1000


def rest_get_all(server, path: str, collection: str, item: str,
                 params: dict | None = None, page_size: int = MAX_PAGE_SIZE,
                 timeout: int = 60) -> list[dict]:
    """site 配下の一覧 `path` を全ページ読み、`body[collection][item]` を連結して返す。

    応答に pagination が無いエンドポイントは 1 回の取得で終える。
    totalAvailable に達するか、空ページが返ったところで止める。
    HTTP エラーは RuntimeError にする（部分的な一覧を返さない）。
    """
    url = f"{server.server_address}/api/{server.version}/sites/{server.site_id}/{path}"
    headers = {"X-Tableau-Auth": server.auth_token, "Accept": "application/json"}
    out: list[dict] = []
    last: list[dict] = []
    page = 1
    while True:
        q = dict(params or {})
        q.update(pageSize=page_size, pageNumber=page)
        r = requests.get(url, headers=headers, params=q, timeout=timeout)
        if r.status_code != 200:
            raise RuntimeError(f"REST GET {path} page {page}: HTTP {r.status_code} {r.text[:200]}")
        body = r.json()
        items = (body.get(collection) or {}).get(item) or []
        if page > 1 and items == last:
            # pageNumber を無視して同じページを返し続ける応答で、読み続けない
            raise RuntimeError(f"REST GET {path}: page {page} が前のページと同じ内容")
        last = items
        out.extend(items)
        pag = body.get("pagination")
        if not pag or not items:
            return out
        total = pag.get("totalAvailable")
        # totalAvailable が無い応答では、空ページが返るまで読み進める（1 ページで打ち切らない）
        if total is not None and len(out) >= int(total):
            return out
        page += 1
