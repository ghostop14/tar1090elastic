#!/usr/bin/python3

"""tar1090elastic - Bridge to import tar1090 aircraft data into Elasticsearch.

Queries a tar1090 server's aircraft.json API, converts each aircraft record
into an ECS 8.17.0 compliant document with a structured adsb.* custom
namespace, and bulk-indexes them into Elasticsearch via data streams.
"""

import argparse
import datetime
import json
import logging
import math
import os
import platform
import sys
from time import sleep
from time import monotonic as _monotonic

import requests
from geopy.distance import geodesic

from alerts import AlertEngine
import search_client as sc
from service_config import load_config, print_config

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
ECS_VERSION = "8.17.0"
HOSTNAME = platform.node()
NM_TO_KM = 1.852
NM_TO_MI = 1.15078
FT_TO_M = 0.3048

CARDINAL_DIRS = [
    "N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
    "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW",
]

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
)
log = logging.getLogger("tar1090elastic")

# Per-key warning tracker: only emit one warning per unknown field per run.
_unknown_field_warned = set()

# ---------------------------------------------------------------------------
# Utility helpers
# ---------------------------------------------------------------------------

def bearing_to_cardinal(deg):
    """Convert a bearing in degrees to a 16-point cardinal direction."""
    idx = round(deg / 22.5) % 16
    return CARDINAL_DIRS[idx]


def calculate_bearing(lat1, lon1, lat2, lon2):
    """Return bearing in degrees from point 1 to point 2."""
    lat1_r, lat2_r = math.radians(lat1), math.radians(lat2)
    dlon = math.radians(lon2 - lon1)
    x = math.sin(dlon) * math.cos(lat2_r)
    y = (math.cos(lat1_r) * math.sin(lat2_r)
         - math.sin(lat1_r) * math.cos(lat2_r) * math.cos(dlon))
    deg = math.degrees(math.atan2(x, y))
    return deg % 360.0


def calculate_elevation(range_ft, altitude_ft):
    """Return elevation angle in degrees from receiver to aircraft."""
    if range_ft <= 0.0:
        return 90.0
    return math.degrees(math.atan2(altitude_ft, range_ft))


# ---------------------------------------------------------------------------
# tar1090 HTTP interface
# ---------------------------------------------------------------------------

def fetch_json(url, timeout=6):
    """Fetch JSON from *url*, return parsed dict or None on failure."""
    try:
        resp = requests.get(url, timeout=timeout)
        resp.raise_for_status()
        return resp.json()
    except requests.RequestException as exc:
        log.warning("HTTP request failed for %s: %s", url, exc)
        return None
    except (json.JSONDecodeError, ValueError) as exc:
        log.warning("JSON parse failed for %s: %s", url, exc)
        return None


def fetch_receiver_info(base_url):
    """Return receiver metadata from tar1090's receiver.json."""
    url = f"{base_url}/data/receiver.json"
    return fetch_json(url)


def fetch_aircraft(base_url):
    """Return aircraft data dict from tar1090's aircraft.json."""
    url = f"{base_url}/data/aircraft.json"
    return fetch_json(url)


# ---------------------------------------------------------------------------
# ECS document section builders
# ---------------------------------------------------------------------------

# The set of all known tar1090 aircraft record keys.  Any key found in a
# record that is NOT in this set will trigger a one-time-per-run warning so
# operators know when tar1090 adds new fields that the ingester doesn't yet
# handle.
_KNOWN_AC_KEYS = {
    # identity
    "hex", "type", "flight", "r", "t", "desc", "ownOp", "year",
    # squawk / emergency
    "squawk", "emergency",
    # category
    "category",
    # altitude
    "alt_baro", "alt_geom", "nav_altitude_mcp",
    # velocity
    "gs", "ias", "tas", "mach",
    "baro_rate", "geom_rate",
    # heading / track
    "track", "calc_track", "track_rate", "roll",
    "mag_heading", "true_heading",
    # nav
    "nav_qnh", "nav_heading", "nav_modes", "nav_altitude_fms",
    # integrity
    "nic", "rc", "version", "nic_baro", "nac_p", "nac_v",
    "sil", "sil_type", "gva", "sda",
    # flags
    "alert", "spi",
    # range/direction from receiver (tar1090 native)
    "r_dst", "r_dir",
    # position
    "lat", "lon", "seen_pos",
    # rough position (FAA privacy extension)
    "rr_lat", "rr_lon",
    # GPS OK position
    "gpsOkLat", "gpsOkLon", "gpsOkBefore",
    # dbFlags (aircraft database flags bitmask)
    "dbFlags",
    # atmosphere
    "wind_dir", "wind_speed", "oat", "tat",
    # signal / source
    "mlat", "tisb",
    "messages", "seen", "rssi",
    # snapshot fields (present at aircraft.json root, not per-aircraft —
    # but guard against them appearing anyway)
    "now", "messages",
}


def _warn_unknown_fields(ac):
    """Emit a one-time warning for each unknown field in an aircraft record."""
    for key in ac:
        if key not in _KNOWN_AC_KEYS and key not in _unknown_field_warned:
            log.warning(
                "Unknown tar1090 field '%s' (value sample: %r) — "
                "consider adding extraction logic.",
                key, ac[key],
            )
            _unknown_field_warned.add(key)


