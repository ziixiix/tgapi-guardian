"""guardian_state.py — 本地状态存储：守护设置、授权与记录的 JSON 持久化

TG Guardian local state store (STEP 2 of the panel merge).

Replaces the Cloudflare D1 ``kv_store`` table (Worker v1.4.42) with one
JSON file on the panel volume, ``sessions/guardian_state.json``.

Design (mirrors the Worker, worker.js v1.4.42):

* The store is a flat string->string map, exactly like D1 ``kv_store``
  (``key TEXT PRIMARY KEY, value TEXT``). Callers JSON-encode records,
  exactly as the Worker's ``kvGet``/``kvPut`` call sites do. Key names
  and record shapes are identical to the Worker's — see KEY MAP below.
* Every mutation persists immediately with an atomic write (temp file
  in the same directory + fsync + ``os.replace`` + directory fsync),
  guarded by one re-entrant threading lock, so the panel's HTTP threads
  and the asyncio monitor thread can never interleave a
  read-modify-write. The previous good file is kept as ``<path>.bak``
  and is used as a load fallback if the live file is corrupt.
* ``cas(key, fn)`` mirrors the Worker's ``mutateJsonValue``/``stateCasUpdate``
  semantics: ``fn(old_str_or_None)`` returns ``(new_str_or_None, result)``
  (``new is None`` deletes the key; ``fn`` returning ``None`` aborts
  without writing). Under the lock the read-compute-write is atomic, so
  unlike D1/KV there is no lost-race retry loop — ``ok`` is always True
  unless the write itself fails (which raises).
* No Telethon, no network, no Bot API. Stdlib only; importable standalone.

KEY MAP (Worker v1.4.42 — every key the Worker reads or writes):

Global keys (no prefix):
  ``accounts``            JSON list [{phone, name}] — source of truth.
  ``onboard``             JSON list of onboard records
                          [{phone, name, state, mode?, created_at (ISO),
                            detail?, code?, password?, submit_seq?, via?}].
  ``removed_accounts``    JSON list [{phone, at (ms)}] (legacy plain-string
                          entries are normalised to {phone, at: 0} on read).
  ``pending_removal``     JSON {phone, at (ms)} — single-slot removal marker.
  ``onboard_result:<phone>`` JSON {state, detail, at (ms)} — terminal
                          tombstone for a finished/cancelled add flow.
  ``onboard_qr:<phone>`` JSON {image (base64 PNG), at (ms)}.
  ``miniapp_rl:<phone>`` JSON list of send timestamps (ms epoch) for the
                          Mini App send-rate gate.

Per-account keys, ``acct:<phone>:<suffix>``:
  ``settings``            JSON {auto_code_after, auto_revoke_after,
                          alerts_enabled, pause_until}.
  ``sustain``             JSON {trigger_at, set_at, minutes, mode
                          ("once"|"loop"|"count"), remaining, total}.
  ``pending_index``       JSON list of pending-device hashes.
  ``pending:<hash>``      JSON pending-device record.
  ``code_index``          JSON list of code-event ids.
  ``code:<id>``           JSON code-event record.
  ``code_frozen``         JSON flood-freeze record (see /code-freeze).
  ``alerts``              newline-separated alert-log lines, "[ISO] text".
  ``sessions``            JSON list of device-session snapshots (heartbeat).
  ``mtproto_heartbeat``   ISO timestamp string of the last monitor heartbeat.
  ``session_string``      raw StringSession (a live login key — see note).
  ``flood_probe``         JSON {requested_at (ISO)} — a pending /check_flood.
  ``flood_probe_result``  JSON {at, lifted, detail, expected_recovery_at?,
                          failed?} — last probe outcome.
  ``flood_triggers``      JSON list of ISO timestamps (last 24 h window).

NOT ported (deliberately):
  ``health_check`` — the Worker's ``GET /`` read/write probe ("ok"). The
  panel's own health line replaces it; nothing else reads this key.
  ``kv_test`` — the ``/test`` endpoint's scratch key. The local equivalent
  is a write/read-back of the state file itself (see ``selftest_write``).
  Legacy bare keys (``pending_index``, ``code_index``, ``code_frozen``,
  ``alerts``, ``sessions``, ``mtproto_heartbeat``, ``settings`` without the
  ``acct:`` prefix, plus bare ``pending:<hash>`` / ``code:<id>``) — only
  ever touched by the Worker's one-time ``migrateLegacyKeys`` on the very
  first /register-account, when ``accounts`` is empty. Live accounts are
  long past that; the migration tool copies them verbatim if present so
  nothing is lost, but no helper addresses them.

NOTE on ``session_string``: the store holds it verbatim so a D1 export
is lossless and GET /pending parity is exact. The pre-merge design doc
recommended retiring it out of the state file (sessions live in the
panel's session files); whether step-2 wiring keeps writing it here is
a wiring-agent decision — this module takes no position and never logs
or prints any stored value.

Session baselines (device lists, pending/code processing state) stay in
``sessions/guardian_devices.json`` as today — NOT in this store.
"""

import copy
import hashlib
import json
import math
import os
import re
import threading
import time
from contextlib import contextmanager

