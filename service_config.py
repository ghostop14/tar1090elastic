"""service_config.py — YAML config loader for tar1090elastic.

Provides load_config() and print_config() for folding a YAML file into an
argparse.Namespace while respecting CLI > YAML > argparse-defaults precedence.

Standalone module — no deps on other project files.
Requires: PyYAML (pyyaml).
"""

import copy
import logging
import os
import re
import sys
from typing import Any, Dict, Optional, Set

import yaml

log = logging.getLogger("tar1090elastic")

# ---------------------------------------------------------------------------
# Sentinel for "was this CLI flag explicitly set?"
# ---------------------------------------------------------------------------

class _Sentinel:
    """Unique token placed as every default so we can detect explicit CLI args."""


_SENTINEL = _Sentinel()


def _explicitly_set_cli_args(argparser, argv) -> Set[str]:
    """Return the set of argparse dest names that appeared explicitly in argv.

    Uses the sentinel-clone idiom: replace every action's default with a
    unique sentinel, parse argv, collect dests whose value is NOT the sentinel.
    """
    clone = copy.deepcopy(argparser)
    for action in clone._actions:
        if action.dest != "help":
            action.default = _SENTINEL
    parsed = clone.parse_args(argv)
    return {dest for dest, val in vars(parsed).items() if not isinstance(val, _Sentinel)}


# ---------------------------------------------------------------------------
# YAML I/O helpers
# ---------------------------------------------------------------------------

def _load_yaml_file(path: str) -> Optional[Dict]:
    """Load and return a YAML file as a dict, or None if the file is absent.

    Empty file → returns {}.
    Malformed YAML or wrong top-level type → logs error and sys.exit(2).
    """
    if not os.path.exists(path):
        return None

    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = yaml.safe_load(fh)
    except yaml.YAMLError as exc:
        log.error("Malformed YAML in %s: %s", path, exc)
        sys.exit(2)
    except OSError as exc:
        log.error("Cannot read config file %s: %s", path, exc)
        sys.exit(2)

    if raw is None:
        log.info("Config file %s is empty — using CLI/defaults only.", path)
        return {}

    if not isinstance(raw, dict):
        log.error(
            "Config file %s: expected a YAML mapping at top level, got %s",
            path, type(raw).__name__,
        )
        sys.exit(2)

    return raw


def _get_yaml_path(cfg: Dict, dotted_key: str) -> Any:
    """Traverse a nested dict using a dotted key path, e.g. 'alerts.slack.webhook_url'.

    Returns None if any key in the path is absent or the value is actually None.
    """
    parts = dotted_key.split(".")
    node = cfg
    for part in parts:
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


# ---------------------------------------------------------------------------
# Observer coord synthesis
# ---------------------------------------------------------------------------

def _synthesize_coord(observer_block: Dict) -> Optional[str]:
    """Build the '<lat>,<lon>,<alt_m>' string from the observer YAML block.

    All three keys (lat, lon, alt_m) must be present and non-None, or
    all three must be absent. Partial config → logs error + sys.exit(2).
    """
    lat = observer_block.get("lat")
    lon = observer_block.get("lon")
    alt_m = observer_block.get("alt_m")

    present = [x is not None for x in (lat, lon, alt_m)]

    if not any(present):
        # All absent — no coord specified, that is fine
        return None

    if not all(present):
        missing = []
        if lat is None:
            missing.append("observer.lat")
        if lon is None:
            missing.append("observer.lon")
        if alt_m is None:
            missing.append("observer.alt_m")
        log.error(
            "Partial observer coordinates in YAML: %s provided but %s missing. "
            "Provide all three (lat, lon, alt_m) or none.",
            ", ".join(k for k, v in zip(
                ("observer.lat", "observer.lon", "observer.alt_m"),
                (lat, lon, alt_m),
            ) if v is not None),
            ", ".join(missing),
        )
        sys.exit(2)

    return f"{lat},{lon},{alt_m}"


# ---------------------------------------------------------------------------
# CLI → YAML mapping table
# ---------------------------------------------------------------------------
# Each entry: (argparse_dest, yaml_dotted_path, python_type)
# Types: str, int, bool
# Special: coord is synthesized from observer block (handled separately).
# CLI-only (NOT in this table): config, print_config, print_template, verify_only.