def _build_identity_section(ac):
    """Return (adsb_partial, flight, hex_code) for identity fields."""
    adsb = {}
    hex_code = ac.get("hex", "")
    flight = ac.get("flight", "").strip()

    if hex_code:
        adsb["hex"] = hex_code
    if ac.get("type"):
        adsb["type"] = ac["type"]
    if flight:
        adsb["flight"] = flight
    if ac.get("squawk"):
        adsb["squawk"] = ac["squawk"]
    if ac.get("emergency") is not None:
        adsb["emergency"] = ac["emergency"]
    if ac.get("category"):
        adsb["category"] = ac["category"]

    # Aircraft database enrichment fields (populated when readsb loads a
    # database such as the ADS-B Exchange aircraft db).
    if ac.get("r"):
        adsb["registration"] = ac["r"]
    if ac.get("t"):
        adsb["type_code"] = ac["t"]
    if ac.get("desc"):
        adsb["description"] = ac["desc"]
    if ac.get("ownOp"):
        adsb["operator"] = ac["ownOp"]
    if ac.get("year"):
        adsb["year"] = ac["year"]

    # dbFlags — store raw bitmask AND decode into boolean sub-fields.
    # Only emit the flags object when dbFlags is present; absent means the
    # aircraft DB is not loaded, not that none of the flags are set.
    db_flags = ac.get("dbFlags")
    if db_flags is not None:
        adsb["dbflags_raw"] = db_flags
        adsb["flags"] = {
            "military":    bool(db_flags & 0x0001),
            "interesting": bool(db_flags & 0x0002),
            "pia":         bool(db_flags & 0x0004),
            "ladd":        bool(db_flags & 0x0008),
        }

    return adsb, flight, hex_code


def _build_altitude_section(ac):
    """Return (altitude dict, on_ground bool).  altitude may be empty."""
    altitude = {}
    on_ground = False

    alt_baro = ac.get("alt_baro")
    if isinstance(alt_baro, str):
        # tar1090 returns the string "ground" when aircraft is on the ground
        altitude["baro_ft"] = 0
        on_ground = True
    elif alt_baro is not None:
        altitude["baro_ft"] = alt_baro

    if ac.get("alt_geom") is not None:
        altitude["geom_ft"] = ac["alt_geom"]
    if ac.get("nav_altitude_mcp") is not None:
        altitude["nav_mcp_ft"] = ac["nav_altitude_mcp"]
    if ac.get("nav_altitude_fms") is not None:
        altitude["nav_fms_ft"] = ac["nav_altitude_fms"]

    return altitude, on_ground


def _build_velocity_section(ac):
    """Return velocity dict; may be empty."""
    velocity = {}
    if ac.get("gs") is not None:
        velocity["gs_kts"] = ac["gs"]
    if ac.get("ias") is not None:
        velocity["ias_kts"] = ac["ias"]
    if ac.get("tas") is not None:
        velocity["tas_kts"] = ac["tas"]
    if ac.get("mach") is not None:
        velocity["mach"] = ac["mach"]
    if ac.get("baro_rate") is not None:
        velocity["baro_rate_fpm"] = ac["baro_rate"]
    if ac.get("geom_rate") is not None:
        velocity["geom_rate_fpm"] = ac["geom_rate"]
    return velocity


def _build_heading_track_section(ac, adsb):
    """Populate track/heading/roll fields directly into *adsb* dict."""
    if ac.get("track") is not None:
        adsb["track_deg"] = ac["track"]
    if ac.get("calc_track") is not None:
        adsb["track_calc_deg"] = ac["calc_track"]
    if ac.get("track_rate") is not None:
        adsb["track_rate_dps"] = ac["track_rate"]
    if ac.get("roll") is not None:
        adsb["roll_deg"] = ac["roll"]

    heading = {}
    if ac.get("mag_heading") is not None:
        heading["magnetic_deg"] = ac["mag_heading"]
    if ac.get("true_heading") is not None:
        heading["true_deg"] = ac["true_heading"]
    if heading:
        adsb["heading"] = heading


def _build_nav_section(ac):
    """Return nav dict; may be empty."""
    nav = {}
    if ac.get("nav_qnh") is not None:
        nav["qnh_mb"] = ac["nav_qnh"]
    if ac.get("nav_heading") is not None:
        nav["heading_deg"] = ac["nav_heading"]
    if ac.get("nav_modes"):
        nav["modes"] = ac["nav_modes"]
    return nav


def _build_atmosphere_section(ac):
    """Return atmosphere dict; may be empty."""
    atm = {}
    if ac.get("wind_dir") is not None:
        atm["wind_dir_deg"] = ac["wind_dir"]
    if ac.get("wind_speed") is not None:
        atm["wind_speed_kts"] = ac["wind_speed"]
    if ac.get("oat") is not None:
        atm["oat_c"] = ac["oat"]
    if ac.get("tat") is not None:
        atm["tat_c"] = ac["tat"]
    return atm


def _build_integrity_section(ac):
    """Return integrity dict; may be empty."""
    integrity = {}
    for field in ("nic", "rc", "version", "nic_baro", "nac_p", "nac_v",
                  "sil", "gva", "sda"):
        if ac.get(field) is not None:
            integrity[field] = ac[field]
    if ac.get("sil_type"):
        integrity["sil_type"] = ac["sil_type"]
    return integrity


def _build_signal_section(ac):
    """Return signal dict; may be empty."""
    signal = {}
    if ac.get("rssi") is not None:
        signal["rssi_dbfs"] = ac["rssi"]
    if ac.get("messages") is not None:
        signal["messages"] = ac["messages"]
    if ac.get("seen") is not None:
        signal["seen_s"] = ac["seen"]
    if ac.get("seen_pos") is not None:
        signal["seen_pos_s"] = ac["seen_pos"]
    return signal


def _build_last_position_section(ac):
    """Return last_position dict; may be empty."""
    ac_lat = ac.get("lat")
    ac_lon = ac.get("lon")
    if ac_lat is None or ac_lon is None:
        return {}
    last_pos = {
        "location": {"lat": ac_lat, "lon": ac_lon},
    }
    if ac.get("nic") is not None:
        last_pos["nic"] = ac["nic"]
    if ac.get("rc") is not None:
        last_pos["rc"] = ac["rc"]
    if ac.get("seen_pos") is not None:
        last_pos["seen_pos_s"] = ac["seen_pos"]
    return last_pos


