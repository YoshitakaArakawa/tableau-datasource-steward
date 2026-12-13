# /// script
# requires-python = ">=3.10"
# dependencies = [
#     "tableauserverclient>=0.40",
#     "python-dotenv>=1.0",
#     "requests>=2.31",
# ]
# ///
"""Tableau Metadata API (GraphQL) client.

Tableau MCP は Metadata API をほぼ非対応のため、lineage 系（下流 workbook 列挙・
workbook 埋め込み calc の取得）は本モジュールで自前に GraphQL を叩く。

OAuth でサインイン済み（tableau_auth.signed_in_server()）の TSC Server から auth token を取り出し、
POST {SERVER}/api/metadata/graphql を呼ぶ。

Usage:
    from tableau_auth import signed_in_server
    from metadata_api import graphql, graphql_paged
    with signed_in_server() as server:
        data = graphql(server, "query { publishedDatasources(first:1){ name luid } }")
        nodes = graphql_paged(server, "query($first:Int!,$after:String){"
                              "publishedDatasourcesConnection(first:$first,after:$after)"
                              "{nodes{name luid} pageInfo{hasNextPage endCursor}}}",
                              "publishedDatasourcesConnection")
"""
from __future__ import annotations

import json
import requests


def graphql(server, query: str, variables: dict | None = None) -> dict:
    """Execute a GraphQL query against the Metadata API. Returns the `data` dict.

    Raises RuntimeError on HTTP error or GraphQL `errors`.
    """
    url = f"{server.server_address}/api/metadata/graphql"
    headers = {
        "X-Tableau-Auth": server.auth_token,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    body = {"query": query}
    if variables:
        body["variables"] = variables
    resp = requests.post(url, headers=headers, data=json.dumps(body), timeout=60)
    if resp.status_code != 200:
        raise RuntimeError(f"Metadata API HTTP {resp.status_code}: {resp.text[:500]}")
    payload = resp.json()
    if payload.get("errors"):
        raise RuntimeError(f"GraphQL errors: {json.dumps(payload['errors'])[:800]}")
    return payload.get("data", {})


def graphql_paged(server, query: str, connection_field: str,
                  variables: dict | None = None, page_size: int = 50) -> list[dict]:
    """`*Connection(first:, after:)` を cursor で最後まで読み、nodes を連結して返す。

    query は `$first: Int!` と `$after: String` を受け、`connection_field` の下に
    `nodes{...}` と `pageInfo{hasNextPage endCursor}` を持つこと。
    Metadata API のノード上限は入れ子（fields 等）も数えるため、page_size は小さめにする。
    """
    out: list[dict] = []
    after = None
    while True:
        conn = graphql(server, query,
                       {**(variables or {}), "first": page_size, "after": after}).get(connection_field)
        if conn is None:
            raise RuntimeError(f"{connection_field}: 応答に connection が無い")
        out.extend(conn.get("nodes") or [])
        info = conn.get("pageInfo") or {}
        if not info.get("hasNextPage"):
            return out
        nxt = info.get("endCursor")
        if not nxt:
            raise RuntimeError(f"{connection_field}: hasNextPage=true だが endCursor が無い")
        if nxt == after:
            raise RuntimeError(f"{connection_field}: endCursor が進まない（同じページの繰り返し）")
        after = nxt


if __name__ == "__main__":
    import sys
    sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent))
    from tableau_auth import signed_in_server

    with signed_in_server() as server:
        data = graphql(
            server,
            "query { publishedDatasourcesConnection(first: 2) { nodes { name luid } totalCount } }",
        )
        print("OK metadata api:", json.dumps(data)[:400])
