"""push.py — Web Push 推送：面板 PWA 的手机通知（VAPID）

Web Push (VAPID) for the tgapi panel PWA (v0.7.0).

The panel is a PWA, so it can send phone push notifications like the
Telegram bot does — new login codes, new devices, Flood triggers.
Bodies are fixed strings supplied by the callers; this module never
sees a verification code, a 2FA password, a session string, or a token.

Storage (under the panel's sessions dir, same volume as the sessions):
  sessions/vapid.json               {"private_key", "public_key"} (base64url)
  sessions/push_subscriptions.json  [{"endpoint", "keys": {...}, "tgid"}, ...]
  ("tgid" = subscriber TGID for 授权 scope filtering, 0 = password
  login; legacy entries without it count as the owner's)
Both files are written chmod 600. The VAPID private key may also come
from the VAPID_PRIVATE_KEY env var (same base64url format); the env var
wins over the file. The public key is public by design and is served at
GET /api/push/vapid-key.

pywebpush is optional at import time: without it the panel still runs
and get_vapid_public_key() returns "" (the client JS then reports that
push is unavailable); sending returns 0.
"""

import base64
import json
import logging
import os

log = logging.getLogger(__name__)

try:
    from pywebpush import Vapid as _Vapid, WebPushException as _WebPushException, webpush as _pywebpush
except ImportError:  # pragma: no cover - pywebpush is in requirements.txt
    _Vapid = None
    _WebPushException = None
    _pywebpush = None

# Set by main.py to the panel's sessions dir (a lambda, so tests that
# patch main.SESSIONS_DIR are honoured). Falls back to ./sessions.
sessions_dir_fn = None

# Real sender contact for the VAPID JWT: the localhost placeholder
# never got a single push accepted (BadJwtToken on every attempt,
# even with fresh keys and fresh subscriptions).
VAPID_CLAIMS = {"sub": "mailto:you@example.com"}


def _sessions_dir():
    if sessions_dir_fn is not None:
        return sessions_dir_fn()
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "sessions")


def _vapid_path():
    return os.path.join(_sessions_dir(), "vapid.json")