__all__ = [
    "LocalState",
    "DEFAULT_SETTINGS",
    "SUSTAIN_DEFAULT_MIN",
    "SUSTAIN_MAX_MIN",
    "ALERT_RETENTION_MS",
    "FLOOD_HISTORY_WINDOW_MS",
    "FLOOD_RECENT_MS",
    "MINIAPP_SEND_COOLDOWN_MS",
    "MINIAPP_SEND_HOURLY_CAP",
    "MINIAPP_SEND_WINDOW_MS",
    "MINIAPP_RESULT_TTL_MS",
    "MINIAPP_QR_FRESH_MS",
    "normalize_phone",
    "acct_key",
    "get_accounts",
    "save_accounts",
    "mutate_accounts",
    "get_settings",
    "save_settings",
    "apply_settings_update",
    "get_sustain",
    "set_sustain",
    "clear_sustain",
    "set_sustain_mode",
    "get_removed",
    "add_removed",
    "prune_removed",
    "clear_removed",
    "get_pending_removal",
    "set_pending_removal",
    "append_alert",
    "get_alerts",
    "clear_alerts",
    "get_flood_probe",
    "put_flood_probe",
    "get_flood_probe_result",
    "put_flood_probe_result",
    "get_flood_triggers",
    "append_flood_trigger",
    "estimate_hours_for_count",
    "get_onboard_list",
    "save_onboard_list",
    "mutate_onboard_list",
    "get_onboard",
    "put_onboard",
    "delete_onboard",
    "get_onboard_result",
    "put_onboard_result",
    "get_onboard_qr",
    "put_onboard_qr",
    "check_rate_limit",
    "get_pending_list",
    "save_pending_list",
    "mutate_pending_list",
    "get_code_events",
    "save_code_events",
    "mutate_code_events",
    "get_code_frozen",
    "put_code_frozen",
    "clear_code_frozen",
    "get_heartbeat",
    "put_heartbeat",
    "get_sessions",
    "put_sessions",
    "get_session_string",
    "delete_account_data",
    "migrate_account_data",
]

# --- Constants (Worker v1.4.42, verbatim values) -------------------------
DEFAULT_SETTINGS = {
    "auto_code_after": 300,
    "auto_revoke_after": 600,
    "alerts_enabled": True,
    "pause_until": 0,
    # 验证码默认处理方案：倒计时结束走 Flood保护（flood）
    # 还是让验证码失效（invalidate，官方 account.invalidateSignInCodes）；
    # 熔断：window 分钟内连续失效 threshold 次后立刻触发 Flood保护
    # （threshold=0 关闭熔断）；code_sync=已同步方案到其他账号的标记，
    # 取消勾选即单独设置。auto_code_after=0 是紧急状态（立刻执行）。
    "code_action": "flood",
    "code_breaker_window_min": 10,
    "code_breaker_threshold": 3,
    "code_sync": False,
}
SETTINGS_AUTO_MIN = 60
SETTINGS_AUTO_MAX = 3600
SUSTAIN_DEFAULT_MIN = 30
SUSTAIN_MAX_MIN = 1440  # 24 h
SUSTAIN_MODES = ("once", "loop", "count")
ALERT_RETENTION_MS = 30 * 24 * 3600 * 1000
FLOOD_HISTORY_WINDOW_MS = 24 * 3600 * 1000
FLOOD_RECENT_MS = 10 * 60 * 1000
MINIAPP_SEND_COOLDOWN_MS = 60 * 1000
MINIAPP_SEND_HOURLY_CAP = 10
MINIAPP_SEND_WINDOW_MS = 3600 * 1000
MINIAPP_RESULT_TTL_MS = 10 * 60 * 1000
MINIAPP_QR_FRESH_MS = 120 * 1000
REMOVED_RETENTION_MS = 3600 * 1000  # /pending only surfaces <1 h-old tombstones

# Per-account suffixes the Worker ever uses (delete/migrate fixed lists).
_FIXED_ACCT_SUFFIXES = (
    "pending_index", "code_index", "code_frozen", "alerts", "sessions",
    "mtproto_heartbeat", "settings", "flood_probe", "flood_probe_result",
    "flood_triggers", "sustain", "session_string",
)
# Worker's LEGACY_KEYS (bare, unprefixed) — documented, not addressed.
LEGACY_KEYS = (
    "pending_index", "code_index", "code_frozen", "alerts",
    "sessions", "mtproto_heartbeat", "settings",
)


def normalize_phone(s):
    """Mirror of the Worker's normalizePhone: accept '+', spaces, dashes,
    parentheses, dots and a leading '00' international prefix; return the
    digits-only form (5-15 digits) or None."""
    if s is None:
        return None
    d = re.sub(r"[\s().+-]", "", str(s).strip())
    if d.startswith("00"):
        d = d[2:]
    if not d.isdigit() or not 5 <= len(d) <= 15:
        return None
    return d


def acct_key(phone, key):
    """Mirror of the Worker's acctKey(): ``acct:<phone>:<key>``."""
    return f"acct:{phone}:{key}" if phone else key


def _js_number(v):
    """Approximate JS Number(v) for the shapes settings JSON can hold."""
    if isinstance(v, bool):
        return 1.0 if v else 0.0
    if isinstance(v, (int, float)):
        return float(v)
    if v is None:
        return 0.0
    if isinstance(v, str):
        t = v.strip()
        if not t:
            return 0.0
        try:
            return float(t)
        except ValueError:
            return math.nan
    return math.nan


def _js_round(v):
    """JS Math.round (half rounds toward +infinity)."""
    return int(math.floor(v + 0.5))


def _parse_json_list(raw):
    """Mirror of the Worker's parseJsonList: [] on missing/bad/non-list."""
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return []
    return parsed if isinstance(parsed, list) else []


def _parse_json_obj(raw):
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _iso_ms(iso):
    """JS Date.parse for an ISO string -> ms epoch, or None."""
    if not iso:
        return None
    try:
        text = str(iso).strip().replace("Z", "+00:00").replace("z", "+00:00")
        from datetime import datetime
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            from datetime import timezone
            dt = dt.replace(tzinfo=timezone.utc)
        return int(round(dt.timestamp() * 1000))
    except ValueError:
        return None