def _build_extended_position_sections(ac):
    """Return (rough_position dict, gps_ok_position dict, gps_ok_before).

    rough_position: populated from rr_lat/rr_lon (FAA privacy LADD/PIA).
    gps_ok_position: populated from gpsOkLat/gpsOkLon.
    gps_ok_before: float seconds, or None.
    """
    rough = {}
    rr_lat = ac.get("rr_lat")
    rr_lon = ac.get("rr_lon")
    if rr_lat is not None and rr_lon is not None:
        rough["location"] = {"lat": rr_lat, "lon": rr_lon}

    gps_ok = {}
    gok_lat = ac.get("gpsOkLat")
    gok_lon = ac.get("gpsOkLon")
    if gok_lat is not None and gok_lon is not None:
        gps_ok["location"] = {"lat": gok_lat, "lon": gok_lon}

    gps_ok_before = ac.get("gpsOkBefore")

    return rough, gps_ok, gps_ok_before


def _build_range_section(ac, altitude, receiver_geo):
    """Return range dict; may be empty."""
    range_info = {}
    ac_lat = ac.get("lat")
    ac_lon = ac.get("lon")

    # Use tar1090's native range/direction if available (preferred)
    if ac.get("r_dst") is not None:
        r_nm = ac["r_dst"]
        range_info["distance_nm"] = round(r_nm, 3)
        range_info["distance_km"] = round(r_nm * NM_TO_KM, 3)
        range_info["distance_mi"] = round(r_nm * NM_TO_MI, 3)
    if ac.get("r_dir") is not None:
        range_info["bearing_deg"] = round(ac["r_dir"], 1)
        range_info["bearing_cardinal"] = bearing_to_cardinal(ac["r_dir"])

    # Fall back to manual geodesic calculation if tar1090 didn't provide range
    if not range_info and receiver_geo and ac_lat is not None and ac_lon is not None:
        coord_rx = (receiver_geo["lat"], receiver_geo["lon"])
        coord_ac = (ac_lat, ac_lon)
        dist = geodesic(coord_rx, coord_ac)
        range_info["distance_km"] = round(dist.km, 3)
        range_info["distance_mi"] = round(dist.miles, 3)
        range_info["distance_nm"] = round(dist.nm, 3)
        bearing = calculate_bearing(receiver_geo["lat"], receiver_geo["lon"],
                                    ac_lat, ac_lon)
        range_info["bearing_deg"] = round(bearing, 1)
        range_info["bearing_cardinal"] = bearing_to_cardinal(bearing)

    # Elevation angle (requires range and altitude)
    if range_info.get("distance_nm") is not None:
        alt_ft = altitude.get("nav_mcp_ft") or altitude.get("baro_ft")
        if alt_ft is not None:
            range_ft = range_info["distance_nm"] * 6076.12  # nm to feet
            if range_ft > 0:
                range_info["elevation_deg"] = round(
                    calculate_elevation(range_ft, alt_ft), 2
                )

    return range_info


# ---------------------------------------------------------------------------
# ECS document builder (orchestrates section builders)
# ---------------------------------------------------------------------------