_MAPPING = [
    # argparse dest         yaml path                           type
    ("elasticserver",       "elasticsearch.url",                str),
    ("index",               "elasticsearch.index",              str),
    ("backend_type",        "elasticsearch.backend_type",       str),
    ("username",            "elasticsearch.username",           str),
    ("password",            "elasticsearch.password",           str),
    ("api_key",             "elasticsearch.api_key",            str),
    ("no_datastream",       "elasticsearch.no_datastream",      bool),
    ("skip_index_setup",    "elasticsearch.skip_index_setup",   bool),
    ("tar1090_url",         "tar1090.url",                      str),
    ("scandelay",           "tar1090.scan_delay_s",             int),
    # coord is synthesized from observer.{lat,lon,alt_m} — see below
    ("name",                "observer.name",                    str),
    # alerts_disabled is INVERTED from alerts.enabled
    ("alert_rules",         "alerts.rules_file",                str),
    ("callsign_file",       "alerts.callsign_file",             str),
    ("slack_webhook",       "alerts.slack.webhook_url",         str),
    ("slack_display_name",  "alerts.slack.display_name",        str),
    ("analytics_base_url",  "alerts.analytics.base_url",        str),
    ("analytics_domain",    "alerts.analytics.domain",          str),
    ("analytics_token",     "alerts.analytics.token",           str),
    ("analytics_insecure",  "alerts.analytics.insecure",        bool),
]


def _apply_yaml_to_args(args, yaml_cfg: Dict, explicit_cli: Set[str]) -> None:
    """Write YAML values into args for any dest NOT explicitly set on the CLI.

    Precedence: CLI-explicit > YAML > argparse defaults.
    Mutates args in-place.
    """
    for dest, yaml_path, typ in _MAPPING:
        if dest in explicit_cli:
            continue  # CLI wins — do not touch

        val = _get_yaml_path(yaml_cfg, yaml_path)
        if val is None:
            continue  # Not in YAML — keep argparse default

        # Coerce to declared type (YAML may give int where str expected, etc.)
        try:
            if typ is bool:
                coerced = bool(val)
            elif typ is int:
                coerced = int(val)
            else:
                coerced = str(val)
        except (TypeError, ValueError) as exc:
            log.error(
                "Config %s: cannot convert %r to %s: %s",
                yaml_path, val, typ.__name__, exc,
            )
            sys.exit(2)

        setattr(args, dest, coerced)

    # TLS inversion: YAML elasticsearch.verify_tls (bool) → args.no_verify_tls (bool)
    if "no_verify_tls" not in explicit_cli:
        v = _get_yaml_path(yaml_cfg, "elasticsearch.verify_tls")
        if v is not None:
            setattr(args, "no_verify_tls", not bool(v))

    # alerts_disabled is inverted from alerts.enabled
    if "alerts_disabled" not in explicit_cli:
        enabled_val = _get_yaml_path(yaml_cfg, "alerts.enabled")
        if enabled_val is not None:
            setattr(args, "alerts_disabled", not bool(enabled_val))

    # observer coord — synthesized from lat/lon/alt_m block
    if "coord" not in explicit_cli:
        observer_block = yaml_cfg.get("observer", {})
        if isinstance(observer_block, dict):
            coord = _synthesize_coord(observer_block)
            if coord is not None:
                setattr(args, "coord", coord)

    # observer.name: empty string in YAML means "not set" — leave args.name as-is
    if "name" not in explicit_cli:
        observer_block = yaml_cfg.get("observer", {})
        if isinstance(observer_block, dict):
            name_val = observer_block.get("name")
            if name_val is not None and name_val != "":
                setattr(args, "name", str(name_val))
            # name="" in YAML → leave args.name untouched (hostname fallback)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def load_config(args, project_name: str, script_dir: str, argparser, argv=None) -> Dict:
    """Resolve YAML config and fold it into args in-place (mutates the Namespace).

    Search order (first match wins):
      1. args.config if set (--config <path>)
      2. <script_dir>/<project_name>.yaml
      3. /etc/<project_name>/<project_name>.yaml
      4. /etc/default/<project_name>.yaml

    If no file is found, returns {} and leaves args untouched (CLI-only path
    continues to work exactly as before).

    Precedence applied to args: CLI-explicit > YAML > argparse defaults.

    Returns the parsed YAML dict (empty dict if no file found or file is empty).
    """
    # Determine where to look
    config_path = getattr(args, "config", None)

    if config_path:
        # Explicit --config: must exist (absence is an error)
        if not os.path.exists(config_path):
            log.error("Config file not found: %s", config_path)
            sys.exit(2)
        search_paths = [config_path]
        mandatory = True
    else:
        search_paths = [
            os.path.join(script_dir, f"{project_name}.yaml"),
            f"/etc/{project_name}/{project_name}.yaml",
            f"/etc/default/{project_name}.yaml",
        ]
        mandatory = False

    yaml_cfg: Optional[Dict] = None
    used_path: Optional[str] = None

    for candidate in search_paths:
        result = _load_yaml_file(candidate)
        if result is not None:
            yaml_cfg = result
            used_path = candidate
            break

    if yaml_cfg is None:
        if mandatory:
            # _load_yaml_file already called sys.exit(2) for bad files;
            # if we reach here the file existed but returned None (impossible
            # given the mandatory check above), but guard anyway.
            log.error("Config file not found: %s", config_path)
            sys.exit(2)
        # No YAML found — CLI-only operation, return empty dict
        return {}

    if used_path:
        log.info("Loaded config from %s", used_path)

    if not yaml_cfg:
        # Empty file
        return {}

    # Determine which CLI args were explicitly set
    explicit_cli = _explicitly_set_cli_args(argparser, argv if argv is not None else sys.argv[1:])

    _apply_yaml_to_args(args, yaml_cfg, explicit_cli)

    return yaml_cfg