def _subs_path():
    return os.path.join(_sessions_dir(), "push_subscriptions.json")


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _load_json(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _save_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
        fh.flush()
        os.fsync(fh.fileno())
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _generate_keypair():
    """(private_b64, public_b64): base64url of the raw 32-byte private
    scalar and of the raw 65-byte uncompressed public point."""
    if _Vapid is None:
        raise RuntimeError("pywebpush is not installed")
    vapid = _Vapid()
    vapid.generate_keys()
    priv = vapid.private_key.private_numbers().private_value.to_bytes(32, "big")
    pub_nums = vapid.public_key.public_numbers()
    pub = b"\x04" + pub_nums.x.to_bytes(32, "big") + pub_nums.y.to_bytes(32, "big")
    return _b64url(priv), _b64url(pub)


def _public_from_private(priv_b64):
    """Derive the public key (base64url raw point) from a private key."""
    if _Vapid is None:
        raise RuntimeError("pywebpush is not installed")
    vapid = _Vapid.from_string(priv_b64)
    pub_nums = vapid.public_key.public_numbers()
    pub = b"\x04" + pub_nums.x.to_bytes(32, "big") + pub_nums.y.to_bytes(32, "big")
    return _b64url(pub)


def get_vapid_keys():
    """(private_b64, public_b64). Env var wins; otherwise load the
    stored pair, or generate + persist one on first start. Returns
    ("", "") when no key can be produced (pywebpush missing)."""
    env_priv = (os.environ.get("VAPID_PRIVATE_KEY") or "").strip()
    if env_priv:
        try:
            return env_priv, _public_from_private(env_priv)
        except Exception as exc:  # noqa: BLE001 - fall back to the file key
            log.warning("VAPID_PRIVATE_KEY unusable, falling back to file: %s", exc)
    stored = _load_json(_vapid_path())
    if stored and stored.get("private_key") and stored.get("public_key"):
        return stored["private_key"], stored["public_key"]
    try:
        priv, pub = _generate_keypair()
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not generate a VAPID keypair: %s", exc)
        return "", ""
    try:
        _save_json(_vapid_path(), {"private_key": priv, "public_key": pub})
    except OSError as exc:
        log.warning("Could not persist the VAPID keypair: %s", exc)
    return priv, pub


def get_vapid_public_key():
    """The public key the browser needs to subscribe ("" if none)."""
    return get_vapid_keys()[1]



def load_subscriptions():
    """Stored push subscriptions (a list of dicts, [] when none)."""
    try:
        with open(_subs_path(), "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    return [s for s in data if isinstance(s, dict) and s.get("endpoint")]


def save_subscriptions(subs):
    _save_json(_subs_path(), list(subs))


def add_subscription(sub, tgid=0):
    """Store a subscription, deduped by endpoint. Returns False when
    the subscription is malformed. `tgid` records who subscribed
    (0 = password login) so senders can filter by 授权 scope; a
    re-subscribe from the same endpoint refreshes the stored TGID."""
    if not isinstance(sub, dict) or not sub.get("endpoint"):
        return False
    try:
        tgid = int(tgid or 0)
    except (TypeError, ValueError):
        tgid = 0
    subs = load_subscriptions()
    for existing in subs:
        if existing.get("endpoint") == sub.get("endpoint"):
            if existing.get("tgid") != tgid:
                existing["tgid"] = tgid
                try:
                    save_subscriptions(subs)
                except OSError as exc:
                    log.warning("Could not store a push subscription: %s", exc)
                    return False
            return True
    stored = dict(sub)
    stored["tgid"] = tgid
    subs.append(stored)
    try:
        save_subscriptions(subs)
    except OSError as exc:
        log.warning("Could not store a push subscription: %s", exc)
        return False
    return True


def remove_subscription(endpoint):
    """Drop the subscription with this endpoint. True if one was there."""
    if not endpoint:
        return False
    subs = load_subscriptions()
    kept = [s for s in subs if s.get("endpoint") != endpoint]
    if len(kept) == len(subs):
        return False
    try:
        save_subscriptions(kept)
    except OSError as exc:
        log.warning("Could not remove a push subscription: %s", exc)
        return False
    return True


def push_payload(title, body, tag="", url="/admin/guard"):
    """The JSON payload the service worker shows. Callers pass only
    fixed safe strings here — never a code, a password, or a secret."""
    return json.dumps(
        {"title": title, "body": body, "tag": tag, "url": url},
        ensure_ascii=False,
    )


def send_push(title, body, tag="", url="/admin/guard", _sender=None, _filter=None):
    """Send a push to every stored subscription (or only those the
    optional _filter(sub) accepts — used for 授权 scope filtering).
    Returns the number of deliveries accepted. Dead subscriptions
    (410/404 from the push service) are pruned. Never raises:
    failures are logged."""
    subs = load_subscriptions()
    if _filter is not None:
        kept_all = subs
        subs = [sub for sub in subs if _filter(sub)]
    else:
        kept_all = None
    if not subs:
        return 0
    priv, _pub = get_vapid_keys()
    if not priv:
        log.warning("No VAPID private key; push not sent.")
        return 0
    sender = _sender or _pywebpush
    if sender is None:
        log.warning("pywebpush is not installed; push not sent.")
        return 0
    data = push_payload(title, body, tag, url)
    sent = 0
    dead = []
    for sub in subs:
        try:
            sender(sub, data, vapid_private_key=priv, vapid_claims=VAPID_CLAIMS, timeout=5)
            sent += 1
        except Exception as exc:  # noqa: BLE001
            resp = getattr(exc, "response", None)
            status = getattr(resp, "status_code", None) if resp is not None else None
            if status in (404, 410):
                log.info("Pruning dead push subscription: %s", sub.get("endpoint"))
                dead.append(sub.get("endpoint"))
            else:
                log.warning("Push failed for %s: %s", sub.get("endpoint"), exc)
    if dead:
        base = kept_all if kept_all is not None else subs
        kept = [s for s in base if s.get("endpoint") not in dead]
        try:
            save_subscriptions(kept)
        except OSError as exc:
            log.warning("Could not prune dead push subscriptions: %s", exc)
    return sent
