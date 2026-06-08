#!/usr/bin/env python3
"""ADS-B anomaly detection and geofence alerting engine with Slack webhook integration."""

import json
import logging
import math
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional

import requests

logger = logging.getLogger("tar1090elastic.alerts")

# ---------------------------------------------------------------------------
# Severity ordering (used by Notifier to filter by minimum severity)
# ---------------------------------------------------------------------------
_SEVERITY_ORDER: Dict[str, int] = {"info": 0, "warning": 1, "critical": 2}

# ---------------------------------------------------------------------------
# Alert dataclass
# ---------------------------------------------------------------------------

@dataclass
class Alert:
    """A single triggered alert produced by the AlertEngine."""
    rule_name: str
    event: str
    hex: str
    severity: str = "warning"  # "info", "warning", or "critical"
    message: str = ""
    details: Dict = field(default_factory=dict)
    # Aircraft position at trigger time. None when the aircraft was not
    # broadcasting position (e.g. the silent_military_callsign rule fires
    # precisely because lat/lon are absent — and that's the whole point).
    aircraft_lat: Optional[float] = None
    aircraft_lon: Optional[float] = None
    # Optional per-rule overrides for downstream API payload fields.
    alert_label: Optional[str] = None      # → ECS rule.name in analytics API
    alert_category: Optional[str] = None   # → ECS rule.category in analytics API


# ---------------------------------------------------------------------------
# Geo helper
# ---------------------------------------------------------------------------