def _iso_from_ms(ms):
    """JS new Date(ms).toISOString()."""
    from datetime import datetime, timezone
    dt = datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S") + ".%03dZ" % (int(ms) % 1000)


# ----------------------------------------------------------------------
# LocalState
# ----------------------------------------------------------------------
class LocalState:
    """One JSON file holding the whole Worker kv_store key space.

    The file is a flat ``{key: value}`` object of strings. Every mutation
    persists synchronously and atomically; all public methods are safe to
    call from any thread.
    """

    def __init__(self, path="sessions/guardian_state.json"):
        self.path = str(path)
        self._lock = threading.RLock()
        self.recovered_from_bak = False
        self._data = {}
        self.load()

    # -- persistence ---------------------------------------------------
    def _read_file(self, path):
        """Parse a state file; return the dict, or None if unreadable."""
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        if not all(isinstance(k, str) and isinstance(v, str)
                   for k, v in data.items()):
            return None
        return data

    def load(self):
        """(Re)read the file from disk. Missing file = empty store. A
        corrupt live file falls back to ``<path>.bak``; if both are
        unreadable, raises ValueError rather than silently starting
        empty (losing guardian state silently is worse than failing)."""
        with self._lock:
            self.recovered_from_bak = False
            data = None
            if os.path.exists(self.path):
                data = self._read_file(self.path)
                if data is None:
                    data = self._read_file(self.path + ".bak")
                    if data is not None:
                        self.recovered_from_bak = True
                if data is None:
                    raise ValueError(
                        "guardian state file is corrupt and no usable "
                        "backup exists: %s" % self.path)
            self._data = dict(data) if data is not None else {}
            return dict(self._data)

    def reload(self):
        """Re-read the file from disk (e.g. after an external writer)."""
        return self.load()

    def _persist_locked(self):
        directory = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(directory, exist_ok=True)
        # Rotate the previous good file to .bak before replacing it.
        if os.path.exists(self.path) and self._read_file(self.path) is not None:
            try:
                with open(self.path, "rb") as src, \
                        open(self.path + ".bak", "wb") as dst:
                    dst.write(src.read())
                    dst.flush()
                    os.fsync(dst.fileno())
            except OSError:
                pass
        tmp = self.path + ".tmp.%d" % threading.get_ident()
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self._data, fh, ensure_ascii=False, indent=2,
                      sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.path)
        try:
            dir_fd = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass

    def close(self):
        """Nothing to flush — every mutation already persisted. Kept for
        symmetry with stores that need it."""
        return None

    def selftest_write(self):
        """Local equivalent of the Worker's /test kv_test probe: write a
        scratch key, read it back from disk, delete it. Returns True."""
        probe_key = "health_check_local"
        probe_value = str(int(time.time() * 1000))
        self.put(probe_key, probe_value)
        with open(self.path, "r", encoding="utf-8") as fh:
            on_disk = json.load(fh)
        ok = on_disk.get(probe_key) == probe_value
        self.delete(probe_key)
        return bool(ok)

    @contextmanager
    def locked(self):
        """Hold the store lock across several operations (e.g. the
        pending/code index+item write sequences). Re-entrant."""
        with self._lock:
            yield self

    # -- primitive key/value API (mirror of kvGet/kvPut/kvDelete) ------
    def get(self, key):
        """str value or None when absent. Never raises on a missing key."""
        with self._lock:
            return self._data.get(key)

    def put(self, key, value):
        """Store a string value (callers JSON-encode records, as in the
        Worker). Non-string values raise TypeError — pass JSON text."""
        if not isinstance(key, str):
            raise TypeError("key must be str")
        if not isinstance(value, str):
            raise TypeError("value must be str (JSON-encode records first)")
        with self._lock:
            self._data[key] = value
            self._persist_locked()
        return True

    def delete(self, key):
        with self._lock:
            existed = key in self._data
            if existed:
                del self._data[key]
                self._persist_locked()
            return existed

    def keys(self, prefix=""):
        """Sorted key names, optionally filtered by prefix."""
        with self._lock:
            if prefix:
                return sorted(k for k in self._data if k.startswith(prefix))
            return sorted(self._data)

    def cas(self, key, fn):
        """Atomic compare-and-swap read-modify-write (mirrors the Worker's
        ``mutateJsonValue`` / ``stateCasUpdate``).

        ``fn(old_str_or_None)`` returns ``(new_str_or_None, result)`` to
        write ``new`` (``None`` deletes the key), or ``None`` to abort
        without writing. Returns ``{"ok": True, "result": result,
        "changed": bool, "value": new_str_or_None}``. Under the lock the
        read-compute-write cannot lose a race, so no retry loop is needed
        (the Worker's 8-try loop exists only because D1/KV CAS can lose).
        If ``fn`` raises, nothing is written and the exception propagates.
        """
        with self._lock:
            old = self._data.get(key)
            out = fn(old)
            if out is None:
                return {"ok": True, "result": None, "changed": False,
                        "value": old}
            new, result = out
            if new is not None and not isinstance(new, str):
                raise TypeError("cas new value must be str or None")
            if new == old:
                return {"ok": True, "result": result, "changed": False,
                        "value": new}
            if new is None:
                self._data.pop(key, None)
            else:
                self._data[key] = new
            self._persist_locked()
            return {"ok": True, "result": result, "changed": True,
                    "value": new}

    def digest(self):
        """sha256 of the canonical file bytes — for cutover verification.
        Returns the hex digest of the in-memory state serialised exactly
        as it is written to disk."""
        with self._lock:
            blob = (json.dumps(self._data, ensure_ascii=False, indent=2,
                               sort_keys=True) + "\n").encode("utf-8")
        return hashlib.sha256(blob).hexdigest()


