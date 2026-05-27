# tar1090elastic - ADS-B to Elasticsearch Bridge

## Overview
Queries a tar1090 server's aircraft.json API, converts each aircraft record into an ECS 8.17.0 compliant Elasticsearch document, and bulk-indexes them into a data stream or traditional index. Includes a built-in alerting engine (rule-based and gate-based anomaly detection) with Slack delivery and optional bearer-token alert delivery to a downstream HTTP endpoint.

## Backend Support

tar1090elastic supports both Elasticsearch 8.x and OpenSearch 2.x.  By default it
auto-detects the backend by probing `GET /` at startup — no configuration needed.

Override via YAML or CLI:
```yaml
elasticsearch:
  backend_type: auto              # auto | elasticsearch | opensearch
```

### Index strategy per backend

| Backend | Strategy | Lifecycle |
|---|---|---|
| Elasticsearch (default) | Data stream + ILM | `tar1090elastic_lifecycle_policy.json` (20 GB/7d hot rollover, 60d delete) |
| Elasticsearch (`--no-datastream`) | Traditional index | No automatic rollover |
| OpenSearch | Write alias + rollover + ISM | `tar1090elastic_ism_policy.json` (20 GB/7d hot rollover, 60d delete) |

### Lifecycle policy phases (both backends)

- **Hot**: rollover at 20 GB primary shard size or 7 days
- **Delete**: after 60 days

### Features
- **Dual backend** — Elasticsearch 8.x or OpenSearch 2.x, auto-detected at startup
- **ECS 8.17.0 compliant** — uses `observer.*`, `source.geo.*`, `event.*`, `related.*` field sets
- **Structured `adsb.*` custom namespace** — altitude, velocity, nav, integrity, signal, range sub-objects
- **Auto-detects receiver coordinates** from tar1090's `receiver.json` (override with `--coord`)
- **Uses tar1090 native range/bearing** (`r_dst`/`r_dir` fields) when available, falls back to geodesic calculation
- **Captures all modern tar1090 fields** — `type`, `nav_modes`, `r_dst`, `r_dir`, `geom_rate`, atmosphere, IAS/TAS/Mach, heading, roll, GPS-OK position
- **Aircraft DB enrichment** — `registration`, `type_code`, `description`, `operator`, `year`, `dbFlags` bitmask decoded into `adsb.flags.*` booleans when readsb is configured with an aircraft database
- **Callsign prefix enrichment** — `adsb.callsign_match.{prefix, common_use}` populated from a curated OSINT prefix list when an aircraft's broadcast flight callsign starts with a known military/ISR/LE pattern
- **Alerting subsystem** — JSON-driven rules with required-condition gates (`no_position`, `position_lost`, `military`, `pia`, `callsign_match`, `low_altitude`, `loitering_near_position`) plus targeted geofences. Slack webhook delivery by default; optional ECS bearer-token alert delivery to a downstream HTTP endpoint (both can run in parallel).
- **Data stream support** — composable index templates with ILM (use `--no-datastream` for traditional indices)
- **Range enrichment** — distance in nm/km/mi, bearing with cardinal direction, elevation angle
- **Unknown-field warnings** — emits one-time log warning for unrecognized tar1090 fields
- **`--print-template` flag** — prints the current index template as a Kibana Dev Tools PUT command
- **`--verify-only` flag** — exercises the alert engine's notifier credentials and exits, useful as a deploy-time sanity check

## Quick Start

```bash
git clone <repo> /opt/sdr/adsb/tar1090elastic
cd /opt/sdr/adsb/tar1090elastic
pip3 install -r requirements.txt

# 1. Copy config templates and fill in your values
cp tar1090elastic.example.yaml  tar1090elastic.yaml
cp alert_rules.json.example     alert_rules.json
chmod 0600 tar1090elastic.yaml  # gitignored; holds ES creds + slack webhook
# Edit tar1090elastic.yaml: elasticsearch.url, tar1090.url, observer coords, slack webhook
# Edit alert_rules.json:    anomaly_rules center_lat/center_lon, geofence center

# 2. Sanity-check the merged config (secrets redacted in the output)
python3 tar1090elastic.py --print-config

# 3. Verify notifier credentials (does not touch ES or tar1090)
python3 tar1090elastic.py --verify-only

# 4. Install the systemd unit
cp tar1090-elastic.service.example tar1090-elastic.service
sudo cp tar1090-elastic.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now tar1090-elastic
sudo journalctl -u tar1090-elastic -f

# Optional: place the YAML system-wide for production
sudo mkdir -p /etc/tar1090elastic
sudo cp tar1090elastic.yaml /etc/tar1090elastic/
sudo chmod 0640 /etc/tar1090elastic/tar1090elastic.yaml
```

