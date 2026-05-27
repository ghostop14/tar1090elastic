#!/usr/bin/python3

"""Create tar1090elastic Kibana dashboards, ES index template, and ILM policy.

Imports all saved objects (dashboard, map, visualizations, saved searches,
index patterns) into Kibana and sets up the Elasticsearch index template
and ILM lifecycle policy.

Basic auth credentials may be embedded in the URL
(``https://user:pass@host:port``); they are lifted into the request session
so they don't leak across redirects. ``--insecure`` (``-k``) disables TLS
verification for internal self-signed certs.

Usage:
    # Internal ELK with HTTPS + self-signed cert + basic auth:
    python3 create_dashboards.py \\
        --kibana-url  https://elastic:PASSWORD@YOUR_ELK_HOST:5601 \\
        --elastic-url https://elastic:PASSWORD@YOUR_ELK_HOST:9200 \\
        --insecure --overwrite

    # Skip Elasticsearch setup (template/ILM already exist):
    python3 create_dashboards.py --kibana-url https://... --dashboards-only -k

    # Skip Kibana import (only set up ES template/ILM):
    python3 create_dashboards.py --elastic-url https://... --es-only -k
"""

import argparse
import json
import os
import sys
from urllib.parse import urlsplit, urlunsplit

import requests

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
NDJSON_FILE = os.path.join(SCRIPT_DIR, "kibana_saved_objects.ndjson")
INDEX_TEMPLATE_FILE = os.path.join(SCRIPT_DIR, "tar1090elastic_index_template.txt")
ILM_POLICY_FILE = os.path.join(SCRIPT_DIR, "tar1090elastic_lifecycle_policy.txt")


def build_session(url, insecure=False):
    """Return (clean_url, requests.Session) for the given URL.

    Embedded basic auth (`https://user:pass@host`) is lifted off the URL
    into the session's `auth` so it doesn't leak into request lines or
    redirected hosts. `insecure=True` disables TLS verification — needed
    for the self-signed certs typical on internal ELK deployments.
    """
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
        # Suppress the InsecureRequestWarning once per process.
        try:
            import urllib3
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        except Exception:
            pass
    return clean, session


def load_es_json(filepath):
    """Load JSON from a file, tolerating an optional ES Dev Tools header line."""
    with open(filepath, "r") as f:
        lines = f.readlines()
    # Strip a leading Dev Tools verb (PUT/POST/GET/DELETE _path) when present;
    # otherwise the file is pure JSON and we parse it directly.
    if lines and lines[0].lstrip().split(" ", 1)[0].upper() in {"PUT", "POST", "GET", "DELETE"}:
        lines = lines[1:]
    return json.loads("".join(lines))


def create_index_template(session, elastic_url, overwrite=False):
    """Push the composable index template to Elasticsearch."""
    url = f"{elastic_url}/_index_template/tar1090"

    if not overwrite:
        resp = session.get(url, timeout=10)
        if resp.status_code == 200:
            print("[OK]  Index template 'tar1090' already exists (use --overwrite to replace)")
            return True

    body = load_es_json(INDEX_TEMPLATE_FILE)
    resp = session.put(url, json=body, headers={"Content-Type": "application/json"},
                       timeout=10)
    if resp.status_code == 200 and resp.json().get("acknowledged"):
        print("[OK]  Index template 'tar1090' created")
        return True
    else:
        print(f"[ERR] Index template creation failed: {resp.status_code} {resp.text}")
        return False


def create_ilm_policy(session, elastic_url, overwrite=False):
    """Push the ILM lifecycle policy to Elasticsearch."""
    url = f"{elastic_url}/_ilm/policy/tar1090"

    if not overwrite:
        resp = session.get(url, timeout=10)
        if resp.status_code == 200:
            print("[OK]  ILM policy 'tar1090' already exists (use --overwrite to replace)")
            return True

    body = load_es_json(ILM_POLICY_FILE)
    resp = session.put(url, json=body, headers={"Content-Type": "application/json"},
                       timeout=10)
    if resp.status_code == 200 and resp.json().get("acknowledged"):
        print("[OK]  ILM policy 'tar1090' created")
        return True
    else:
        print(f"[ERR] ILM policy creation failed: {resp.status_code} {resp.text}")
        return False