# ----------------------------------------------------------------------
# Domain helpers (module-level functions taking a LocalState).
# Names and behaviour mirror the Worker helpers in worker.js.
# ----------------------------------------------------------------------

def _acct(state, phone, suffix):
    return acct_key(phone, suffix)


def _get_json_list(state, key):
    return _parse_json_list(state.get(key))


def _put_json(state, key, value):
    return state.put(key, json.dumps(value, ensure_ascii=False))


# -- accounts -----------------------------------------------------------
def get_accounts(state):
    """Mirror of Worker getAccounts: filtered [{phone, name}] (drops
    entries without a normalisable phone)."""
    out = []
    for a in _get_json_list(state, "accounts"):
        if isinstance(a, dict) and normalize_phone(a.get("phone")):
            out.append(copy.deepcopy(a))
    return out


def save_accounts(state, lst):
    return _put_json(state, "accounts", list(lst))


def mutate_accounts(state, fn):
    """CAS variant of get_accounts+save_accounts (Worker mutateAccounts).
    ``fn(list)`` returns {"next": list, "result": ...} to write, or
    {"result": ...} / None to abort. Returns {"ok", "result"}."""
    def _apply(raw):
        parsed = _parse_json_list(raw)
        lst = [a for a in parsed
               if isinstance(a, dict) and normalize_phone(a.get("phone"))]
        out = fn(lst)
        if not out or out.get("next") is None:
            return None
        return (json.dumps(out["next"], ensure_ascii=False),
                out.get("result"))

    r = state.cas("accounts", _apply)
    return {"ok": r["ok"], "result": r["result"]}


# -- settings -----------------------------------------------------------
def get_settings(state, phone):
    """Mirror of Worker getSettings: out-of-range auto times fall back to
    the default (they are NOT clamped — an invalid stored value is
    ignored); alerts_enabled only when a real bool; pause_until kept
    when -1 or >= 0."""
    out = dict(DEFAULT_SETTINGS)
    raw = state.get(_acct(state, phone, "settings"))
    if not raw:
        return out
    try:
        s = json.loads(raw)
    except (ValueError, TypeError):
        return out
    if not isinstance(s, dict):
        return out
    for k in ("auto_code_after", "auto_revoke_after"):
        v = _js_number(s.get(k))
        # 两个倒计时都是 0-3600 任意秒数（0=立刻执行）。
        if math.isfinite(v) and 0 <= v <= SETTINGS_AUTO_MAX:
            out[k] = _js_round(v)
    if isinstance(s.get("alerts_enabled"), bool):
        out["alerts_enabled"] = s["alerts_enabled"]
    if s.get("code_action") in ("flood", "invalidate"):
        out["code_action"] = s["code_action"]
    for k, lo, hi in (("code_breaker_window_min", 1, 1440),
                      ("code_breaker_threshold", 0, 20)):
        v = _js_number(s.get(k))
        if math.isfinite(v) and lo <= v <= hi:
            out[k] = _js_round(v)
    if isinstance(s.get("code_sync"), bool):
        out["code_sync"] = s["code_sync"]
    pu = _js_number(s.get("pause_until"))
    if math.isfinite(pu) and (pu == -1 or pu >= 0):
        out["pause_until"] = _js_round(pu)
    return out


def save_settings(state, phone, settings):
    """Mirror of Worker saveSettings: stores the dict as given (no
    validation — callers validate via apply_settings_update)."""
    return _put_json(state, _acct(state, phone, "settings"), dict(settings))


def apply_settings_update(state, phone, updates):
    """Mirror of the Worker's /guard-settings + /set_guard validation:
    auto times must be integers 0-3600 (bool rejected — JS
    Number.isInteger(true) is false too), alerts_enabled must be a bool.
    Raises ValueError on a bad value (the Worker answers ok:false);
    on success saves and returns the new settings dict. Unknown keys
    are ignored, exactly like the Worker endpoint."""
    settings = get_settings(state, phone)
    for k in ("auto_code_after", "auto_revoke_after"):
        if updates.get(k) is None:
            continue
        v = updates[k]
        if isinstance(v, bool):
            raise ValueError("%s out of range" % k)
        if not isinstance(v, int):
            # The Worker takes Number(body[k]) then requires isInteger;
            # a float like 300.5 or a non-numeric string fails there.
            # Accept integral floats/strings the same way Number() would.
            try:
                num = _js_number(v)
            except Exception:
                num = math.nan
            if not math.isfinite(num) or int(num) != num:
                raise ValueError("%s must be an integer 0-3600" % k)
            v = int(num)
        if not 0 <= v <= SETTINGS_AUTO_MAX:
            raise ValueError("%s out of range" % k)
        settings[k] = int(v)
    if updates.get("alerts_enabled") is not None:
        if not isinstance(updates["alerts_enabled"], bool):
            raise ValueError("alerts_enabled must be boolean")
        settings["alerts_enabled"] = updates["alerts_enabled"]
    if updates.get("code_action") is not None:
        if updates["code_action"] not in ("flood", "invalidate"):
            raise ValueError("code_action must be flood or invalidate")
        settings["code_action"] = updates["code_action"]
    for k, lo, hi in (("code_breaker_window_min", 1, 1440),
                      ("code_breaker_threshold", 0, 20)):
        if updates.get(k) is None:
            continue
        v = updates[k]
        if isinstance(v, bool):
            raise ValueError("%s out of range" % k)
        try:
            num = _js_number(v)
        except Exception:
            num = math.nan
        if not math.isfinite(num) or int(num) != num or not lo <= num <= hi:
            raise ValueError("%s out of range" % k)
        settings[k] = int(num)
    if updates.get("code_sync") is not None:
        if not isinstance(updates["code_sync"], bool):
            raise ValueError("code_sync must be boolean")
        settings["code_sync"] = updates["code_sync"]
    save_settings(state, phone, settings)
    return settings


