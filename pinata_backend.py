import os
import json
import time
import threading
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
    "mysticmc": {"name": "MysticMC", "realms": ["MysticMC"], "max": 175},
}


SERVERS_FILE_PATH = _data_path("SERVERS_FILE_PATH", "pinata_servers.json")


def _parse_servers(parsed):
    servers = {}
    for server_id, cfg in parsed.items():
        realms = [str(r) for r in cfg.get("realms", [])]
        max_count = int(cfg.get("max", 100))
        if not realms or max_count <= 0:
            raise ValueError(f"server {server_id!r} needs realms and a positive max")
        servers[str(server_id).lower()] = {
            "name": str(cfg.get("name", server_id)),
            "realms": realms,
            "max": max_count,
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
        parsed = json.loads(raw)
        servers = {}
        for server_id, cfg in parsed.items():
            realms = [str(r) for r in cfg.get("realms", [])]
            max_count = int(cfg.get("max", 100))
            if not realms or max_count <= 0:
                raise ValueError(f"server {server_id!r} needs realms and a positive max")
            servers[str(server_id).lower()] = {
                "name": str(cfg.get("name", server_id)),
                "realms": realms,
                "max": max_count,
            }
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

    server_id, realm, target_error = _resolve_target(server_id, realm)
    if target_error:
        return jsonify({"error": target_error}), 400
    realm_key = _key(server_id, realm)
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
    out = {}
    for key, entry in _party_state.items():
        if _server_of(key) != server_id:
            continue
        realm = _realm_of(key)
        stale = (now - entry["updated_at"]) > PARTY_STALE_AFTER_SECONDS
        if entry["active"] and (now - entry.get("changed_at", now)) > PARTY_FROZEN_AFTER_SECONDS:
            stale = True
        out[realm] = {
            "active": entry["active"] and not stale,
            "llama_hits": entry["llama_hits"] if not stale else [],
            "countdown": entry["countdown"] if not stale else None,
        }
    return jsonify(out)


_test_overrides = {}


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


@app.route("/counts", methods=["GET"])
def counts():
    now = time.time()
    server_id = _requested_server()
    if server_id is None:
        return jsonify({"error": "unknown server"}), 404
    with _lock:
        out = {}
        for key, entry in _effective_state(now).items():
            if _server_of(key) != server_id:
                continue
            realm = _realm_of(key)
            updated_at = entry["updated_at"]
            out[realm] = {
                "count": entry["count"],
                "updated_at": updated_at,
                "stale": (updated_at is None) or (now - updated_at > STALE_AFTER_SECONDS),
                "reporter": entry["reporter"],
                "max": SERVERS[server_id]["max"],
            }
    return jsonify(out)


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


def _server_view(server_id, cfg):
    return {
        "name": cfg["name"],
        "realms": list(cfg["realms"]),
        "max": cfg["max"],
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

    clamped = []
    with _lock:
        cfg = SERVERS[server_id]
        if new_name is not None:
            cfg["name"] = new_name
        if new_max is not None:
            cfg["max"] = new_max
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
    print(f"[Pinata] ADMIN: updated server {server_id}: name={view['name']!r} max={view['max']} clamped={clamped}")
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

    raw_realms = data.get("realms")
    if isinstance(raw_realms, str):
        raw_realms = raw_realms.split(",")
    realms = []
    for r in raw_realms or []:
        r = str(r).strip()
        if r and ":" not in r and len(r) <= 32 and r not in realms:
            realms.append(r)
    if not realms:
        return jsonify({"error": "provide at least one realm name (no colons)"}), 400

    name = str(data.get("name") or server_id).strip()[:40]
    with _lock:
        SERVERS[server_id] = {"name": name, "realms": realms, "max": max_count}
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


ADMIN_PANEL_HTML = """<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Pinata Tracker Admin</title>
<style>
  * { box-sizing: border-box; }
  body {
    font-family: -apple-system, system-ui, sans-serif;
    background: #101014; color: #e8e8ea;
    margin: 0; padding: 16px 16px 60px;
    max-width: 480px; margin-left: auto; margin-right: auto;
  }
  h1 { font-size: 20px; margin: 0 0 4px; }
  h2 { font-size: 15px; color: #b0b3f8; margin: 28px 0 10px; border-bottom: 1px solid #2b2d31; padding-bottom: 6px; }
  .sub { color: #888; font-size: 13px; margin-bottom: 20px; }
  input {
    width: 100%; padding: 12px; margin-bottom: 8px;
    background: #1c1c22; border: 1px solid #33333b; border-radius: 8px;
    color: #e8e8ea; font-size: 15px;
  }
  button {
    width: 100%; padding: 13px; margin-bottom: 8px;
    background: #5865F2; border: none; border-radius: 8px;
    color: white; font-size: 15px; font-weight: 600;
  }
  button:active { background: #4752c4; }
  button.danger { background: #ED4245; }
  button.danger:active { background: #c53537; }
  button.secondary { background: #2b2d31; }
  button.secondary:active { background: #35373c; }
  .row { display: flex; gap: 8px; }
  .row button { margin-bottom: 8px; }
  pre {
    background: #1c1c22; border: 1px solid #33333b; border-radius: 8px;
    padding: 12px; font-size: 12px; white-space: pre-wrap; word-break: break-word;
    max-height: 260px; overflow-y: auto;
  }
  .status { padding: 10px; border-radius: 8px; background: #1c1c22; font-size: 13px; margin-bottom: 8px; }
  .status.on { border-left: 4px solid #ED4245; }
  .status.off { border-left: 4px solid #57F287; }
</style>
</head>
<body>

<h1>Pinata Tracker Admin</h1>
<div class="sub">Enter your admin key once — it's saved on this device only.</div>

<input id="adminKey" type="password" placeholder="Admin key" autocomplete="off">

<div id="statusBox" class="status">Loading status...</div>

<h2>Maintenance</h2>
<button onclick="maintenance(true)">Enable Maintenance</button>
<button class="secondary" onclick="maintenance(false)">Disable (restore counts)</button>

<h2>Key Management Unlock</h2>
<input id="unlockTarget" placeholder="Player name (blank = everyone)">
<input id="unlockDuration" type="number" placeholder="Minutes (default 15)" value="15">
<div class="row">
  <button onclick="unlock()">Unlock</button>
  <button class="danger" onclick="lock()">Lock</button>
</div>

<h2>Keys</h2>
<button class="secondary" onclick="listKeys()">List All Keys</button>
<input id="lookupTarget" placeholder="Player name or key to look up">
<button class="secondary" onclick="lookupKey()">Look Up</button>
<input id="revokeTarget" placeholder="Player name to revoke">
<button class="danger" onclick="revokeKey()">Revoke</button>

<h2>Servers</h2>
<select id="serverSelect" onchange="fillServerFields()" style="width:100%;padding:12px;margin-bottom:8px;background:#1c1c22;border:1px solid #33333b;border-radius:8px;color:#e8e8ea;font-size:15px;"></select>
<input id="serverName" placeholder="Display name">
<input id="serverMax" type="number" min="1" placeholder="Max pinata count">
<div id="serverRealms" class="sub"></div>
<div class="row">
  <button onclick="saveServer()">Save Changes</button>
  <button class="danger" onclick="removeServer()">Remove Server</button>
</div>
<div class="sub" style="margin-top:14px;">Add a server</div>
<input id="newServerId" placeholder="Server id (e.g. cryomc)">
<input id="newServerName" placeholder="Display name (e.g. CryoMC)">
<input id="newServerRealms" placeholder="Realms, comma separated (e.g. CryoMC)">
<input id="newServerMax" type="number" min="1" placeholder="Max pinata count" value="100">
<button class="secondary" onclick="addServer()">Add Server</button>

<h2>Test Ping (fake count, temporary)</h2>
<select id="testRealm" style="width:100%;padding:12px;margin-bottom:8px;background:#1c1c22;border:1px solid #33333b;border-radius:8px;color:#e8e8ea;font-size:15px;">
  __TEST_OPTIONS__
</select>
<div class="row">
  <input id="testCount" type="number" min="0" placeholder="Count" value="90">
  <input id="testSeconds" type="number" min="1" max="120" placeholder="Seconds" value="10">
</div>
<button onclick="testCount()">Run Test</button>
<button class="secondary" onclick="clearTest()">Cancel Test</button>

<h2>Leaderboard</h2>
<button class="secondary" onclick="leaderboard()">Load Leaderboard</button>

<h2>Coverage (% not stale)</h2>
<div class="row">
  <button class="secondary" onclick="coverage(1)">Last Hour</button>
  <button class="secondary" onclick="coverage(24)">Last Day</button>
  <button class="secondary" onclick="coverage(168)">Last Week</button>
</div>
<input id="coverageHours" type="number" placeholder="Custom hours">
<button class="secondary" onclick="coverageCustom()">Load Custom</button>

<h2>Pinata Debug</h2>
<div class="row">
  <button class="secondary" onclick="call('/admin/party', 'GET')">Show Party State</button>
  <button class="secondary" onclick="call('/admin/suitecore', 'GET')">SuiteCore Status</button>
</div>
<div class="row">
  <button class="secondary" onclick="call('/admin/suitecore/only', 'POST', { enabled: true })">SuiteCore Only: ON</button>
  <button class="secondary" onclick="call('/admin/suitecore/only', 'POST', { enabled: false })">SuiteCore Only: OFF</button>
</div>
<div class="row">
  <button class="secondary" onclick="clearParty(null)">Clear All</button>
  __CLEAR_BUTTONS__
</div>

<h2>Result</h2>
<pre id="output">Results show up here.</pre>

<script>
const base = window.location.origin;

function getKey() {
  return document.getElementById('adminKey').value || localStorage.getItem('pinataAdminKey') || '';
}
document.getElementById('adminKey').addEventListener('input', e => {
  localStorage.setItem('pinataAdminKey', e.target.value);
});
window.addEventListener('load', () => {
  const saved = localStorage.getItem('pinataAdminKey');
  if (saved) document.getElementById('adminKey').value = saved;
  refreshStatus();
  loadServers();
});

async function call(path, method, body) {
  const out = document.getElementById('output');
  out.textContent = 'Loading...';
  try {
    const opts = { method, headers: {} };
    if (method === 'POST') {
      opts.headers['Content-Type'] = 'application/json';
      opts.headers['X-Admin-Key'] = getKey();
      opts.body = JSON.stringify(body || {});
    } else {
      opts.headers['X-Admin-Key'] = getKey();
    }
    const resp = await fetch(base + path, opts);
    const data = await resp.json();
    out.textContent = 'HTTP ' + resp.status + '\\n' + JSON.stringify(data, null, 2);
    return data;
  } catch (e) {
    out.textContent = 'Error: ' + e;
  }
}

async function refreshStatus() {
  try {
    const m = await (await fetch(base + '/maintenance')).json();
    const v = await (await fetch(base + '/version')).json();
    const box = document.getElementById('statusBox');
    box.className = 'status ' + (m.enabled ? 'on' : 'off');
    box.textContent = 'Maintenance: ' + (m.enabled ? 'ON' : 'off') + '  |  Latest version: ' + v.latest;
  } catch (e) {
    document.getElementById('statusBox').textContent = 'Could not load status';
  }
}

let serversCache = {};

async function loadServers() {
  try {
    const resp = await fetch(base + '/admin/servers', { headers: { 'X-Admin-Key': getKey() } });
    if (!resp.ok) return;
    const data = await resp.json();
    serversCache = data.servers || {};
    const sel = document.getElementById('serverSelect');
    const current = sel.value;
    sel.innerHTML = '';
    Object.keys(serversCache).forEach(id => {
      const opt = document.createElement('option');
      opt.value = id;
      opt.textContent = serversCache[id].name + ' (' + id + ')';
      sel.appendChild(opt);
    });
    if (current && serversCache[current]) sel.value = current;
    fillServerFields();
  } catch (e) {}
}

function fillServerFields() {
  const id = document.getElementById('serverSelect').value;
  const s = serversCache[id];
  if (!s) return;
  document.getElementById('serverName').value = s.name;
  document.getElementById('serverMax').value = s.max;
  document.getElementById('serverRealms').textContent = 'Realms: ' + s.realms.join(', ') + (s.default ? '  |  default server' : '');
}

function saveServer() {
  const server = document.getElementById('serverSelect').value;
  const name = document.getElementById('serverName').value.trim();
  const max = parseInt(document.getElementById('serverMax').value, 10);
  if (!server || isNaN(max)) return;
  call('/admin/servers/update', 'POST', { server, name, max }).then(loadServers);
}

function addServer() {
  const server = document.getElementById('newServerId').value.trim();
  const name = document.getElementById('newServerName').value.trim();
  const realms = document.getElementById('newServerRealms').value.trim();
  const max = parseInt(document.getElementById('newServerMax').value, 10);
  if (!server || !realms || isNaN(max)) return;
  call('/admin/servers/add', 'POST', { server, name, realms, max }).then(d => {
    if (d && d.ok) setTimeout(() => location.reload(), 800);
  });
}

function removeServer() {
  const server = document.getElementById('serverSelect').value;
  if (!server || !confirm('Remove server ' + server + '? Its counts are deleted and mods will get errors for it.')) return;
  call('/admin/servers/remove', 'POST', { server }).then(d => {
    if (d && d.ok) setTimeout(() => location.reload(), 800);
  });
}

function maintenance(enabled) {
  if (enabled && !confirm('Enable maintenance mode? This resets all counts to 0.')) return;
  call('/admin/maintenance', 'POST', { enabled }).then(refreshStatus);
}

function unlock() {
  const player = document.getElementById('unlockTarget').value.trim();
  const duration = parseFloat(document.getElementById('unlockDuration').value) || 15;
  const body = player ? { player, duration_minutes: duration } : { scope: 'all', duration_minutes: duration };
  call('/admin/unlock', 'POST', body);
}

function lock() {
  const player = document.getElementById('unlockTarget').value.trim();
  const body = player ? { player } : { scope: 'all' };
  call('/admin/lock', 'POST', body);
}

function listKeys() {
  call('/admin/keys', 'GET');
}

function lookupKey() {
  const target = document.getElementById('lookupTarget').value.trim();
  if (!target) return;
  const param = target.length > 20 ? 'key' : 'player';
  const out = document.getElementById('output');
  fetch(base + '/admin/keys/lookup?' + param + '=' + encodeURIComponent(target), {
    headers: { 'X-Admin-Key': getKey() }
  }).then(r => r.json()).then(d => out.textContent = JSON.stringify(d, null, 2));
}

function revokeKey() {
  const player = document.getElementById('revokeTarget').value.trim();
  if (!player || !confirm('Revoke key for ' + player + '?')) return;
  call('/admin/keys/revoke', 'POST', { player });
}

function testCount() {
  const realm = document.getElementById('testRealm').value;
  const count = parseInt(document.getElementById('testCount').value, 10);
  const duration_seconds = parseFloat(document.getElementById('testSeconds').value) || 10;
  if (isNaN(count) || count < 0) return;
  call('/admin/test_count', 'POST', { realm, count, duration_seconds });
}

function clearTest() {
  call('/admin/test_count', 'POST', { clear: true });
}

function leaderboard() {
  call('/admin/leaderboard', 'GET');
}

function coverage(hours) {
  call('/admin/coverage?hours=' + hours, 'GET');
}

function clearParty(realm) {
  call('/admin/party/clear', 'POST', realm ? { realm: realm } : {});
}

function coverageCustom() {
  const hours = parseFloat(document.getElementById('coverageHours').value);
  if (!hours || hours <= 0) return;
  coverage(hours);
}
</script>
</body>
</html>
"""


@app.route("/admin/panel", methods=["GET"])
def admin_panel():


    import html as _html
    options = "".join(
        f'<option value="{_html.escape(key)}">{_html.escape(SERVERS[_server_of(key)]["name"])} - {_html.escape(_realm_of(key))}</option>'
        for key in REALMS
    )
    buttons = "".join(
        f'<button class="secondary" onclick="clearParty(\'{_html.escape(key)}\')">Clear {_html.escape(_realm_of(key))}</button>'
        for key in REALMS
    )
    page = ADMIN_PANEL_HTML.replace("__TEST_OPTIONS__", options).replace("__CLEAR_BUTTONS__", buttons)
    return page, 200, {"Content-Type": "text/html"}


@app.route("/version", methods=["GET"])
def latest_version():


    return jsonify({
        "latest": os.environ.get("LATEST_MOD_VERSION", "2.2.0"),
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


pinata_discord.start({sid: (lambda sid=sid: _realm_snapshot(sid)) for sid in SERVERS}, DEFAULT_SERVER_ID)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    app.run(host="0.0.0.0", port=port)