def build_ecs_document(ac, timestamp_iso, observer_info, receiver_geo,
                       snapshot_info=None, callsign_match=None):
    """Build an ECS 8.17.0 compliant document from a single aircraft entry.

    Parameters
    ----------
    ac : dict
        Single aircraft record from tar1090.
    timestamp_iso : str
        ISO 8601 timestamp string (UTC).
    observer_info : dict
        Observer metadata (name, hostname, product, version).
    receiver_geo : dict or None
        {"lat": float, "lon": float, "alt_m": float} or None.
    snapshot_info : dict or None
        {"now_epoch": float, "messages_total": int} from aircraft.json root.
    callsign_match : dict or None
        {"prefix": str, "common_use": str} from AlertEngine.match_callsign,
        or None when the flight callsign doesn't match a known prefix.
        Attached to adsb.callsign_match for dashboard display.
    """
    now_utc = datetime.datetime.now(datetime.timezone.utc)

    # Warn about unknown fields (once per key per run)
    _warn_unknown_fields(ac)

    # --- Identity ---
    adsb, flight, hex_code = _build_identity_section(ac)

    doc = {
        "@timestamp": timestamp_iso,
        "ecs": {"version": ECS_VERSION},
        "event": {
            "kind": "event",
            "category": ["network"],
            "type": ["info"],
            "module": "tar1090",
            "dataset": "tar1090.aircraft",
            "action": "aircraft-observed",
            "created": now_utc.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        },
        "observer": observer_info.copy(),
        "related": {"hosts": []},
    }

    # message
    if flight:
        doc["message"] = f"{flight} detected"
    elif hex_code:
        doc["message"] = f"{hex_code} detected"

    # related.hosts for correlation
    if hex_code:
        doc["related"]["hosts"].append(hex_code)
    if flight:
        doc["related"]["hosts"].append(flight)

    # --- Observer geo ---
    if receiver_geo:
        doc["observer"]["geo"] = {
            "location": {"lat": receiver_geo["lat"], "lon": receiver_geo["lon"]},
        }
        if receiver_geo.get("alt_m") is not None:
            doc["observer"]["geo"]["altitude"] = receiver_geo["alt_m"]

    # --- Source geo (aircraft position) ---
    ac_lat = ac.get("lat")
    ac_lon = ac.get("lon")
    if ac_lat is not None and ac_lon is not None:
        doc["source"] = {
            "geo": {
                "location": {"lat": ac_lat, "lon": ac_lon},
                "name": "aircraft position",
            }
        }

    # --- Time enrichment ---
    ts_utc = datetime.datetime.fromisoformat(timestamp_iso.replace("Z", "+00:00"))
    try:
        ts_local = ts_utc.astimezone()
    except Exception:
        ts_local = ts_utc

    # --- Altitude ---
    altitude, on_ground = _build_altitude_section(ac)
    if on_ground:
        adsb["on_ground"] = True
    if altitude:
        adsb["altitude"] = altitude

    # --- Velocity ---
    velocity = _build_velocity_section(ac)
    if velocity:
        adsb["velocity"] = velocity

    # --- Heading / track / roll ---
    _build_heading_track_section(ac, adsb)

    # --- Nav ---
    nav = _build_nav_section(ac)
    if nav:
        adsb["nav"] = nav

    # --- Atmosphere ---
    atmosphere = _build_atmosphere_section(ac)
    if atmosphere:
        adsb["atmosphere"] = atmosphere

    # --- Integrity ---
    integrity = _build_integrity_section(ac)
    if integrity:
        adsb["integrity"] = integrity

    # --- Signal ---
    signal = _build_signal_section(ac)
    if signal:
        adsb["signal"] = signal

    # --- MLAT / TIS-B source flags ---
    if ac.get("mlat"):
        adsb["mlat"] = ac["mlat"]
    if ac.get("tisb"):
        adsb["tisb"] = ac["tisb"]

    # --- Alert and SPI flags ---
    # Use explicit `is not None` check so that a numeric 0 (not set) is still
    # recorded as False, rather than being silently dropped.
    if ac.get("alert") is not None:
        adsb["alert"] = bool(ac["alert"])
    if ac.get("spi") is not None:
        adsb["spi"] = bool(ac["spi"])

    # --- Last known position (last_position) ---
    last_position = _build_last_position_section(ac)
    if last_position:
        adsb["last_position"] = last_position

    # --- Extended position (rough / GPS-ok) ---
    rough_pos, gps_ok_pos, gps_ok_before = _build_extended_position_sections(ac)
    if rough_pos:
        adsb["rough_position"] = rough_pos
    if gps_ok_pos:
        adsb["gps_ok_position"] = gps_ok_pos
    if gps_ok_before is not None:
        adsb["gps_ok_before"] = gps_ok_before

    # --- Range ---
    range_info = _build_range_section(ac, altitude, receiver_geo)
    if range_info:
        adsb["range"] = range_info

    # --- ICAO tracking URL ---
    if hex_code:
        adsb["icao_url"] = f"https://tar1090.adsbexchange.com/?icao={hex_code}"

    # --- Time enrichment ---
    adsb["time"] = {
        "hour_utc": ts_utc.hour,
        "day_of_week_utc": ts_utc.strftime("%A"),
        "hour_local": ts_local.hour,
        "day_of_week_local": ts_local.strftime("%A"),
    }

    # --- Snapshot metadata (aircraft.json root fields) ---
    if snapshot_info:
        adsb["snapshot"] = snapshot_info

    # --- Callsign enrichment ---
    # Attached when AlertEngine.match_callsign returns a hit; surfaces the
    # OSINT-curated common_use in the dashboard for both alerting and analysis.
    if callsign_match:
        adsb["callsign_match"] = callsign_match

    doc["adsb"] = adsb
    return doc


# ---------------------------------------------------------------------------
# Search backend operations (via search_client abstraction)
# ---------------------------------------------------------------------------

def connect_backend(server_url, resolved_backend, username="", password="",
                    api_key="", verify_tls=True):
    """Create and return a SearchClient for the resolved backend."""
    try:
        client = sc.make_client(
            backend=resolved_backend, url=server_url,
            username=username, password=password,
            api_key=api_key, verify_tls=verify_tls,
        )
        info = client.cluster_info()
        log.info("Connected to %s %s (%s)",
                 resolved_backend,
                 (info.get("version") or {}).get("number", "?"),
                 info.get("cluster_name", "?"))
        return client
    except Exception as exc:
        log.error("Failed to connect to %s: %s", resolved_backend, exc)
        return None


def setup_data_stream(client, index_name, policy_name, policy_body):
    """Create a composable index template and bootstrap the ES data stream.

    Uses a composable index template targeting the data stream pattern.
    Idempotent — safe to call on every startup.
    """
    template_body = build_index_template(index_name)
    sc.ensure_data_stream(
        client,
        template_name=index_name,
        template_body=template_body,
        policy_name=policy_name,
        policy_body=policy_body,
        stream_name=index_name,
    )


def setup_os_alias(client, index_name, policy_name, policy_body):
    """Create write-alias + rollover + ISM policy for OpenSearch.

    Idempotent — safe to call on every startup.
    """
    # build_index_template returns an ES-flavored body with `data_stream: {}`.
    # Strip the ES-only field so OpenSearch installs it as a regular composable
    # template against the write-alias-fronted indices.
    template_body = dict(build_index_template(index_name))
    template_body.pop("data_stream", None)
    sc.ensure_index_setup(
        client,
        template_name=index_name,
        template_body=template_body,
        policy_name=policy_name,
        policy_body=policy_body,
        alias=index_name,
        initial_index=f"{index_name}-000001",
    )


def setup_legacy_index(client, index_name):
    """Create a traditional index (non-data-stream) for compatibility.

    Used when --no-datastream is specified (ES only).
    """
    if client.index_exists(index_name):
        log.info("Index '%s' already exists.", index_name)
        return

    mapping = build_index_mapping()
    try:
        client.create_index(index_name, {
            "mappings": mapping["mappings"],
            "settings": mapping.get("settings", {}),
        })
        log.info("Created index '%s'.", index_name)
    except Exception as exc:
        log.error("Failed to create index: %s", exc)
        raise