# -- sustain ------------------------------------------------------------
def get_sustain(state, phone):
    """Mirror of Worker getSustain: the record, or None when absent or
    without trigger_at."""
    s = _parse_json_obj(state.get(_acct(state, phone, "sustain")))
    return s if s and s.get("trigger_at") else None


def set_sustain(state, phone, minutes, mode="once", total=1):
    """Mirror of Worker setSustain + the /guard-sustain endpoint clamping:
    non-finite minutes -> default 30; round (JS Math.round); clamp to
    1..SUSTAIN_MAX_MIN (1440). mode outside once/loop/count -> "once";
    total only matters for "count" (positive int, else 1). Returns the
    stored record {trigger_at, set_at, minutes, mode, remaining, total}."""
    try:
        m = _js_number(minutes)
    except Exception:
        m = math.nan
    if not math.isfinite(m):
        m = SUSTAIN_DEFAULT_MIN
    m = _js_round(m)
    m = max(1, min(SUSTAIN_MAX_MIN, m))
    mode = mode if mode in SUSTAIN_MODES else "once"
    total = int(total) if (mode == "count" and isinstance(total, int)
                          and not isinstance(total, bool)
                          and total > 0) else 1
    now = int(time.time() * 1000)
    rec = {
        "trigger_at": _iso_from_ms(now + m * 60 * 1000),
        "set_at": _iso_from_ms(now),
        "minutes": m,
        "mode": mode,
        "remaining": None if mode == "loop" else total,
        "total": None if mode == "loop" else total,
    }
    _put_json(state, _acct(state, phone, "sustain"), rec)
    return rec


def clear_sustain(state, phone):
    return state.delete(_acct(state, phone, "sustain"))


def set_sustain_mode(state, phone, mode, total=1):
    """Mirror of Worker setSustainMode: None when no timer is set (the
    Worker returns null); otherwise rewrites mode/total/remaining in
    place and returns the record."""
    s = get_sustain(state, phone)
    if not s:
        return None
    mode = mode if mode in SUSTAIN_MODES else "once"
    s["mode"] = mode
    s["total"] = None if mode == "loop" else (
        int(total) if isinstance(total, int) and not isinstance(total, bool)
        and total > 0 else 1)
    s["remaining"] = None if mode == "loop" else s["total"]
    _put_json(state, _acct(state, phone, "sustain"), s)
    return s


# -- removed accounts ---------------------------------------------------
def get_removed(state):
    """Mirror of Worker getRemoved: [{phone, at}] with legacy plain-string
    entries normalised to {phone, at: 0}; entries without a normalisable
    phone are dropped."""
    out = []
    for r in _get_json_list(state, "removed_accounts"):
        if isinstance(r, str):
            r = {"phone": r, "at": 0}
        if isinstance(r, dict) and normalize_phone(r.get("phone")):
            out.append({"phone": r["phone"], "at": r.get("at") or 0})
    return out


def _save_removed(state, lst):
    return _put_json(state, "removed_accounts", lst)


def add_removed(state, phone):
    """CAS append of a {phone, at: now_ms} tombstone (Worker /guard-remove
    path); no-op when already listed. Returns the full list."""
    def _apply(raw):
        lst = _parse_json_list(raw)
        norm = []
        for r in lst:
            if isinstance(r, str):
                r = {"phone": r, "at": 0}
            if isinstance(r, dict) and normalize_phone(r.get("phone")):
                norm.append({"phone": r["phone"], "at": r.get("at") or 0})
        if any(r["phone"] == phone for r in norm):
            return None
        norm.append({"phone": phone, "at": int(time.time() * 1000)})
        return (json.dumps(norm, ensure_ascii=False), norm)

    r = state.cas("removed_accounts", _apply)
    return r["result"] if r["result"] is not None else get_removed(state)


def prune_removed(state, now_ms=None):
    """Mirror of the Worker's /pending filter: tombstones older than 1 h
    (at == 0 legacy entries are kept) are dropped. Returns the kept list
    of phones. Note the Worker filters at read time; this helper persists
    the prune — call it from a periodic sweep, not on the hot path."""
    now = int(time.time() * 1000) if now_ms is None else int(now_ms)
    kept = [r for r in get_removed(state)
            if not r.get("at") or now - r["at"] < REMOVED_RETENTION_MS]
    _save_removed(state, kept)
    return [r["phone"] for r in kept]


def get_pending_removal(state):
    """Single-slot removal marker {phone, at} or None."""
    return _parse_json_obj(state.get("pending_removal"))


def set_pending_removal(state, obj_or_none):
    if obj_or_none is None:
        return state.delete("pending_removal")
    return _put_json(state, "pending_removal", obj_or_none)


# -- alerts -------------------------------------------------------------
def _alert_line_time_ms(line):
    m = re.search(r"\[([^\]]+)\]", str(line))
    if not m:
        return None
    return _iso_ms(m.group(1))


