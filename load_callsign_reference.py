#!/usr/bin/env python3
"""Load military_callsigns.json into Elasticsearch as a reference index.

Creates (or refreshes) the military_aircraft_callsigns index, then bulk-loads
the prefix/common_use entries from military_callsigns.json. Each prefix is
used as the document _id so reloads are idempotent — re-running the script
updates descriptions and adds new prefixes without leaving stale rows behind.

Optionally also pushes the companion Kibana dashboard NDJSON for browsing
the index in Discover/Dashboard.

Usage:
    python3 load_callsign_reference.py \\
        --elastic-url https://elastic:PASSWORD@YOUR_ELK_HOST:9200 \\
        --kibana-url  https://elastic:PASSWORD@YOUR_ELK_HOST:5601 \\
        --insecure --overwrite

    # Just the index, skip Kibana:
    python3 load_callsign_reference.py --elastic-url https://... --insecure
"""

import argparse
import json
import os
import sys
from urllib.parse import urlsplit, urlunsplit

import requests

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
CALLSIGN_FILE = os.path.join(SCRIPT_DIR, "military_callsigns.json")
NDJSON_FILE = os.path.join(SCRIPT_DIR, "kibana_callsign_objects.ndjson")
INDEX_NAME = "military_aircraft_callsigns"

INDEX_MAPPING = {
    "mappings": {
        "properties": {
            "prefix":     {"type": "keyword"},
            "common_use": {"type": "keyword"},
        }
    }
}


def build_session(url, insecure=False):
    """Return (clean_url, requests.Session) — lifts URL-embedded basic auth
    into the session and toggles TLS verification per --insecure."""
    parts = urlsplit(url)
    auth = None
    if parts.username is not None:
        auth = (parts.username, parts.password or "")
        host = parts.hostname or ""
        if parts.port:
            host = f"{host}:{parts.port}"
        parts = parts._replace(netloc=host)
    clean = urlunsplit(parts)
    session = requests.Session()
    if auth:
        session.auth = auth
    if insecure:
        session.verify = False
        try:
            import urllib3
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        except Exception:
            pass
    return clean, session


def ensure_index(session, elastic_url, overwrite):
    """Create the index with the keyword mapping. If it exists and overwrite
    is set, delete it first so the mapping is fresh."""
    url = f"{elastic_url}/{INDEX_NAME}"
    resp = session.get(url, timeout=10)
    exists = resp.status_code == 200

    if exists and overwrite:
        resp = session.delete(url, timeout=10)
        if resp.status_code != 200:
            print(f"[ERR] Failed to delete existing index: {resp.status_code} {resp.text}")
            return False
        print(f"[OK]  Deleted existing index '{INDEX_NAME}'")
        exists = False

    if not exists:
        resp = session.put(url, json=INDEX_MAPPING,
                           headers={"Content-Type": "application/json"}, timeout=10)
        if not (resp.status_code == 200 and resp.json().get("acknowledged")):
            print(f"[ERR] Index creation failed: {resp.status_code} {resp.text}")
            return False
        print(f"[OK]  Created index '{INDEX_NAME}'")
    else:
        print(f"[OK]  Index '{INDEX_NAME}' already exists (use --overwrite to refresh)")
    return True