def build_index_mapping():
    """Return the index mapping dict for ECS + adsb.* fields."""
    return {
        "settings": {
            "number_of_shards": 1,
            "number_of_replicas": 0,
        },
        "mappings": {
            "properties": {
                # ECS core
                "@timestamp": {"type": "date"},
                "ecs": {"properties": {
                    "version": {"type": "keyword"},
                }},
                "message": {"type": "text"},
                "event": {"properties": {
                    "kind": {"type": "keyword"},
                    "category": {"type": "keyword"},
                    "type": {"type": "keyword"},
                    "module": {"type": "keyword"},
                    "dataset": {"type": "keyword"},
                    "action": {"type": "keyword"},
                    "created": {"type": "date"},
                }},

                # Observer (receiver)
                "observer": {"properties": {
                    "type": {"type": "keyword"},
                    "vendor": {"type": "keyword"},
                    "product": {"type": "keyword"},
                    "name": {"type": "keyword"},
                    "hostname": {"type": "keyword"},
                    "version": {"type": "keyword"},
                    "geo": {"properties": {
                        "location": {"type": "geo_point"},
                        "altitude": {"type": "float"},
                    }},
                }},

                # Source (aircraft)
                "source": {"properties": {
                    "geo": {"properties": {
                        "location": {"type": "geo_point"},
                        "name": {"type": "keyword"},
                    }},
                }},

                # Related
                "related": {"properties": {
                    "hosts": {"type": "keyword"},
                }},

                # Custom: adsb.* (dynamic: false — unknown sub-fields
                # will not be auto-mapped and silently dropped instead
                # of polluting the index with unexpected types)
                "adsb": {
                    "dynamic": "false",
                    "properties": {
                        # Identity
                        "hex": {"type": "keyword"},
                        "type": {"type": "keyword"},
                        "flight": {"type": "keyword"},
                        "squawk": {"type": "keyword"},
                        "emergency": {"type": "keyword"},
                        "category": {"type": "keyword"},
                        "on_ground": {"type": "boolean"},
                        "alert": {"type": "boolean"},
                        "spi": {"type": "boolean"},
                        "mlat": {"type": "keyword"},
                        "tisb": {"type": "keyword"},
                        "icao_url": {"type": "keyword"},

                        # Aircraft DB enrichment
                        "registration": {"type": "keyword"},
                        "type_code": {"type": "keyword"},
                        "description": {"type": "keyword"},
                        "operator": {"type": "keyword"},
                        "year": {"type": "keyword"},
                        "dbflags_raw": {"type": "integer"},

                        # dbFlags decoded booleans
                        "flags": {"properties": {
                            "military":    {"type": "boolean"},
                            "interesting": {"type": "boolean"},
                            "pia":         {"type": "boolean"},
                            "ladd":        {"type": "boolean"},
                        }},

                        # Altitude
                        "altitude": {"properties": {
                            "baro_ft":    {"type": "integer"},
                            "geom_ft":    {"type": "integer"},
                            "nav_mcp_ft": {"type": "integer"},
                            "nav_fms_ft": {"type": "integer"},
                        }},

                        # Velocity
                        "velocity": {"properties": {
                            "gs_kts":          {"type": "float"},
                            "ias_kts":         {"type": "float"},
                            "tas_kts":         {"type": "float"},
                            "mach":            {"type": "float"},
                            "baro_rate_fpm":   {"type": "integer"},
                            "geom_rate_fpm":   {"type": "integer"},
                        }},

                        # Track / heading / roll
                        "track_deg":      {"type": "float"},
                        "track_calc_deg": {"type": "float"},
                        "track_rate_dps": {"type": "float"},
                        "roll_deg":       {"type": "float"},
                        "heading": {"properties": {
                            "magnetic_deg": {"type": "float"},
                            "true_deg":     {"type": "float"},
                        }},

                        # Nav
                        "nav": {"properties": {
                            "qnh_mb":     {"type": "float"},
                            "heading_deg": {"type": "float"},
                            "modes":      {"type": "keyword"},
                        }},

                        # Atmosphere
                        "atmosphere": {"properties": {
                            "wind_dir_deg":   {"type": "float"},
                            "wind_speed_kts": {"type": "float"},
                            "oat_c":          {"type": "float"},
                            "tat_c":          {"type": "float"},
                        }},

                        # Integrity
                        "integrity": {"properties": {
                            "nic":      {"type": "integer"},
                            "rc":       {"type": "integer"},
                            "version":  {"type": "integer"},
                            "nic_baro": {"type": "integer"},
                            "nac_p":    {"type": "integer"},
                            "nac_v":    {"type": "integer"},
                            "sil":      {"type": "integer"},
                            "sil_type": {"type": "keyword"},
                            "gva":      {"type": "integer"},
                            "sda":      {"type": "integer"},
                        }},

                        # Signal quality
                        "signal": {"properties": {
                            "rssi_dbfs":  {"type": "float"},
                            "messages":   {"type": "long"},
                            "seen_s":     {"type": "float"},
                            "seen_pos_s": {"type": "float"},
                        }},

                        # Last known position (with accuracy info)
                        "last_position": {"properties": {
                            "location":   {"type": "geo_point"},
                            "nic":        {"type": "integer"},
                            "rc":         {"type": "integer"},
                            "seen_pos_s": {"type": "float"},
                        }},

                        # Rough position (FAA privacy LADD/PIA extension)
                        "rough_position": {"properties": {
                            "location": {"type": "geo_point"},
                        }},

                        # GPS-OK position (last position while GPS was valid)
                        "gps_ok_position": {"properties": {
                            "location": {"type": "geo_point"},
                        }},
                        "gps_ok_before": {"type": "float"},

                        # Range from receiver
                        "range": {"properties": {
                            "distance_nm":      {"type": "float"},
                            "distance_km":      {"type": "float"},
                            "distance_mi":      {"type": "float"},
                            "bearing_deg":      {"type": "float"},
                            "bearing_cardinal": {"type": "keyword"},
                            "elevation_deg":    {"type": "float"},
                        }},

                        # Time enrichment
                        "time": {"properties": {
                            "hour_utc":         {"type": "integer"},
                            "day_of_week_utc":  {"type": "keyword"},
                            "hour_local":       {"type": "integer"},
                            "day_of_week_local": {"type": "keyword"},
                        }},

                        # Snapshot metadata (from aircraft.json root)
                        "snapshot": {"properties": {
                            "now_epoch":      {"type": "double"},
                            "messages_total": {"type": "long"},
                        }},

                        # Callsign-prefix match enrichment (from military_callsigns.json)
                        "callsign_match": {"properties": {
                            "prefix":     {"type": "keyword"},
                            "common_use": {"type": "keyword"},
                        }},
                    },
                },
            }
        }
    }


