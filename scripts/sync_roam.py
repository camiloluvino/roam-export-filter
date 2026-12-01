#!/usr/bin/env python3
"""
Sync a compiled RoamJS plugin (.js) to all Roam Research graphs configured in
ROAM_CLOUD_TOKENS (JSON env var or --tokens-file).

Only updates graphs where the target page (e.g. roam/js/chatbotRoam) already
exists and has a {{[[roam/js]]}} block with a child code block.
"""

import argparse
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import requests

PULL_QUERY = """
[:find (pull ?e [:node/title
                 {:block/children
                  [:block/uid :block/string :block/order
                   {:block/children [:block/uid :block/string :block/order]}]}])
 :in $ ?title
 :where [?e :node/title ?title]]
""".strip()


def post_with_retry(url, payload, headers, timeout=60, allow_redirects=True, retries=3):
    for attempt in range(retries):
        resp = requests.post(
            url,
            json=payload,
            headers=headers,
            allow_redirects=allow_redirects,
            timeout=timeout,
        )
        if resp.status_code in (429, 502, 503, 504) and attempt < retries - 1:
            wait = 5 * (attempt + 1)
            time.sleep(wait)
            continue
        return resp
    return resp


def resolve_peer_and_query(graph, token, page_title):
    headers = {
        "Authorization": f"Bearer {token}",
        "X-Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    base_url = f"https://api.roamresearch.com/api/graph/{graph}"
    payload = {"query": PULL_QUERY, "args": [page_title]}

    resp = post_with_retry(
        f"{base_url}/q", payload, headers, timeout=25, allow_redirects=False
    )
    if resp.status_code in (301, 302, 307, 308):
        peer_q_url = resp.headers["Location"]
        peer_base = peer_q_url.rsplit("/q", 1)[0]
        resp = post_with_retry(peer_q_url, payload, headers, timeout=25)
    else:
        peer_base = base_url

    return peer_base, headers, resp


def find_code_block(page_obj):
    children = sorted(
        page_obj.get(":block/children", []), key=lambda x: x.get(":block/order", 0)
    )
    for child in children:
        text = child.get(":block/string", "")
        if "roam/js" in text.lower():
            sub = sorted(
                child.get(":block/children", []), key=lambda x: x.get(":block/order", 0)
            )
            if sub:
                return sub[0].get(":block/uid"), sub[0].get(":block/string", "")
    # Fallback: first child that has a child block
    for child in children:
        sub = sorted(
            child.get(":block/children", []), key=lambda x: x.get(":block/order", 0)
        )
        if sub:
            return sub[0].get(":block/uid"), sub[0].get(":block/string", "")
    return None, None


def sync_graph(graph, token, page_title, new_string, dry_run=False):
    try:
        peer_base, headers, resp = resolve_peer_and_query(graph, token, page_title)
        if resp.status_code in (401, 403):
            return (graph, "AUTH_ERROR", f"HTTP {resp.status_code} (token vencido/inválido)")
        if resp.status_code != 200:
            return (graph, "ERROR", f"Query HTTP {resp.status_code}")

        rows = resp.json().get("result", [])
        if not rows:
            return (graph, "SKIP", "sin página")

        uid, current_str = find_code_block(rows[0][0])
        if not uid:
            return (graph, "SKIP", "página sin bloque de código hijo")

        if current_str.replace("\r\n", "\n").strip() == new_string.strip():
            return (graph, "UNCHANGED", f"ya al día [{uid}]")

        if dry_run:
            return (graph, "DRY_RUN", f"actualizaría [{uid}] ({len(current_str)} -> {len(new_string)} chars)")

        write_payload = {
            "action": "update-block",
            "block": {"uid": uid, "string": new_string},
        }
        w_resp = post_with_retry(
            f"{peer_base}/write", write_payload, headers, timeout=90
        )
        if w_resp.status_code != 200:
            return (graph, "ERROR", f"Write HTTP {w_resp.status_code}: {w_resp.text[:120]}")

        return (graph, "UPDATED", f"actualizado [{uid}] ({len(new_string)//1000} KB)")
    except Exception as e:
        return (graph, "ERROR", f"{type(e).__name__}: {e}")


def main():
    parser = argparse.ArgumentParser(description="Sync RoamJS plugin to Roam graphs")
    parser.add_argument("--page", required=True, help="Roam page title (e.g. roam/js/chatbotRoam)")
    parser.add_argument("--file", required=True, help="Path to compiled .js file")
    parser.add_argument("--tokens-file", help="Optional path to local tokens JSON file")
    parser.add_argument("--dry-run", action="store_true", help="Check without writing")
    args = parser.parse_args()

    if args.tokens_file:
        with open(args.tokens_file, "r", encoding="utf-8") as f:
            tokens = json.load(f)
    else:
        raw_env = os.environ.get("ROAM_CLOUD_TOKENS", "").strip()
        if not raw_env:
            print("ERROR: ROAM_CLOUD_TOKENS env var is empty.", file=sys.stderr)
            sys.exit(1)
        tokens = json.loads(raw_env)

    with open(args.file, "r", encoding="utf-8") as f:
        js_code = f.read().lstrip("\ufeff").replace("\r\n", "\n")

    new_string = f"```javascript\n{js_code}\n```"
    print(f"Plugin: {args.page} | Archivo: {args.file} ({len(js_code)} chars) | Grafos: {len(tokens)}")

    with ThreadPoolExecutor(max_workers=4) as ex:
        futures = [
            ex.submit(sync_graph, g, tok, args.page, new_string, args.dry_run)
            for g, tok in sorted(tokens.items())
        ]
        results = [fut.result() for fut in futures]

    counts = {}
    print("\n--- Resultado por grafo ---")
    for graph, status, detail in results:
        counts[status] = counts.get(status, 0) + 1
        print(f"  [{status:10s}] {graph}: {detail}")

    print("\n--- Resumen ---")
    for k in ("UPDATED", "UNCHANGED", "SKIP", "AUTH_ERROR", "DRY_RUN", "ERROR"):
        if k in counts:
            print(f"  {k}: {counts[k]}")

    if counts.get("ERROR", 0) > 0:
        sys.exit(1)


if __name__ == "__main__":
    main()
