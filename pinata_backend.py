import os
import json
import time
import threading
import hashlib
import hmac
import secrets
import requests
from flask import Flask, request, jsonify

app = Flask(__name__)

DATA_DIR = os.environ.get("DATA_DIR") or ("/data" if os.path.isdir("/data") and os.access("/data", os.W_OK) else ".")
print(f"[Pinata] Saving data in: {os.path.abspath(DATA_DIR)}"
      + ("" if DATA_DIR != "." else "  (NOT a volume - data will be lost on redeploy!)"))


def _data_path(env_name, filename):
    return os.environ.get(env_name) or os.path.join(DATA_DIR, filename)


REPORT_KEY = os.environ.get("PINATA_REPORT_KEY", "changeme")
ADMIN_KEY = os.environ.get("PINATA_ADMIN_KEY", "changeme-admin")
KEYS_FILE_PATH = _data_path("KEYS_FILE_PATH", "pinata_keys.json")
ALLOWED_ADMIN_IPS = {
    ip.strip() for ip in os.environ.get("ALLOWED_ADMIN_IPS", "").split(",") if ip.strip()
}
DEFAULT_SERVERS = {
    "mysticmc": {"name": "MysticMC", "realms": ["MysticMC"], "max": 175, "poll_seconds": 1,
                 "default_threshold": 166, "ping_update_at": 158, "ping_start_at": 174},
}


SERVERS_FILE_PATH = _data_path("SERVERS_FILE_PATH", "pinata_servers.json")


def _clamp_poll(value):
    try:
        return max(1, min(60, int(value)))
    except (TypeError, ValueError):
        return 1


