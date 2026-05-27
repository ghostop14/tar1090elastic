#!/usr/bin/env python3
"""Generate kibana_callsign_objects.ndjson — the 4 saved objects for the
Military Callsign Reference dashboard. Built programmatically so the file
is reproducible and reviewable."""

import json

NOW = "2026-05-19T00:00:00.000Z"
INDEX_NAME = "military_aircraft_callsigns"

TAG_ID    = "b0000001-callsigns-0001-000000000001"
IDX_ID    = "b0000002-callsigns-0001-000000000001"
SEARCH_ID = "b0000003-callsigns-0001-000000000001"
DASH_ID   = "b0000004-callsigns-0001-000000000001"

base = {
    "coreMigrationVersion": "8.8.0",
    "created_at": NOW,
    "managed": False,
    "updated_at": NOW,
    "version": "WzEsMV0=",
}


tag = {
    **base,
    "id": TAG_ID,
    "type": "tag",
    "attributes": {
        "color": "#54B399",
        "description": "Reference: military aircraft callsign prefixes",
        "name": "callsign-reference",
    },
    "references": [],
    "typeMigrationVersion": "8.0.0",
}


index_pattern = {
    **base,
    "id": IDX_ID,
    "type": "index-pattern",
    "attributes": {
        "fieldAttrs": "{}",
        "fieldFormatMap": "{}",
        "fields": "[]",
        "name": "military_aircraft_callsigns",
        "runtimeFieldMap": "{}",
        "sourceFilters": "[]",
        # No timeFieldName — this is reference data, not time-series.
        "title": INDEX_NAME,
        "typeMeta": "{}",
    },
    "references": [],
    "typeMigrationVersion": "8.0.0",
}


search = {
    **base,
    "id": SEARCH_ID,
    "type": "search",
    "attributes": {
        "title": "Military Callsign Reference",
        "description": "All known military/ISR/LE callsign prefixes with their common-use descriptions.",
        "columns": ["prefix", "common_use"],
        "sort": [["prefix", "asc"]],
        "kibanaSavedObjectMeta": {
            "searchSourceJSON": json.dumps({
                "query": {"language": "kuery", "query": ""},
                "filter": [],
                "indexRefName": "kibanaSavedObjectMeta.searchSourceJSON.index",
            }),
        },
    },
    "references": [
        {
            "id": IDX_ID,
            "name": "kibanaSavedObjectMeta.searchSourceJSON.index",
            "type": "index-pattern",
        },
        {
            "id": TAG_ID,
            "name": "tag-ref-callsigns",
            "type": "tag",
        },
    ],
    "typeMigrationVersion": "10.5.0",
}


# Dashboard with one panel embedding the saved search.
# embeddableConfig is required for Kibana 8.19+ — empty enhancements is fine.
panel = {
    "version": "8.17.0",
    "type": "search",
    "gridData": {"x": 0, "y": 0, "w": 48, "h": 32, "i": "panel_callsigns"},
    "panelIndex": "panel_callsigns",
    "embeddableConfig": {"enhancements": {}},
    "panelRefName": "panel_callsigns",
}

dashboard = {
    **base,
    "id": DASH_ID,
    "type": "dashboard",
    "attributes": {
        "title": "Military Callsign Reference",
        "description": "Browse the full list of OSINT-curated military/ISR/LE callsign prefixes used by the ADS-B enrichment pipeline.",
        "timeRestore": False,
        "optionsJSON": json.dumps({
            "useMargins": True,
            "syncColors": False,
            "syncCursor": True,
            "syncTooltips": False,
            "hidePanelTitles": False,
        }),
        "panelsJSON": json.dumps([panel]),
        "controlGroupInput": {
            "controlStyle": "oneLine",
            "chainingSystem": "HIERARCHICAL",
            "panelsJSON": "{}",
            "ignoreParentSettingsJSON": json.dumps({
                "ignoreFilters": False,
                "ignoreQuery": False,
                "ignoreTimerange": False,
                "ignoreValidations": False,
            }),
        },
        "kibanaSavedObjectMeta": {
            "searchSourceJSON": json.dumps({
                "query": {"query": "", "language": "kuery"},
                "filter": [],
            }),
        },
    },
    "references": [
        {
            "id": TAG_ID,
            "name": "tag-ref-callsigns",
            "type": "tag",
        },
        {
            "id": SEARCH_ID,
            "name": "panel_callsigns",
            "type": "search",
        },
    ],
    "typeMigrationVersion": "10.2.0",
}


out_path = "/opt/sdr/adsb/tar1090elastic/kibana_callsign_objects.ndjson"
with open(out_path, "w") as f:
    for obj in (tag, index_pattern, search, dashboard):
        f.write(json.dumps(obj) + "\n")

# Verify round-trip
with open(out_path) as f:
    for i, line in enumerate(f):
        json.loads(line)
print(f"Wrote 4 objects to {out_path}")