def load_entries(session, elastic_url):
    """Bulk-load entries from military_callsigns.json into the index. Uses the
    prefix as the document _id so re-runs upsert cleanly."""
    if not os.path.isfile(CALLSIGN_FILE):
        print(f"[ERR] Callsign file not found: {CALLSIGN_FILE}")
        return False

    with open(CALLSIGN_FILE) as f:
        data = json.load(f)
    entries = data.get("prefixes", [])
    if not entries:
        print(f"[WARN] No entries in {CALLSIGN_FILE}")
        return True

    # Build NDJSON body for _bulk: alternating action + source lines.
    lines = []
    for e in entries:
        prefix = e.get("prefix")
        if not prefix:
            continue
        lines.append(json.dumps({"index": {"_index": INDEX_NAME, "_id": prefix}}))
        lines.append(json.dumps({"prefix": prefix, "common_use": e.get("common_use", "")}))
    body = "\n".join(lines) + "\n"

    url = f"{elastic_url}/_bulk?refresh=wait_for"
    resp = session.post(url, data=body,
                        headers={"Content-Type": "application/x-ndjson"}, timeout=30)
    if resp.status_code != 200:
        print(f"[ERR] Bulk load failed: {resp.status_code} {resp.text[:500]}")
        return False
    result = resp.json()
    if result.get("errors"):
        err_count = sum(1 for item in result["items"]
                        if item.get("index", {}).get("error"))
        print(f"[ERR] Bulk had {err_count} errors")
        return False
    print(f"[OK]  Loaded {len(entries)} callsign entries")
    return True


def import_dashboard(session, kibana_url, overwrite):
    """Push the companion Kibana NDJSON (tag + index-pattern + search + dashboard)."""
    if not os.path.isfile(NDJSON_FILE):
        print(f"[WARN] Dashboard NDJSON not found, skipping: {NDJSON_FILE}")
        return True

    url = f"{kibana_url}/api/saved_objects/_import"
    if overwrite:
        url += "?overwrite=true"
    with open(NDJSON_FILE, "rb") as f:
        resp = session.post(
            url,
            files={"file": ("kibana_callsign_objects.ndjson", f, "application/ndjson")},
            headers={"kbn-xsrf": "true"},
            timeout=30,
        )
    if resp.status_code != 200:
        print(f"[ERR] Kibana import failed: {resp.status_code} {resp.text}")
        return False
    result = resp.json()
    if result.get("success"):
        print(f"[OK]  Imported {result.get('successCount', 0)} saved objects")
        return True
    errors = result.get("errors", [])
    all_conflicts = all(e.get("error", {}).get("type") == "conflict" for e in errors)
    if all_conflicts and not overwrite:
        print(f"[OK]  All {len(errors)} objects already exist (use --overwrite to replace)")
        return True
    for err in errors:
        emsg = err.get("error", {}).get("message", str(err.get("error")))
        print(f"       {err.get('type')}/{err.get('id')}: {emsg}")
    return False


def test_connection(session, url, name):
    try:
        resp = session.get(url, timeout=5)
        if resp.status_code < 400:
            return True
        print(f"[ERR] {name} returned HTTP {resp.status_code}")
        return False
    except Exception as exc:
        print(f"[ERR] {name} connection error: {exc}")
        return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--elastic-url", help="Elasticsearch URL")
    parser.add_argument("--kibana-url", help="Kibana URL (optional — for dashboard import)")
    parser.add_argument("--overwrite", action="store_true",
                        help="Delete & recreate index; overwrite saved objects")
    parser.add_argument("-k", "--insecure", action="store_true",
                        help="Skip TLS certificate verification")
    args = parser.parse_args()

    if not args.elastic_url:
        parser.error("--elastic-url is required")

    success = True

    es_url, es_session = build_session(args.elastic_url, insecure=args.insecure)
    print(f"\n--- Elasticsearch: {es_url} ---")
    if not test_connection(es_session, es_url, "Elasticsearch"):
        return 1
    if not ensure_index(es_session, es_url, args.overwrite):
        success = False
    elif not load_entries(es_session, es_url):
        success = False

    kb_url = None
    if args.kibana_url:
        kb_url, kb_session = build_session(args.kibana_url, insecure=args.insecure)
        print(f"\n--- Kibana: {kb_url} ---")
        if not test_connection(kb_session, f"{kb_url}/api/status", "Kibana"):
            return 1
        if not import_dashboard(kb_session, kb_url, args.overwrite):
            success = False

    print()
    if success:
        print("Done.")
        if kb_url:
            print(f"  Dashboard: {kb_url}/app/dashboards#/view/b0000004-callsigns-0001-000000000001")
    else:
        print("Completed with errors.")
    return 0 if success else 1


if __name__ == "__main__":
    sys.exit(main())