def prune_alert_lines(text, now_ms=None):
    """Mirror of Worker pruneAlertLines: drop blank lines and lines whose
    [timestamp] is older than 30 days; lines without a parseable
    timestamp are kept."""
    now = int(time.time() * 1000) if now_ms is None else int(now_ms)
    cutoff = now - ALERT_RETENTION_MS
    kept = []
    for line in str(text or "").split("\n"):
        if not line.strip():
            continue
        t = _alert_line_time_ms(line)
        if t is None or t >= cutoff:
            kept.append(line)
    return "\n".join(kept)


def append_alert(state, phone, line):
    """Mirror of Worker appendAlert (CAS): append one line, pruning to
    the 30-day retention. A lost race re-appends on the fresh log."""
    key = _acct(state, phone, "alerts")

    def _apply(prev):
        return (prune_alert_lines((prev + "\n" if prev else "") + line),
                None)

    state.cas(key, _apply)


def get_alerts(state, phone, limit=30):
    """Alert-log lines, newest first, capped at ``limit`` — exactly what
    the Worker's GET /pending returns (last 30, reversed). /logs shows
    the last 15 of the same list."""
    raw = state.get(_acct(state, phone, "alerts")) or ""
    lines = [l for l in prune_alert_lines(raw).split("\n") if l.strip()]
    return list(reversed(lines[-limit:])) if limit else []


def clear_alerts(state, phone):
    """Mirror of Worker /clear_alerts: stores an empty log (the key stays,
    holding ""). Returns the number of lines cleared."""
    key = _acct(state, phone, "alerts")
    raw = state.get(key) or ""
    n = len([l for l in raw.split("\n") if l.strip()])
    state.put(key, "")
    return n


# -- flood probe / flood triggers ---------------------------------------
def get_flood_probe(state, phone):
    return _parse_json_obj(state.get(_acct(state, phone, "flood_probe")))


def put_flood_probe(state, phone, rec):
    """Store a probe record {requested_at}; None deletes the key (the
    Worker deletes flood_probe when /flood-probe reports)."""
    key = _acct(state, phone, "flood_probe")
    if rec is None:
        return state.delete(key)
    return _put_json(state, key, rec)


def get_flood_probe_result(state, phone):
    return _parse_json_obj(
        state.get(_acct(state, phone, "flood_probe_result")))


def put_flood_probe_result(state, phone, rec):
    """Store the last probe outcome {at, lifted, detail, ...}; None
    deletes the key."""
    key = _acct(state, phone, "flood_probe_result")
    if rec is None:
        return state.delete(key)
    return _put_json(state, key, rec)


def get_flood_triggers(state, phone):
    """List of ISO timestamps (Worker recordFloodTrigger history)."""
    lst = _get_json_list(state, _acct(state, phone, "flood_triggers"))
    return [t for t in lst if isinstance(t, str)]


def estimate_hours_for_count(n):
    """Mirror of Worker estimateHoursForCount: 1st-3rd -> 1 h, 4th -> 6 h,
    5th+ -> 24 h. A rough guide only — only a real code arrival proves
    a flood lifted."""
    if n <= 3:
        return 1
    if n == 4:
        return 6
    return 24


def append_flood_trigger(state, phone, rec):
    """Mirror of Worker recordFloodTrigger: prune the 24 h window, append
    one trigger, return the new count. ``rec`` is an ISO timestamp string,
    a ms epoch, or a dict with a frozen_at/at field (the /code-freeze
    record); stored as an ISO string, exactly like the Worker."""
    if isinstance(rec, dict):
        at_ms = _iso_ms(rec.get("frozen_at") or rec.get("at"))
        iso = rec.get("frozen_at") or rec.get("at")
        if at_ms is None:
            at_ms = int(time.time() * 1000)
            iso = _iso_from_ms(at_ms)
    elif isinstance(rec, (int, float)) and not isinstance(rec, bool):
        at_ms = int(rec)
        iso = _iso_from_ms(at_ms)
    else:
        at_ms = _iso_ms(rec)
        if at_ms is None:
            at_ms = int(time.time() * 1000)
        iso = _iso_from_ms(at_ms)
    key = _acct(state, phone, "flood_triggers")
    holder = {}

    def _apply(raw):
        hist = [t for t in _parse_json_list(raw) if isinstance(t, str)]
        cutoff = at_ms - FLOOD_HISTORY_WINDOW_MS
        hist = [t for t in hist
                if (_iso_ms(t) is not None and _iso_ms(t) > cutoff)]
        hist.append(iso)
        holder["count"] = len(hist)
        return (json.dumps(hist, ensure_ascii=False), len(hist))

    state.cas(key, _apply)
    return holder.get("count", len(get_flood_triggers(state, phone)))


# -- onboard ------------------------------------------------------------
def get_onboard_list(state):
    """The global ``onboard`` list (Worker getOnboard). NOTE: the Worker
    keys onboard records as ONE global list, not ``onboard:<phone>`` —
    per-phone records live inside that list."""
    return _get_json_list(state, "onboard")


def save_onboard_list(state, lst):
    return _put_json(state, "onboard", list(lst))


def mutate_onboard_list(state, fn):
    """CAS variant (Worker mutateOnboard). ``fn(list)`` answers like
    mutate_accounts' fn. Returns {"ok", "result"}."""
    def _apply(raw):
        out = fn(_parse_json_list(raw))
        if not out or out.get("next") is None:
            return None
        return (json.dumps(out["next"], ensure_ascii=False),
                out.get("result"))

    r = state.cas("onboard", _apply)
    return {"ok": r["ok"], "result": r["result"]}