def _haversine_miles(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Return great-circle distance in statute miles between two WGS-84 points.

    Uses the haversine formula, accurate to ~0.5% at distances under 3 miles.
    Statute miles chosen to match aviation convention for geofence radii in this
    application (pilot-friendly units).
    """
    R_MILES = 3958.8  # mean Earth radius in statute miles
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = (math.sin(dlat / 2) ** 2
         + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2))
         * math.sin(dlon / 2) ** 2)
    return R_MILES * 2 * math.asin(math.sqrt(a))


def _normalize_flight(flight: Optional[str]) -> Optional[str]:
    """Strip trailing/leading whitespace from a callsign; return None if empty.

    tar1090 pads callsigns with trailing spaces (e.g. 'PDT4850 ').
    """
    if flight is None:
        return None
    stripped = flight.strip()
    return stripped if stripped else None


# ---------------------------------------------------------------------------
# Notifier base class
# ---------------------------------------------------------------------------

class Notifier:
    """Base notifier: filter alerts by minimum severity and dispatch asynchronously.

    Subclasses override _build_payload and _do_post to implement specific
    delivery mechanisms (Slack, PagerDuty, generic webhook, etc.).
    BearerWebhookNotifier would be a future subclass adding Authorization headers
    and a custom _build_payload for bearer-token-authenticated endpoints.
    """

    def __init__(self, display_name: str, min_severity: str = "info") -> None:
        self._display_name = display_name
        self._min_severity_order = _SEVERITY_ORDER.get(min_severity, 0)

    def matches(self, alert: Alert) -> bool:
        """Return True if this alert meets the minimum severity threshold."""
        return _SEVERITY_ORDER.get(alert.severity, 0) >= self._min_severity_order

    def send(self, alerts: List[Alert]) -> None:
        """Filter alerts by severity and dispatch the remainder in a daemon thread.

        The daemon thread ensures the host process can exit cleanly without
        waiting for in-flight HTTP requests.
        """
        filtered = [a for a in alerts if self.matches(a)]
        if not filtered:
            return
        payload = self._build_payload(filtered)

        def _worker():
            self._do_post(payload)

        t = threading.Thread(target=_worker, daemon=True, name="alert-notifier")
        t.start()

    def _build_payload(self, alerts: List[Alert]) -> dict:
        """Build the delivery payload from a list of alerts. Override in subclasses."""
        raise NotImplementedError

    def _do_post(self, payload: dict) -> None:
        """Deliver the payload. Override in subclasses."""
        raise NotImplementedError


# ---------------------------------------------------------------------------
# Deep-link helper
# ---------------------------------------------------------------------------

def adsbx_deep_link(hex_code: str) -> str:
    """ADS-B Exchange deep-link by ICAO 24-bit hex.

    The globe map opens centered on the aircraft with its recent track. Shared
    by the Slack notifier (rendered as a <url|text> link) and the analytics
    alert notifier (sent as alert.external_link.url so the elk-ui panels show a
    one-click external-info button), keeping the two link forms from drifting.
    """
    return f"https://globe.adsbexchange.com/?icao={hex_code.lower()}"


# ---------------------------------------------------------------------------
# Slack notifier
# ---------------------------------------------------------------------------

class SlackNotifier(Notifier):
    """Post ADS-B alerts to a Slack incoming webhook."""

    def __init__(self,
                 webhook_url: str,
                 display_name: str = "ADS-B Monitor",
                 min_severity: str = "info") -> None:
        super().__init__(display_name, min_severity)
        self._webhook_url = webhook_url

    def _build_payload(self, alerts: List[Alert]) -> dict:
        """Build the Slack message payload.

        Header uses rotating_light for any warning/critical alert, airplane for info-only.
        Each alert line ends with a clickable ADS-B Exchange link keyed by ICAO hex
        so operators can jump to the aircraft's live track from a Slack notification.
        """
        has_alarm = any(a.severity in ("warning", "critical") for a in alerts)
        if has_alarm:
            header = f":rotating_light: ADS-B Alert — {self._display_name}"
        else:
            header = f":airplane: ADS-B Status — {self._display_name}"

        parts = [f"*{header}*\n"]
        for a in alerts:
            if a.severity == "critical":
                icon = ":red_circle:"
            elif a.severity == "warning":
                icon = ":warning:"
            else:
                icon = ":large_blue_circle:"
            line = f"{icon} *{a.rule_name}*: {a.message}"
            if a.hex:
                # Slack renders <url|text> as a clickable link to the aircraft's
                # live track. Same deep-link is sent to the analytics alert API.
                adsbx = adsbx_deep_link(a.hex)
                line += f"  <{adsbx}|:airplane: Track on ADS-B Exchange>"
            parts.append(line)

        text = "\n".join(parts)
        # `unfurl_links: False` suppresses Slack's automatic preview cards for
        # the ADS-B Exchange links so the channel stays clean.
        return {
            "username": self._display_name,
            "text": text,
            "unfurl_links": False,
            "unfurl_media": False,
        }

    def _do_post(self, payload: dict) -> None:
        """HTTP POST to the Slack webhook; log exceptions without re-raising.

        Uses timeout=10. No retries — a transient Slack outage should not
        block the alert engine or fill logs with backoff noise.
        """
        try:
            resp = requests.post(self._webhook_url, json=payload, timeout=10)
            resp.raise_for_status()
        except Exception:
            logger.exception("Slack webhook post failed")


# ---------------------------------------------------------------------------
# External alert API notifier (bearer-token HTTP POST of ECS-shaped alerts)
# ---------------------------------------------------------------------------

# ECS severity mapping: 1 = critical, 100 = informational (per ECS convention).
# Pulled from the integration guide; lower numbers = more urgent.
_ANALYTICS_SEVERITY_MAP: Dict[str, int] = {
    "critical": 10,
    "warning":  40,
    "info":     70,
}


class AnalyticsAlertNotifier(Notifier):
    """Post alerts to an external alert API endpoint via bearer-token HTTP POST.

    Each alert is POSTed individually to <base_url>/alerts with a
    bearer-token Authorization header and an ECS-shaped JSON body. 503
    responses are retried with exponential backoff (UPSTREAM_UNAVAILABLE
    semantics); 400/401/200-dropped responses abort without retry.

    The endpoint contract is generic — any service that accepts ECS-shaped
    bearer-auth POSTs at <base_url>/alerts and <base_url>/alerts/verify will
    work.
    """

    def __init__(self,
                 base_url: str,
                 domain: str,
                 token: str,
                 display_name: str = "ADS-B Monitor",
                 min_severity: str = "info",
                 verify_tls: bool = True,
                 max_retries: int = 5,
                 backoff_base: float = 1.0,
                 backoff_factor: float = 2.0,
                 receiver_geo: Optional[dict] = None) -> None:
        super().__init__(display_name, min_severity)
        self._base_url = base_url.rstrip("/")
        self._domain = domain
        self._token = token
        self._verify_tls = verify_tls
        self._max_retries = max_retries
        self._backoff_base = backoff_base
        self._backoff_factor = backoff_factor
        self._receiver_geo = receiver_geo
        if not verify_tls:
            try:
                import urllib3
                urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
            except Exception:
                pass

    # Override send() — each alert is a separate POST, not a batched payload.
    def send(self, alerts: List[Alert]) -> None:
        filtered = [a for a in alerts if self.matches(a)]
        if not filtered:
            return
        for alert in filtered:
            payload = self._build_alert_payload(alert)
            t = threading.Thread(
                target=self._post_with_retry,
                args=(payload, alert),
                daemon=True,
                name="alert-analytics",
            )
            t.start()

    def _build_alert_payload(self, alert: Alert) -> dict:
        """Build the ECS-shaped request body for one alert.

        Per-rule alert_label and alert_category (set on the rule in
        alert_rules.json) override the default rule.name / rule.category.
        observer.geo.location is populated from the receiver position when
        known; source.geo.location is populated from the aircraft position
        at trigger time when the aircraft was broadcasting it.
        """
        observer: dict = {
            "name": self._display_name,
            "type": "adsb-receiver",
        }
        if self._receiver_geo and self._receiver_geo.get("lat") is not None \
                and self._receiver_geo.get("lon") is not None:
            observer["geo"] = {
                "location": {
                    "lat": float(self._receiver_geo["lat"]),
                    "lon": float(self._receiver_geo["lon"]),
                }
            }

        rule_name = alert.alert_label or f"{alert.rule_name}:{alert.event}"
        rule_category = alert.alert_category or alert.rule_name

        body: dict = {
            "domain": self._domain,
            "alert": {
                "message": alert.message,
                "observer": observer,
                "rule": {
                    "name": rule_name,
                    "category": rule_category,
                },
                "event": {
                    "severity": _ANALYTICS_SEVERITY_MAP.get(alert.severity, 70),
                    "category": "network",
                    "action": alert.event,
                },
                "labels": {
                    "hex": alert.hex,
                },
                "tar1090_details": alert.details,
            },
        }

        if alert.aircraft_lat is not None and alert.aircraft_lon is not None:
            body["alert"]["source"] = {
                "geo": {
                    "location": {
                        "lat": float(alert.aircraft_lat),
                        "lon": float(alert.aircraft_lon),
                    }
                }
            }

        # Optional external-info deep-link. elk-ui renders this as a one-click
        # "open external" button in its alert panels; the server sanitizes the
        # URL (https/http only) before storing. Same link the Slack message uses.
        if alert.hex:
            body["alert"]["external_link"] = {
                "url": adsbx_deep_link(alert.hex),
                "label": "Track on ADS-B Exchange",
            }
        return body

    def _post_with_retry(self, payload: dict, alert: Alert) -> None:
        url = f"{self._base_url}/elasticengine/v1/alerts"
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
        }
        for attempt in range(self._max_retries + 1):
            try:
                resp = requests.post(
                    url, json=payload, headers=headers,
                    timeout=15, verify=self._verify_tls,
                )
            except requests.RequestException as exc:
                logger.warning("AnalyticsAlertNotifier: network error (attempt %d/%d): %s",
                               attempt + 1, self._max_retries + 1, exc)
                if attempt < self._max_retries:
                    time.sleep(self._backoff_base * (self._backoff_factor ** attempt))
                continue

            if resp.status_code == 201:
                try:
                    data = resp.json()
                except ValueError:
                    data = {}
                logger.info(
                    "AnalyticsAlertNotifier: accepted alert_id=%s rule=%s hex=%s",
                    data.get("alert_id", "?"), alert.rule_name, alert.hex,
                )
                return

            if resp.status_code == 200:
                try:
                    if resp.json().get("status") == "dropped":
                        logger.warning(
                            "AnalyticsAlertNotifier: domain '%s' is disabled — alert dropped",
                            self._domain,
                        )
                        return
                except ValueError:
                    pass

            if resp.status_code == 401:
                logger.error(
                    "AnalyticsAlertNotifier: 401 authentication failed — check token/domain (domain=%s)",
                    self._domain,
                )
                return

            if resp.status_code == 400:
                err = {}
                try:
                    err = resp.json().get("error", {}) or {}
                except ValueError:
                    pass
                logger.error(
                    "AnalyticsAlertNotifier: 400 bad payload [%s]: %s",
                    err.get("code", "?"), err.get("message", resp.text[:200]),
                )
                return

            if resp.status_code == 503:
                if attempt < self._max_retries:
                    delay = self._backoff_base * (self._backoff_factor ** attempt)
                    logger.warning(
                        "AnalyticsAlertNotifier: 503 UPSTREAM_UNAVAILABLE (attempt %d/%d) — retrying in %.1fs",
                        attempt + 1, self._max_retries + 1, delay,
                    )
                    time.sleep(delay)
                    continue
                logger.error("AnalyticsAlertNotifier: 503 retry budget exhausted")
                return

            logger.error(
                "AnalyticsAlertNotifier: unexpected status %d: %s",
                resp.status_code, resp.text[:200],
            )
            return

    def verify(self) -> bool:
        """Test the domain+token pair against the /alerts/verify endpoint.

        Returns True on 200 ok, False otherwise. Logs the reason on failure.
        """
        url = f"{self._base_url}/elasticengine/v1/alerts/verify"
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
        }
        try:
            resp = requests.post(
                url, json={"domain": self._domain}, headers=headers,
                timeout=10, verify=self._verify_tls,
            )
        except requests.RequestException as exc:
            logger.error("AnalyticsAlertNotifier: verify network error: %s", exc)
            return False

        if resp.status_code == 200:
            try:
                ok = resp.json().get("status") == "ok"
            except ValueError:
                ok = False
            if ok:
                logger.info(
                    "AnalyticsAlertNotifier: verify OK — domain=%s endpoint=%s",
                    self._domain, url,
                )
                return True
            logger.error("AnalyticsAlertNotifier: verify 200 but unexpected body: %s", resp.text[:200])
            return False

        if resp.status_code == 401:
            logger.error("AnalyticsAlertNotifier: verify 401 — check domain and token")
            return False

        logger.error("AnalyticsAlertNotifier: verify unexpected status %d: %s",
                     resp.status_code, resp.text[:200])
        return False


# ---------------------------------------------------------------------------
# Alert engine
# ---------------------------------------------------------------------------

class AlertEngine:
    """Evaluates ADS-B aircraft records against configurable rules and dispatches alerts.

    Rules fall into two categories:
      - anomaly_rules: list of named rules; each fires when ALL its listed
        conditions match (boolean gate model). Available condition tokens:
        no_position, position_lost, military, pia, callsign_match, low_altitude.
      - proximity_geofence: per-aircraft, per-registration location monitoring
        with enter/leave state transitions.

    The engine is designed to be called from a single thread (the main poll
    loop in tar1090elastic.py).  No locking is needed on internal state.
    """

    def __init__(self,
                 rules_file: str,
                 callsign_file: str,
                 slack_webhook_url: str = "",
                 slack_display_name: str = "ADS-B Monitor",
                 analytics_base_url: str = "",
                 analytics_domain: str = "",
                 analytics_token: str = "",
                 analytics_insecure: Optional[bool] = None,
                 receiver_geo: Optional[Dict] = None,
                 eviction_ttl_seconds: int = 1200) -> None:
        self._rules: dict = {}
        self._callsign_prefixes: List[dict] = []
        self._helicopter_t_allowlist: frozenset = frozenset()
        # Per-aircraft state: hex → state dict
        self._state: Dict[str, dict] = {}
        # Tracked geographic zones for loitering detection. Built from anomaly
        # rules that reference 'loitering_near_position'. key → cfg dict.
        self._tracked_zones: Dict[str, dict] = {}
        # Monotonic time of last eviction sweep (rate-limited to once per 300s)
        self._last_eviction_mono: float = 0.0
        self._eviction_ttl: int = eviction_ttl_seconds
        self._notifiers: List[Notifier] = []

        self._load_rules(rules_file)
        self._load_tracked_zones()
        self._load_callsign_prefixes(callsign_file)

        self._receiver_geo = receiver_geo

        if slack_webhook_url:
            self._notifiers.append(
                SlackNotifier(slack_webhook_url, slack_display_name)
            )
            slack_status = "enabled"
        else:
            slack_status = "disabled"

        # Resolve analytics config: CLI args (constructor params) override the
        # analytics block in alert_rules.json. Empty CLI value = use rules-file
        # value. Both must end up populated for the notifier to construct.
        rules_analytics = self._rules.get("analytics", {}) if isinstance(self._rules.get("analytics"), dict) else {}
        eff_base   = analytics_base_url or rules_analytics.get("base_url", "")
        eff_domain = analytics_domain   or rules_analytics.get("domain", "")
        eff_token  = analytics_token    or rules_analytics.get("token", "")
        if analytics_insecure is None:
            eff_insecure = bool(rules_analytics.get("insecure", False))
        else:
            eff_insecure = bool(analytics_insecure)
        eff_min_sev = str(rules_analytics.get("min_severity", "info"))
        eff_enabled = rules_analytics.get("enabled", True) if rules_analytics else True

        if eff_enabled and eff_base and eff_domain and eff_token:
            self._notifiers.append(
                AnalyticsAlertNotifier(
                    base_url=eff_base,
                    domain=eff_domain,
                    token=eff_token,
                    display_name=slack_display_name,
                    min_severity=eff_min_sev,
                    verify_tls=not eff_insecure,
                    receiver_geo=self._receiver_geo,
                )
            )
            analytics_status = f"enabled (domain={eff_domain})"
        elif not eff_enabled:
            analytics_status = "disabled (analytics.enabled=false in rules file)"
        else:
            analytics_status = "disabled (missing base_url/domain/token)"

        if not self._notifiers:
            logger.warning(
                "AlertEngine: no notifiers configured — alerts will be logged only."
            )

        logger.info(
            "AlertEngine: slack=%s analytics=%s rules=%s callsigns=%d loaded eviction_ttl=%ds",
            slack_status,
            analytics_status,
            rules_file,
            len(self._callsign_prefixes),
            eviction_ttl_seconds,
        )

    # ------------------------------------------------------------------
    # Rule / config accessors
    # ------------------------------------------------------------------

    def _load_rules(self, rules_file: str) -> None:
        """Load alert_rules.json.  Missing file disables all rules with a warning."""
        if not os.path.isfile(rules_file):
            logger.warning("Rules file not found: %s — all alerts disabled.", rules_file)
            return
        try:
            with open(rules_file, "r") as fh:
                self._rules = json.load(fh)
            logger.info("Loaded alert rules from %s", rules_file)
        except Exception:
            logger.exception("Failed to load rules file %s", rules_file)
            return

        raw_allowlist = self._rules.get("helicopter_t_allowlist", [])
        self._helicopter_t_allowlist = frozenset(t.upper() for t in raw_allowlist)

    def _load_tracked_zones(self) -> None:
        """Scan anomaly_rules for loitering_near_position conditions and build
        the zone registry. Each unique (center_lat, center_lon, max_miles) tuple
        becomes one tracked zone — different rules sharing the same center+radius
        share state per aircraft, so adding a second rule on the same zone is free.
        """
        self._tracked_zones = {}
        for rule in self._rules.get("anomaly_rules", []):
            if not isinstance(rule, dict):
                continue
            if "loitering_near_position" not in rule.get("conditions", []):
                continue
            lat = rule.get("center_lat")
            lon = rule.get("center_lon")
            radius = rule.get("max_miles", 5)
            if lat is None or lon is None:
                logger.warning(
                    "Rule '%s' uses loitering_near_position but is missing center_lat/center_lon — skipped.",
                    rule.get("name", "<unnamed>"))
                continue
            key = f"{float(lat):.6f},{float(lon):.6f},{float(radius)}"
            self._tracked_zones[key] = {
                "lat": float(lat),
                "lon": float(lon),
                "max_miles": float(radius),
            }
        if self._tracked_zones:
            logger.info("Loitering-detection zones tracked: %d (%s)",
                        len(self._tracked_zones),
                        ", ".join(self._tracked_zones.keys()))

    def _load_callsign_prefixes(self, callsign_file: str) -> None:
        """Load military_callsigns.json prefix list.  Missing file → empty list with warning."""
        if not os.path.isfile(callsign_file):
            logger.warning(
                "Callsign file not found: %s — suspicious_callsign signal disabled.",
                callsign_file,
            )
            return
        try:
            with open(callsign_file, "r") as fh:
                data = json.load(fh)
            raw = data.get("prefixes", [])
            # Normalise prefixes to uppercase at load time so hot-path comparisons
            # are O(len(prefixes)) with no per-aircraft .upper() on the prefix.
            self._callsign_prefixes = [
                {"prefix": e["prefix"].upper(), "common_use": e.get("common_use", "")}
                for e in raw
                if e.get("prefix")
            ]
            logger.info("Loaded %d callsign prefixes from %s",
                        len(self._callsign_prefixes), callsign_file)
        except Exception:
            logger.exception("Failed to load callsign file %s", callsign_file)

    def match_callsign(self, flight: Optional[str]) -> Optional[dict]:
        """Return {prefix, common_use} if the callsign matches a known prefix, else None.

        First-match-wins against the loaded prefix list. Case-insensitive,
        whitespace-stripped. Empty or missing flight → no match.

        Public so callers outside the engine (e.g. document enrichment in the
        ingest path) can attach the same metadata that drives the
        suspicious_callsign signal — no duplicated prefix table.
        """
        if not self._callsign_prefixes:
            return None
        normalized = _normalize_flight(flight)
        if not normalized:
            return None
        upper_flight = normalized.upper()
        for entry in self._callsign_prefixes:
            if upper_flight.startswith(entry["prefix"]):
                return {"prefix": entry["prefix"], "common_use": entry["common_use"]}
        return None

    def _rule_enabled(self, *keys: str) -> bool:
        """Navigate nested config dicts and return the 'enabled' flag.

        Example: _rule_enabled('proximity_geofence', 0)
        returns self._rules['proximity_geofence'][0]['enabled'] for the first fence.
        Returns False when any intermediate key is absent.
        """
        node = self._rules
        for k in keys:
            if not isinstance(node, dict):
                return False
            node = node.get(k, {})
        if not isinstance(node, dict):
            return False
        return bool(node.get("enabled", False))

    def _rule_param(self, *keys_and_param: str, default=None):
        """Navigate nested config and return a leaf value.

        Last element of keys_and_param is the parameter key; preceding elements
        are the path into the nested dict.
        """
        *keys, param = keys_and_param
        node = self._rules
        for k in keys:
            if not isinstance(node, dict):
                return default
            node = node.get(k, {})
        if not isinstance(node, dict):
            return default
        return node.get(param, default)

    # ------------------------------------------------------------------
    # Per-aircraft state management
    # ------------------------------------------------------------------

    def _get_state(self, hex_code: str, now_mono: float) -> dict:
        """Return (and lazily initialise) the mutable state dict for an aircraft.

        Touching last_seen_mono here lets the eviction sweep use a single
        timestamp regardless of which rules fired.
        """
        if hex_code not in self._state:
            self._state[hex_code] = {
                "last_seen_mono": now_mono,
                "ever_had_position": False,
                "geofence_status": {},           # fence_name → "inside"|"outside"|None
                "geofence_last_outside_mono": {}, # fence_name → float (mono when left fence)
                "alert_cooldowns": {},            # (rule_name, event) → float (mono)
            }
        else:
            self._state[hex_code]["last_seen_mono"] = now_mono
        return self._state[hex_code]

    def _in_cooldown(self,
                     hex_code: str,
                     rule_name: str,
                     event: str,
                     realert_minutes: float,
                     now_mono: float) -> bool:
        """Return True if this (hex, rule, event) combination is still within its cooldown window.

        Monotonic time is used so NTP step corrections do not reset or extend
        cooldown windows unexpectedly.  Minimum cooldown is clamped to 60s to
        prevent alert storms if a rule is misconfigured with realert_minutes=0.
        """
        state = self._state.get(hex_code)
        if state is None:
            return False
        key = (rule_name, event)
        last = state["alert_cooldowns"].get(key)
        if last is None:
            return False
        # Floor at 60 seconds regardless of what the config says
        effective_sec = max(60.0, realert_minutes * 60.0)
        return (now_mono - last) < effective_sec

    def _mark_cooldown(self,
                       hex_code: str,
                       rule_name: str,
                       event: str,
                       now_mono: float) -> None:
        """Record that an alert fired for (hex, rule, event) at now_mono."""
        state = self._state.get(hex_code)
        if state is None:
            return
        state["alert_cooldowns"][(rule_name, event)] = now_mono

    # ------------------------------------------------------------------
    # Aircraft type helpers
    # ------------------------------------------------------------------

    def _is_helicopter(self, ac: dict) -> bool:
        """Return True if this aircraft is a helicopter.

        Primary signal: ICAO category A7 (rotorcraft/helicopter).
        Fallback: type-code 't' field matched against the configurable allowlist.
        Using two signals because category is often absent from older transponders
        while type-code comes from the aircraft database.
        """
        category = ac.get("category", "")
        if category == "A7":
            return True
        t_code = (ac.get("t") or "").upper()
        return bool(t_code and t_code in self._helicopter_t_allowlist)

    # ------------------------------------------------------------------
    # Geofence evaluation
    # ------------------------------------------------------------------

    def _evaluate_geofence(self,
                           ac: dict,
                           state: dict,
                           now_mono: float) -> List[Alert]:
        """Evaluate all configured proximity fences for one aircraft.

        Each fence specifies a list of registrations to watch. Only aircraft
        whose 'r' field matches a fence's registrations list are evaluated
        against that fence.  Position-less aircraft cannot trigger enter/leave.
        """
        fences = self._rules.get("proximity_geofence", [])
        if not fences:
            return []

        alerts = []
        registration = ac.get("r")  # exact match, case-sensitive (tail numbers are uppercase)

        for fence in fences:
            if not fence.get("enabled", True):
                continue

            fence_name: str = fence.get("name", "unnamed")
            fence_regs: list = fence.get("registrations", [])

            # Registration filter: aircraft must appear in the fence's watch list
            if not fence_regs or registration not in fence_regs:
                continue

            # Type filter: if fence specifies a type, aircraft must match
            fence_type = fence.get("type")
            if fence_type == "helicopter" and not self._is_helicopter(ac):
                continue
            # Other type values can be added in future iterations; currently only
            # "helicopter" and absent (match-any) are handled.

            # Position required to evaluate distance
            lat = ac.get("lat")
            lon = ac.get("lon")
            if lat is None or lon is None:
                continue

            # Altitude: extract numeric value; "ground" treated as 0
            alt_baro = ac.get("alt_baro")
            if alt_baro == "ground":
                alt_numeric: Optional[float] = 0.0
            elif isinstance(alt_baro, (int, float)):
                alt_numeric = float(alt_baro)
            else:
                alt_numeric = None  # missing → altitude check fails → don't enter

            center = fence.get("center", [0.0, 0.0])
            radius_miles: float = fence.get("radius_miles", 1.0)
            alt_max: Optional[float] = fence.get("altitude_max_ft")
            alt_min: Optional[float] = fence.get("altitude_min_ft")
            leave_dwell_min: float = fence.get("leave_dwell_minutes", 5.0)
            realert_min: float = fence.get("realert_minutes", 60.0)

            distance_miles = _haversine_miles(lat, lon, center[0], center[1])
            within_radius = distance_miles <= radius_miles

            # Altitude band check (only relevant for enter evaluation)
            within_altitude = True
            if alt_numeric is None:
                # No altitude data → cannot confirm aircraft is in the band
                within_altitude = False
            else:
                if alt_max is not None and alt_numeric > alt_max:
                    within_altitude = False
                if alt_min is not None and alt_numeric < alt_min:
                    within_altitude = False

            currently_inside = within_radius and within_altitude

            prev_status = state["geofence_status"].get(fence_name)

            if prev_status is None:
                # First time we've seen this aircraft: record status but do not
                # fire an alert.  We need a state transition to generate an event.
                state["geofence_status"][fence_name] = "inside" if currently_inside else "outside"
                continue

            if currently_inside:
                state["geofence_status"][fence_name] = "inside"
                # Clear any pending "left" timer — aircraft came back in
                state["geofence_last_outside_mono"].pop(fence_name, None)

                if prev_status == "outside":
                    # Transition: outside → inside
                    event_key = f"entered:{fence_name}"
                    if not self._in_cooldown(hex_code=ac["hex"],
                                             rule_name="proximity_geofence",
                                             event=event_key,
                                             realert_minutes=realert_min,
                                             now_mono=now_mono):
                        r_str = registration or ac["hex"]
                        raw_lat_e = ac.get("lat")
                        raw_lon_e = ac.get("lon")
                        alerts.append(Alert(
                            rule_name="proximity_geofence",
                            event=event_key,
                            hex=ac["hex"],
                            severity="warning",
                            message=(
                                f"Aircraft {ac['hex']} ({r_str}) entered geofence "
                                f"'{fence_name}' — {distance_miles:.2f} mi from center"
                                + (f", alt {int(alt_numeric)} ft" if alt_numeric is not None else "")
                                + "."
                            ),
                            details={
                                "fence": fence_name,
                                "distance_miles": round(distance_miles, 3),
                                "registration": registration,
                                "altitude_ft": int(alt_numeric) if alt_numeric is not None else None,
                            },
                            aircraft_lat=float(raw_lat_e) if raw_lat_e is not None else None,
                            aircraft_lon=float(raw_lon_e) if raw_lon_e is not None else None,
                            alert_label=fence.get("alert_label"),
                            alert_category=fence.get("alert_category"),
                        ))
                        self._mark_cooldown(ac["hex"], "proximity_geofence", event_key, now_mono)
                        logger.warning(
                            "ALERT [proximity_geofence:entered] hex=%s reg=%s fence=%s dist=%.2fmi",
                            ac["hex"], registration, fence_name, distance_miles,
                        )

            else:
                # Aircraft is outside the fence
                state["geofence_status"][fence_name] = "outside"

                if prev_status == "inside":
                    # Transition: inside → outside.  Start the leave-dwell timer.
                    # We do NOT fire yet; the aircraft might just be briefly poking
                    # outside the radius boundary.
                    state["geofence_last_outside_mono"][fence_name] = now_mono

                # Sustained outside: fire "left" after dwell period expires
                outside_since = state["geofence_last_outside_mono"].get(fence_name)
                if outside_since is not None:
                    dwell_elapsed = now_mono - outside_since
                    if dwell_elapsed >= leave_dwell_min * 60.0:
                        event_key = f"left:{fence_name}"
                        if not self._in_cooldown(hex_code=ac["hex"],
                                                 rule_name="proximity_geofence",
                                                 event=event_key,
                                                 realert_minutes=realert_min,
                                                 now_mono=now_mono):
                            r_str = registration or ac["hex"]
                            raw_lat_l = ac.get("lat")
                            raw_lon_l = ac.get("lon")
                            alerts.append(Alert(
                                rule_name="proximity_geofence",
                                event=event_key,
                                hex=ac["hex"],
                                severity="info",
                                message=(
                                    f"Aircraft {ac['hex']} ({r_str}) left geofence "
                                    f"'{fence_name}' — outside for "
                                    f"{dwell_elapsed / 60.0:.1f} minutes."
                                ),
                                details={
                                    "fence": fence_name,
                                    "outside_duration_minutes": round(dwell_elapsed / 60.0, 1),
                                    "registration": registration,
                                },
                                aircraft_lat=float(raw_lat_l) if raw_lat_l is not None else None,
                                aircraft_lon=float(raw_lon_l) if raw_lon_l is not None else None,
                                alert_label=fence.get("alert_label"),
                                alert_category=fence.get("alert_category"),
                            ))
                            self._mark_cooldown(ac["hex"], "proximity_geofence", event_key, now_mono)
                            logger.info(
                                "ALERT [proximity_geofence:left] hex=%s reg=%s fence=%s dwell=%.1fmin",
                                ac["hex"], registration, fence_name, dwell_elapsed / 60.0,
                            )
                        # Clear the timer so we don't re-fire on the next poll
                        state["geofence_last_outside_mono"].pop(fence_name, None)

        return alerts

    # ------------------------------------------------------------------
    # Anomaly rule evaluation (required-condition gates)
    # ------------------------------------------------------------------

    def _check_condition(self,
                         name: str,
                         ac: dict,
                         state: dict,
                         rule: dict) -> Optional[dict]:
        """Evaluate one condition token. Returns a metadata dict (truthy) if
        the condition matches, or None otherwise. The metadata is threaded
        into the alert payload so the operator sees *why* the rule fired.
        """
        if name == "no_position":
            lat = ac.get("lat")
            lon = ac.get("lon")
            if lat is not None and lon is not None:
                return None
            messages = ac.get("messages", 0)
            min_msg = int(rule.get("min_messages", 10))
            if not isinstance(messages, (int, float)) or messages < min_msg:
                return None
            if state.get("ever_had_position", False):
                return None  # this is the position_lost case
            return {"reason": "never_broadcast_position", "messages": int(messages)}

        if name == "position_lost":
            lat = ac.get("lat")
            lon = ac.get("lon")
            if lat is not None and lon is not None:
                return None
            messages = ac.get("messages", 0)
            min_msg = int(rule.get("min_messages", 10))
            if not isinstance(messages, (int, float)) or messages < min_msg:
                return None
            if not state.get("ever_had_position", False):
                return None  # this is the no_position case
            return {"reason": "position_lost", "messages": int(messages)}

        if name == "military":
            db = ac.get("dbFlags") or 0
            return {"dbflag": "military"} if (db & 0x0001) else None

        if name == "pia":
            db = ac.get("dbFlags") or 0
            return {"dbflag": "pia"} if (db & 0x0004) else None

        if name == "callsign_match":
            return self.match_callsign(ac.get("flight"))

        if name == "low_altitude":
            alt = ac.get("alt_baro")
            if not isinstance(alt, (int, float)) or isinstance(alt, bool):
                return None
            max_alt = int(rule.get("max_altitude_ft", 2000))
            if alt < max_alt:
                return {"alt_ft": int(alt), "threshold_ft": max_alt}
            return None

        if name == "loitering_near_position":
            raw_lat = rule.get("center_lat")
            raw_lon = rule.get("center_lon")
            if raw_lat is None or raw_lon is None:
                return None
            center_lat = float(raw_lat)
            center_lon = float(raw_lon)
            max_miles = float(rule.get("max_miles", 5))
            min_obs = int(rule.get("min_observations", 45))
            zone_key = f"{center_lat:.6f},{center_lon:.6f},{max_miles}"
            zs = state.get("zones", {}).get(zone_key)
            if not zs or zs["count"] < min_obs:
                return None
            centroid_lat = zs["lat_sum"] / zs["count"]
            centroid_lon = zs["lon_sum"] / zs["count"]
            centroid_dist = _haversine_miles(centroid_lat, centroid_lon,
                                             center_lat, center_lon)
            return {
                "observations": int(zs["count"]),
                "centroid_lat": round(centroid_lat, 5),
                "centroid_lon": round(centroid_lon, 5),
                "centroid_dist_mi": round(centroid_dist, 2),
                "max_miles": max_miles,
            }

        logger.warning("Unknown anomaly condition '%s' in rule '%s'",
                       name, rule.get("name", "<unnamed>"))
        return None

    def _evaluate_anomaly(self,
                          ac: dict,
                          state: dict,
                          now_mono: float) -> List[Alert]:
        """Evaluate every enabled rule in anomaly_rules. A rule fires when
        ALL its listed conditions return truthy metadata.

        Each rule keeps its own cooldown bucket per aircraft via the
        (hex, rule_name="anomaly_rules", event=rule.name) tuple.
        """
        rules = self._rules.get("anomaly_rules", [])
        if not isinstance(rules, list):
            return []

        hex_code = ac.get("hex", "")
        alerts: List[Alert] = []

        for rule in rules:
            if not isinstance(rule, dict) or not rule.get("enabled", False):
                continue
            rule_name = rule.get("name", "<unnamed>")
            conditions = rule.get("conditions", [])
            if not conditions:
                continue

            matched: Dict[str, dict] = {}
            failed = False
            for cond in conditions:
                meta = self._check_condition(cond, ac, state, rule)
                if meta is None:
                    failed = True
                    break
                matched[cond] = meta
            if failed:
                continue

            realert_min = float(rule.get("realert_minutes", 60.0))
            if self._in_cooldown(hex_code, "anomaly_rules", rule_name, realert_min, now_mono):
                continue

            alerts.append(self._build_anomaly_alert(ac, rule, matched, hex_code))
            self._mark_cooldown(hex_code, "anomaly_rules", rule_name, now_mono)

        return alerts

    def _build_anomaly_alert(self,
                             ac: dict,
                             rule: dict,
                             matched: Dict[str, dict],
                             hex_code: str) -> Alert:
        """Render the slack-bound Alert for a fired rule, including per-condition context."""
        reg = ac.get("r")
        flight_str = _normalize_flight(ac.get("flight", ""))

        if reg and flight_str:
            identity = f"{hex_code} ({reg}, '{flight_str}')"
        elif reg:
            identity = f"{hex_code} ({reg})"
        elif flight_str:
            identity = f"{hex_code} ('{flight_str}')"
        else:
            identity = hex_code

        rule_name = rule.get("name", "<unnamed>")
        rule_desc = rule.get("description") or rule_name
        detail_parts: List[str] = []
        for cond, meta in matched.items():
            if cond == "no_position":
                detail_parts.append(
                    f"never broadcast position ({meta['messages']} messages observed)"
                )
            elif cond == "position_lost":
                detail_parts.append(
                    f"position lost ({meta['messages']} messages observed)"
                )
            elif cond == "military":
                detail_parts.append("military (dbFlags bit 0x0001)")
            elif cond == "pia":
                detail_parts.append("PIA (dbFlags bit 0x0004)")
            elif cond == "callsign_match":
                detail_parts.append(
                    f"callsign match: {meta['prefix']} ({meta['common_use']})"
                )
            elif cond == "low_altitude":
                detail_parts.append(
                    f"low altitude: {meta['alt_ft']} ft (< {meta['threshold_ft']})"
                )
            elif cond == "loitering_near_position":
                detail_parts.append(
                    f"loitering near position: {meta['observations']} obs, "
                    f"centroid ({meta['centroid_lat']},{meta['centroid_lon']}) "
                    f"{meta['centroid_dist_mi']} mi from configured center "
                    f"(radius {meta['max_miles']} mi)"
                )
            else:
                detail_parts.append(cond)

        message = (
            f"Aircraft {identity} matched anomaly rule '{rule_name}'. "
            + "; ".join(detail_parts) + "."
        )
        logger.warning("ALERT [anomaly_rules:%s] %s", rule_name, message)

        raw_lat = ac.get("lat")
        raw_lon = ac.get("lon")
        ac_lat = float(raw_lat) if raw_lat is not None else None
        ac_lon = float(raw_lon) if raw_lon is not None else None

        return Alert(
            rule_name="anomaly_rules",
            event=rule_name,
            hex=hex_code,
            severity="warning",
            message=message,
            details={
                "rule_name": rule_name,
                "rule_description": rule_desc,
                "conditions": matched,
            },
            aircraft_lat=ac_lat,
            aircraft_lon=ac_lon,
            alert_label=rule.get("alert_label"),
            alert_category=rule.get("alert_category"),
        )

    # ------------------------------------------------------------------
    # Eviction
    # ------------------------------------------------------------------

    def _evict_stale(self, now_mono: float) -> None:
        """Remove state entries for aircraft not seen within eviction_ttl_seconds.

        Rate-limited to once per 300 seconds to avoid scanning the full state
        dict on every poll when there are many tracked aircraft.
        """
        if (now_mono - self._last_eviction_mono) < 300.0:
            return
        self._last_eviction_mono = now_mono
        stale = [
            hex_code
            for hex_code, st in self._state.items()
            if (now_mono - st["last_seen_mono"]) >= self._eviction_ttl
        ]
        for hex_code in stale:
            del self._state[hex_code]
        if stale:
            logger.debug("Evicted %d stale aircraft state entries", len(stale))

    # ------------------------------------------------------------------
    # Dispatch
    # ------------------------------------------------------------------

    def _dispatch(self, alerts: List[Alert]) -> None:
        """Send alerts to all configured notifiers."""
        for notifier in self._notifiers:
            notifier.send(alerts)

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    def evaluate(self,
                 aircraft: List[dict],
                 now_mono: float) -> List[Alert]:
        """Evaluate all alert rules against a snapshot of aircraft records.

        Called once per poll cycle with the raw list from tar1090's aircraft.json.
        Returns all alerts that fired (for logging / testing); side-effects include
        updating per-aircraft state and dispatching notifications.

        Args:
            aircraft:  list of raw aircraft dicts from data["aircraft"].
            now_mono:  time.monotonic() value at poll time.  Used for cooldowns
                       and state transitions — never NTP-corrected, so clock
                       adjustments do not skew cooldown windows.
        """
        all_alerts: List[Alert] = []

        for ac in aircraft:
            hex_code = ac.get("hex")
            if not hex_code:
                continue

            state = self._get_state(hex_code, now_mono)

            raw_lat = ac.get("lat")
            raw_lon = ac.get("lon")
            if raw_lat is not None and raw_lon is not None:
                lat = float(raw_lat)
                lon = float(raw_lon)
                # Sticky position flag — see no_location condition.
                state["ever_had_position"] = True
                # Update loitering counters for each tracked zone the aircraft
                # is currently inside. Running sums let the loitering condition
                # compute centroid in O(1).
                if self._tracked_zones:
                    zones_state = state.setdefault("zones", {})
                    for zk, zcfg in self._tracked_zones.items():
                        if _haversine_miles(lat, lon, zcfg["lat"], zcfg["lon"]) <= zcfg["max_miles"]:
                            zs = zones_state.setdefault(zk, {"count": 0, "lat_sum": 0.0, "lon_sum": 0.0})
                            zs["count"] += 1
                            zs["lat_sum"] += lat
                            zs["lon_sum"] += lon

            # Run rules
            all_alerts.extend(self._evaluate_geofence(ac, state, now_mono))
            all_alerts.extend(self._evaluate_anomaly(ac, state, now_mono))

        self._evict_stale(now_mono)

        if all_alerts:
            self._dispatch(all_alerts)

        return all_alerts