def build_index_template(index_name):
    """Return a composable index template body for data streams."""
    mapping = build_index_mapping()
    return {
        "index_patterns": [f"{index_name}*"],
        "data_stream": {},
        "priority": 500,
        "template": {
            "settings": mapping["settings"],
            "mappings": mapping["mappings"],
        },
    }


def print_index_template(index_name):
    """Print the index template as a Kibana Dev Tools PUT command."""
    template_body = build_index_template(index_name)
    print(f"PUT _index_template/{index_name}")
    print(json.dumps(template_body, indent=2))


def bulk_index(client, index_name, documents, resolved_backend, no_datastream=False):
    """Bulk-index a list of ECS documents into the given index/data stream.

    op_type selection:
      ES + data stream (default): op_type='create' (required by data streams)
      ES + legacy index (--no-datastream): op_type='' (standard index writes)
      OS + write alias: op_type='' (alias writes don't need create)
    """
    if not documents:
        return

    if resolved_backend == "elasticsearch" and not no_datastream:
        op = "create"
    else:
        op = ""

    actions = list(sc.build_bulk_actions(documents, index_name, op_type=op))

    try:
        success, errors = client.bulk(actions)
        if errors:
            log.warning("Bulk index completed with %d errors.", len(errors))
            for err in errors[:3]:
                log.warning("  %s", err)
        else:
            log.info("Indexed %d aircraft documents.", success)
    except Exception as exc:
        log.error("Bulk index failed: %s", exc)


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------

def resolve_receiver_geo(args, base_url):
    """Determine receiver coordinates from receiver.json or CLI args.

    Priority: receiver.json (auto-detected), then --coord override.
    Returns {"lat": float, "lon": float, "alt_m": float|None} or None.
    """
    geo = None

    # Try receiver.json first
    receiver = fetch_receiver_info(base_url)
    if receiver and receiver.get("lat") and receiver.get("lon"):
        geo = {
            "lat": receiver["lat"],
            "lon": receiver["lon"],
            "alt_m": None,
        }
        log.info("Receiver position from receiver.json: %.6f, %.6f",
                 geo["lat"], geo["lon"])

    # CLI --coord overrides (also provides altitude)
    if args.coord:
        parts = args.coord.split(",")
        if len(parts) == 3:
            geo = {
                "lat": float(parts[0]),
                "lon": float(parts[1]),
                "alt_m": float(parts[2]),
            }
            log.info("Receiver position from --coord: %.6f, %.6f, %.1fm",
                     geo["lat"], geo["lon"], geo["alt_m"])
        else:
            log.error("--coord must be lat,lon,alt_m (got %d components)",
                      len(parts))
            sys.exit(1)

    if geo is None:
        log.warning("No receiver coordinates available. Range calculations "
                    "will depend on tar1090 native r_dst/r_dir fields.")

    return geo


def build_observer_info(args, receiver_info):
    """Build the static observer metadata dict."""
    observer = {
        "type": "sensor",
        "vendor": "readsb",
        "product": "tar1090",
        "name": args.name or HOSTNAME,
        "hostname": HOSTNAME,
    }
    if receiver_info and receiver_info.get("version"):
        observer["version"] = receiver_info["version"]
    return observer