# ---------------------------------------------------------------------------
# Redaction
# ---------------------------------------------------------------------------

# Leaf key names that are always redacted, regardless of nesting
_SENSITIVE_KEYS = frozenset({"password", "token", "secret", "webhook_url", "api_key"})


def _redact_value(key: str, value: Any) -> Any:
    """Return a redacted representation of a sensitive value."""
    if not value:
        return value  # Empty string / None / falsy → nothing to redact
    if key == "url" and isinstance(value, str):
        # Redact user:pass@ in URLs (e.g. https://user:pass@host:9200)
        return re.sub(r"://[^:@/]+:[^:@/]+@", r"://***:***@", value)
    if key == "webhook_url" and isinstance(value, str):
        return "https://hooks.slack.com/services/***"
    # Generic sensitive key
    return "***"


def _redact(cfg: Any, parent_key: str = "") -> Any:
    """Recursively walk cfg and redact sensitive leaf values.

    Works on both plain dicts and nested structures.
    The elasticsearch.url field gets special URL-credential scrubbing.
    """
    if isinstance(cfg, dict):
        out = {}
        for k, v in cfg.items():
            if isinstance(v, dict):
                out[k] = _redact(v, parent_key=k)
            elif k in _SENSITIVE_KEYS or (k == "url" and parent_key == "elasticsearch"):
                out[k] = _redact_value(k, v)
            else:
                out[k] = v
        return out
    return cfg


def print_config(args, redacted: bool = True) -> None:
    """Print effective configuration to stdout as YAML; secrets redacted by default.

    The `args` Namespace is already the merged result (CLI > YAML > defaults)
    by the time this is called, so the canonical view is built directly from it.
    """
    # Build effective config from args so CLI-only operation shows something useful
    effective: Dict[str, Any] = {
        "elasticsearch": {
            "backend_type":    getattr(args, "backend_type", None),
            "url":             getattr(args, "elasticserver", None),
            "username":        getattr(args, "username", None),
            "password":        getattr(args, "password", None),
            "api_key":         getattr(args, "api_key", None),
            "verify_tls":      not getattr(args, "no_verify_tls", False),
            "index":           getattr(args, "index", None),
            "no_datastream":   getattr(args, "no_datastream", False),
            "skip_index_setup": getattr(args, "skip_index_setup", False),
        },
        "tar1090": {
            "url": getattr(args, "tar1090_url", None),
            "scan_delay_s": getattr(args, "scandelay", None),
        },
        "observer": {
            "coord": getattr(args, "coord", None),
            "name": getattr(args, "name", None),
        },
        "alerts": {
            "enabled": not getattr(args, "alerts_disabled", False),
            "rules_file": getattr(args, "alert_rules", None),
            "callsign_file": getattr(args, "callsign_file", None),
            "slack": {
                "webhook_url": getattr(args, "slack_webhook", None),
                "display_name": getattr(args, "slack_display_name", None),
            },
            "analytics": {
                "base_url": getattr(args, "analytics_base_url", None),
                "token": getattr(args, "analytics_token", None),
                "domain": getattr(args, "analytics_domain", None),
                "insecure": getattr(args, "analytics_insecure", None),
            },
        },
    }

    # Remove None leaves for cleaner output
    def _strip_none(d):
        if isinstance(d, dict):
            return {k: _strip_none(v) for k, v in d.items() if v is not None}
        return d

    effective = _strip_none(effective)

    if redacted:
        effective = _redact(effective)

    print(yaml.dump(effective, default_flow_style=False, sort_keys=False), end="")