Already running with a CLI-only systemd unit? Skip to [Migration from CLI-only](#migration-from-cli-only) — your existing setup keeps working unchanged; migration to the YAML config is opt-in.

## Configuration

tar1090elastic supports two configuration methods that can be freely mixed. CLI flags always
win over YAML values; YAML values win over argparse defaults.

### YAML config file (recommended)

Copy the template, fill in your values, and optionally check what the merged config looks like:

```bash
cp tar1090elastic.example.yaml tar1090elastic.yaml
# edit tar1090elastic.yaml

python3 tar1090elastic.py --print-config
```

The script searches for the YAML file in this order (first match wins):

1. `--config <path>` — explicit override
2. `<script_dir>/tar1090elastic.yaml` — adjacent to the script (typical deploy)
3. `/etc/tar1090elastic/tar1090elastic.yaml` — system-wide, project-scoped (recommended for production)
4. `/etc/default/tar1090elastic.yaml` — system-wide, traditional fallback location

Required fields: `elasticsearch.url`, `elasticsearch.index`, `tar1090.url`.

```yaml
elasticsearch:
  url: https://elastic:pass@elkstack.example.com:9200
  index: tar1090

tar1090:
  url: http://adsb.example.local/tar1090
  scan_delay_s: 10

observer:
  lat: 33.0       # your receiver lat
  lon: -80.0      # your receiver lon
  alt_m: 31

alerts:
  enabled: true
  slack:
    webhook_url: https://hooks.slack.com/services/YOUR/WEBHOOK/URL
```

### Command-line flags (legacy)

All original CLI flags still work exactly as before — no changes required to existing
deployments. Pass the three required flags directly:

```bash
python3 tar1090elastic.py \
  --elasticserver=https://elastic:pass@elkstack.example.com:9200 \
  --index=tar1090 \
  --tar1090-url=http://adsb.example.local/tar1090
```

### Mixed mode

YAML provides the base configuration; any CLI flag you pass overrides the corresponding
YAML value. Useful for one-off testing or overriding a single field without editing
the config file:

```bash
python3 tar1090elastic.py --config /etc/tar1090elastic/tar1090elastic.yaml \
  --scandelay=5
```

### Diagnostics

```bash
# Print the effective merged config (secrets redacted):
python3 tar1090elastic.py --print-config

# Verify notifier credentials without connecting to ES or tar1090:
python3 tar1090elastic.py --verify-only
```

### Migration from CLI-only

If your existing service file passes `--elasticserver`, `--index`, `--tar1090-url`,
`--coord`, and `--slack-webhook` as flags, you can migrate those values to YAML:

1. Copy `tar1090elastic.example.yaml` → `tar1090elastic.yaml`
2. Move each flag's value into the corresponding YAML key (see the YAML config section above)
3. Strip the moved flags from `ExecStart` in `tar1090-elastic.service`
4. Reload: `systemctl daemon-reload && systemctl restart tar1090-elastic`

The `tar1090elastic.yaml` file is gitignored so credentials will not appear in git history.

### Systemd service

**Legacy ExecStart** (all flags inline — original method, still fully supported):

```
ExecStart=/usr/bin/python3 /opt/sdr/adsb/tar1090elastic/tar1090elastic.py \
    --elasticserver=https://elastic:pass@elkstack.example.com:9200 \
    --index=tar1090 \
    --tar1090-url=http://adsb.example.local/tar1090 \
    --coord=YOUR_LAT,YOUR_LON,YOUR_ALT_M \
    --slack-webhook=https://hooks.slack.com/services/YOUR/WEBHOOK/URL
```

**Simplified ExecStart** (credentials in `tar1090elastic.yaml`):

```
ExecStart=/usr/bin/python3 /opt/sdr/adsb/tar1090elastic/tar1090elastic.py
```

With the YAML installed at `/etc/tar1090elastic/tar1090elastic.yaml` it's picked up automatically. To override the search path explicitly (e.g. when testing an alternate file):

```
ExecStart=/usr/bin/python3 /opt/sdr/adsb/tar1090elastic/tar1090elastic.py \
    --config=/etc/tar1090elastic/tar1090elastic.yaml
```

### ECS Field Mapping

| ECS Field | Source |
|---|---|
| `@timestamp` | tar1090 `now` epoch (UTC) |
| `observer.name` | `--name` or hostname |
| `observer.geo.location` | `receiver.json` or `--coord` |
| `source.geo.location` | Aircraft lat/lon |
| `related.hosts` | ICAO hex + flight callsign |
| `event.module` | `tar1090` |
| `event.dataset` | `tar1090.aircraft` |

### Custom `adsb.*` Namespace

| Field | Type | Description |
|---|---|---|
| `adsb.hex` | keyword | ICAO hex identifier |
| `adsb.type` | keyword | Message source type (e.g. `adsb_icao`) |
| `adsb.flight` | keyword | Callsign / flight number |
| `adsb.squawk` | keyword | Transponder squawk code |
| `adsb.emergency` | keyword | Emergency status |
| `adsb.category` | keyword | Aircraft category (A1-A7, B1-B7) |
| `adsb.on_ground` | boolean | True when alt_baro reports "ground" |
| `adsb.registration` | keyword | Aircraft registration (e.g. N12345) — requires aircraft DB |
| `adsb.type_code` | keyword | ICAO type code (e.g. B738) — requires aircraft DB |
| `adsb.description` | keyword | Aircraft description — requires aircraft DB |
| `adsb.operator` | keyword | Operator/airline — requires aircraft DB |
| `adsb.year` | keyword | Manufacture year — requires aircraft DB |
| `adsb.dbflags_raw` | integer | Raw `dbFlags` bitmask — requires aircraft DB |
| `adsb.flags.military` | boolean | Military aircraft flag (dbFlags bit 0) |
| `adsb.flags.interesting` | boolean | Interesting aircraft flag (dbFlags bit 1) |
| `adsb.flags.pia` | boolean | Privacy ICAO Address flag (dbFlags bit 2) |
| `adsb.flags.ladd` | boolean | LADD-restricted flag (dbFlags bit 3) |
| `adsb.altitude.baro_ft` | integer | Barometric altitude (ft) |
| `adsb.altitude.geom_ft` | integer | Geometric altitude (ft) |
| `adsb.altitude.nav_mcp_ft` | integer | MCP/FCU selected altitude (ft) |
| `adsb.altitude.nav_fms_ft` | integer | FMS selected altitude (ft) |
| `adsb.velocity.gs_kts` | float | Ground speed (knots) |
| `adsb.velocity.ias_kts` | float | Indicated airspeed (knots) |
| `adsb.velocity.tas_kts` | float | True airspeed (knots) |
| `adsb.velocity.mach` | float | Mach number |
| `adsb.velocity.baro_rate_fpm` | integer | Baro vertical rate (ft/min) |
| `adsb.velocity.geom_rate_fpm` | integer | Geometric vertical rate (ft/min) |
| `adsb.track_deg` | float | Ground track from `track` source (degrees, 0=N) |
| `adsb.track_calc_deg` | float | Calculated ground track from `calc_track` source (degrees, 0=N) |
| `adsb.track_rate_dps` | float | Track rate of change (degrees/sec) |
| `adsb.roll_deg` | float | Roll angle (degrees) |
| `adsb.heading.magnetic_deg` | float | Magnetic heading (degrees) |
| `adsb.heading.true_deg` | float | True heading (degrees) |
| `adsb.nav.qnh_mb` | float | Altimeter setting (mb) |
| `adsb.nav.heading_deg` | float | FMS heading (degrees) |
| `adsb.nav.modes` | keyword[] | Nav modes (autopilot, vnav, tcas, etc.) |
| `adsb.atmosphere.wind_dir_deg` | float | Wind direction (degrees) |
| `adsb.atmosphere.wind_speed_kts` | float | Wind speed (knots) |
| `adsb.atmosphere.oat_c` | float | Outside air temperature (°C) |
| `adsb.atmosphere.tat_c` | float | Total air temperature (°C) |
| `adsb.integrity.*` | various | NIC, NAC, SIL, GVA, SDA, RC, version |
| `adsb.signal.rssi_dbfs` | float | Signal strength (dBFS) |
| `adsb.signal.messages` | long | Message count |
| `adsb.signal.seen_s` | float | Seconds since last message |
| `adsb.signal.seen_pos_s` | float | Seconds since last position |
| `adsb.last_position.location` | geo_point | Last known position (from lat/lon) |
| `adsb.last_position.nic` | integer | NIC at last position |
| `adsb.last_position.rc` | integer | RC at last position |
| `adsb.last_position.seen_pos_s` | float | Seconds since last position (duplicated for convenience) |
| `adsb.rough_position.location` | geo_point | FAA privacy approximate position (rr_lat/rr_lon) |
| `adsb.gps_ok_position.location` | geo_point | Last position while GPS was valid |
| `adsb.gps_ok_before` | float | Time before which GPS was valid |
| `adsb.range.distance_nm` | float | Range from receiver (nm) |
| `adsb.range.distance_km` | float | Range from receiver (km) |
| `adsb.range.distance_mi` | float | Range from receiver (mi) |
| `adsb.range.bearing_deg` | float | Bearing from receiver (degrees) |
| `adsb.range.bearing_cardinal` | keyword | Cardinal direction (N, NNE, etc.) |
| `adsb.range.elevation_deg` | float | Elevation angle from receiver |
| `adsb.snapshot.now_epoch` | double | Epoch timestamp of the aircraft.json snapshot |
| `adsb.snapshot.messages_total` | long | Total messages received by tar1090 at snapshot time |
| `adsb.time.hour_utc` | integer | Hour of day (UTC) |
| `adsb.time.day_of_week_utc` | keyword | Day name (UTC) |
| `adsb.time.hour_local` | integer | Hour of day (local) |
| `adsb.time.day_of_week_local` | keyword | Day name (local) |
| `adsb.icao_url` | keyword | adsbexchange.com tracking link |

## Installation

```bash
pip3 install -r requirements.txt
```

## Command-line Options

Config file:
```
  --config PATH            Path to YAML config file (default: auto-detect)
  --print-config           Print effective merged config (redacted) and exit
```

Core ingest:
```
  --elasticserver URL      Elasticsearch URL (e.g. https://user:pass@host:9200)
  --index NAME             Index or data stream name (default: tar1090)
  --tar1090-url URL        tar1090 base URL (e.g. http://adsb.local/tar1090)
  --scandelay SECONDS      Polling interval (default: 20)
  --coord LAT,LON,ALT_M    Receiver coordinates (overrides receiver.json)
  --name NAME              Observer name (default: hostname)
  --no-datastream          Use traditional index instead of data stream
  --skip-index-setup       Skip index/template creation
  --print-template         Print index template as Kibana Dev Tools PUT and exit
```

Alert engine:
```
  --alert-rules PATH       Path to alert_rules.json (default: adjacent to script)
  --callsign-file PATH     Path to military_callsigns.json (default: adjacent)
  --alerts-disabled        Disable the alert engine entirely
  --verify-only            Construct the engine, verify all notifier credentials, exit
```

Slack notifier:
```
  --slack-webhook URL      Slack incoming webhook URL for alert delivery
  --slack-display-name N   Display name in Slack posts (default: "ADS-B Monitor")
```

External alert API notifier (optional — most operators won't have this):
```
  --analytics-base-url U   Override alert_rules.json analytics.base_url
  --analytics-domain D     Override alert_rules.json analytics.domain
  --analytics-token T      Override alert_rules.json analytics.token
  --analytics-insecure     Skip TLS verification (self-signed certs)
```

## Example

```bash
python3 tar1090elastic.py \
    --elasticserver=http://user:pass@YOUR_ELK_HOST:9200 \
    --index=tar1090 \
    --tar1090-url=http://YOUR_TAR1090_HOST/tar1090 \
    --coord=LAT,LON,ALT_M \
    --slack-webhook=https://hooks.slack.com/services/YOUR/WEBHOOK/URL
```

## Alerting Subsystem

The engine evaluates each polled aircraft batch against the rules in `alert_rules.json` and dispatches matched alerts to one or more notifiers. The engine is non-blocking: notifier delivery happens on daemon threads so a slow webhook never delays the next ingest cycle.

Notifier credentials can be configured in three equivalent places (highest-priority wins):

1. **`tar1090elastic.yaml`** — `alerts.slack.webhook_url`, `alerts.analytics.*` (recommended: keeps all credentials in one gitignored file)
2. **CLI flags** — `--slack-webhook`, `--analytics-token`, etc. (useful for one-off runs)
3. **`alert_rules.json`** — `analytics` block (original location — still honoured when not overridden above)

### Rule families

**`anomaly_rules`** — required-condition gates. A rule fires when ALL of its listed conditions match. Available condition tokens:

| Condition | Matches when |
|---|---|
| `no_position` | Aircraft has NEVER broadcast lat/lon and `messages >= min_messages` |
| `position_lost` | Aircraft broadcast position previously but currently has none |
| `military` | `dbFlags` bit `0x0001` is set (requires aircraft DB) |
| `pia` | `dbFlags` bit `0x0004` is set — Privacy ICAO Address |
| `callsign_match` | Stripped/upcased `flight` starts with a prefix from `military_callsigns.json` |
| `low_altitude` | `alt_baro` is numeric AND `< max_altitude_ft` (rule param, default 2000) |
| `loitering_near_position` | Per-aircraft position centroid within `max_miles` of `(center_lat, center_lon)` with at least `min_observations` in-zone observations |

Each rule can also carry:
- `alert_label` — overrides the API payload `rule.name` (the human-readable label shown in dashboards)
- `alert_category` — overrides the API payload `rule.category` (used for grouping/filtering)
- `realert_minutes` — per-(aircraft, rule) cooldown (default 60, floor 1 minute)
- `enabled` — toggle the rule without removing it

**`proximity_geofence`** — array of targeted scenarios. Each entry watches a list of registrations and fires an "entered" alert when the aircraft transitions outside→inside the circle, and a "left" alert after `leave_dwell_minutes` of sustained outside-the-circle observations. Optional altitude band and type filter.

### Rules shipped by default

The committed `alert_rules.json.example` enables a conservative subset designed to produce useful signal without flooding Slack. After `cp alert_rules.json.example alert_rules.json` you get:

| Rule | Default | Required conditions |
|---|---|---|
| `silent_military_callsign` | **enabled** | `no_position` + `military` + `callsign_match` |
| `military_near_position` | **enabled** | `military` + `loitering_near_position` |
| `callsign_near_position` | **enabled** | `callsign_match` + `loitering_near_position` |
| `military_callsign` | disabled | `military` + `callsign_match` (very noisy in busy airspace; enable only if your AOR has low mil traffic) |
| `example_helicopter_fence` (proximity_geofence) | disabled | Template — fill in `registrations`, `center_lat`, `center_lon`, `radius_nm` for your scenario |

To turn a rule on or off, flip its `enabled` field in `alert_rules.json` and restart the service. The `military_near_position` and `callsign_near_position` rules both reference a `(center_lat, center_lon)` you set per-rule in the JSON — that's your "point of interest" (base, port, prison, etc.). Each rule has its own `realert_minutes` cooldown (default 60, floor 1 minute) so a single aircraft cannot flood the channel.

Aircraft DB flag matches (`military`, `pia`, `interesting`, `ladd`) require readsb to be loaded with an aircraft database — see [Aircraft Database Enrichment](#aircraft-database-enrichment-dbflags--registration--operator). Without the DB, those conditions never match and any rule depending on them silently never fires.

### Notifiers

**Slack** — incoming webhook. Configured via `alerts.slack.webhook_url` in `tar1090elastic.yaml`, `--slack-webhook` CLI flag, or the service file flag. Sends a markdown-formatted message containing all alerts from the cycle.

**External alert API (optional)** — POSTs ECS-shaped alerts to a downstream HTTP endpoint with bearer-token authentication. Configured under `alerts.analytics` in `tar1090elastic.yaml`, or in `alert_rules.json` under the `analytics` key (YAML overrides rules-file values). Omitted from the example file by default. If you don't have such an endpoint, leave the block out — Slack alone is the typical configuration.

Each fired alert fans out to every configured notifier in parallel.

### Callsign prefix list (`military_callsigns.json`)

A curated OSINT list of callsign prefixes commonly used by military/ISR/LE/government operators, with a `common_use` description per entry. Format:

```json
{
  "prefixes": [
    {"prefix": "REAPR",  "common_use": "MQ-9 Reaper UAS operations (and reportedly heavy bombers)"},
    {"prefix": "RCH",    "common_use": "USAF airlift — abbreviated REACH callsign"},
    {"prefix": "VIPER",  "common_use": "F-16 Fighting Falcon"}
  ]
}
```

Match semantics: stripped + uppercased flight callsign, `startswith()`. First match wins. Empty/missing callsign matches nothing. The list is loaded at engine startup; restart the service after edits.

Matched aircraft are enriched in their ECS doc with `adsb.callsign_match.{prefix, common_use}` for dashboard display, regardless of whether any rule fires on them.

### Callsign Reference Index (optional)

`load_callsign_reference.py` builds a separate Elasticsearch index `military_aircraft_callsigns` from the JSON file, suitable for browsing in Kibana. Useful for sanity-checking the prefix list and looking up what `common_use` text the engine would attach.

```bash
python3 load_callsign_reference.py \
    --elastic-url=https://user:pass@YOUR_ELK_HOST:9200 \
    --kibana-url=https://user:pass@YOUR_ELK_HOST:5601 \
    --insecure --overwrite
```

This creates the index + a small Kibana dashboard (`b0000004-callsigns-0001-000000000001`) for browsing.

## Elasticsearch Setup

The script auto-creates a composable index template and data stream. For manual setup, see:
- `tar1090elastic_index_template.txt` — composable index template (PUT to `_index_template/tar1090`)
- `tar1090elastic_lifecycle_policy.txt` — ILM policy (PUT to `_ilm/policy/tar1090`)

### Rolling Over the Data Stream After a Mapping Change

When you update the index template (e.g., after a schema change), existing backing indices keep
their old mapping. New fields will only appear in documents indexed after a rollover creates a
new backing index with the updated template. Run this once after deploying a new template:

```
POST tar1090/_rollover
{}
```

You can verify the new backing index has the updated mapping in Kibana Dev Tools:
```
GET .ds-tar1090-<date>-<n>/_mapping
```

## Aircraft Database Enrichment (dbFlags / registration / operator)

The `adsb.flags.*`, `adsb.registration`, `adsb.operator`, `adsb.type_code`, `adsb.description`,
and `adsb.year` fields are only populated when **readsb** is configured to load an aircraft
database. Without a database:

- `adsb.flags` is **omitted entirely** from each document (not written as `false`). This
  is intentional — absent means "no DB loaded", not "not flagged".
- `adsb.registration`, `adsb.operator`, etc. will not appear in documents.

The wiedehopf `tar1090-db` project ships a CSV (with military/interesting/PIA/LADD flags) on
its `csv` branch. readsb loads it via `--db-file`.

### 1. Download the database

```bash
sudo mkdir -p /usr/local/share/tar1090-db
sudo curl -L -o /usr/local/share/tar1090-db/aircraft.csv.gz \
  https://github.com/wiedehopf/tar1090-db/raw/refs/heads/csv/aircraft.csv.gz
```

The `-L` is required because GitHub redirects to `raw.githubusercontent.com`.

Verify:
```bash
zcat /usr/local/share/tar1090-db/aircraft.csv.gz | head -3
```

### 2. Add the readsb flags

Add `--db-file=/usr/local/share/tar1090-db/aircraft.csv.gz --db-file-lt` to your readsb
launch. On Debian/Ubuntu installs of readsb the launch arguments live in
`/etc/default/readsb` under the `DECODER_OPTIONS` variable. Example:

```
DECODER_OPTIONS="--lat 33.14196 --lon -80.10852 --max-range 450 --write-json-every 1 --db-file=/usr/local/share/tar1090-db/aircraft.csv.gz --db-file-lt"
```

Then restart:
```bash
sudo systemctl restart readsb
```

`--db-file-lt` enables the long-type description field (`desc`).

### 3. Verify

```bash
curl -s http://localhost/tar1090/data/aircraft.json | \
  jq '.aircraft[] | select(.r != null) | {hex, r, t, desc, dbFlags}' | head -40
```

Aircraft should now have `r`/`t`/`desc` populated and flagged aircraft will show `dbFlags`.

### 4. Keep the database fresh

readsb only reads the file at startup. wiedehopf updates the CSV branch frequently — set up
a weekly refresh:

```bash
sudo tee /etc/cron.weekly/update-tar1090-db <<'EOF'
#!/bin/bash
curl -L -o /usr/local/share/tar1090-db/aircraft.csv.gz.new \
  https://github.com/wiedehopf/tar1090-db/raw/refs/heads/csv/aircraft.csv.gz \
  && mv /usr/local/share/tar1090-db/aircraft.csv.gz.new /usr/local/share/tar1090-db/aircraft.csv.gz \
  && systemctl restart readsb
EOF
sudo chmod +x /etc/cron.weekly/update-tar1090-db
```

## Kibana Dashboard: ECS Version Filter

The included `ADS-B Anomaly Watch` dashboard applies a global filter of `ecs.version: "8.17.0"`.
This means only documents written by this version of tar1090elastic will appear. If you have
older data in the same data stream (written by a prior schema version without `ecs.version`),
those documents will be filtered out. This is intentional — the field structure changed
significantly. To view older data, remove or modify the `ecs.version` filter in the dashboard.

Old schema documents and new schema documents can coexist in the same data stream without
conflict. Older backing indices retain their original mapping; the filter distinguishes them.

## Kibana Saved Objects

`kibana_saved_objects.ndjson` contains:
- **Tag**: `adsb-anomaly` (orange label)
- **Lens viz**: `Military/Interesting Anomaly Watch` — per-hex datatable with last-value aggregations including the callsign-match columns
- **Discover search**: `Anomalous Mil/Interesting Aircraft` — pre-filtered table for ad-hoc exploration
- **Dashboard**: `ADS-B Anomaly Watch` — the Lens viz wrapped in a dashboard panel

Import via the bundled script:
```bash
python3 create_dashboards.py \
    --kibana-url=https://user:pass@YOUR_ELK_HOST:5601 \
    --elastic-url=https://user:pass@YOUR_ELK_HOST:9200 \
    --insecure --overwrite
```

Or manually: Stack Management → Saved Objects → Import.

The dashboard uses a global KQL filter that picks up flag-bit aircraft AND callsign-matched aircraft:
```
(adsb.flags.military: true OR adsb.flags.pia: true OR adsb.flags.interesting: true
    OR adsb.callsign_match.prefix: *) AND ecs.version: "8.17.0"
```

**Note:** Results will be empty until both:
1. readsb is configured with an aircraft database (so `dbFlags` and `adsb.callsign_match.*` can populate), AND
2. tar1090elastic v2 is deployed (writing `ecs.version: "8.17.0"` documents).

## License

GNU General Public License v3.0 — see [LICENSE](LICENSE) for the full text. The project follows the same license as the reference implementation [sparrow-wifi](https://github.com/ghostop14/sparrow-wifi).

### Using tar1090elastic as a component in your own pipeline

Running tar1090elastic as a standalone service that writes to Elasticsearch — where your own application then reads from Elasticsearch (or Kibana, or some intermediate layer) — is **aggregation** under GPLv3, not a derivative work. Your application code is **not** obligated to be GPL-licensed in that arrangement. You can ship a commercial product whose architecture includes this bridge as one of its data-ingest services, communicate with it via the Elasticsearch index it populates, and keep your own code under any license you choose.

GPL terms **do** apply when you modify the source, embed code from this project into your own program (copying functions, importing as a Python module that you then redistribute, etc.), or distribute a fork. In those cases the combined or modified work must also be GPLv3.

If you're unsure whether your intended use is aggregation or derivation, the [GNU FAQ on aggregation vs. combination](https://www.gnu.org/licenses/gpl-faq.en.html#MereAggregation) is the authoritative reference.