def get_onboard(state, phone):
    """The onboard record for one phone, or None."""
    for rec in get_onboard_list(state):
        if isinstance(rec, dict) and rec.get("phone") == phone:
            return copy.deepcopy(rec)
    return None


def put_onboard(state, phone, rec):
    """Upsert one phone's record into the global ``onboard`` list (CAS).
    Returns the stored record."""
    rec = dict(rec)
    rec["phone"] = phone

    def _apply(raw):
        lst = _parse_json_list(raw)
        for i, item in enumerate(lst):
            if isinstance(item, dict) and item.get("phone") == phone:
                lst[i] = rec
                break
        else:
            lst.append(rec)
        return (json.dumps(lst, ensure_ascii=False), rec)

    state.cas("onboard", _apply)
    return rec


def delete_onboard(state, phone):
    """Remove one phone's record from the global ``onboard`` list (CAS).
    Returns True when a record was removed."""
    holder = {}

    def _apply(raw):
        lst = _parse_json_list(raw)
        kept = [o for o in lst
                if not (isinstance(o, dict) and o.get("phone") == phone)]
        holder["removed"] = len(kept) != len(lst)
        if not holder["removed"]:
            return None
        return (json.dumps(kept, ensure_ascii=False), True)

    state.cas("onboard", _apply)
    return bool(holder.get("removed"))


def get_onboard_result(state, phone):
    """Terminal tombstone {state, detail, at} or None. The Worker only
    trusts it while fresh (MINIAPP_RESULT_TTL_MS = 10 min) — the caller
    applies that check (see miniappFlowState)."""
    return _parse_json_obj(state.get("onboard_result:%s" % phone))


def put_onboard_result(state, phone, rec):
    if rec is None:
        return state.delete("onboard_result:%s" % phone)
    return _put_json(state, "onboard_result:%s" % phone, rec)


def get_onboard_qr(state, phone):
    """{image (base64 PNG), at (ms)} or None."""
    return _parse_json_obj(state.get("onboard_qr:%s" % phone))


def put_onboard_qr(state, phone, png_b64):
    """Store the QR PNG (base64 string) the monitor reports. The Worker
    endpoint caps the image at 140000 chars — that check lives in the
    HTTP layer, not here. None deletes the key."""
    key = "onboard_qr:%s" % phone
    if png_b64 is None:
        return state.delete(key)
    return _put_json(state, key,
                     {"image": png_b64, "at": int(time.time() * 1000)})


# -- Mini App send-rate gate --------------------------------------------
def check_rate_limit(state, phone, now_ms=None):
    """Port of the Worker's miniappSendGate, exactly: the send log is the
    JSON list of ms timestamps under ``miniapp_rl:<phone>``. Entries
    older than 1 h are dropped; then the HOURLY cap (5) is checked
    FIRST, then the 60 s cooldown. A passing call records the send
    (atomic via cas) and returns {"ok": True}. A failing call does NOT
    write (mirroring the Worker) and returns {"ok": False,
    "error": "rate_limited", "detail": ..., "retry_after_s": int}."""
    now = int(time.time() * 1000) if now_ms is None else int(now_ms)
    key = "miniapp_rl:%s" % phone
    holder = {}

    def _apply(raw):
        try:
            parsed = json.loads(raw) if raw else []
        except (ValueError, TypeError):
            parsed = []
        log = [t for t in parsed if isinstance(t, (int, float))
               and not isinstance(t, bool) and math.isfinite(t)]
        log = [t for t in log if now - t < MINIAPP_SEND_WINDOW_MS]
        if len(log) >= MINIAPP_SEND_HOURLY_CAP:
            retry = math.ceil((log[0] + MINIAPP_SEND_WINDOW_MS - now) / 1000)
            holder["res"] = {
                "ok": False, "error": "rate_limited",
                "detail": "这个号码一小时内发送次数已达上限",
                "retry_after_s": max(0, int(retry))}
            return None  # abort: do not write
        last = log[-1] if log else None
        if last is not None and now - last < MINIAPP_SEND_COOLDOWN_MS:
            retry = math.ceil(
                (MINIAPP_SEND_COOLDOWN_MS - (now - last)) / 1000)
            holder["res"] = {
                "ok": False, "error": "rate_limited",
                "detail": "发送太频繁，请 %d 秒后再试" % max(0, int(retry)),
                "retry_after_s": max(0, int(retry))}
            return None  # abort: do not write
        log.append(now)
        holder["res"] = {"ok": True}
        return (json.dumps(log), holder["res"])

    state.cas(key, _apply)
    return holder["res"]


# -- pending devices / code events --------------------------------------
def _read_index_items(state, phone, index_suffix, item_prefix, id_field):
    raw_index = state.get(_acct(state, phone, index_suffix))
    if not raw_index:
        return []
    try:
        ids = json.loads(raw_index)
    except (ValueError, TypeError):
        return []
    if not isinstance(ids, list):
        return []
    out = []
    for ident in ids:
        raw = state.get(_acct(state, phone, "%s%s" % (item_prefix, ident)))
        if not raw:
            continue
        try:
            out.append(json.loads(raw))
        except (ValueError, TypeError):
            continue
    return out


def get_pending_list(state, phone):
    """Mirror of Worker getPendingList (index + per-hash items)."""
    return _read_index_items(state, phone, "pending_index", "pending:", "hash")