def _default_levels(max_count):
    return {
        "default_threshold": max(1, min(max_count, -(-max_count * 95 // 100))),
        "ping_update_at": max(1, min(max_count, -(-max_count * 90 // 100))),
        "ping_start_at": max(1, min(max_count, -(-max_count * 99 // 100))),
    }


def _level_value(raw, fallback, max_count):
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return fallback
    return max(1, min(max_count, value))


def _parse_servers(parsed):
    servers = {}
    for server_id, cfg in parsed.items():
        realms = [str(r) for r in cfg.get("realms", [])]
        max_count = int(cfg.get("max", 100))
        if not realms or max_count <= 0:
            raise ValueError(f"server {server_id!r} needs realms and a positive max")
        defaults = _default_levels(max_count)
        servers[str(server_id).lower()] = {
            "name": str(cfg.get("name", server_id)),
            "realms": realms,
            "max": max_count,
            "poll_seconds": _clamp_poll(cfg.get("poll_seconds", 1)),
            "enabled": cfg.get("enabled", True) is not False,
            "default_threshold": _level_value(cfg.get("default_threshold"), defaults["default_threshold"], max_count),
            "ping_update_at": _level_value(cfg.get("ping_update_at"), defaults["ping_update_at"], max_count),
            "ping_start_at": _level_value(cfg.get("ping_start_at"), defaults["ping_start_at"], max_count),
        }
    return servers


def _load_servers():
    if os.path.exists(SERVERS_FILE_PATH):
        try:
            with open(SERVERS_FILE_PATH) as f:
                saved = _parse_servers(json.load(f))
            if saved:
                print(f"[Pinata] Loaded server settings from {os.path.abspath(SERVERS_FILE_PATH)}")
                return saved
        except (OSError, ValueError, TypeError, AttributeError) as e:
            print(f"[Pinata] Could not read servers file, using environment/defaults: {e}")
    raw = os.environ.get("PINATA_SERVERS", "").strip()
    if not raw:
        return {sid: {**cfg, "realms": list(cfg["realms"])} for sid, cfg in DEFAULT_SERVERS.items()}
    try:
        servers = _parse_servers(json.loads(raw))
        return servers or {sid: {**cfg, "realms": list(cfg["realms"])} for sid, cfg in DEFAULT_SERVERS.items()}
    except (ValueError, TypeError, AttributeError) as e:
        print(f"[Pinata] PINATA_SERVERS is invalid, using defaults: {e}")
        return {sid: {**cfg, "realms": list(cfg["realms"])} for sid, cfg in DEFAULT_SERVERS.items()}


SERVERS = _load_servers()
DEFAULT_SERVER_ID = os.environ.get("PINATA_DEFAULT_SERVER", "mysticmc").strip().lower()
if DEFAULT_SERVER_ID not in SERVERS:
    DEFAULT_SERVER_ID = next(iter(SERVERS))


def _key(server_id, realm):
    return f"{server_id}:{realm}"


def _server_of(key):
    return key.split(":", 1)[0]


def _realm_of(key):
    return key.split(":", 1)[1] if ":" in key else key


REALMS = [_key(sid, realm) for sid, cfg in SERVERS.items() for realm in cfg["realms"]]
print(f"[Pinata] Servers: " + ", ".join(f"{sid}({cfg['max']})" for sid, cfg in SERVERS.items()))


def _save_servers():
    try:
        with open(SERVERS_FILE_PATH, "w") as f:
            json.dump(SERVERS, f, indent=2)
    except OSError as e:
        print(f"[Pinata] Failed to save servers file: {e}")


def _empty_party_entry():
    return {"active": False, "llama_hits": [], "countdown": None, "updated_at": 0}


def _register_server_keys(server_id):
    for realm in SERVERS[server_id]["realms"]:
        key = _key(server_id, realm)
        if key not in REALMS:
            REALMS.append(key)
        _state.setdefault(key, {"count": None, "updated_at": None, "reporter": None})
        _party_state.setdefault(key, _empty_party_entry())


def _unregister_server_keys(server_id):
    for key in [k for k in REALMS if _server_of(k) == server_id]:
        REALMS.remove(key)
        _state.pop(key, None)
        _party_state.pop(key, None)
        _own_count.pop(key, None)
        _own_updated_at.pop(key, None)
        _test_overrides.pop(key, None)


def _max_for_key(key):
    cfg = SERVERS.get(_server_of(key))
    return cfg["max"] if cfg else 100


def _resolve_target(server_id, realm):
    realm = str(realm or "")
    server_id = str(server_id or "").strip().lower()
    if ":" in realm and not server_id:
        server_id, realm = realm.split(":", 1)
    if not server_id:
        server_id = DEFAULT_SERVER_ID
    cfg = SERVERS.get(server_id)
    if cfg is None:
        return None, None, f"unknown server '{server_id}'"
    if realm not in cfg["realms"]:
        return None, None, f"unknown realm '{realm}' for server '{server_id}'"
    return server_id, realm, None

STATE_FILE_PATH = _data_path("STATE_FILE_PATH", "pinata_state.json")

DISABLED_MOD_VERSIONS = {
    v.strip() for v in os.environ.get("DISABLED_MOD_VERSIONS", "1.0.0,1.0.1,1.0.2,1.0.3").split(",") if v.strip()
}

RATE_LIMIT_MAX_REQUESTS = 30
RATE_LIMIT_WINDOW_SECONDS = 60

_lock = threading.Lock()


def _default_state():
    return {realm: {"count": None, "updated_at": None, "reporter": None} for realm in REALMS}


def _load_state_from_disk():
    abs_path = os.path.abspath(STATE_FILE_PATH)
    print(f"[Pinata] STATE_FILE_PATH resolves to: {abs_path}")
    if os.path.exists(STATE_FILE_PATH):
        try:
            with open(STATE_FILE_PATH) as f:
                loaded = json.load(f)
            state = _default_state()
            for realm in REALMS:
                if realm in loaded.get("realms", loaded):
                    state[realm] = loaded.get("realms", loaded)[realm]
            maintenance = loaded.get("maintenance", False)
            backup = loaded.get("pre_maintenance_backup")
            print(f"[Pinata] Restored state from {abs_path}: {state} maintenance={maintenance}")
            return state, maintenance, backup
        except (json.JSONDecodeError, ValueError, OSError) as e:
            print(f"[Pinata] Failed to load state file, starting fresh: {e}")
    else:
        print(f"[Pinata] No existing state file at {abs_path} — starting fresh")
    return _default_state(), False, None


def _save_state_to_disk():
    try:
        with open(STATE_FILE_PATH, "w") as f:
            json.dump({
                "realms": _state,
                "maintenance": _maintenance,
                "pre_maintenance_backup": _pre_maintenance_backup,
            }, f)
    except OSError as e:
        print(f"[Pinata] Failed to save state file: {e}")


_state, _maintenance, _pre_maintenance_backup = _load_state_from_disk()
_own_count = {
    realm: (_state[realm].get("count") if _state[realm].get("reporter") != "suitecore" else None)
    for realm in REALMS
}
_own_updated_at = {
    realm: (_state[realm].get("updated_at") if _state[realm].get("reporter") != "suitecore" else None)
    for realm in REALMS
}

COVERAGE_LOG_PATH = _data_path("COVERAGE_LOG_PATH", "pinata_coverage_log.json")
COVERAGE_SAMPLE_INTERVAL_SECONDS = 60
COVERAGE_RETENTION_DAYS = 35


def _load_coverage_log():
    if os.path.exists(COVERAGE_LOG_PATH):
        try:
            with open(COVERAGE_LOG_PATH) as f:
                return json.load(f)
        except (json.JSONDecodeError, ValueError, OSError) as e:
            print(f"[Pinata] Failed to load coverage log, starting empty: {e}")
    return []


def _save_coverage_log():
    try:
        with open(COVERAGE_LOG_PATH, "w") as f:
            json.dump(_coverage_log, f)
    except OSError as e:
        print(f"[Pinata] Failed to save coverage log: {e}")


_coverage_log = _load_coverage_log()


def _coverage_sampler_loop():
    while True:
        time.sleep(COVERAGE_SAMPLE_INTERVAL_SECONDS)
        now = time.time()
        sample = {"t": now}
        with _lock:
            for realm in REALMS:
                updated_at = _state[realm]["updated_at"]
                fresh = updated_at is not None and (now - updated_at) <= STALE_AFTER_SECONDS
                sample[realm] = fresh
                own = _own_updated_at.get(realm)
                sample[realm + "_own"] = own is not None and (now - own) <= STALE_AFTER_SECONDS
            _coverage_log.append(sample)
            cutoff = now - COVERAGE_RETENTION_DAYS * 86400
            while _coverage_log and _coverage_log[0]["t"] < cutoff:
                _coverage_log.pop(0)
            _save_coverage_log()


threading.Thread(target=_coverage_sampler_loop, daemon=True).start()

SUITECORE_PARTNER_KEY = os.environ.get("SUITECORE_PARTNER_KEY", "")
SUITECORE_URL = os.environ.get("SUITECORE_URL", "https://suitecore.gg/api/partner/v1/vote?suite=mystic")
SUITECORE_SUITE = "mystic"
SUITECORE_SERVER_ID = os.environ.get("SUITECORE_SERVER_ID", "mysticmc").strip().lower()
SUITECORE_POLL_SECONDS = max(3, int(os.environ.get("SUITECORE_POLL_SECONDS", "10")))
SUITECORE_JUMP_CONFIRM = 40
SUITECORE_DRY_RUN = os.environ.get("SUITECORE_DRY_RUN", "").strip().lower() in ("1", "true", "yes")

_suitecore_status = {"enabled": bool(SUITECORE_PARTNER_KEY), "dry_run": SUITECORE_DRY_RUN, "last_ok": None, "last_error": None, "last_applied": {}}
_suitecore_pending = {}
_suitecore_only = False


def _parse_iso_epoch(value):
    from datetime import datetime, timezone
    if not isinstance(value, str):
        return None
    v = value.strip().replace("Z", "+00:00")
    if "." in v:
        head, rest = v.split(".", 1)
        digits = ""
        i = 0
        while i < len(rest) and rest[i].isdigit():
            digits += rest[i]
            i += 1
        v = head + "." + digits[:6].ljust(6, "0") + rest[i:]
    try:
        dt = datetime.fromisoformat(v)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _suitecore_fetch():
    import urllib.request
    req = urllib.request.Request(SUITECORE_URL, headers={"X-SuiteCore-Partner-Key": SUITECORE_PARTNER_KEY, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=8) as resp:
        if resp.status != 200:
            raise RuntimeError(f"HTTP {resp.status}")
        return json.loads(resp.read().decode("utf-8"))


def _suitecore_apply(payload):
    if not isinstance(payload, dict) or payload.get("version") != 1:
        raise ValueError("unexpected response shape")
    servers = None
    for suite in payload.get("suites", []):
        if isinstance(suite, dict) and suite.get("suite") == SUITECORE_SUITE and suite.get("available") is True:
            servers = suite.get("servers")
            break
    if not isinstance(servers, list):
        raise ValueError("suite not available in response")

    target_cfg = SERVERS.get(SUITECORE_SERVER_ID)
    if target_cfg is None:
        raise ValueError(f"SuiteCore server '{SUITECORE_SERVER_ID}' is not configured")
    target_max = target_cfg["max"]
    jump_confirm = max(1, round(SUITECORE_JUMP_CONFIRM * target_max / 100))
    by_realm = {r.lower(): _key(SUITECORE_SERVER_ID, r) for r in target_cfg["realms"]}
    applied = {}
    now = time.time()
    with _lock:
        if _maintenance:
            return applied
        changed = False
        for entry in servers:
            if not isinstance(entry, dict):
                continue
            realm = by_realm.get(str(entry.get("server", "")).lower())
            votes = entry.get("votes")
            vmax = entry.get("max", 100)
            reported = _parse_iso_epoch(entry.get("reportedAt"))
            if realm is None or isinstance(votes, bool) or not isinstance(votes, int):
                continue
            if vmax != target_max or votes < 0 or votes > target_max or reported is None or reported > now + 60:
                continue
            current = _state[realm]
            if not _suitecore_only and current["updated_at"] is not None and reported <= current["updated_at"]:
                continue
            if _suitecore_only and current["updated_at"] is not None and reported == current["updated_at"] and current["count"] == votes:
                continue
            previous = current["count"]
            if previous is not None and abs(votes - previous) >= jump_confirm:
                if _suitecore_pending.get(realm) != votes:
                    _suitecore_pending[realm] = votes
                    print(f"[Pinata] SuiteCore: large jump {realm} {previous}->{votes}, waiting for confirmation")
                    continue
            _suitecore_pending.pop(realm, None)
            if SUITECORE_DRY_RUN:
                applied[realm] = votes
                print(f"[Pinata] SuiteCore DRY RUN: would set {realm} {previous}->{votes}")
                continue
            _state[realm] = {"count": votes, "updated_at": reported, "reporter": "suitecore", "key_owner": "suitecore"}
            applied[realm] = votes
            changed = True
        if changed:
            _save_state_to_disk()
    return applied


def _suitecore_loop():
    while True:
        try:
            applied = _suitecore_apply(_suitecore_fetch())
            _suitecore_status["last_ok"] = time.time()
            _suitecore_status["last_error"] = None
            if applied:
                _suitecore_status["last_applied"] = {**applied, "at": time.time()}
                print(f"[Pinata] SuiteCore applied: {applied}")
        except Exception as e:
            _suitecore_status["last_error"] = f"{type(e).__name__}: {e}"
            print(f"[Pinata] SuiteCore poll failed: {type(e).__name__}: {e}")
        time.sleep(SUITECORE_POLL_SECONDS)


if SUITECORE_PARTNER_KEY:
    threading.Thread(target=_suitecore_loop, daemon=True).start()
else:
    print("[Pinata] SuiteCore sync disabled (SUITECORE_PARTNER_KEY not set)")


def _load_partner_keys():
    out = {}
    for item in os.environ.get("PARTNER_KEYS", "").split(","):
        item = item.strip()
        if ":" not in item:
            continue
        name, key = item.split(":", 1)
        name, key = name.strip(), key.strip()
        if name and len(key) >= 24:
            out[name] = key
    return out


_partner_keys = _load_partner_keys()


def _identify_partner(provided):
    import hmac
    if not provided or not isinstance(provided, str):
        return None
    for name, key in _partner_keys.items():
        if hmac.compare_digest(provided.encode(), key.encode()):
            return name
    return None


@app.route("/partner/v1/vote", methods=["GET"])
def partner_vote():
    partner = _identify_partner(request.headers.get("X-Pinata-Partner-Key"))
    if partner is None:
        return jsonify({"error": "unauthorized"}), 401
    if not _check_rate_limit(partner, "partner", 60):
        return jsonify({"error": "rate limited"}), 429

    from datetime import datetime, timezone
    now = time.time()
    servers = []
    partner_cfg = SERVERS.get(SUITECORE_SERVER_ID, {})
    partner_max = partner_cfg.get("max", 100)
    with _lock:
        available = not _maintenance
        for key in REALMS:
            if _server_of(key) != SUITECORE_SERVER_ID:
                continue
            realm = _realm_of(key)
            count = _own_count.get(key)
            updated = _own_updated_at.get(key)
            if not available or count is None or updated is None:
                continue
            servers.append({
                "server": realm.lower(),
                "name": realm,
                "votes": count,
                "max": partner_max,
                "votesNeeded": max(0, partner_max - count),
                "reportedAt": datetime.fromtimestamp(updated, timezone.utc).isoformat(),
                "reportedSecondsAgo": int(now - updated),
                "origin": "first_hand",
            })
    print(f"[Pinata] Partner pull: partner={partner!r} servers={len(servers)}")
    return jsonify({
        "version": 1,
        "generatedAt": datetime.fromtimestamp(now, timezone.utc).isoformat(),
        "suites": [{"suite": "pinatatracker", "available": available, "servers": servers}],
    })


@app.route("/admin/party", methods=["GET"])
def admin_party():
    if not _admin_authorized():
        return jsonify({"error": "unauthorized"}), 401
    now = time.time()
    with _lock:
        out = {}
        for realm, entry in _party_state.items():
            updated = entry.get("updated_at") or 0
            changed = entry.get("changed_at") or updated
            out[realm] = {
                "active": entry["active"],
                "llama_hits": entry["llama_hits"],
                "countdown": entry["countdown"],
                "reporter": entry.get("reporter"),
                "client_id": entry.get("client_id"),
                "last_report_seconds_ago": round(now - updated, 1) if updated else None,
                "unchanged_for_seconds": round(now - changed, 1) if updated else None,
                "served_as_active": bool(entry["active"] and (now - updated) <= PARTY_STALE_AFTER_SECONDS
                                         and (now - changed) <= PARTY_FROZEN_AFTER_SECONDS),
            }
    return jsonify(out)


@app.route("/admin/party/clear", methods=["POST"])
def admin_party_clear():
    if not _admin_authorized():
        return jsonify({"error": "unauthorized"}), 401
    data = request.get_json(silent=True) or {}
    realm = data.get("realm")
    if not realm and not data.get("server"):
        targets = REALMS
    else:
        server_id, realm_name, error = _resolve_target(data.get("server"), realm or "")
        if error:
            return jsonify({"error": error}), 400
        targets = [_key(server_id, realm_name)]
    with _lock:
        for r in targets:
            _party_state[r] = {"active": False, "llama_hits": [], "countdown": None, "updated_at": 0}
    print(f"[Pinata] ADMIN: cleared party state for {targets}")
    return jsonify({"ok": True, "cleared": targets})


@app.route("/admin/suitecore", methods=["GET"])
def admin_suitecore():
    if not _admin_authorized():
        return jsonify({"error": "unauthorized"}), 401
    return jsonify({**_suitecore_status, "suitecore_only": _suitecore_only})


@app.route("/admin/suitecore/only", methods=["POST"])
def admin_suitecore_only():
    if not _admin_authorized():
        return jsonify({"error": "unauthorized"}), 401
    global _suitecore_only
    data = request.get_json(silent=True) or {}
    _suitecore_only = bool(data.get("enabled", True))
    print(f"[Pinata] ADMIN: suitecore_only set to {_suitecore_only}")
    return jsonify({"ok": True, "suitecore_only": _suitecore_only})


_party_state = {realm: {"active": False, "llama_hits": [], "countdown": None, "updated_at": 0} for realm in REALMS}
PARTY_STALE_AFTER_SECONDS = 25
PARTY_FROZEN_AFTER_SECONDS = 60

import datetime
print(f"[Pinata] ===== BACKEND STARTED at {datetime.datetime.now(datetime.timezone.utc).isoformat()} UTC =====")

_rate_limit_log = {}


def _load_player_keys():
    if os.path.exists(KEYS_FILE_PATH):
        try:
            with open(KEYS_FILE_PATH) as f:
                return json.load(f)
        except (json.JSONDecodeError, ValueError, OSError) as e:
            print(f"[Pinata] Failed to load player keys, starting empty: {e}")
    return {}


def _save_player_keys():
    try:
        with open(KEYS_FILE_PATH, "w") as f:
            json.dump(_player_keys, f, indent=2)
    except OSError as e:
        print(f"[Pinata] Failed to save player keys: {e}")


_player_keys = _load_player_keys()

REPORT_COUNTS_PATH = _data_path("REPORT_COUNTS_PATH", "pinata_report_counts.json")


def _load_report_counts():
    if os.path.exists(REPORT_COUNTS_PATH):
        try:
            with open(REPORT_COUNTS_PATH) as f:
                return json.load(f)
        except (json.JSONDecodeError, ValueError, OSError) as e:
            print(f"[Pinata] Failed to load report counts, starting empty: {e}")
    return {}


def _save_report_counts():
    try:
        with open(REPORT_COUNTS_PATH, "w") as f:
            json.dump(_report_counts, f, indent=2)
    except OSError as e:
        print(f"[Pinata] Failed to save report counts: {e}")


_report_counts = _load_report_counts()


_unlocked_keys = {}
_global_unlock_until = 0

REQUIRE_VERIFIED_DEFAULT = os.environ.get("REQUIRE_VERIFIED_REPORTERS", "true").lower() != "false"
VERIFY_SETTING_PATH = _data_path("VERIFY_SETTING_PATH", "pinata_verify_setting.json")


def _load_verify_setting():
    try:
        with open(VERIFY_SETTING_PATH) as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("required"), bool):
            return data["required"]
    except (OSError, ValueError):
        pass
    return REQUIRE_VERIFIED_DEFAULT


REQUIRE_VERIFIED = _load_verify_setting()


def _set_require_verified(value):
    global REQUIRE_VERIFIED
    REQUIRE_VERIFIED = bool(value)
    try:
        tmp = VERIFY_SETTING_PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"required": REQUIRE_VERIFIED}, f)
        os.replace(tmp, VERIFY_SETTING_PATH)
    except OSError as e:
        print(f"[Pinata] Failed to save verify setting: {e}")
VERIFIED_KEYS_PATH = _data_path("VERIFIED_KEYS_PATH", "pinata_verified_keys.json")
MAX_KEYS_PER_PLAYER = 5
_verified_lock = threading.Lock()


def _key_hash(key):
    return hashlib.sha256(str(key).encode("utf-8")).hexdigest()


def _load_verified_keys():
    if os.path.exists(VERIFIED_KEYS_PATH):
        try:
            with open(VERIFIED_KEYS_PATH) as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
        except (json.JSONDecodeError, ValueError, OSError) as e:
            print(f"[Pinata] Failed to load verified keys: {e}")
    return {}


def _save_verified_keys():
    try:
        tmp = VERIFIED_KEYS_PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump(_verified_keys, f, indent=2)
        os.replace(tmp, VERIFIED_KEYS_PATH)
    except OSError as e:
        print(f"[Pinata] Failed to save verified keys: {e}")


_verified_keys = _load_verified_keys()


def _is_verified(provided_key):
    if not REQUIRE_VERIFIED:
        return True
    if provided_key and provided_key == REPORT_KEY:
        return True
    return bool(provided_key) and _key_hash(provided_key) in _verified_keys


def _bind_key(key, uuid, name, discord_id):
    with _verified_lock:
        _verified_keys[_key_hash(key)] = {
            "uuid": uuid, "name": name, "discord_id": str(discord_id or ""), "verified_at": time.time(),
        }
        mine = sorted(((h, v) for h, v in _verified_keys.items() if v.get("uuid") == uuid),
                      key=lambda item: item[1].get("verified_at", 0), reverse=True)
        for stale_hash, _ in mine[MAX_KEYS_PER_PLAYER:]:
            _verified_keys.pop(stale_hash, None)
        _save_verified_keys()


def _can_read_counts(provided_key):
    if not REQUIRE_VERIFIED:
        return True
    secret = request.headers.get("X-Link-Secret", "")
    if LINK_BOT_SECRET and secret and hmac.compare_digest(secret, LINK_BOT_SECRET):
        return True
    return _is_verified(provided_key)


def _unverified_response():
    return jsonify({"error": "unverified: link your Minecraft account in Discord, then run /pinatatracker link",
                    "unverified": True}), 403


def _resolve_key(player=None, key=None):
    if key:
        return key
    if player:
        for k, p in _player_keys.items():
            if p.lower() == player.lower():
                return k
    return None


def _identify_reporter(provided_key):
    if provided_key == REPORT_KEY:
        return "(shared key)"
    if provided_key in _player_keys:
        return _player_keys[provided_key]
    return None


STALE_AFTER_SECONDS = 90


def _check_rate_limit(client_id, bucket="report", max_requests=None):
    now = time.time()
    limit = max_requests or RATE_LIMIT_MAX_REQUESTS
    log = _rate_limit_log.setdefault((bucket, client_id), [])
    log[:] = [t for t in log if now - t < RATE_LIMIT_WINDOW_SECONDS]
    if len(log) >= limit:
        return False
    log.append(now)
    return True


@app.route("/report", methods=["POST"])
def report():
    provided_key = request.headers.get("X-Api-Key")

    data = request.get_json(silent=True) or {}
    realm       = str(data.get("realm", ""))
    server_id   = data.get("server_id")
    count       = data.get("count")
    player      = str(data.get("player", "unknown"))[:32]
    client_id   = data.get("client_id")
    mod_version = data.get("mod_version")

    key_owner = _identify_reporter(provided_key)
    if key_owner is None:


        if provided_key and isinstance(provided_key, str) and len(provided_key) >= 16\
                and client_id and isinstance(client_id, str) and mod_version not in (None, ""):
            with _lock:
                _player_keys[provided_key] = player
                _save_player_keys()
            key_owner = player
            print(f"[Pinata] Self-registered new key for player={player!r} client={str(client_id)[:8]}")
        else:
            print(f"[Pinata] REJECTED (401 unauthorized): body={data}")
            return jsonify({"error": "unauthorized"}), 401

    if not _is_verified(provided_key):
        print(f"[Pinata] REJECTED (403 unverified): player={player!r} client={str(client_id)[:8]}")
        return _unverified_response()

    print(f"[Pinata] Incoming report: key_owner={key_owner!r} realm={realm!r} count={count!r} player={player!r} "
          f"client_id={client_id!r} mod_version={mod_version!r} raw={data}")

    if mod_version in DISABLED_MOD_VERSIONS:
        print(f"[Pinata] REJECTED (403): mod_version {mod_version!r} is disabled")
        return jsonify({"error": f"mod version {mod_version} is disabled — please update"}), 403

    server_id, realm, target_error = _resolve_target(server_id, realm)
    if target_error:
        print(f"[Pinata] REJECTED (400): {target_error}")
        return jsonify({"error": target_error}), 400
    realm_key = _key(server_id, realm)
    if not _is_enabled(server_id):
        return jsonify({"ok": True, "ignored": True, "disabled": True})
    max_count = SERVERS[server_id]["max"]
    if not isinstance(count, int) or isinstance(count, bool) or not (0 <= count <= max_count):
        print(f"[Pinata] REJECTED (400): invalid count {count!r} for {server_id} (max {max_count})")
        return jsonify({"error": f"count must be an int 0-{max_count}"}), 400
    if not client_id or not isinstance(client_id, str):
        print(f"[Pinata] REJECTED (400): missing/invalid client_id {client_id!r}")
        return jsonify({"error": "missing client_id — update your mod"}), 400
    if not mod_version or not isinstance(mod_version, str):
        print(f"[Pinata] REJECTED (400): missing/invalid mod_version {mod_version!r}")
        return jsonify({"error": "missing mod_version — update your mod"}), 400
    if mod_version in DISABLED_MOD_VERSIONS:
        print(f"[Pinata] REJECTED (403): mod_version {mod_version!r} is disabled")
        return jsonify({"error": f"mod version {mod_version} is disabled — please update"}), 403

    if _maintenance:
        print(f"[Pinata] REJECTED (503): under maintenance, ignoring report from {player!r}")
        return jsonify({"error": "under maintenance"}), 503

    if _suitecore_only:
        return jsonify({"ok": True, "ignored": True})

    if not _check_rate_limit(client_id):
        print(f"[Pinata] REJECTED (429): rate limited client_id={client_id!r} key_owner={key_owner!r}")
        return jsonify({"error": "rate limited"}), 429

    with _lock:
        now = time.time()
        _state[realm_key] = {"count": count, "updated_at": now, "reporter": player, "key_owner": key_owner}
        _own_updated_at[realm_key] = now
        _own_count[realm_key] = count
        _report_counts[key_owner] = _report_counts.get(key_owner, 0) + 1
        _save_state_to_disk()
        _save_report_counts()

    print(f"[Pinata] Accepted report: key_owner={key_owner!r} server={server_id} realm={realm} count={count} player={player} client={client_id[:8]}")
    return jsonify({"ok": True, "server_id": server_id, "realm": realm, "count": count})


@app.route("/party_report", methods=["POST"])
def party_report():
    provided_key = request.headers.get("X-Api-Key")

    data = request.get_json(silent=True) or {}
    realm       = str(data.get("realm", ""))
    server_id   = data.get("server_id")
    active      = bool(data.get("active", False))
    llama_hits  = data.get("llama_hits", [])
    countdown   = data.get("countdown")
    client_id   = data.get("client_id")
    mod_version = data.get("mod_version")

    if mod_version in DISABLED_MOD_VERSIONS:
        return jsonify({"error": f"mod version {mod_version} is disabled — please update"}), 403

    if not _is_verified(provided_key):
        return _unverified_response()

    server_id, realm, target_error = _resolve_target(server_id, realm)
    if target_error:
        return jsonify({"error": target_error}), 400
    realm_key = _key(server_id, realm)
    if not _is_enabled(server_id):
        return jsonify({"ok": True, "ignored": True, "disabled": True})
    if not client_id or not isinstance(client_id, str):
        return jsonify({"error": "missing client_id"}), 400
    if not mod_version or not isinstance(mod_version, str):
        return jsonify({"error": "missing mod_version"}), 400
    if mod_version in DISABLED_MOD_VERSIONS:
        return jsonify({"error": f"mod version {mod_version} is disabled — please update"}), 403
    if not isinstance(llama_hits, list) or not all(isinstance(h, int) for h in llama_hits):
        return jsonify({"error": "llama_hits must be a list of ints"}), 400
    if countdown is not None and not isinstance(countdown, (int, float)):
        return jsonify({"error": "countdown must be a number or null"}), 400

    key_owner = _identify_reporter(provided_key)
    if key_owner is None:
        if provided_key and isinstance(provided_key, str) and len(provided_key) >= 16:
            with _lock:
                _player_keys[provided_key] = data.get("player", "unknown")
                _save_player_keys()
            key_owner = data.get("player", "unknown")
        else:
            return jsonify({"error": "unauthorized"}), 401

    if not _check_rate_limit(client_id, "party", 120):
        return jsonify({"error": "rate limited"}), 429

    with _lock:
        now_ts = time.time()
        previous = _party_state[realm_key]
        same = (previous["active"] == active
                and previous["llama_hits"] == llama_hits
                and previous["countdown"] == countdown)
        changed_at = previous.get("changed_at", now_ts) if same and previous["updated_at"] else now_ts
        _party_state[realm_key] = {
            "active": active,
            "llama_hits": llama_hits,
            "countdown": countdown,
            "updated_at": now_ts,
            "changed_at": changed_at,
            "reporter": data.get("player"),
            "client_id": client_id[:8],
        }

    print(f"[Pinata] Party report: server={server_id} realm={realm} active={active} llama_hits={llama_hits} "
          f"countdown={countdown} key_owner={key_owner!r}")
    return jsonify({"ok": True})


@app.route("/party_status", methods=["GET"])
def party_status():
    now = time.time()
    server_id = _requested_server()
    if server_id is None:
        return jsonify({"error": "unknown server"}), 404
    return jsonify(_party_for(server_id, now))


_test_overrides = {}


def _is_enabled(server_id):
    cfg = SERVERS.get(server_id)
    return bool(cfg) and cfg.get("enabled", True) is not False


def _requested_server():
    server_id = str(request.args.get("server", "") or "").strip().lower() or DEFAULT_SERVER_ID
    return server_id if server_id in SERVERS else None


def _effective_state(now=None):
    now = now or time.time()
    out = {realm: dict(entry) for realm, entry in _state.items()}
    for realm in list(_test_overrides):
        ov = _test_overrides[realm]
        if now >= ov["expires"]:
            del _test_overrides[realm]
            continue
        out[realm] = {"count": ov["count"], "updated_at": ov["started"], "reporter": "admin-test"}
    return out


def _counts_for(server_id, now):
    out = {}
    for key, entry in _effective_state(now).items():
        if _server_of(key) != server_id:
            continue
        updated_at = entry["updated_at"]
        out[_realm_of(key)] = {
            "count": entry["count"],
            "updated_at": updated_at,
            "stale": (updated_at is None) or (now - updated_at > STALE_AFTER_SECONDS),
            "reporter": entry["reporter"],
            "max": SERVERS[server_id]["max"],
            "default_threshold": SERVERS[server_id]["default_threshold"],
            "ping_update_at": SERVERS[server_id]["ping_update_at"],
            "ping_start_at": SERVERS[server_id]["ping_start_at"],
        }
    return out


def _party_for(server_id, now):
    out = {}
    for key, entry in _party_state.items():
        if _server_of(key) != server_id:
            continue
        stale = (now - entry["updated_at"]) > PARTY_STALE_AFTER_SECONDS
        if entry["active"] and (now - entry.get("changed_at", now)) > PARTY_FROZEN_AFTER_SECONDS:
            stale = True
        out[_realm_of(key)] = {
            "active": entry["active"] and not stale,
            "llama_hits": entry["llama_hits"] if not stale else [],
            "countdown": entry["countdown"] if not stale else None,
        }
    return out


@app.route("/counts", methods=["GET"])
def counts():
    now = time.time()
    server_id = _requested_server()
    if server_id is None:
        return jsonify({"error": "unknown server"}), 404
    if not _can_read_counts(request.headers.get("X-Api-Key")):
        return jsonify({})
    with _lock:
        if not _is_enabled(server_id):
            return jsonify({})
        return jsonify(_counts_for(server_id, now))


@app.route("/state", methods=["GET"])
def state():
    now = time.time()
    server_id = _requested_server()
    if server_id is None:
        return jsonify({"error": "unknown server"}), 404
    provided_key = request.headers.get("X-Api-Key")
    unlocked = now < _global_unlock_until
    if not unlocked:
        expiry = _unlocked_keys.get(provided_key)
        unlocked = bool(expiry and now < expiry)
    readable = _can_read_counts(provided_key)
    with _lock:
        body = {
            "server": server_id,
            "unverified": not readable,
            "max": SERVERS[server_id]["max"],
            "poll_seconds": SERVERS[server_id].get("poll_seconds", 1),
            "default_threshold": SERVERS[server_id]["default_threshold"],
            "ping_update_at": SERVERS[server_id]["ping_update_at"],
            "ping_start_at": SERVERS[server_id]["ping_start_at"],
            "enabled": _is_enabled(server_id),
            "maintenance": _maintenance,
            "unlocked": unlocked,
            "counts": _counts_for(server_id, now) if (readable and _is_enabled(server_id)) else {},
            "party": _party_for(server_id, now) if (readable and _is_enabled(server_id)) else {},
        }
    return jsonify(body)


def _validate_server_id(value):
    import re
    server_id = str(value or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9_-]{2,32}", server_id):
        return None
    return server_id


def _validate_max(value):
    if isinstance(value, bool):
        return None
    try:
        max_count = int(value)
    except (TypeError, ValueError):
        return None
    return max_count if 1 <= max_count <= 100000 else None


def _validate_poll(value):
    if isinstance(value, bool):
        return None
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        return None
    return seconds if 1 <= seconds <= 60 else None


LEVEL_FIELDS = ("default_threshold", "ping_update_at", "ping_start_at")


def _read_levels(data, max_count):
    out = {}
    for field in LEVEL_FIELDS:
        if field not in data:
            continue
        value = _validate_max(data.get(field))
        if value is None or value > max_count:
            return None, f"{field} must be a whole number between 1 and {max_count}"
        out[field] = value
    return out, None


def _server_view(server_id, cfg):
    return {
        "name": cfg["name"],
        "realms": list(cfg["realms"]),
        "max": cfg["max"],
        "poll_seconds": cfg.get("poll_seconds", 1),
        "enabled": cfg.get("enabled", True) is not False,
        "default_threshold": cfg["default_threshold"],
        "ping_update_at": cfg["ping_update_at"],
        "ping_start_at": cfg["ping_start_at"],
        "default": server_id == DEFAULT_SERVER_ID,
    }


@app.route("/admin/servers", methods=["GET"])
def admin_servers():
    if not _admin_authorized():
        return jsonify({"error": "unauthorized"}), 401
    with _lock:
        return jsonify({
            "default": DEFAULT_SERVER_ID,
            "servers": {sid: _server_view(sid, cfg) for sid, cfg in SERVERS.items()},
        })


@app.route("/admin/servers/update", methods=["POST"])
def admin_servers_update():
    if not _admin_authorized():
        return jsonify({"error": "unauthorized"}), 401
    data = request.get_json(silent=True) or {}
    server_id = str(data.get("server", "")).strip().lower()
    if server_id not in SERVERS:
        return jsonify({"error": f"unknown server '{server_id}'"}), 404

    new_max = None
    if "max" in data:
        new_max = _validate_max(data.get("max"))
        if new_max is None:
            return jsonify({"error": "max must be a whole number between 1 and 100000"}), 400
    new_name = None
    if "name" in data:
        new_name = str(data.get("name", "")).strip()[:40]
        if not new_name:
            return jsonify({"error": "name cannot be empty"}), 400

    new_poll = None
    if "poll_seconds" in data:
        new_poll = _validate_poll(data.get("poll_seconds"))
        if new_poll is None:
            return jsonify({"error": "poll_seconds must be a whole number between 1 and 60"}), 400

    with _lock:
        effective_max = new_max if new_max is not None else SERVERS[server_id]["max"]
    new_levels, level_error = _read_levels(data, effective_max)
    if level_error:
        return jsonify({"error": level_error}), 400

    new_enabled = None
    if "enabled" in data:
        if not isinstance(data.get("enabled"), bool):
            return jsonify({"error": "enabled must be true or false"}), 400
        new_enabled = data["enabled"]

    clamped = []
    with _lock:
        cfg = SERVERS[server_id]
        if new_enabled is not None:
            cfg["enabled"] = new_enabled
        if new_levels:
            cfg.update(new_levels)
        if new_name is not None:
            cfg["name"] = new_name
        if new_poll is not None:
            cfg["poll_seconds"] = new_poll
        if new_max is not None:
            cfg["max"] = new_max
            for field in LEVEL_FIELDS:
                cfg[field] = max(1, min(new_max, cfg[field]))
            for key in REALMS:
                if _server_of(key) != server_id:
                    continue
                entry = _state.get(key)
                if entry and isinstance(entry.get("count"), int) and entry["count"] > new_max:
                    entry["count"] = new_max
                    clamped.append(_realm_of(key))
                if isinstance(_own_count.get(key), int) and _own_count[key] > new_max:
                    _own_count[key] = new_max
                _test_overrides.pop(key, None)
            if clamped:
                _save_state_to_disk()
        _save_servers()
        view = _server_view(server_id, cfg)
    print(f"[Pinata] ADMIN: updated server {server_id}: name={view['name']!r} max={view['max']} poll={view['poll_seconds']}s default_threshold={view['default_threshold']} ping_update_at={view['ping_update_at']} ping_start_at={view['ping_start_at']} enabled={view['enabled']} clamped={clamped}")
    return jsonify({"ok": True, "server": server_id, **view, "clamped_realms": clamped})


@app.route("/admin/servers/add", methods=["POST"])
def admin_servers_add():
    if not _admin_authorized():
        return jsonify({"error": "unauthorized"}), 401
    data = request.get_json(silent=True) or {}
    server_id = _validate_server_id(data.get("server"))
    if server_id is None:
        return jsonify({"error": "server id must be 2-32 characters: lowercase letters, digits, - or _"}), 400
    if server_id in SERVERS:
        return jsonify({"error": f"server '{server_id}' already exists"}), 409

    max_count = _validate_max(data.get("max", 100))
    if max_count is None:
        return jsonify({"error": "max must be a whole number between 1 and 100000"}), 400

    poll_seconds = _validate_poll(data.get("poll_seconds", 5))
    if poll_seconds is None:
        return jsonify({"error": "poll_seconds must be a whole number between 1 and 60"}), 400

    new_levels, level_error = _read_levels(data, max_count)
    if level_error:
        return jsonify({"error": level_error}), 400

    raw_realms = data.get("realms")
    if isinstance(raw_realms, str):
        raw_realms = raw_realms.split(",")
    realms = []
    for r in raw_realms or []:
        r = str(r).strip()
        if r and ":" not in r and len(r) <= 32 and r not in realms:
            realms.append(r)
    name = str(data.get("name") or server_id).strip()[:40]
    if not realms:
        fallback = name.replace(":", "")[:32].strip() or server_id
        realms = [fallback]
    with _lock:
        SERVERS[server_id] = {"name": name, "realms": realms, "max": max_count, "poll_seconds": poll_seconds,
                              "enabled": True, **_default_levels(max_count), **new_levels}
        _register_server_keys(server_id)
        _save_servers()
        view = _server_view(server_id, SERVERS[server_id])
    print(f"[Pinata] ADMIN: added server {server_id}: {view}")
    return jsonify({"ok": True, "server": server_id, **view})


@app.route("/admin/servers/remove", methods=["POST"])
def admin_servers_remove():
    if not _admin_authorized():
        return jsonify({"error": "unauthorized"}), 401
    data = request.get_json(silent=True) or {}
    server_id = str(data.get("server", "")).strip().lower()
    if server_id not in SERVERS:
        return jsonify({"error": f"unknown server '{server_id}'"}), 404
    if server_id == DEFAULT_SERVER_ID:
        return jsonify({"error": "the default server cannot be removed"}), 400
    with _lock:
        del SERVERS[server_id]
        _unregister_server_keys(server_id)
        _save_servers()
        _save_state_to_disk()
    print(f"[Pinata] ADMIN: removed server {server_id}")
    return jsonify({"ok": True, "removed": server_id})


@app.route("/servers", methods=["GET"])
def servers_list():
    return jsonify({
        "default": DEFAULT_SERVER_ID,
        "servers": {sid: {"name": cfg["name"], "realms": cfg["realms"], "max": cfg["max"]}
                    for sid, cfg in SERVERS.items()},
    })


@app.route("/maintenance", methods=["GET"])
def maintenance_status():
    return jsonify({"enabled": _maintenance})


def _get_client_ip():


    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.remote_addr


def _admin_authorized():
    if request.headers.get("X-Admin-Key") != ADMIN_KEY:
        return False
    client_ip = _get_client_ip()
    if ALLOWED_ADMIN_IPS and client_ip not in ALLOWED_ADMIN_IPS:
        print(f"[Pinata] ADMIN REJECTED: correct key but IP {client_ip} not in allowlist")
        return False
    return True


@app.route("/admin/maintenance", methods=["POST"])
def admin_maintenance():
    if not _admin_authorized():
        return jsonify({"error": "unauthorized"}), 401

    global _maintenance, _pre_maintenance_backup
    data = request.get_json(silent=True) or {}
    enabled = bool(data.get("enabled", True))
    reset_counts = bool(data.get("reset_counts", True))
    restore_counts = bool(data.get("restore_counts", True))

    with _lock:
        if enabled:
            if reset_counts:
                _pre_maintenance_backup = {realm: dict(_state[realm]) for realm in REALMS}
                for realm in REALMS:
                    _state[realm] = {"count": 0, "updated_at": time.time(), "reporter": "admin-maintenance"}
                print(f"[Pinata] ADMIN: backed up pre-maintenance state: {_pre_maintenance_backup}")
        else:
            if restore_counts and _pre_maintenance_backup is not None:
                for realm in REALMS:
                    if realm in _pre_maintenance_backup:
                        _state[realm] = _pre_maintenance_backup[realm]
                print(f"[Pinata] ADMIN: restored pre-maintenance state: {_pre_maintenance_backup}")
                _pre_maintenance_backup = None

        _maintenance = enabled
        _save_state_to_disk()

    print(f"[Pinata] ADMIN: maintenance set to {enabled} (reset_counts={reset_counts}, restore_counts={restore_counts})")
    return jsonify({"ok": True, "maintenance": _maintenance})


@app.route("/admin/test_count", methods=["POST"])
def admin_test_count():
    if not _admin_authorized():
        return jsonify({"error": "unauthorized"}), 401

    data = request.get_json(silent=True) or {}
    raw_realm = str(data.get("realm", ""))

    if data.get("clear"):
        with _lock:
            if raw_realm:
                server_id, realm_name, error = _resolve_target(data.get("server"), raw_realm)
                if error:
                    return jsonify({"error": error}), 400
                _test_overrides.pop(_key(server_id, realm_name), None)
            else:
                _test_overrides.clear()
        print(f"[Pinata] ADMIN: test override cleared ({raw_realm or 'all'})")
        return jsonify({"ok": True, "cleared": raw_realm or "all"})

    server_id, realm_name, error = _resolve_target(data.get("server"), raw_realm)
    if error:
        return jsonify({"error": error}), 400
    realm = _key(server_id, realm_name)
    max_count = SERVERS[server_id]["max"]
    count = data.get("count")
    if not isinstance(count, int) or isinstance(count, bool) or not (0 <= count <= max_count):
        return jsonify({"error": f"count must be an int 0-{max_count}"}), 400
    try:
        duration = float(data.get("duration_seconds", 10))
    except (TypeError, ValueError):
        return jsonify({"error": "duration_seconds must be a number"}), 400
    duration = max(1.0, min(duration, 120.0))

    now = time.time()
    with _lock:
        _test_overrides[realm] = {"count": count, "started": now, "expires": now + duration}
    print(f"[Pinata] ADMIN: TEST override {realm}={count} for {duration:g}s")
    return jsonify({"ok": True, "realm": realm, "count": count, "duration_seconds": duration})


@app.route("/admin/keys", methods=["GET"])
def admin_list_keys():
    if not _admin_authorized():
        return jsonify({"error": "unauthorized"}), 401
    return jsonify({"keys": _player_keys})


@app.route("/admin/keys/add", methods=["POST"])
def admin_add_key():
    if not _admin_authorized():
        return jsonify({"error": "unauthorized"}), 401

    data = request.get_json(silent=True) or {}
    player = str(data.get("player", "")).strip()
    if not player:
        return jsonify({"error": "missing player name"}), 400

    import secrets
    new_key = secrets.token_urlsafe(24)

    with _lock:
        _player_keys[new_key] = player
        _save_player_keys()

    print(f"[Pinata] ADMIN: issued new key for player={player!r}")
    return jsonify({"ok": True, "player": player, "key": new_key})


@app.route("/admin/keys/revoke", methods=["POST"])
def admin_revoke_key():
    if not _admin_authorized():
        return jsonify({"error": "unauthorized"}), 401

    data = request.get_json(silent=True) or {}
    key = data.get("key")
    player = data.get("player")

    with _lock:
        removed = []
        if key and key in _player_keys:
            removed.append((key, _player_keys.pop(key)))
        elif player:
            matching = [k for k, p in _player_keys.items() if p == player]
            for k in matching:
                removed.append((k, _player_keys.pop(k)))
        _save_player_keys()

    print(f"[Pinata] ADMIN: revoked keys: {removed}")
    return jsonify({"ok": True, "revoked": [p for _, p in removed]})


@app.route("/admin/keys/lookup", methods=["GET"])
def admin_lookup_key():
    if not _admin_authorized():
        return jsonify({"error": "unauthorized"}), 401

    key = request.args.get("key")
    player = request.args.get("player")

    if key:
        owner = _player_keys.get(key)
        if owner is None and key == REPORT_KEY:
            owner = "(shared key)"
        return jsonify({"key": key, "player": owner, "found": owner is not None})

    if player:
        matches = [{"key": k, "player": p} for k, p in _player_keys.items() if p.lower() == player.lower()]
        return jsonify({"player": player, "keys": matches, "found": len(matches) > 0})

    return jsonify({"error": "provide a 'key' or 'player' query parameter"}), 400


@app.route("/admin/leaderboard", methods=["GET"])
def admin_leaderboard():
    if not _admin_authorized():
        return jsonify({"error": "unauthorized"}), 401

    ranked = sorted(_report_counts.items(), key=lambda item: item[1], reverse=True)
    return jsonify({"leaderboard": [{"player": p, "reports": c} for p, c in ranked]})


@app.route("/admin/coverage", methods=["GET"])
def admin_coverage():
    if not _admin_authorized():
        return jsonify({"error": "unauthorized"}), 401

    try:
        hours = float(request.args.get("hours", 24))
    except (TypeError, ValueError):
        return jsonify({"error": "hours must be a number"}), 400

    if hours <= 0:
        return jsonify({"error": "hours must be positive"}), 400

    cutoff = time.time() - hours * 3600

    with _lock:
        relevant = [s for s in _coverage_log if s["t"] >= cutoff]

    def _pct(values):
        if not values:
            return None
        return round(100.0 * sum(1 for v in values if v) / len(values), 1)

    combined = {}
    uncombined = {}
    for realm in REALMS:
        combined[realm] = _pct([s[realm] for s in relevant if realm in s])
        uncombined[realm] = _pct([s.get(realm + "_own", s[realm]) for s in relevant if realm in s])

    return jsonify({
        "period_hours": hours,
        "samples": len(relevant),
        "sample_interval_seconds": COVERAGE_SAMPLE_INTERVAL_SECONDS,
        "coverage": combined,
        "coverage_combined": combined,
        "coverage_uncombined": uncombined,
    })


@app.route("/admin/unlock", methods=["POST"])
def admin_unlock():
    if not _admin_authorized():
        return jsonify({"error": "unauthorized"}), 401

    global _global_unlock_until
    data = request.get_json(silent=True) or {}
    scope = data.get("scope")
    player = data.get("player")
    key = data.get("key")
    duration_minutes = data.get("duration_minutes", 15)

    try:
        duration_minutes = float(duration_minutes)
    except (TypeError, ValueError):
        duration_minutes = 15

    expiry = time.time() + duration_minutes * 60

    if scope == "all" or (not player and not key and not scope):
        _global_unlock_until = expiry
        print(f"[Pinata] ADMIN: unlocked key management for EVERYONE for {duration_minutes} min")
        return jsonify({"ok": True, "scope": "all", "expires_in_minutes": duration_minutes})

    resolved_key = _resolve_key(player=player, key=key)
    if not resolved_key:
        return jsonify({"error": "no matching player/key found"}), 404

    _unlocked_keys[resolved_key] = expiry
    owner = _player_keys.get(resolved_key, "(shared key)")
    print(f"[Pinata] ADMIN: unlocked key management for {owner!r} for {duration_minutes} min")
    return jsonify({"ok": True, "player": owner, "expires_in_minutes": duration_minutes})


@app.route("/admin/lock", methods=["POST"])
def admin_lock():
    if not _admin_authorized():
        return jsonify({"error": "unauthorized"}), 401

    global _global_unlock_until
    data = request.get_json(silent=True) or {}
    scope = data.get("scope")
    player = data.get("player")
    key = data.get("key")

    if scope == "all" or (not player and not key and not scope):
        _global_unlock_until = 0
        _unlocked_keys.clear()
        print("[Pinata] ADMIN: locked key management for EVERYONE")
        return jsonify({"ok": True, "scope": "all"})

    resolved_key = _resolve_key(player=player, key=key)
    if not resolved_key:
        return jsonify({"error": "no matching player/key found"}), 404

    _unlocked_keys.pop(resolved_key, None)
    owner = _player_keys.get(resolved_key, "(shared key)")
    print(f"[Pinata] ADMIN: locked key management for {owner!r}")
    return jsonify({"ok": True, "player": owner})


@app.route("/keys/unlock_status", methods=["GET"])
def keys_unlock_status():


    provided_key = request.headers.get("X-Api-Key")
    now = time.time()

    if now < _global_unlock_until:
        return jsonify({"unlocked": True, "expires_in_seconds": int(_global_unlock_until - now)})

    expiry = _unlocked_keys.get(provided_key)
    if expiry and now < expiry:
        return jsonify({"unlocked": True, "expires_in_seconds": int(expiry - now)})

    return jsonify({"unlocked": False})


ADMIN_PANEL_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>Pinata Tracker Admin</title>
<style>
  :root {
    --bg: #0e0f13; --panel: #171920; --panel2: #1e212a; --line: #2a2d38;
    --text: #eceef4; --muted: #8b90a0; --accent: #6c7bff; --accent2: #5563e8;
    --good: #3ddc84; --warn: #ffc247; --bad: #ff5c6c;
  }
  * { box-sizing: border-box; }
  html { -webkit-text-size-adjust: 100%; }
  body {
    margin: 0; background: var(--bg); color: var(--text);
    font: 15px/1.45 -apple-system, BlinkMacSystemFont, "Segoe UI", system-ui, sans-serif;
  }
  .wrap { max-width: 920px; margin: 0 auto; padding: 18px 16px 90px; }
  header { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; margin-bottom: 16px; }
  h1 { font-size: 21px; margin: 0; letter-spacing: -0.2px; }
  h1 span { color: var(--accent); }
  .chips { display: flex; gap: 8px; flex-wrap: wrap; }
  .chip {
    display: inline-flex; align-items: center; gap: 7px; padding: 6px 11px;
    background: var(--panel); border: 1px solid var(--line); border-radius: 999px; font-size: 13px; color: var(--muted);
  }
  .dot { width: 8px; height: 8px; border-radius: 50%; background: var(--muted); }
  .dot.good { background: var(--good); box-shadow: 0 0 8px var(--good); }
  .dot.bad { background: var(--bad); box-shadow: 0 0 8px var(--bad); }
  .keybar { display: flex; gap: 8px; margin-bottom: 16px; }
  .keybar input { flex: 1; }
  nav { display: flex; gap: 4px; padding: 4px; background: var(--panel); border: 1px solid var(--line); border-radius: 12px; margin-bottom: 18px; overflow-x: auto; }
  nav button {
    flex: 1; min-width: 84px; padding: 10px 12px; background: transparent; color: var(--muted);
    border: 0; border-radius: 9px; font-weight: 600; font-size: 14px; cursor: pointer;
  }
  nav button.active { background: var(--accent); color: #fff; }
  section { display: none; }
  section.active { display: block; }
  .card { background: var(--panel); border: 1px solid var(--line); border-radius: 14px; padding: 16px; margin-bottom: 14px; }
  .card h2 { font-size: 15px; margin: 0 0 4px; }
  .card p.hint { margin: 0 0 12px; color: var(--muted); font-size: 13px; }
  .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 14px; }
  .grid .card { margin-bottom: 0; }
  label { display: block; font-size: 12px; color: var(--muted); margin: 10px 0 5px; text-transform: uppercase; letter-spacing: .5px; }
  input, select {
    width: 100%; padding: 11px 12px; background: var(--panel2); color: var(--text);
    border: 1px solid var(--line); border-radius: 9px; font-size: 15px; outline: none;
  }
  input:focus, select:focus { border-color: var(--accent); }
  .btn {
    padding: 11px 16px; background: var(--accent); color: #fff; border: 0; border-radius: 9px;
    font-size: 14px; font-weight: 600; cursor: pointer; white-space: nowrap;
  }
  .btn:active { background: var(--accent2); }
  .btn.ghost { background: var(--panel2); border: 1px solid var(--line); color: var(--text); }
  .btn.danger { background: transparent; border: 1px solid var(--bad); color: var(--bad); }
  .btn.small { padding: 6px 10px; font-size: 12px; }
  .btn:disabled { opacity: .5; cursor: default; }
  .row { display: flex; gap: 8px; margin-top: 12px; flex-wrap: wrap; }
  .row > * { flex: 1; }
  .row.tight > * { flex: 0 0 auto; }
  .split { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
  .meter { height: 10px; background: var(--panel2); border-radius: 99px; overflow: hidden; margin: 10px 0 6px; }
  .meter > i { display: block; height: 100%; background: var(--good); border-radius: 99px; transition: width .4s; }
  .meter > i.warn { background: var(--warn); }
  .meter > i.bad { background: var(--bad); }
  .big { font-size: 30px; font-weight: 700; letter-spacing: -1px; }
  .big small { font-size: 15px; color: var(--muted); font-weight: 500; letter-spacing: 0; }
  .muted { color: var(--muted); font-size: 13px; }
  .tag { font-size: 11px; padding: 2px 8px; border-radius: 99px; background: var(--panel2); color: var(--muted); margin-left: 6px; vertical-align: middle; }
  .tag.good { color: var(--good); } .tag.bad { color: var(--bad); }
  table { width: 100%; border-collapse: collapse; font-size: 14px; }
  th { text-align: left; color: var(--muted); font-weight: 600; font-size: 12px; text-transform: uppercase; letter-spacing: .5px; padding: 8px 6px; border-bottom: 1px solid var(--line); }
  td { padding: 9px 6px; border-bottom: 1px solid var(--line); vertical-align: middle; }
  tr:last-child td { border-bottom: 0; }
  td.num, th.num { text-align: right; }
  code { font: 12px ui-monospace, Menlo, Consolas, monospace; color: var(--muted); }
  .seg { display: flex; background: var(--panel2); border: 1px solid var(--line); border-radius: 9px; padding: 3px; gap: 3px; }
  .seg button { flex: 1; padding: 8px; background: transparent; color: var(--muted); border: 0; border-radius: 7px; font-weight: 600; cursor: pointer; }
  .seg button.active { background: var(--accent); color: #fff; }
  details { margin-top: 4px; }
  summary { cursor: pointer; color: var(--muted); font-size: 13px; padding: 6px 0; }
  pre {
    margin: 8px 0 0; padding: 12px; background: var(--panel2); border: 1px solid var(--line); border-radius: 9px;
    font: 12px ui-monospace, Menlo, Consolas, monospace; white-space: pre-wrap; word-break: break-word; max-height: 300px; overflow: auto;
  }
  #toast {
    position: fixed; left: 50%; bottom: 22px; transform: translate(-50%, 30px); opacity: 0; pointer-events: none;
    background: var(--panel2); border: 1px solid var(--line); border-left: 4px solid var(--good);
    padding: 11px 16px; border-radius: 10px; max-width: 92vw; font-size: 14px; transition: .25s; z-index: 10;
  }
  #toast.show { transform: translate(-50%, 0); opacity: 1; }
  #toast.err { border-left-color: var(--bad); }
  .empty { color: var(--muted); text-align: center; padding: 18px 0; font-size: 14px; }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <h1><span>●</span> Pinata Tracker Admin</h1>
    <div class="chips">
      <div class="chip"><i class="dot" id="maintDot"></i><span id="maintText">Loading</span></div>
      <div class="chip" id="verChip">v?</div>
    </div>
  </header>

  <div class="keybar">
    <input id="adminKey" type="password" placeholder="Admin key" autocomplete="off">
    <button class="btn ghost" onclick="reloadAll()">Connect</button>
  </div>

  <nav id="tabs">
    <button data-tab="overview" class="active">Overview</button>
    <button data-tab="servers">Servers</button>
    <button data-tab="keys">Keys</button>
    <button data-tab="tools">Tools</button>
  </nav>

  <section id="overview" class="active">
    <div id="liveGrid" class="grid"></div>
    <div class="card" style="margin-top:14px">
      <h2>Maintenance mode</h2>
      <p class="hint">Resets every count to 0 and shows players the maintenance banner. Disabling restores live counts.</p>
      <div class="row tight">
        <button class="btn danger" id="maintOn" onclick="maintenance(true)">Enable maintenance</button>
        <button class="btn ghost" id="maintOff" onclick="maintenance(false)">Disable maintenance</button>
      </div>
    </div>
  </section>

  <section id="servers">
    <div id="serverCards" class="grid"></div>
    <div class="card" style="margin-top:14px">
      <h2>Add a server</h2>
      <p class="hint">The server id must match the add-on's id (lowercase, e.g. <code>cryomc</code>).</p>
      <div class="split">
        <div><label>Server id</label><input id="newId" placeholder="cryomc"></div>
        <div><label>Display name</label><input id="newName" placeholder="CryoMC"></div>
      </div>
      <div class="split">
        <div><label>Max pinata count</label><input id="newMax" type="number" min="1" value="100"></div>
        <div><label>Mods check every (seconds)</label><input id="newPoll" type="number" min="1" max="60" value="5"></div>
      </div>
      <div class="row"><button class="btn" onclick="addServer()">Add server</button></div>
    </div>
  </section>

  <section id="keys">
    <div class="grid">
      <div class="card">
        <h2>Issue a key</h2>
        <p class="hint">Creates a personal report key for a player.</p>
        <input id="issuePlayer" placeholder="Player name">
        <div class="row"><button class="btn" onclick="issueKey()">Issue key</button></div>
      </div>
      <div class="card">
        <h2>Key management unlock</h2>
        <p class="hint">Lets a player manage their own key for a while. Leave the name blank for everyone.</p>
        <input id="unlockPlayer" placeholder="Player name (blank = everyone)">
        <label>Minutes</label>
        <input id="unlockMinutes" type="number" min="1" value="15">
        <div class="row tight">
          <button class="btn" onclick="unlock()">Unlock</button>
          <button class="btn ghost" onclick="lock()">Lock</button>
        </div>
      </div>
    </div>
    <div class="card" style="margin-top:14px">
      <h2>All keys <span class="tag" id="keyCount">0</span></h2>
      <input id="keyFilter" placeholder="Search players or keys" oninput="renderKeys()" style="margin:10px 0">
      <div id="keyTable"></div>
    </div>
  </section>

  <section id="tools">
    <div class="grid">
      <div class="card">
        <h2>Test ping</h2>
        <p class="hint">Shows a fake count for a short time so you can test alerts.</p>
        <label>Server</label>
        <select id="testRealm"></select>
        <div class="split">
          <div><label>Count</label><input id="testCount" type="number" min="0" value="90"></div>
          <div><label>Seconds</label><input id="testSeconds" type="number" min="1" max="120" value="10"></div>
        </div>
        <div class="row tight">
          <button class="btn" onclick="testCount()">Run test</button>
          <button class="btn ghost" onclick="api('/admin/test_count','POST',{clear:true},'Test cancelled')">Cancel</button>
        </div>
      </div>
      <div class="card">
        <h2>Clear party state</h2>
        <p class="hint">Use if a party shows as active when it is not.</p>
        <label>Server</label>
        <select id="clearRealm"></select>
        <div class="row"><button class="btn danger" onclick="clearParty()">Clear</button></div>
      </div>
    </div>

    <div class="card" style="margin-top:14px">
      <h2>Reporter coverage</h2>
      <p class="hint">Share of time each server had fresh data.</p>
      <div class="seg" id="covSeg">
        <button data-h="1">1 hour</button>
        <button data-h="24" class="active">24 hours</button>
        <button data-h="168">7 days</button>
      </div>
      <div id="covOut" style="margin-top:10px"></div>
    </div>

    <div class="card">
      <h2>Top reporters</h2>
      <div id="lbOut"></div>
    </div>

    <div class="card">
      <h2>Verified reporters</h2>
      <div class="muted" id="verOut">Loading...</div>
    </div>

    <div class="card">
      <h2>Advanced</h2>
      <div class="row tight">
        <button class="btn ghost small" onclick="api('/admin/party','GET',null,null,true)">Party state</button>
        <button class="btn ghost small" onclick="api('/admin/suitecore','GET',null,null,true)">SuiteCore status</button>
        <button class="btn ghost small" onclick="api('/admin/suitecore/only','POST',{enabled:true},'SuiteCore only: on')">SuiteCore only: on</button>
        <button class="btn ghost small" onclick="api('/admin/suitecore/only','POST',{enabled:false},'SuiteCore only: off')">SuiteCore only: off</button>
      </div>
      <details open id="rawBox" style="display:none"><summary>Response</summary><pre id="raw"></pre></details>
    </div>
  </section>
</div>
<div id="toast"></div>

<script>
const base = location.origin;
const $ = id => document.getElementById(id);
let servers = {};
let keys = {};
let covHours = 24;

function esc(s) {
  return String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

function getKey() {
  return $('adminKey').value || localStorage.getItem('pinataAdminKey') || '';
}

function toast(msg, isErr) {
  const t = $('toast');
  t.textContent = msg;
  t.className = 'show' + (isErr ? ' err' : '');
  clearTimeout(toast.t);
  toast.t = setTimeout(() => { t.className = ''; }, 3200);
}

async function api(path, method, body, okMsg, showRaw) {
  try {
    const opts = { method: method || 'GET', headers: { 'X-Admin-Key': getKey() } };
    if (opts.method === 'POST') {
      opts.headers['Content-Type'] = 'application/json';
      opts.body = JSON.stringify(body || {});
    }
    const resp = await fetch(base + path, opts);
    const data = await resp.json().catch(() => ({}));
    if (showRaw) {
      $('rawBox').style.display = 'block';
      $('raw').textContent = 'HTTP ' + resp.status + '\n' + JSON.stringify(data, null, 2);
    }
    if (!resp.ok) {
      toast(resp.status === 401 ? 'Wrong or missing admin key' : (data.error || 'Request failed (' + resp.status + ')'), true);
      return null;
    }
    if (okMsg) toast(okMsg);
    return data;
  } catch (e) {
    toast('Network error', true);
    return null;
  }
}

document.querySelectorAll('#tabs button').forEach(b => b.addEventListener('click', () => showTab(b.dataset.tab)));

function showTab(name) {
  document.querySelectorAll('#tabs button').forEach(b => b.classList.toggle('active', b.dataset.tab === name));
  document.querySelectorAll('section').forEach(s => s.classList.toggle('active', s.id === name));
  history.replaceState(null, '', '#' + name);
  if (name === 'keys') loadKeys();
  if (name === 'tools') { loadLeaderboard(); loadCoverage(); }
}

$('adminKey').addEventListener('input', e => localStorage.setItem('pinataAdminKey', e.target.value));

document.querySelectorAll('#covSeg button').forEach(b => b.addEventListener('click', () => {
  covHours = parseFloat(b.dataset.h);
  document.querySelectorAll('#covSeg button').forEach(x => x.classList.toggle('active', x === b));
  loadCoverage();
}));

async function refreshStatus() {
  try {
    const m = await (await fetch(base + '/maintenance')).json();
    const v = await (await fetch(base + '/version')).json();
    $('maintDot').className = 'dot ' + (m.enabled ? 'bad' : 'good');
    $('maintText').textContent = m.enabled ? 'Maintenance on' : 'Live';
    $('verChip').textContent = 'Latest mod v' + v.latest;
    $('maintOn').disabled = !!m.enabled;
    $('maintOff').disabled = !m.enabled;
  } catch (e) {
    $('maintText').textContent = 'Offline';
  }
}

function barClass(pct) { return pct >= 90 ? 'bad' : pct >= 80 ? 'warn' : ''; }

async function loadServers() {
  const data = await api('/admin/servers');
  if (!data) return;
  servers = data.servers || {};
  const ids = Object.keys(servers);

  $('serverCards').innerHTML = ids.map(id => {
    const s = servers[id];
    return '<div class="card"><h2>' + esc(s.name) + (s.default ? '<span class="tag">default</span>' : '') +
      '<span class="tag">' + esc(id) + '</span>' +
      (s.enabled ? '<span class="tag good">enabled</span>' : '<span class="tag bad">disabled</span>') + '</h2>' +
      '<label>Display name</label><input id="n_' + esc(id) + '" value="' + esc(s.name) + '">' +
      '<label>Max pinata count</label><input id="m_' + esc(id) + '" type="number" min="1" value="' + s.max + '">' +
      '<label>Mods check every (seconds)</label><input id="p_' + esc(id) + '" type="number" min="1" max="60" value="' + s.poll_seconds + '">' +
      '<label>Mod default ping threshold (count)</label><input id="dt_' + esc(id) + '" type="number" min="1" max="' + s.max + '" value="' + s.default_threshold + '">' +
      '<label>Discord vote party ping at (count)</label><input id="pu_' + esc(id) + '" type="number" min="1" max="' + s.max + '" value="' + s.ping_update_at + '">' +
      '<label>Discord "pinata starting" ping at (count)</label><input id="ps_' + esc(id) + '" type="number" min="1" max="' + s.max + '" value="' + s.ping_start_at + '">' +
      '<div class="row tight"><button class="btn" onclick="saveServer(\'' + esc(id) + '\')">Save</button>' +
      '<button class="btn' + (s.enabled ? ' danger' : '') + '" onclick="setServerEnabled(\'' + esc(id) + '\', ' + (s.enabled ? 'false' : 'true') + ')">' + (s.enabled ? 'Disable' : 'Enable') + '</button>' +
      (s.default ? '' : '<button class="btn danger" onclick="removeServer(\'' + esc(id) + '\')">Remove</button>') +
      '</div></div>';
  }).join('');

  const unique = ([...ids.map(id => '<option value="' + esc(id + ':' + servers[id].realms[0]) + '">' + esc(servers[id].name) + '</option>')]);
  const cur = $('testRealm').value;
  $('testRealm').innerHTML = unique.join('');
  if (cur) $('testRealm').value = cur;
  $('clearRealm').innerHTML = '<option value="">All servers</option>' + unique.join('');
  return ids;
}

async function loadLive() {
  const ids = Object.keys(servers);
  if (!ids.length) { $('liveGrid').innerHTML = '<div class="empty">Enter your admin key to load servers.</div>'; return; }
  const cards = await Promise.all(ids.map(async id => {
    let c = {};
    try { c = await (await fetch(base + '/counts?server=' + encodeURIComponent(id))).json(); } catch (e) {}
    const entries = Object.values(c).filter(x => x && typeof x === 'object');
    const e = entries[0];
    const max = servers[id].max;
    const hasCount = e && typeof e.count === 'number';
    const count = hasCount ? e.count : '–';
    const pct = hasCount ? Math.min(100, Math.round(100 * e.count / max)) : 0;
    const stale = !e || e.stale;
    return '<div class="card"><h2>' + esc(servers[id].name) +
      '<span class="tag ' + (stale ? 'bad' : 'good') + '">' + (stale ? 'no live data' : 'live') + '</span></h2>' +
      '<div class="big">' + count + ' <small>/ ' + max + '</small></div>' +
      '<div class="meter"><i class="' + barClass(pct) + '" style="width:' + pct + '%"></i></div>' +
      '<div class="muted">' + (e && e.reporter ? 'Last report by ' + esc(e.reporter) : 'No reports yet') + ' · mods check every ' + servers[id].poll_seconds + 's</div></div>';
  }));
  $('liveGrid').innerHTML = cards.join('');
}

async function saveServer(id) {
  const name = $('n_' + id).value.trim();
  const max = parseInt($('m_' + id).value, 10);
  const poll_seconds = parseInt($('p_' + id).value, 10);
  const default_threshold = parseInt($('dt_' + id).value, 10);
  const ping_update_at = parseInt($('pu_' + id).value, 10);
  const ping_start_at = parseInt($('ps_' + id).value, 10);
  if (isNaN(max) || isNaN(poll_seconds) || isNaN(default_threshold) || isNaN(ping_update_at) || isNaN(ping_start_at)) return toast('Fill in every number field', true);
  const d = await api('/admin/servers/update', 'POST', { server: id, name, max, poll_seconds, default_threshold, ping_update_at, ping_start_at }, 'Saved ' + name);
  if (d) { await loadServers(); loadLive(); }
}

async function setServerEnabled(id, enabled) {
  if (!enabled && !confirm('Disable ' + servers[id].name + '? It disappears from the mod HUD and the Discord image, and the bot stops pinging for it. You can enable it again at any time.')) return;
  const d = await api('/admin/servers/update', 'POST', { server: id, enabled }, (enabled ? 'Enabled ' : 'Disabled ') + servers[id].name);
  if (d) { await loadServers(); loadLive(); }
}

async function loadVerified() {
  const d = await api('/admin/verified', 'GET', null, null, false);
  const out = $('verOut');
  if (!d || !d.players) { out.textContent = 'Could not load verified players'; return; }
  const note = d.required ? 'Verification is ON: only linked players can send or see counts.' : 'Verification is OFF: anyone can send and see counts.';
  const toggle = '<div style="margin:8px 0"><button class="btn small" onclick="setVerifyRequired(' + (!d.required) + ')">' + (d.required ? 'Turn verification off' : 'Turn verification on') + '</button></div>';
  if (!d.players.length) { out.innerHTML = esc(note) + toggle + 'No verified players yet.'; return; }
  out.innerHTML = esc(note) + toggle + '<table style="width:100%;margin-top:8px"><tr><th align="left">Player</th><th align="left">Discord ID</th><th align="left">Linked</th><th></th></tr>' +
    d.players.map(p => '<tr><td>' + esc(p.name) + '</td><td>' + esc(p.discord_id || '') + '</td><td>' + new Date(p.verified_at * 1000).toLocaleString() +
      '</td><td><button class="btn danger small" onclick="revokeVerified(\'' + esc(p.uuid) + '\')">Revoke</button></td></tr>').join('') + '</table>';
}

async function setVerifyRequired(required) {
  const d = await api('/admin/verified/required', 'POST', { required }, required ? 'Verification on' : 'Verification off');
  if (d) loadVerified();
}

async function revokeVerified(uuid) {
  if (!confirm('Revoke this player? Their counts stop being accepted until they link again.')) return;
  const d = await api('/admin/verified/revoke', 'POST', { uuid }, 'Revoked');
  if (d) loadVerified();
}

async function addServer() {
  const server = $('newId').value.trim().toLowerCase();
  const name = $('newName').value.trim();
  const max = parseInt($('newMax').value, 10);
  const poll_seconds = parseInt($('newPoll').value, 10);
  if (!server || isNaN(max) || isNaN(poll_seconds)) return toast('Server id, max and check interval are required', true);
  const d = await api('/admin/servers/add', 'POST', { server, name, max, poll_seconds }, 'Added ' + (name || server));
  if (d) {
    $('newId').value = ''; $('newName').value = '';
    await loadServers(); loadLive();
  }
}

async function removeServer(id) {
  if (!confirm('Remove ' + servers[id].name + '? Its counts are deleted and mods will get errors for it.')) return;
  const d = await api('/admin/servers/remove', 'POST', { server: id }, 'Removed ' + id);
  if (d) { await loadServers(); loadLive(); }
}

async function maintenance(enabled) {
  if (enabled && !confirm('Enable maintenance mode? This resets all counts to 0.')) return;
  const d = await api('/admin/maintenance', 'POST', { enabled }, enabled ? 'Maintenance enabled' : 'Maintenance disabled');
  if (d) { refreshStatus(); loadLive(); }
}

async function loadKeys() {
  const d = await api('/admin/keys');
  if (!d) return;
  keys = d.keys || {};
  renderKeys();
}

function renderKeys() {
  const q = $('keyFilter').value.trim().toLowerCase();
  const rows = Object.entries(keys)
    .filter(([k, p]) => !q || p.toLowerCase().includes(q) || k.toLowerCase().includes(q))
    .sort((a, b) => a[1].localeCompare(b[1]));
  $('keyCount').textContent = Object.keys(keys).length;
  $('keyTable').innerHTML = rows.length
    ? '<table><tr><th>Player</th><th>Key</th><th></th></tr>' + rows.map(([k, p]) =>
        '<tr><td>' + esc(p) + '</td><td><code>' + esc(k.slice(0, 8)) + '…</code></td><td class="num">' +
        '<button class="btn danger small" data-k="' + esc(k) + '" data-p="' + esc(p) + '" onclick="revokeKey(this)">Revoke</button></td></tr>').join('') + '</table>'
    : '<div class="empty">No keys found.</div>';
}

async function issueKey() {
  const player = $('issuePlayer').value.trim();
  if (!player) return toast('Enter a player name', true);
  const d = await api('/admin/keys/add', 'POST', { player });
  if (!d) return;
  $('issuePlayer').value = '';
  try { await navigator.clipboard.writeText(d.key); toast('Key issued for ' + player + ' and copied'); }
  catch (e) { prompt('Key for ' + player, d.key); }
  loadKeys();
}

async function revokeKey(btn) {
  const key = btn.dataset.k, player = btn.dataset.p;
  if (!confirm('Revoke this key for ' + player + '?')) return;
  const d = await api('/admin/keys/revoke', 'POST', { key }, 'Revoked ' + player);
  if (d) loadKeys();
}

function unlock() {
  const player = $('unlockPlayer').value.trim();
  const duration_minutes = parseFloat($('unlockMinutes').value) || 15;
  api('/admin/unlock', 'POST', player ? { player, duration_minutes } : { scope: 'all', duration_minutes },
      'Unlocked ' + (player || 'everyone') + ' for ' + duration_minutes + ' min');
}

function lock() {
  const player = $('unlockPlayer').value.trim();
  api('/admin/lock', 'POST', player ? { player } : { scope: 'all' }, 'Locked ' + (player || 'everyone'));
}

function testCount() {
  const realm = $('testRealm').value;
  const count = parseInt($('testCount').value, 10);
  const duration_seconds = parseFloat($('testSeconds').value) || 10;
  if (!realm || isNaN(count) || count < 0) return toast('Enter a valid count', true);
  api('/admin/test_count', 'POST', { realm, count, duration_seconds }, 'Test ping running for ' + duration_seconds + 's');
}

async function clearParty() {
  const realm = $('clearRealm').value;
  const d = await api('/admin/party/clear', 'POST', realm ? { realm } : {}, 'Party state cleared');
}

async function loadCoverage() {
  const d = await api('/admin/coverage?hours=' + covHours);
  if (!d) return;
  const cov = d.coverage_combined || d.coverage || {};
  const own = d.coverage_uncombined || {};
  const rows = Object.keys(cov).map(k => {
    const sid = k.split(':')[0];
    const name = servers[sid] ? servers[sid].name : k;
    const fmt = v => v === null || v === undefined ? '–' : v + '%';
    return '<tr><td>' + esc(name) + '</td><td class="num">' + fmt(cov[k]) + '</td><td class="num">' + fmt(own[k]) + '</td></tr>';
  });
  $('covOut').innerHTML = rows.length
    ? '<table><tr><th>Server</th><th class="num">Combined</th><th class="num">Players only</th></tr>' + rows.join('') + '</table>' +
      '<div class="muted" style="margin-top:8px">' + d.samples + ' samples</div>'
    : '<div class="empty">No data yet.</div>';
}

async function loadLeaderboard() {
  const d = await api('/admin/leaderboard');
  if (!d) return;
  const lb = (d.leaderboard || []).slice(0, 15);
  $('lbOut').innerHTML = lb.length
    ? '<table><tr><th>#</th><th>Player</th><th class="num">Reports</th></tr>' + lb.map((r, i) =>
        '<tr><td>' + (i + 1) + '</td><td>' + esc(r.player) + '</td><td class="num">' + r.reports + '</td></tr>').join('') + '</table>'
    : '<div class="empty">No reports yet.</div>';
}

async function reloadAll() {
  await refreshStatus();
  if (!getKey()) { servers = {}; loadLive(); $('verOut').textContent = 'Enter the admin key to see verified players'; return; }
  await loadServers();
  loadLive();
  loadVerified();
}

window.addEventListener('load', async () => {
  const saved = localStorage.getItem('pinataAdminKey');
  if (saved) $('adminKey').value = saved;
  await reloadAll();
  const tab = location.hash.slice(1);
  if (['overview', 'servers', 'keys', 'tools'].includes(tab)) showTab(tab);
  setInterval(() => { if ($('overview').classList.contains('active')) { refreshStatus(); loadLive(); } }, 10000);
});
</script>
</body>
</html>
"""


@app.route("/admin/panel", methods=["GET"])
def admin_panel():
    return ADMIN_PANEL_HTML, 200, {"Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store"}


LINK_BOT_SECRET = os.environ.get("LINK_BOT_SECRET", "")
LINK_REQUIRE_MOJANG = os.environ.get("LINK_REQUIRE_MOJANG", "true").lower() != "false"
LINK_CODE_TTL = 600
LINK_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_link_codes = {}
_link_by_uuid = {}
_link_cooldown = {}
_link_lock = threading.Lock()


def _link_prune(now):
    for code in [c for c, v in _link_codes.items() if v["expires"] <= now]:
        entry = _link_codes.pop(code)
        if _link_by_uuid.get(entry["uuid"]) == code:
            del _link_by_uuid[entry["uuid"]]
    for key in [k for k, t in _link_cooldown.items() if t <= now]:
        del _link_cooldown[key]


def _mojang_has_joined(name, server_hash):
    try:
        resp = requests.get(
            "https://sessionserver.mojang.com/session/minecraft/hasJoined",
            params={"username": name, "serverId": server_hash},
            timeout=6,
        )
    except requests.RequestException as e:
        print(f"[Pinata] Mojang session check failed: {e}")
        return None
    if resp.status_code != 200:
        return None
    try:
        data = resp.json()
        raw = str(data["id"])
        uuid = f"{raw[0:8]}-{raw[8:12]}-{raw[12:16]}-{raw[16:20]}-{raw[20:]}"
        return uuid, str(data["name"])
    except (ValueError, KeyError, IndexError):
        return None


@app.route("/link/code", methods=["POST"])
def link_code():
    data = request.get_json(silent=True) or {}
    name = str(data.get("name", "")).strip()
    server_hash = str(data.get("server_hash", "")).strip()
    api_key = data.get("api_key")
    if not isinstance(api_key, str) or not (16 <= len(api_key) <= 128):
        api_key = None
    if not name or len(name) > 16:
        return jsonify({"error": "missing or invalid name"}), 400

    if LINK_REQUIRE_MOJANG:
        if not server_hash or len(server_hash) > 64:
            return jsonify({"error": "missing session proof"}), 400
        verified = _mojang_has_joined(name, server_hash)
        if verified is None:
            return jsonify({"error": "could not verify your Minecraft session"}), 401
        uuid, name = verified
    else:
        uuid = str(data.get("uuid", name)).strip().lower()[:40] or name.lower()

    now = time.time()
    ip = _get_client_ip()
    with _link_lock:
        _link_prune(now)
        if _link_cooldown.get(uuid) or _link_cooldown.get("ip:" + str(ip)):
            return jsonify({"error": "please wait a few seconds before requesting another code"}), 429
        _link_cooldown[uuid] = now + 10
        _link_cooldown["ip:" + str(ip)] = now + 3
        old = _link_by_uuid.pop(uuid, None)
        if old:
            _link_codes.pop(old, None)
        code = "".join(secrets.choice(LINK_ALPHABET) for _ in range(6))
        while code in _link_codes:
            code = "".join(secrets.choice(LINK_ALPHABET) for _ in range(6))
        _link_codes[code] = {"uuid": uuid, "name": name, "api_key": api_key, "expires": now + LINK_CODE_TTL}
        _link_by_uuid[uuid] = code
    print(f"[Pinata] Issued link code for {name} ({uuid})")
    return jsonify({"ok": True, "code": code, "name": name, "expires_in": LINK_CODE_TTL})


@app.route("/link/verify", methods=["POST"])
def link_verify():
    supplied = request.headers.get("X-Link-Secret", "")
    if not LINK_BOT_SECRET or not hmac.compare_digest(supplied, LINK_BOT_SECRET):
        return jsonify({"error": "unauthorized"}), 401
    data = request.get_json(silent=True) or {}
    code = str(data.get("code", "")).strip().upper()
    now = time.time()
    with _link_lock:
        _link_prune(now)
        entry = _link_codes.pop(code, None)
        if entry:
            _link_by_uuid.pop(entry["uuid"], None)
    if not entry:
        return jsonify({"ok": False, "error": "invalid or expired code"}), 404
    if entry.get("api_key"):
        _bind_key(entry["api_key"], entry["uuid"], entry["name"], data.get("discord_id"))
    print(f"[Pinata] Link code used for {entry['name']} ({entry['uuid']}) by discord {data.get('discord_id')} "
          f"key_bound={bool(entry.get('api_key'))}")
    return jsonify({"ok": True, "uuid": entry["uuid"], "name": entry["name"], "key_bound": bool(entry.get("api_key"))})


def _revoke(uuid=None, discord_id=None):
    removed = 0
    with _verified_lock:
        for key_hash, info in list(_verified_keys.items()):
            if (uuid and info.get("uuid") == uuid) or (discord_id and info.get("discord_id") == str(discord_id)):
                del _verified_keys[key_hash]
                removed += 1
        if removed:
            _save_verified_keys()
    return removed


@app.route("/link/revoke", methods=["POST"])
def link_revoke():
    supplied = request.headers.get("X-Link-Secret", "")
    if not LINK_BOT_SECRET or not hmac.compare_digest(supplied, LINK_BOT_SECRET):
        return jsonify({"error": "unauthorized"}), 401
    data = request.get_json(silent=True) or {}
    uuid = str(data.get("uuid", "")).strip() or None
    discord_id = str(data.get("discord_id", "")).strip() or None
    if not uuid and not discord_id:
        return jsonify({"error": "uuid or discord_id required"}), 400
    removed = _revoke(uuid, discord_id)
    print(f"[Pinata] Revoked {removed} key(s) uuid={uuid} discord={discord_id}")
    return jsonify({"ok": True, "removed": removed})


@app.route("/admin/verified", methods=["GET"])
def admin_verified():
    if not _admin_authorized():
        return jsonify({"error": "unauthorized"}), 401
    players = {}
    with _verified_lock:
        for info in _verified_keys.values():
            entry = players.setdefault(info.get("uuid"), {
                "uuid": info.get("uuid"), "name": info.get("name"), "discord_id": info.get("discord_id"),
                "verified_at": info.get("verified_at", 0), "keys": 0,
            })
            entry["keys"] += 1
            entry["verified_at"] = max(entry["verified_at"], info.get("verified_at", 0))
    ordered = sorted(players.values(), key=lambda p: str(p.get("name") or "").lower())
    return jsonify({"required": REQUIRE_VERIFIED, "players": ordered})


@app.route("/admin/verified/required", methods=["POST"])
def admin_verified_required():
    if not _admin_authorized():
        return jsonify({"error": "unauthorized"}), 401
    data = request.get_json(silent=True) or {}
    value = data.get("required")
    if not isinstance(value, bool):
        return jsonify({"error": "required must be true or false"}), 400
    _set_require_verified(value)
    print(f"[Pinata] ADMIN set verification required = {value}")
    return jsonify({"ok": True, "required": REQUIRE_VERIFIED})


@app.route("/admin/verified/revoke", methods=["POST"])
def admin_verified_revoke():
    if not _admin_authorized():
        return jsonify({"error": "unauthorized"}), 401
    data = request.get_json(silent=True) or {}
    uuid = str(data.get("uuid", "")).strip()
    if not uuid:
        return jsonify({"error": "uuid required"}), 400
    removed = _revoke(uuid=uuid)
    print(f"[Pinata] ADMIN revoked {removed} key(s) for uuid={uuid}")
    return jsonify({"ok": True, "removed": removed})


@app.route("/version", methods=["GET"])
def latest_version():


    return jsonify({
        "latest": os.environ.get("LATEST_MOD_VERSION", "2.0.0"),
        "message": os.environ.get("LATEST_MOD_VERSION_MESSAGE", ""),
    })


@app.route("/health", methods=["GET"])
def health():
    return jsonify({"ok": True})


import pinata_discord
from pinata_image import render_pinata_image
from flask import Response


def _realm_snapshot(server_id=None):
    server_id = server_id or DEFAULT_SERVER_ID
    if not _is_enabled(server_id):
        return [], True
    max_count = SERVERS[server_id]["max"]
    now = time.time()
    with _lock:
        effective = _effective_state(now)
        out = []
        for realm in SERVERS[server_id]["realms"]:
            key = _key(server_id, realm)
            entry = effective[key]
            updated_at = entry["updated_at"]
            stale = (updated_at is None) or (now - updated_at > STALE_AFTER_SECONDS)
            party = _party_state[key]
            party_active = (bool(party["active"])
                            and (now - party["updated_at"]) <= PARTY_STALE_AFTER_SECONDS
                            and (now - party.get("changed_at", now)) <= PARTY_FROZEN_AFTER_SECONDS)
            out.append((realm, entry["count"], stale, party_active, max_count))
    return out, _maintenance


@app.route("/tracker.png", methods=["GET"])
def tracker_png():
    server_id = _requested_server()
    if server_id is None:
        return jsonify({"error": "unknown server"}), 404
    realms, maintenance = _realm_snapshot(server_id)
    return Response(render_pinata_image(realms, scale=4, maintenance=maintenance), mimetype="image/png",
                    headers={"Cache-Control": "no-store"})


def _all_snapshot():
    rows = []
    for sid in list(SERVERS):
        if not _is_enabled(sid):
            continue
        server_rows, _ = _realm_snapshot(sid)
        rows.extend(server_rows)
    return rows, (_maintenance or not rows)


_discord_targets = {sid: (lambda sid=sid: _realm_snapshot(sid)) for sid in SERVERS}
_discord_targets[pinata_discord.ALL_SERVERS_KEY] = _all_snapshot
pinata_discord.start(_discord_targets)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    app.run(host="0.0.0.0", port=port)
