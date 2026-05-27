# tar1090elastic — project notes

Guidance for AI assistants and human contributors working in this repo. Deployment-specific context for a given operator lives in `CLAUDE.local.md` (gitignored).

## What this is
ADS-B-to-Elasticsearch bridge. Polls a `tar1090` server's `aircraft.json`, normalizes each record into ECS 8.17.0-compliant docs, bulk-indexes them to a data stream, and runs a rule-based alert engine that fans matches out to Slack and an optional bearer-token HTTP alert endpoint.

## Files at a glance
- `tar1090elastic.py` — main entrypoint; argparse, main poll loop, ES bulk indexing, ECS doc construction.
- `alerts.py` — `AlertEngine`, rule evaluators, notifier classes (Slack webhook, external alert API). Self-contained.
- `service_config.py` — standalone YAML config loader. Search order: `--config` → `<script_dir>/tar1090elastic.yaml` → `/etc/tar1090elastic/tar1090elastic.yaml` → `/etc/default/tar1090elastic.yaml`. Precedence: CLI-explicit > YAML > argparse defaults.
- `tar1090elastic.example.yaml`, `alert_rules.json.example`, `tar1090-elastic.service.example` — templates. The corresponding non-`.example` files are gitignored and hold live credentials.
- `military_callsigns.json` — OSINT prefix list for the `callsign_match` rule condition.
- `create_dashboards.py`, `load_callsign_reference.py`, `build_callsign_ndjson.py` — out-of-band Kibana/index loaders, not on the main ingest hot path.

## Configuration model
Three sources, merged in this order (later wins):
1. argparse defaults
2. YAML file (via `service_config.load_config`, which mutates `args` in-place)
3. CLI flags (a sentinel-clone trick in `service_config._explicitly_set_cli_args` distinguishes "explicitly passed" from "argparse default" — a CLI value matching the default still counts as explicit)

A fourth, lower-precedence source exists for alert credentials only: `alert_rules.json` top-level `slack.*` / `analytics.*`. The `AlertEngine` constructor uses `cli_or_yaml_value or rules_file_value or default`. This works because YAML merge happens before `AlertEngine.__init__`, so the constructor receives the CLI-or-YAML winner and the existing `or` chain naturally yields `rules_file` only as last-resort.

## Things to be careful about
- **`--print-config` must redact secrets.** Targets: `elasticsearch.url` (the `user:pass@` portion), `alerts.slack.webhook_url`, `alerts.analytics.token`. Defensive: any leaf key in `{password, token, secret, webhook_url, api_key}`. If you add a new credential field, add it to `_SENSITIVE_KEYS` or `_redact()` in `service_config.py`.
- **ECS 8.17.0 lock.** Bundled Kibana dashboards filter on `ecs.version: "8.17.0"`. Don't change the ECS version stamp without also updating the dashboard filter. Documents from older schema versions coexist in the same data stream by design.
- **`adsb.flags.*` is omitted, not false, when no aircraft DB is loaded.** That distinction matters for downstream queries — don't "fix" it to always write `false`.
- **AlertEngine notifier delivery runs on daemon threads.** Don't block in notifier code; don't add synchronous network calls in the hot ingest path.
- **CLI-only deployments must keep working.** `--elasticserver`, `--index`, `--tar1090-url` are NOT `required=True` at argparse time. Required-field validation happens post-YAML-merge in `main()`, AFTER the `--verify-only` and `--print-template` exit paths so those diagnostics work with YAML-only config.

## Common verification commands
```bash
# Syntax-check
python3 -c "import ast; ast.parse(open('service_config.py').read()); ast.parse(open('tar1090elastic.py').read())"

# Print the effective config (secrets redacted) without running the pipeline
python3 tar1090elastic.py --print-config

# Verify notifier credentials (Slack + external alert API) without touching ES or tar1090
python3 tar1090elastic.py --verify-only

# Show the current index template as a Kibana Dev Tools PUT
python3 tar1090elastic.py --print-template
```