def main():
    argparser = argparse.ArgumentParser(
        description="tar1090 to Elasticsearch / OpenSearch bridge (ECS 8.17.0)")
    argparser.add_argument(
        "--elasticserver", default=None,
        help="Elasticsearch / OpenSearch URL, e.g. https://user:pass@host:9200")
    argparser.add_argument(
        "--backend-type", dest="backend_type",
        choices=["auto", "elasticsearch", "opensearch"],
        default="auto",
        help="Search backend (default: auto-detect from cluster /). "
             "Use 'elasticsearch' or 'opensearch' to skip the probe.")
    argparser.add_argument(
        "--username", default="",
        help="Basic-auth username (alternative to URL-embedded creds)")
    argparser.add_argument(
        "--password", default="",
        help="Basic-auth password")
    argparser.add_argument(
        "--api-key", dest="api_key", default="",
        help="API key for Elasticsearch authentication "
             "(not supported by OpenSearch)")
    argparser.add_argument(
        "--no-verify-tls", dest="no_verify_tls", action="store_true",
        default=False,
        help="Skip TLS certificate verification")
    argparser.add_argument(
        "--index", default=None,
        help="Elasticsearch index or data stream name")
    argparser.add_argument(
        "--tar1090-url", dest="tar1090_url", default=None,
        help="tar1090 base URL, e.g. http://adsb.local/tar1090")
    argparser.add_argument(
        "--scandelay", type=int, default=20,
        help="Polling interval in seconds (default: 20)")
    argparser.add_argument(
        "--coord",
        help="Receiver coordinates: lat,lon,alt_m (overrides receiver.json)")
    argparser.add_argument(
        "--name",
        help="Observer name (default: hostname)")
    argparser.add_argument(
        "--no-datastream", dest="no_datastream", action="store_true",
        default=False,
        help="Use a traditional index instead of a data stream")
    argparser.add_argument(
        "--skip-index-setup", dest="skip_index_setup", action="store_true",
        default=False,
        help="Skip index/template creation (already set up externally)")
    argparser.add_argument(
        "--print-template", dest="print_template", action="store_true",
        default=False,
        help="Print the index template as a Kibana Dev Tools PUT command and exit")
    argparser.add_argument(
        "--alert-rules", dest="alert_rules",
        default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "alert_rules.json"),
        help="Path to alert_rules.json (default: adjacent to this script)")
    argparser.add_argument(
        "--callsign-file", dest="callsign_file",
        default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "military_callsigns.json"),
        help="Path to military_callsigns.json (default: adjacent to this script)")
    argparser.add_argument(
        "--slack-webhook", dest="slack_webhook",
        default="",
        help="Slack incoming webhook URL for alert delivery")
    argparser.add_argument(
        "--slack-display-name", dest="slack_display_name",
        default="ADS-B Monitor",
        help="Display name for Slack alert posts (default: 'ADS-B Monitor')")
    argparser.add_argument(
        "--alerts-disabled", dest="alerts_disabled", action="store_true",
        default=False,
        help="Disable the alert engine entirely (overrides all alert configuration)")
    argparser.add_argument(
        "--analytics-base-url", dest="analytics_base_url",
        default="",
        help="External alert API base URL (overrides alert_rules.json analytics.base_url)")
    argparser.add_argument(
        "--analytics-domain", dest="analytics_domain",
        default="",
        help="External alert API domain (overrides alert_rules.json analytics.domain)")
    argparser.add_argument(
        "--analytics-token", dest="analytics_token",
        default="",
        help="External alert API bearer token (overrides alert_rules.json analytics.token)")
    argparser.add_argument(
        "--analytics-insecure", dest="analytics_insecure", action="store_const", const=True,
        default=None,
        help="Skip TLS verification for analytics API (overrides alert_rules.json analytics.insecure)")
    argparser.add_argument(
        "--verify-only", dest="verify_only", action="store_true", default=False,
        help="Construct the alert engine, verify each notifier's credentials, and exit. "
             "Does not connect to Elasticsearch or tar1090. Exit code 0 = all checks "
             "passed, 1 = at least one check failed.")
    argparser.add_argument(
        "--config", dest="config", default=None,
        help="Path to YAML config file. If omitted, searches "
             "<script_dir>/tar1090elastic.yaml, then /etc/tar1090elastic/tar1090elastic.yaml, "
             "then /etc/default/tar1090elastic.yaml.")
    argparser.add_argument(
        "--print-config", dest="print_config", action="store_true", default=False,
        help="Print the effective merged configuration (with secrets redacted) and exit.")

    args = argparser.parse_args()

    script_dir = os.path.dirname(os.path.abspath(__file__))
    load_config(args, "tar1090elastic", script_dir, argparser, sys.argv[1:])

    if args.print_config:
        print_config(args, redacted=True)
        sys.exit(0)

    # --print-template: emit and exit without connecting to ES
    if args.print_template:
        print_index_template(args.index)
        sys.exit(0)

    # --verify-only: construct the alert engine, ping each notifier's
    # credentials, exit. Does not touch ES or tar1090 — useful for deploy-time
    # sanity checks that the rules file + analytics token are valid.
    if args.verify_only:
        if args.alerts_disabled:
            log.error("--verify-only conflicts with --alerts-disabled; nothing to verify")
            sys.exit(2)
        try:
            engine = AlertEngine(
                rules_file=args.alert_rules,
                callsign_file=args.callsign_file,
                slack_webhook_url=args.slack_webhook,
                slack_display_name=args.slack_display_name,
                analytics_base_url=args.analytics_base_url or "",
                analytics_domain=args.analytics_domain or "",
                analytics_token=args.analytics_token or "",
                analytics_insecure=args.analytics_insecure,
                receiver_geo=None,
            )
        except Exception:
            log.exception("[verify] Failed to construct AlertEngine")
            sys.exit(1)

        notifiers = engine._notifiers
        if not notifiers:
            log.warning("[verify] No notifiers configured — nothing to verify.")
            sys.exit(0)

        log.info("[verify] %d notifier(s) loaded: %s",
                 len(notifiers), ", ".join(type(n).__name__ for n in notifiers))
        failed = 0
        for n in notifiers:
            verify_fn = getattr(n, "verify", None)
            if not callable(verify_fn):
                log.info("[verify] %s: skipped (no verify method)", type(n).__name__)
                continue
            if verify_fn():
                log.info("[verify] %s: OK", type(n).__name__)
            else:
                log.error("[verify] %s: FAILED", type(n).__name__)
                failed += 1
        if failed:
            log.error("[verify] %d check(s) failed", failed)
            sys.exit(1)
        log.info("[verify] All checks passed.")
        sys.exit(0)

    # Post-merge required-field check (runs after YAML is folded in)
    _missing = []
    if not args.elasticserver:
        _missing.append("elasticsearch.url (or --elasticserver)")
    if not args.index:
        _missing.append("elasticsearch.index (or --index)")
    if not args.tar1090_url:
        _missing.append("tar1090.url (or --tar1090-url)")
    if _missing:
        log.error("Missing required configuration: %s", ", ".join(_missing))
        sys.exit(2)

    # Resolve backend (auto-detect or honor explicit choice)
    verify_tls = not getattr(args, "no_verify_tls", False)
    _raw_backend = getattr(args, "backend_type", "auto") or "auto"
    resolved_backend = sc.resolve_backend(
        _raw_backend, args.elasticserver,
        username=getattr(args, "username", ""),
        password=getattr(args, "password", ""),
        api_key=getattr(args, "api_key", ""),
        verify_tls=verify_tls,
    )
    if resolved_backend == "opensearch" and getattr(args, "api_key", ""):
        log.info("api_key set but backend is opensearch; "
                 "OpenSearch does not support ES API-key auth — "
                 "use username/password instead.")

    # Connect to backend
    es = connect_backend(
        args.elasticserver, resolved_backend,
        username=getattr(args, "username", ""),
        password=getattr(args, "password", ""),
        api_key=getattr(args, "api_key", ""),
        verify_tls=verify_tls,
    )
    if es is None:
        sys.exit(2)

    # Fetch receiver metadata
    receiver_info = fetch_receiver_info(args.tar1090_url)
    if receiver_info:
        log.info("tar1090 version: %s", receiver_info.get("version", "unknown"))

    # Resolve receiver geo
    receiver_geo = resolve_receiver_geo(args, args.tar1090_url)

    # Build static observer info
    observer_info = build_observer_info(args, receiver_info)

    # Instantiate alert engine (unless explicitly disabled).
    # Analytics API creds live in alert_rules.json by default; CLI flags
    # (if set) override the rules-file values.
    alert_engine = None
    if not args.alerts_disabled:
        alert_engine = AlertEngine(
            rules_file=args.alert_rules,
            callsign_file=args.callsign_file,
            slack_webhook_url=args.slack_webhook,
            slack_display_name=args.slack_display_name,
            analytics_base_url=args.analytics_base_url or "",
            analytics_domain=args.analytics_domain or "",
            analytics_token=args.analytics_token or "",
            analytics_insecure=args.analytics_insecure,
            receiver_geo=receiver_geo,
        )

    # Load lifecycle policy files for index setup
    here = os.path.dirname(os.path.abspath(__file__))
    if resolved_backend == "opensearch":
        _policy_file = os.path.join(here, "tar1090elastic_ism_policy.json")
        _policy_name = "tar1090"
    else:
        _policy_file = os.path.join(here, "tar1090elastic_lifecycle_policy.json")
        _policy_name = "tar1090"
    try:
        with open(_policy_file, "r") as _pf:
            _policy_body = json.load(_pf)
    except Exception as exc:
        log.warning("Could not load policy file %s: %s", _policy_file, exc)
        _policy_body = {}

    # Set up index / data stream
    if not args.skip_index_setup:
        if resolved_backend == "opensearch":
            setup_os_alias(es, args.index, _policy_name, _policy_body)
        elif args.no_datastream:
            setup_legacy_index(es, args.index)
        else:
            setup_data_stream(es, args.index, _policy_name, _policy_body)

    log.info("Collecting data (interval: %ds)...", args.scandelay)

    last_ts = None

    try:
        while True:
            data = fetch_aircraft(args.tar1090_url)

            if data is None:
                log.warning("Failed to fetch aircraft data, retrying...")
                sleep(args.scandelay)
                continue

            # Extract and compare timestamp
            now_epoch = data.get("now")
            if now_epoch is None:
                log.warning("Aircraft data missing 'now' timestamp, skipping.")
                sleep(args.scandelay)
                continue

            if last_ts is not None and now_epoch == last_ts:
                sleep(args.scandelay)
                continue
            last_ts = now_epoch

            # Convert epoch to UTC ISO 8601
            ts_utc = datetime.datetime.fromtimestamp(
                now_epoch, tz=datetime.timezone.utc)
            timestamp_iso = ts_utc.strftime("%Y-%m-%dT%H:%M:%S.%fZ")

            # Snapshot metadata from the aircraft.json root
            snapshot_info = {
                "now_epoch": now_epoch,
                "messages_total": data.get("messages"),
            }
            # Remove None values from snapshot
            snapshot_info = {k: v for k, v in snapshot_info.items()
                             if v is not None}

            # Build ECS documents
            documents = []
            for ac in data.get("aircraft", []):
                # Skip aircraft with no useful identity
                if "hex" not in ac:
                    continue

                # Per-doc callsign enrichment via the shared prefix table on
                # the alert engine. Skipped when alerts are disabled — the
                # engine owns the prefix list.
                callsign_match = None
                if alert_engine is not None:
                    callsign_match = alert_engine.match_callsign(ac.get("flight"))

                doc = build_ecs_document(
                    ac, timestamp_iso, observer_info, receiver_geo,
                    snapshot_info=snapshot_info,
                    callsign_match=callsign_match)
                documents.append(doc)

            # Evaluate alert rules against raw aircraft records.
            # Runs before bulk_index so alert failures cannot block ingest.
            # Wraps in try/except so any unhandled exception in the alert engine
            # is logged but never interrupts the indexing pipeline.
            if alert_engine is not None:
                try:
                    alert_engine.evaluate(
                        data.get("aircraft", []),
                        _monotonic(),
                    )
                except Exception:
                    log.exception("Alert engine error (ingest continues)")

            if documents:
                bulk_index(es, args.index, documents,
                           resolved_backend=resolved_backend,
                           no_datastream=args.no_datastream)
                log.info("Processed %d aircraft (%d total from tar1090).",
                         len(documents), len(data.get("aircraft", [])))

            sleep(args.scandelay)

    except KeyboardInterrupt:
        log.info("Shutting down.")


if __name__ == "__main__":
    main()