def import_saved_objects(session, kibana_url, overwrite=False):
    """Import Kibana saved objects (dashboard, map, visualizations, etc.)."""
    if not os.path.exists(NDJSON_FILE):
        print(f"[ERR] NDJSON file not found: {NDJSON_FILE}")
        return False

    url = f"{kibana_url}/api/saved_objects/_import"
    if overwrite:
        url += "?overwrite=true"

    with open(NDJSON_FILE, "rb") as f:
        resp = session.post(
            url,
            files={"file": ("kibana_saved_objects.ndjson", f, "application/ndjson")},
            headers={"kbn-xsrf": "true"},
            timeout=30,
        )

    if resp.status_code != 200:
        print(f"[ERR] Kibana import failed: {resp.status_code} {resp.text}")
        return False

    result = resp.json()
    if result.get("success"):
        count = result.get("successCount", 0)
        print(f"[OK]  Imported {count} saved objects into Kibana")
        return True
    else:
        errors = result.get("errors", [])
        success_count = result.get("successCount", 0)
        print(f"[WARN] Imported {success_count} objects with {len(errors)} error(s):")
        for err in errors:
            etype = err.get("type", "?")
            eid = err.get("id", "?")
            emsg = err.get("error", {}).get("message", str(err.get("error", "")))
            print(f"       {etype}/{eid}: {emsg}")
        all_conflicts = all(
            e.get("error", {}).get("type") == "conflict" for e in errors)
        if all_conflicts and not overwrite:
            print(f"[OK]  All {len(errors)} objects already exist (use --overwrite to replace)")
            return True
        return success_count > 0


def test_connection(session, url, name):
    """Test connectivity to a URL using the configured session (auth, verify)."""
    try:
        resp = session.get(url, timeout=5)
        if resp.status_code < 400:
            return True
        print(f"[ERR] {name} returned HTTP {resp.status_code}")
        return False
    except requests.ConnectionError:
        print(f"[ERR] Cannot connect to {name} at {url}")
        return False
    except Exception as exc:
        print(f"[ERR] {name} connection error: {exc}")
        return False


def main():
    parser = argparse.ArgumentParser(
        description="Create tar1090elastic dashboards and Elasticsearch resources")
    parser.add_argument(
        "--kibana-url",
        help="Kibana URL (e.g. http://elkstack:5601)")
    parser.add_argument(
        "--elastic-url",
        help="Elasticsearch URL (e.g. http://elastic:elastic@elkstack:9200)")
    parser.add_argument(
        "--overwrite", action="store_true",
        help="Overwrite existing objects and templates")
    parser.add_argument(
        "--dashboards-only", action="store_true",
        help="Only import Kibana dashboards (skip ES template/ILM)")
    parser.add_argument(
        "--es-only", action="store_true",
        help="Only create ES index template and ILM policy (skip Kibana)")
    parser.add_argument(
        "-k", "--insecure", action="store_true",
        help="Skip TLS certificate verification (for self-signed certs)")

    args = parser.parse_args()

    if not args.kibana_url and not args.elastic_url:
        parser.error("At least one of --kibana-url or --elastic-url is required")

    if args.dashboards_only and args.es_only:
        parser.error("--dashboards-only and --es-only are mutually exclusive")

    success = True

    # Elasticsearch setup
    if args.elastic_url and not args.dashboards_only:
        es_url, es_session = build_session(args.elastic_url, insecure=args.insecure)
        print(f"\n--- Elasticsearch: {es_url} ---")
        if not test_connection(es_session, es_url, "Elasticsearch"):
            return 1
        if not create_index_template(es_session, es_url, args.overwrite):
            success = False
        if not create_ilm_policy(es_session, es_url, args.overwrite):
            success = False

    # Kibana import
    kb_url = None
    if args.kibana_url and not args.es_only:
        kb_url, kb_session = build_session(args.kibana_url, insecure=args.insecure)
        print(f"\n--- Kibana: {kb_url} ---")
        if not test_connection(kb_session, f"{kb_url}/api/status", "Kibana"):
            return 1
        if not import_saved_objects(kb_session, kb_url, args.overwrite):
            success = False

    print()
    if success:
        print("Done. Dashboard available at:")
        if kb_url:
            print(f"  {kb_url}/app/dashboards#/view/a0000004-adsb-0001-0001-000000000001")
    else:
        print("Completed with errors.")

    return 0 if success else 1


if __name__ == "__main__":
    sys.exit(main())