def save_pending_list(state, phone, items):
    """Mirror of Worker savePendingList: index first, then each item.
    (The CAS variant below is the race-safe form — prefer it when a
    concurrent writer is possible.)"""
    items = list(items)
    hashes = [str(i["hash"]) for i in items]
    state.put(_acct(state, phone, "pending_index"),
              json.dumps(hashes, ensure_ascii=False))
    for item in items:
        state.put(_acct(state, phone, "pending:" + str(item["hash"])),
                  json.dumps(item, ensure_ascii=False))
    return True


def mutate_pending_list(state, phone, fn):
    """Mirror of Worker mutatePendingList: fn(items) answers like
    mutate_accounts' fn; item payloads are written first, then the index
    swaps. The whole operation holds the store lock, so unlike the
    Worker there is no window between the item writes and the index
    swap. Returns {"ok", "result"}."""
    index_key = _acct(state, phone, "pending_index")
    holder = {}
    with state.locked():
        items = get_pending_list(state, phone)
        out = fn(items)
        if not out or out.get("next") is None:
            return {"ok": True, "result": out.get("result") if out else None}
        for item in out["next"]:
            state.put(_acct(state, phone, "pending:" + str(item["hash"])),
                      json.dumps(item, ensure_ascii=False))
        state.put(index_key, json.dumps(
            [str(x["hash"]) for x in out["next"]], ensure_ascii=False))
        holder["result"] = out.get("result")
    return {"ok": True, "result": holder.get("result")}


def get_code_events(state, phone):
    """Mirror of Worker getCodeEvents (index + per-id items)."""
    return _read_index_items(state, phone, "code_index", "code:", "id")


def save_code_events(state, phone, items):
    """Mirror of Worker saveCodeEvents."""
    items = list(items)
    ids = [str(i["id"]) for i in items]
    state.put(_acct(state, phone, "code_index"),
              json.dumps(ids, ensure_ascii=False))
    for item in items:
        state.put(_acct(state, phone, "code:" + str(item["id"])),
                  json.dumps(item, ensure_ascii=False))
    return True


def mutate_code_events(state, phone, fn):
    """Mirror of Worker mutateCodeEvents (see mutate_pending_list)."""
    index_key = _acct(state, phone, "code_index")
    holder = {}
    with state.locked():
        items = get_code_events(state, phone)
        out = fn(items)
        if not out or out.get("next") is None:
            return {"ok": True, "result": out.get("result") if out else None}
        for item in out["next"]:
            state.put(_acct(state, phone, "code:" + str(item["id"])),
                      json.dumps(item, ensure_ascii=False))
        state.put(index_key, json.dumps(
            [str(x["id"]) for x in out["next"]], ensure_ascii=False))
        holder["result"] = out.get("result")
    return {"ok": True, "result": holder.get("result")}


# -- code_frozen ----------------------------------------------------------
def get_code_frozen(state, phone):
    """Mirror of Worker frozenInfo: the record dict, None when absent,
    {"broken": True} when unparsable."""
    raw = state.get(_acct(state, phone, "code_frozen"))
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return {"broken": True}


def put_code_frozen(state, phone, record):
    """Store a freeze record; None deletes the key."""
    key = _acct(state, phone, "code_frozen")
    if record is None:
        return state.delete(key)
    return _put_json(state, key, record)


def clear_code_frozen(state, phone):
    return state.delete(_acct(state, phone, "code_frozen"))


# -- heartbeat / sessions / session_string ------------------------------
def get_heartbeat(state, phone):
    """Last monitor heartbeat (ISO string) or None."""
    return state.get(_acct(state, phone, "mtproto_heartbeat"))


def put_heartbeat(state, phone, at):
    return state.put(_acct(state, phone, "mtproto_heartbeat"), at)


def get_sessions(state, phone):
    """Device-session snapshot list from the last heartbeat, or None."""
    raw = state.get(_acct(state, phone, "sessions"))
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return parsed if isinstance(parsed, list) else None


def put_sessions(state, phone, sessions):
    return _put_json(state, _acct(state, phone, "sessions"), list(sessions))


def get_session_string(state, phone):
    """Raw StringSession for the account, or None. A live login key —
    callers must never log or transmit it except to the monitor process
    that owns the session (same rule as the Worker's /pending hand-out)."""
    return state.get(_acct(state, phone, "session_string"))


# -- whole-account delete / migrate --------------------------------------
def delete_account_data(state, phone):
    """Delete every per-account key for one phone (Worker /remove_account
    path). DELIBERATE FIX vs the Worker: deleteAccountData's fixed list
    omits sustain, flood_triggers, flood_probe and flood_probe_result,
    which would otherwise survive an account removal; this version also
    removes those, plus every pending:/code: item. Returns the number of
    keys deleted."""
    prefix = "acct:%s:" % phone
    victims = state.keys(prefix)
    for key in victims:
        state.delete(key)
    return len(victims)


def migrate_account_data(state, old_phone, new_phone):
    """Mirror of Worker migrateAccountData (/change_phone): copy every
    per-account record from old_phone to new_phone (raw values, as-is —
    the phone lives in the key prefix, not the stored JSON), then delete
    the old copies. Returns the number of records moved."""
    if old_phone == new_phone:
        return 0
    old_prefix = "acct:%s:" % old_phone
    new_prefix = "acct:%s:" % new_phone
    moved = 0
    with state.locked():
        for key in state.keys(old_prefix):
            new_key = new_prefix + key[len(old_prefix):]
            state.put(new_key, state.get(key))
            moved += 1
        for key in state.keys(old_prefix):
            state.delete(key)
    return moved


def clear_removed(state, phone):
    """Drop a phone's tombstone (re-registering the account)."""
    kept = [r for r in get_removed(state) if r["phone"] != phone]
    _save_removed(state, kept)
    return [r["phone"] for r in kept]
