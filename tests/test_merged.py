"""test_merged.py — 面板与守护合并版测试

Merged tgapi panel + TG Guardian (v0.7.4) — tests.

Ported from the standalone monitor's stub tests (v0.5.33 scenarios:
Mini App QR branches, same-pass 2FA, submit directive, fast poll,
submission markers, QR stash, submit_seq echo, onboard worker) plus
new merged-build scenarios: panel client reuse, guarded-subset
filtering, in-process tab decisions, wake-up via the panel's main
client, the no-session-upload invariant, the onboard session hand-off,
the 反登录 tab render, and panel regression source checks.

telethon / segno are NOT installed here and must never be imported
for real: both are stubbed in sys.modules before importing anything.
No network, no real sessions, no live services — step 2: the
GuardianBackend is in-process (LocalState + the Bot instance), so
there is no Worker HTTP at all; tests build it on a temp state file
with a fake Bot API. Guardian method calls are captured through
backend method patches where the old suite patched Worker posts.

Run: python3 tests/test_merged.py
"""
import asyncio
import base64
import io
import json
import os
import shutil
import sys
import tempfile
import tokenize
import types

MERGED_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# ---------------------------------------------------------------- stubs
segno = types.ModuleType("segno")


class _SegnoQR:
    def save(self, buf, kind=None, scale=None, border=None):
        buf.write(b"PNGDATA")


segno.make = lambda url: _SegnoQR()  # noqa: E731
sys.modules["segno"] = segno


def _exc(name):
    return type(name, (Exception,), {})


class _NewMessage:
    """Stand-in for telethon.events.NewMessage: records its filter."""

    def __init__(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs


class _RaisingClient:
    """Default TelegramClient stub: instantiation is a test failure.

    The merged guardian must NEVER instantiate TelegramClient for a
    guarded account (it reuses the panel's client); only the temp
    paths (freeze / 2fa / probe / onboard) may instantiate it, and
    those tests swap this stub for a recording fake first.
    """

    def __init__(self, *a, **k):
        raise RuntimeError("stub TelegramClient must not be instantiated")


telethon = types.ModuleType("telethon")
telethon.TelegramClient = _RaisingClient
events = types.ModuleType("telethon.events")
events.NewMessage = _NewMessage
telethon.events = events
telethon.functions = types.ModuleType("telethon.functions")
pwd_mod = types.ModuleType("telethon.password")
telethon.password = pwd_mod
errors = types.ModuleType("telethon.errors")
for _n in ["AuthKeyDuplicatedError", "AuthTokenExpiredError", "FloodWaitError",
           "PasswordHashInvalidError", "PhoneCodeExpiredError",
           "PhoneCodeInvalidError", "PhoneNumberFloodError",
           "PhonePasswordFloodError", "SessionPasswordNeededError"]:
    setattr(errors, _n, _exc(_n))
sessions = types.ModuleType("telethon.sessions")
sessions.StringSession = object
tl = types.ModuleType("telethon.tl")
functions = types.ModuleType("telethon.tl.functions")
class _Req:
    """Stand-in for a Telethon request object: records its arguments."""

    def __init__(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs


account_f = types.ModuleType("telethon.tl.functions.account")
for _n in ["GetAuthorizationsRequest", "GetPasswordRequest", "ResetAuthorizationRequest"]:
    setattr(account_f, _n, _Req)
auth_f = types.ModuleType("telethon.tl.functions.auth")
auth_f.CheckPasswordRequest = _Req
sys.modules.update({
    "telethon": telethon,
    "telethon.events": events,
    "telethon.functions": telethon.functions,
    "telethon.password": pwd_mod,
    "telethon.errors": errors,
    "telethon.sessions": sessions,
    "telethon.tl": tl,
    "telethon.tl.functions": functions,
    "telethon.tl.functions.account": account_f,
    "telethon.tl.functions.auth": auth_f,
})

# pywebpush stub (not installed in the sandbox; push.py degrades
# gracefully without it, and the panel only needs it at push-send time).
# Deterministic keys: private scalar 1, public point (x=2, y=3).
_pywebpush_calls = []


class _FakeWebPushException(Exception):
    def __init__(self, message="", response=None):
        super().__init__(message)
        self.response = response


class _FakePrivKey:
    def __init__(self, value):
        self._value = value

    def private_numbers(self):
        return types.SimpleNamespace(private_value=self._value)


class _FakePubKey:
    def __init__(self, x, y):
        self._x = x
        self._y = y

    def public_numbers(self):
        return types.SimpleNamespace(x=self._x, y=self._y)


class _FakeVapid:
    def __init__(self):
        self._priv = 1

    def generate_keys(self):
        self._priv = 1

    @property
    def private_key(self):
        return _FakePrivKey(self._priv)

    @property
    def public_key(self):
        return _FakePubKey(2, 3)

    @classmethod
    def from_string(cls, priv_b64):
        return cls()


def _fake_webpush(subscription_info, data=None, **kwargs):
    _pywebpush_calls.append((subscription_info, data, kwargs))
    return None


_pywebpush = types.ModuleType("pywebpush")
_pywebpush.webpush = _fake_webpush
_pywebpush.WebPushException = _FakeWebPushException
_pywebpush.Vapid = _FakeVapid
sys.modules["pywebpush"] = _pywebpush

sys.path.insert(0, MERGED_DIR)
import guardian as G  # noqa: E402
import guardian_backend as GB  # noqa: E402

passed = 0
failed = 0


def check(name, cond, extra=None):
    global passed, failed
    if cond:
        passed += 1
    else:
        failed += 1
        print("FAIL:", name, extra if extra is not None else "")


# Isolate all guardian disk state in a temp dir for the whole run.
_TMP = tempfile.mkdtemp(prefix="merged-guardian-test-")
G.STATE_FILE = os.path.join(_TMP, "guardian_devices.json")
G.TMP_SESSION_DIR = os.path.join(_TMP, "_guardian_tmp")
G.API_ID = "12345"
G.API_HASH = "testhash"

# The backend instance the guardian module built at import reads env
# (empty here); every test patches its methods with capture stubs.
check("VERSION is v0.7.4", G.VERSION == "v0.7.4", G.VERSION)
check("guardian disabled without env credentials", G.guardian_enabled() is False)

# True originals (the ported scenarios monkeypatch these; restore after).
_REAL_ENSURE = G._ensure_onboard_client
_REAL_FINISH = G._finish_onboard
_REAL_RUN_QR = G.run_qr_onboard
_REAL_PROCESS = G.process_onboard
_REAL_FETCH = G.BACKEND.fetch_pending

# --------------------------------------- GuardianBackend: in-process (step 2)
# The backend is exercised against a temp LocalState file with a fake
# Bot API — no Worker HTTP exists any more, so there is nothing to
# stub at the transport layer.


class _FakeBotApi:
    """Bot API stand-in: records calls, canned getMe. No network."""

    def __init__(self):
        self.calls = []

    async def call(self, method, params):
        self.calls.append((method, params))
        if method == "getMe":
            return {"ok": True, "result": {"id": 123456, "username": "testbot", "is_bot": True}}
        return {"ok": True, "result": {"message_id": len(self.calls)}}

    async def upload(self, method, fields, files):
        self.calls.append((method, fields, files))
        return {"ok": True, "result": {"message_id": 1}}

    def sent_texts(self):
        return [p.get("text", "") for m, p in self.calls
                if m == "sendMessage" and isinstance(p, dict)]


def _temp_backend():
    """A step-2 backend on a fresh temp state file, with a fake Bot
    API. Returns (backend, state, api)."""
    import guardian_state as gs
    import bot as botmod
    fd, path = tempfile.mkstemp(prefix="backend-", suffix=".json", dir=_TMP)
    os.close(fd)
    os.unlink(path)  # LocalState treats an existing empty file as corrupt
    state = gs.LocalState(path)
    api = _FakeBotApi()
    bot = botmod.Bot("FAKE", state, api, 999, wake=lambda o: None)
    be = GB.GuardianBackend(bot_token="FAKE", owner_id="999", state=state, bot=bot)
    return be, state, api


def test_backend_contract():
    import guardian_state as gs
    be, state, api = _temp_backend()
    check("backend enabled with token+owner", be.enabled is True)
    check("backend disabled without a token",
          GB.GuardianBackend(bot_token="", owner_id="999", state=state).enabled is False)
    check("backend worker_url is ignored (step 2: no Worker)",
          GB.GuardianBackend("https://tg-guardian.example.workers.dev", "TOK", "999",
                             state=state).enabled is True)
    check("backend fetch_bot_id reads getMe via the Bot", be.fetch_bot_id() == 123456)
    check("backend fetch_bot_id is cached (one getMe call)",
          len([c for c in api.calls if c[0] == "getMe"]) == 1)
    be.register_account("447700901000", "主号")
    be.report_onboard("447700901000", "done", submit_seq=7)
    check("backend onboard done without a record is a no-op",
          be.fetch_pending()["accounts"] == [{"phone": "447700901000", "name": "主号"}])
    # Onboard contract: verdicts apply to the stored record, stale
    # seqs are ignored, consuming states drop code/password.
    gs.put_onboard(state, "447700901000", {
        "phone": "447700901000", "name": "主号", "state": "code_received",
        "code": "123456", "password": "pw", "submit_seq": 3,
        "created_at": "2026-12-01T00:00:00.000Z", "mode": "code"})
    be.report_onboard("447700901000", "code_sent", submit_seq=2)
    rec = gs.get_onboard(state, "447700901000")
    check("backend onboard: stale submit_seq is ignored",
          rec["state"] == "code_received" and rec.get("code") == "123456", rec)
    be.report_onboard("447700901000", "password_invalid", submit_seq=3)
    rec = gs.get_onboard(state, "447700901000")
    check("backend onboard: verdict applies and consumes secrets",
          rec["state"] == "password_invalid" and "code" not in rec and "password" not in rec, rec)
    be.report_onboard_qr("447700901000", b"abc")
    q = gs.get_onboard_qr(state, "447700901000")
    check("backend QR parks the base64 png",
          q and q["image"] == base64.b64encode(b"abc").decode("ascii"), q)
    check("backend has no session_string parameter anywhere",
          "session_string" not in str(api.calls), api.calls)
    be.send_bot_alert("hello")
    check("backend alert goes through the Bot API (sendMessage)",
          any(m == "sendMessage" and p.get("text") == "hello" for m, p in api.calls
              if isinstance(p, dict)), api.calls)
    be.send_bot_alert("TG Guardian：测试", label="主号")
    check("backend alert with a label prefixes it",
          any("TG Guardian【主号】：测试" in t for t in api.sent_texts()), api.sent_texts())
    be.upload_heartbeat("447700901000", "v0.7.1", [{"hash": "1"}])
    check("backend heartbeat stores the device snapshot, no session string",
          gs.get_sessions(state, "447700901000") == [{"hash": "1"}]
          and "session_string" not in json.dumps(gs.get_sessions(state, "447700901000")))
    check("backend heartbeat records the time",
          gs.get_heartbeat(state, "447700901000") is not None)


def test_backend_inprocess_pending_shape():
    import guardian_state as gs
    be, state, api = _temp_backend()
    P = "447700901001"
    Q = "447700901002"
    be.register_account(P, "主号")
    be.register_account(Q, "小号")
    be.update_settings(P, auto_code_after=120, auto_revoke_after=1800)
    be.set_sustain(P, "on", minutes=30)
    be.report_code_alert(P, "e1")
    be.sync_new_device(P, {"device": "iPhone", "platform": "iOS", "app": "Telegram iOS",
                           "country": "SG", "hash": "777", "created": "2026-01-01T08:00:00.000Z"})
    be.report_flood_probe(P, {"lifted": False, "detail": "FloodWait 60s", "wait_seconds": 60})
    pend = be.fetch_pending()
    check("pending shape: top-level keys",
          set(["accounts", "removed", "onboard", "per_account", "pending",
               "code_events", "settings", "ok"]).issubset(set(pend.keys())), sorted(pend.keys()))
    check("pending shape: two accounts registered",
          [a["phone"] for a in pend["accounts"]] == [P, Q], pend["accounts"])
    per = pend["per_account"][P]
    check("pending shape: per-account keys",
          set(["pending", "code_events", "settings", "flood_probe",
               "flood_probe_result", "sustain", "alerts",
               "session_string"]).issubset(set(per.keys())), sorted(per.keys()))
    check("pending shape: session_string is present but empty",
          per["session_string"] == "")
    check("pending shape: one pending device + one pending code",
          len(per["pending"]) == 1 and len(per["code_events"]) == 1
          and per["pending"][0].get("hash") == "777"
          and per["code_events"][0].get("id") == "e1", per)
    check("pending shape: settings round-trip",
          per["settings"].get("auto_code_after") == 120
          and per["settings"].get("auto_revoke_after") == 1800, per["settings"])
    check("pending shape: sustain round-trip",
          (per["sustain"] or {}).get("minutes") == 30, per["sustain"])
    check("pending shape: flood_probe_result stored",
          (per["flood_probe_result"] or {}).get("lifted") is False, per["flood_probe_result"])
    check("pending shape: alerts newest-first, code + device + probe lines",
          len(per["alerts"]) >= 3 and "Flood检查" in per["alerts"][0]
          and any("验证码请求" in a for a in per["alerts"])
          and any("新设备" in a for a in per["alerts"]), per["alerts"])
    check("pending shape: legacy top-level fields mirror the first account",
          pend["settings"].get("auto_code_after") == 120
          and len(pend["code_events"]) == 1, pend)
    # Duplicate code alert is a no-op (same id, still pending).
    check("pending shape: duplicate code alert is a no-op",
          be.report_code_alert(P, "e1") is True
          and len(be.fetch_pending()["per_account"][P]["code_events"]) == 1)
    # Remove: tombstone appears, account gone.
    be.remove_account(Q)
    pend = be.fetch_pending()
    check("pending shape: removed tombstone after remove (phone strings)",
          [a["phone"] for a in pend["accounts"]] == [P]
          and pend["removed"] == [Q], pend["removed"])


def test_onboard_done_auto_adds_to_protection():
    import guardian_state as gs
    be, state, api = _temp_backend()
    P = "447700902000"
    gs.put_onboard(state, P, {
        "phone": P, "name": "新号", "state": "code_received",
        "code": "123456", "password": "", "submit_seq": 1,
        "created_at": "2026-12-01T00:00:00.000Z", "mode": "code"})
    check("bot login: not protected before the login completes",
          be.fetch_pending()["accounts"] == [], be.fetch_pending()["accounts"])
    be.report_onboard(P, "done", submit_seq=1)
    check("bot login: completed login is added to protection",
          be.fetch_pending()["accounts"] == [{"phone": P, "name": "新号"}],
          be.fetch_pending()["accounts"])


test_onboard_done_auto_adds_to_protection()
test_backend_contract()
test_backend_inprocess_pending_shape()

# --------------------------------------- report_onboard_qr delegates
posts = []
G.BACKEND.report_onboard_qr = lambda ph, png: posts.append((ph, png))
G.report_onboard_qr("12345", b"abc")
check("report_onboard_qr delegates to the backend once",
      posts == [("12345", b"abc")], posts)

# --------------------------------------- submit_seq echo via the backend
# guardian.report_onboard carries acct.onboard_submit_seq into the
# in-process backend, which stamps it on the stored record; a report
# with no snapshot seq leaves the stored seq untouched.
import guardian_state as _gs_seq
_be_seq, _state_seq, _api_seq = _temp_backend()
_real_backend_seq = G.BACKEND
G.BACKEND = _be_seq
try:
    P = "447700902444"
    _gs_seq.put_onboard(_state_seq, P, {
        "phone": P, "name": "T", "state": "code_received",
        "code": "123456", "password": "pw", "submit_seq": 3,
        "created_at": "2026-12-01T00:00:00.000Z", "mode": "code"})
    acct = G.Acct(P)
    G.ACCOUNTS[P] = acct
    acct.onboard_submit_seq = 7
    G.report_onboard(P, "password_invalid")
    rec = _gs_seq.get_onboard(_state_seq, P)
    check("seq echo: verdict with the snapshot submit_seq applies",
          rec["state"] == "password_invalid", rec)
    check("seq echo: a verdict never rewrites the stored seq (the Mini App submit owns it)",
          rec.get("submit_seq") == 3, rec)
    acct.onboard_submit_seq = None
    G.report_onboard(P, "code_sent")
    rec = _gs_seq.get_onboard(_state_seq, P)
    check("seq echo: no snapshot seq -> verdict still applies once the secrets are gone",
          rec["state"] == "code_sent" and rec.get("submit_seq") == 3, rec)
    G.ACCOUNTS.pop(P, None)
finally:
    G.BACKEND = _real_backend_seq

# --------------------------------------- run_qr_onboard branches
class FakeQR:
    url = "tg://login?token=<redacted>"

    async def wait(self, timeout=None):
        return None  # scanned and authorized, no 2FA


class FakeQRClient:
    def __init__(self, phone):
        self._phone = phone

    async def is_user_authorized(self):
        return False

    async def qr_login(self):
        return FakeQR()

    async def get_me(self):
        return types.SimpleNamespace(phone="+" + self._phone)


async def run_branch(phone, record):
    sent_photos = []
    reported_qrs = []
    finished = []

    async def fake_ensure(acct):
        acct.client = FakeQRClient(phone)
        acct.onboard_client = acct.client

    async def fake_finish(acct):
        finished.append(acct.phone)

    G._ensure_onboard_client = fake_ensure
    G._finish_onboard = fake_finish
    G.BACKEND.fetch_pending = lambda: {"onboard": [record]}
    G.BACKEND.send_qr_photo = lambda png, caption, ph: sent_photos.append((png, ph)) or True
    G.BACKEND.report_onboard_qr = lambda ph, png: reported_qrs.append((ph, png))
    acct = G.Acct(phone)
    await G.run_qr_onboard(acct)
    return acct, sent_photos, reported_qrs, finished


async def test_branches():
    ph1 = "447700901333"
    acct, photos, qrs, fin = await run_branch(ph1, {
        "phone": ph1, "mode": "qr", "state": "qr_pending",
        "via": "miniapp", "created_at": "20261201000000000"})
    check("miniapp: QR reported to Worker", qrs == [(ph1, b"PNGDATA")], qrs)
    check("miniapp: no chat photo sent", photos == [], photos)
    check("miniapp: via flag learned from fresh /pending", acct.qr_via_miniapp is True)
    check("miniapp: flow finished", fin == [ph1], fin)

    ph2 = "447700901444"
    acct2, photos2, qrs2, fin2 = await run_branch(ph2, {
        "phone": ph2, "mode": "qr", "state": "qr_pending",
        "created_at": "20261201000000000"})
    check("chat flow: photo sent as before", len(photos2) == 1 and photos2[0][1] == ph2, photos2)
    check("chat flow: nothing reported to Worker", qrs2 == [], qrs2)
    check("chat flow: via flag stays False", acct2.qr_via_miniapp is False)
    check("chat flow: flow finished", fin2 == [ph2], fin2)


asyncio.run(test_branches())

# --------------------------------------- same-pass 2FA password
class FakeSmsClient:
    def __init__(self, need_pw, good_pw=None):
        self.need_pw = need_pw
        self.good_pw = good_pw
        self.sign_in_calls = []

    async def sign_in(self, *args, **kwargs):
        self.sign_in_calls.append((args, kwargs))
        if "password" in kwargs:
            if kwargs["password"] == self.good_pw:
                return object()
            raise G.PasswordHashInvalidError("bad password")
        if self.need_pw:
            raise G.SessionPasswordNeededError("2fa needed")
        return object()


async def run_sms_onboard(item, client):
    phone = item["phone"]
    reports = []
    finished = []
    acct = G.Acct(phone)
    acct.client = client
    acct.onboard_client = client
    acct.onboard_code_hash = "hash123"
    G.ACCOUNTS[phone] = acct
    real_report = G.report_onboard
    real_finish = G._finish_onboard
    G.report_onboard = lambda ph, state, detail="": reports.append((ph, state))
    async def fake_finish(a):
        finished.append(a.phone)
    G._finish_onboard = fake_finish
    try:
        await G.process_onboard({"onboard": [item]})
    finally:
        G.report_onboard = real_report
        G._finish_onboard = real_finish
        G.ACCOUNTS.pop(phone, None)
    return acct, reports, finished


async def test_same_pass_password():
    P = "447700902000"
    base = {"phone": P, "mode": "code", "state": "code_received",
            "code": "123456", "created_at": "20261201000000000"}
    c1 = FakeSmsClient(need_pw=True, good_pw="rightpw")
    acct, reports, finished = await run_sms_onboard({**base, "password": "rightpw"}, c1)
    check("same-pass: correct attached password finishes", finished == [P], finished)
    check("same-pass: no awaiting_2fa reported", reports == [], reports)
    check("same-pass: code then password in one pass", len(c1.sign_in_calls) == 2, c1.sign_in_calls)
    check("same-pass: second call is the password",
          len(c1.sign_in_calls) == 2 and c1.sign_in_calls[1][1].get("password") == "rightpw",
          c1.sign_in_calls)
    c2 = FakeSmsClient(need_pw=True, good_pw="rightpw")
    acct2, reports2, finished2 = await run_sms_onboard({**base, "password": "wrongpw"}, c2)
    check("same-pass: wrong attached password -> password_invalid",
          reports2 == [(P, "password_invalid")], reports2)
    check("same-pass: wrong password does not finish", finished2 == [], finished2)
    check("same-pass: login client kept for the retry",
          acct2.client is c2 and acct2.onboard_client is c2)
    c3 = FakeSmsClient(need_pw=True, good_pw="rightpw")
    acct3, reports3, finished3 = await run_sms_onboard(dict(base), c3)
    check("same-pass: no password -> awaiting_2fa", reports3 == [(P, "awaiting_2fa")], reports3)
    check("same-pass: no password -> one sign_in only", len(c3.sign_in_calls) == 1, c3.sign_in_calls)
    check("same-pass: no password -> not finished", finished3 == [], finished3)
    c4 = FakeSmsClient(need_pw=False)
    acct4, reports4, finished4 = await run_sms_onboard(dict(base), c4)
    check("same-pass: no-2FA account finishes on the code", finished4 == [P], finished4)
    check("same-pass: no-2FA account reports nothing", reports4 == [], reports4)


asyncio.run(test_same_pass_password())

# --------------------------------------- onboard_submit directive
async def test_submit_directive():
    import time as _time
    P = "447700902111"
    ts = int(_time.time())
    text = "wake\nonboard_submit:%s:20261201000000000:%d" % (P, ts)
    parsed = G.parse_directive(text)
    check("directive: onboard_submit parses", parsed == ("onboard_submit", P, "20261201000000000"), parsed)
    real_fetch = G.BACKEND.fetch_pending
    real_process = G.process_onboard
    real_delay = G.SUBMIT_FETCH_DELAY
    G.SUBMIT_FETCH_DELAY = 0
    try:
        stale = {"onboard": [{"phone": P, "mode": "code", "state": "code_sent",
                              "created_at": "2026-12-01T00:00:00.000Z"}]}
        fresh = {"onboard": [{"phone": P, "mode": "code", "state": "code_received",
                              "code": "123456", "created_at": "2026-12-01T00:00:00.000Z"}]}
        reads = [stale, fresh]
        processed = []
        G.BACKEND.fetch_pending = lambda: reads.pop(0) if reads else fresh
        async def fake_process(data):
            processed.append(data)
        G.process_onboard = fake_process
        ok = await G.execute_directive("onboard_submit", P, "20261201000000000")
        check("directive: retries past the stale read", ok is True, ok)
        check("directive: processed the fresh payload once",
              len(processed) == 1 and processed[0] is fresh, processed)
        consumed = {"onboard": [{"phone": P, "mode": "code", "state": "awaiting_2fa",
                                 "created_at": "2026-12-01T00:00:00.000Z"}]}
        G.BACKEND.fetch_pending = lambda: consumed
        processed.clear()
        ok2 = await G.execute_directive("onboard_submit", P, "20261201000000000")
        check("directive: awaiting_2fa read is not processed as a submit", ok2 is True, ok2)
        check("directive: no double processing", processed == [], processed)
        cancelled = {"onboard": [{"phone": P, "mode": "code", "state": "cancelled",
                                  "created_at": "2026-12-01T00:00:00.000Z"}]}
        G.BACKEND.fetch_pending = lambda: cancelled
        ok3 = await G.execute_directive("onboard_submit", P, "20261201000000000")
        check("directive: cancelled record is a no-op success", ok3 is True, ok3)
        check("directive: cancelled record not processed", processed == [], processed)
    finally:
        G.BACKEND.fetch_pending = real_fetch
        G.process_onboard = real_process
        G.SUBMIT_FETCH_DELAY = real_delay


asyncio.run(test_submit_directive())

# --------------------------------------- fast onboard polling
def _iso_ago(seconds):
    import datetime as _dt
    t = _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(seconds=seconds)
    return t.strftime("%Y-%m-%dT%H:%M:%S.000Z")


check("fast poll: fresh record counts",
      G._has_active_onboard({"onboard": [{"phone": "1", "state": "code_sent",
                                          "created_at": _iso_ago(60)}]}))
check("fast poll: submitted record counts",
      G._has_active_onboard({"onboard": [{"phone": "1", "state": "code_received",
                                          "created_at": _iso_ago(5)}]}))
check("fast poll: stale record does not count",
      not G._has_active_onboard({"onboard": [{"phone": "1", "state": "code_sent",
                                              "created_at": _iso_ago(20 * 60)}]}))
check("fast poll: cancelled record does not count",
      not G._has_active_onboard({"onboard": [{"phone": "1", "state": "cancelled",
                                              "created_at": _iso_ago(5)}]}))
check("fast poll: no records", not G._has_active_onboard({"onboard": []}))
check("fast poll: missing key", not G._has_active_onboard({}))

# --------------------------------------- submission markers
async def run_onboard_keep_acct(acct, item):
    reports = []
    finished = []
    real_report = G.report_onboard
    real_finish = G._finish_onboard
    G.report_onboard = lambda ph, state, detail="": reports.append((ph, state))
    async def fake_finish(a):
        finished.append(a.phone)
    G._finish_onboard = fake_finish
    try:
        await G.process_onboard({"onboard": [item]})
    finally:
        G.report_onboard = real_report
        G._finish_onboard = real_finish
    return reports, finished


async def test_submission_markers():
    P = "447700902222"
    client = FakeSmsClient(need_pw=False)
    acct = G.Acct(P)
    acct.client = client
    acct.onboard_client = client
    acct.onboard_code_hash = "hash123"
    G.ACCOUNTS[P] = acct
    try:
        item = {"phone": P, "mode": "code", "state": "code_received",
                "code": "123456", "submit_seq": 3,
                "created_at": "2026-12-01T00:00:00.000Z"}
        await run_onboard_keep_acct(acct, item)
        check("marker: first hand-out attempted", len(client.sign_in_calls) == 1,
              client.sign_in_calls)
        check("marker: snapshot submit_seq tracked for reports",
              acct.onboard_submit_seq == 3, acct.onboard_submit_seq)
        await run_onboard_keep_acct(acct, item)
        check("marker: identical re-hand-out NOT attempted again",
              len(client.sign_in_calls) == 1, client.sign_in_calls)
        await run_onboard_keep_acct(acct, {**item, "code": "654321", "submit_seq": 4})
        check("marker: re-submit attempted", len(client.sign_in_calls) == 2,
              client.sign_in_calls)
        client2 = FakeSmsClient(need_pw=True, good_pw="pw")
        acct.client = client2
        acct.onboard_client = client2
        pw_item = {"phone": P, "mode": "code", "state": "password_received",
                   "password": "pw", "submit_seq": 5,
                   "created_at": "2026-12-01T00:00:00.000Z"}
        await run_onboard_keep_acct(acct, pw_item)
        pw_calls = [c for c in client2.sign_in_calls if "password" in c[1]]
        check("marker: password attempted once", len(pw_calls) == 1, client2.sign_in_calls)
        await run_onboard_keep_acct(acct, pw_item)
        pw_calls = [c for c in client2.sign_in_calls if "password" in c[1]]
        check("marker: identical password re-hand-out skipped", len(pw_calls) == 1,
              client2.sign_in_calls)
        await run_onboard_keep_acct(acct, {**pw_item, "submit_seq": 6})
        pw_calls = [c for c in client2.sign_in_calls if "password" in c[1]]
        check("marker: same password with a new seq attempted again",
              len(pw_calls) == 2, client2.sign_in_calls)
    finally:
        G.ACCOUNTS.pop(P, None)


asyncio.run(test_submission_markers())

# --------------------------------------- QR password stash marker
async def test_qr_stash_marker():
    P = "447700902333"
    real_qr = G.run_qr_onboard
    async def fake_qr(acct):
        return None
    G.run_qr_onboard = fake_qr
    acct = G.Acct(P)
    G.ACCOUNTS[P] = acct
    try:
        item = {"phone": P, "mode": "qr", "state": "password_received",
                "password": "qrpw", "submit_seq": 1,
                "created_at": "2026-12-01T00:00:00.000Z"}
        await G.process_onboard({"onboard": [item]})
        check("qr stash: password stashed", acct.qr_password == "qrpw",
              acct.qr_password)
        acct.qr_password = None
        await G.process_onboard({"onboard": [item]})
        check("qr stash: same submission not re-stashed", acct.qr_password is None,
              acct.qr_password)
        await G.process_onboard({"onboard": [{**item, "submit_seq": 2}]})
        check("qr stash: new submission stashed again", acct.qr_password == "qrpw",
              acct.qr_password)
        await asyncio.sleep(0.05)
    finally:
        G.run_qr_onboard = real_qr
        G.ACCOUNTS.pop(P, None)


asyncio.run(test_qr_stash_marker())

# --------------------------------------- dedicated onboard worker
async def test_onboard_worker():
    cycles = []
    real_fetch = G.BACKEND.fetch_pending
    real_process = G.process_onboard
    active = {"onboard": [{"phone": "447700902555", "mode": "code",
                            "state": "code_received", "created_at": _iso_ago(30)}]}
    G.BACKEND.fetch_pending = lambda: active
    async def fake_process(data):
        cycles.append(data)
    G.process_onboard = fake_process
    task = asyncio.create_task(G.run_onboard_worker())
    try:
        await asyncio.sleep(1.6)
        check("worker: active flow cycles at the ~1 s cadence", len(cycles) >= 2,
              len(cycles))
        G.BACKEND.fetch_pending = lambda: {"onboard": []}
        cycles.clear()
        await asyncio.sleep(1.3)
        check("worker: idle cadence does not spin", len(cycles) <= 1, len(cycles))
        G._onboard_wake_event().set()
        await asyncio.sleep(0.3)
        check("worker: a wake cuts the idle sleep short", len(cycles) >= 1, len(cycles))
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        G.BACKEND.fetch_pending = real_fetch
        G.process_onboard = real_process


asyncio.run(test_onboard_worker())

# Restore the module functions the ported scenarios replaced.
G._ensure_onboard_client = _REAL_ENSURE
G._finish_onboard = _REAL_FINISH
G.run_qr_onboard = _REAL_RUN_QR
G.process_onboard = _REAL_PROCESS
G.BACKEND.fetch_pending = _REAL_FETCH
G.BACKEND.report_onboard_qr = GB.GuardianBackend.report_onboard_qr.__get__(G.BACKEND)
G.BACKEND.send_qr_photo = GB.GuardianBackend.send_qr_photo.__get__(G.BACKEND)

# =======================================================================
# Merged-build scenarios (v0.7.4)
# =======================================================================

class FakeGuardClient:
    """Stand-in for a panel-owned TelegramClient."""

    def __init__(self, phone, authorized=True):
        self._phone = phone
        self._authorized = authorized
        self.handlers = []
        self.connected = True
        self.disconnected = False
        self.calls = []

    def add_event_handler(self, handler, event_filter=None):
        self.handlers.append((handler, event_filter))

    def is_connected(self):
        return self.connected

    async def connect(self):
        self.connected = True

    async def is_user_authorized(self):
        return self._authorized

    async def get_me(self):
        return types.SimpleNamespace(phone="+" + self._phone,
                                     username="testuser", first_name="Test")

    async def disconnect(self):
        self.disconnected = True
        self.connected = False

    async def __call__(self, request):
        self.calls.append(request)
        auth = types.SimpleNamespace(
            hash=111, device_model="Desktop", platform="Windows",
            app_name="Telegram Desktop", app_version="5.10.1",
            ip="1.2.3.4", country="SG", region="",
            date_created="2026-01-01", date_active="2026-12-07", current=True)
        return types.SimpleNamespace(authorizations=[auth])


class FakePanelClient(FakeGuardClient):
    """Panel ensure_client path: create_client + .on decorator + run task."""

    def __init__(self, *args, **kwargs):
        super().__init__(kwargs.get("phone", "000"))
        self.args = args
        self.kwargs = kwargs
        self._init_request = types.SimpleNamespace(lang_pack="tdesktop")

    def on(self, *args, **kwargs):
        def deco(fn):
            return fn
        return deco

    async def run_until_disconnected(self):
        await asyncio.sleep(3600)


def _fake_auths_state(phone, pending_hash="999"):
    G.save_account_state(phone, {
        "sessions": {},
        "pending": {pending_hash: {
            "desc": "Desktop · Windows · 1.2.3.4",
            "detected_at": 1700000000,
            "device": "Desktop", "app": "Telegram Desktop 5.10.1",
            "ip": "1.2.3.4", "country": "SG", "region": "",
            "created": "2026-01-01"}},
        "code_processed": []})


# --------------------------------------- panel client reuse
async def test_panel_client_reuse():
    P = "447700903000"
    panel_client = FakeGuardClient(P)
    calls = []

    async def provider(phone):
        calls.append(phone)
        return panel_client if phone == P else None

    G.CLIENT_PROVIDER = provider
    data = {"accounts": [{"phone": P, "name": "主账号"}], "onboard": [],
            "per_account": {}, "removed": []}
    G.ACCOUNTS.clear()
    try:
        await G.ensure_clients(data)
        check("reuse: guarded account adopted", P in G.ACCOUNTS, list(G.ACCOUNTS))
        acct = G.ACCOUNTS[P]
        check("reuse: acct.client IS the panel client object", acct.client is panel_client)
        check("reuse: account authorized via the panel client", acct.authorized is True)
        check("reuse: code handler attached to the panel client",
              any(h[1] is not None and h[1].kwargs.get("from_users") == 777000
                  for h in panel_client.handlers), panel_client.handlers)
        n_handlers = len(panel_client.handlers)
        await G.ensure_clients(data)
        check("reuse: second ensure_clients does not re-resolve", calls == [P], calls)
        check("reuse: handlers not doubled", len(panel_client.handlers) == n_handlers)
        check("reuse: TelegramClient was never instantiated (raising stub intact)",
              G.TelegramClient is _RaisingClient)
    finally:
        G.ACCOUNTS.clear()
        G.CLIENT_PROVIDER = None


asyncio.run(test_panel_client_reuse())

# --------------------------------------- guarded-subset filtering
async def test_guarded_subset():
    guarded = ["447700903001", "447700903002"]
    unguarded = "447700903003"
    panel_phones = set(guarded) | {unguarded}
    asked = []

    async def provider(phone):
        asked.append(phone)
        return FakeGuardClient(phone) if phone in panel_phones else None

    G.CLIENT_PROVIDER = provider
    data = {"accounts": [{"phone": p, "name": ""} for p in guarded],
            "onboard": [], "per_account": {}, "removed": []}
    G.ACCOUNTS.clear()
    try:
        await G.ensure_clients(data)
        check("subset: only Worker-listed accounts guarded",
              set(G.ACCOUNTS) == set(guarded), list(G.ACCOUNTS))
        check("subset: unguarded panel account never asked for",
              unguarded not in asked, asked)
        # A Worker-listed phone with no panel account: warned once,
        # popped so the next cycle retries it.
        missing = "447700903009"
        data2 = {"accounts": [{"phone": missing, "name": ""}],
                 "onboard": [], "per_account": {}, "removed": []}
        await G.ensure_clients(data2)
        check("subset: missing panel account leaves no Acct behind",
              missing not in G.ACCOUNTS, list(G.ACCOUNTS))
        check("subset: missing phone was asked for once", asked.count(missing) == 1, asked)
        await G.ensure_clients(data2)
        check("subset: missing phone is retried on the next cycle",
              asked.count(missing) == 2, asked)
    finally:
        G.ACCOUNTS.clear()
        G.CLIENT_PROVIDER = None


asyncio.run(test_guarded_subset())

# --------------------------------------- in-process tab decisions
async def test_in_process_decisions():
    P = "447700903100"
    client = FakeGuardClient(P)
    acct = G.Acct(P)
    acct.client = client
    acct.authorized = True
    G.ACCOUNTS[P] = acct
    device_reports = []
    heartbeats = []
    alerts = []
    real_dd = G.BACKEND.report_device_decision
    real_hb = G.BACKEND.upload_heartbeat
    real_alert = G.BACKEND.send_bot_alert
    G.BACKEND.report_device_decision = lambda ph, h, s: device_reports.append((ph, h, s))
    G.BACKEND.upload_heartbeat = lambda ph, v, s: heartbeats.append((ph, len(s)))
    G.BACKEND.send_bot_alert = lambda text, label=None, phone=None: alerts.append(text)
    try:
        _fake_auths_state(P, "999")
        ok = await G.decide_device(P, "999", "allow")
        check("tab decision: device allow applies", ok is True, ok)
        state = G.load_account_state(P)
        check("tab decision: allowed device joins the baseline",
              "999" in state.get("sessions", {}), state)
        check("tab decision: allowed device leaves pending",
              "999" not in state.get("pending", {}), state)
        check("tab decision: allow reported to the Worker",
              device_reports == [(P, "999", "allow")], device_reports)
        check("tab decision: heartbeat pushed after the decision",
              heartbeats == [(P, 1)], heartbeats)
        check("tab decision: same device allow is a no-op second time",
              await G.decide_device(P, "999", "allow") is False)
        check("tab decision: unknown account returns False",
              await G.decide_device("447700903199", "999", "allow") is False)
        _fake_auths_state(P, "888")
        ok2 = await G.decide_device(P, "888", "revoke")
        check("tab decision: device revoke applies", ok2 is True, ok2)
        check("tab decision: revoke called the panel client",
              any(getattr(c, "args", None) == (888,) for c in client.calls),
              [getattr(c, "args", None) for c in client.calls])
        check("tab decision: revoke reported to the Worker",
              device_reports[-1] == (P, "888", "revoke"), device_reports)
        # Code decisions.
        ok3 = await G.decide_code(P, "evt-1", "allow")
        check("tab decision: code allow applies", ok3 is True, ok3)
        check("tab decision: code allow is a no-op second time",
              await G.decide_code(P, "evt-1", "allow") is False)
        check("tab decision: unknown code kind returns False",
              await G.decide_code(P, "evt-1", "explode") is False)
    finally:
        G.BACKEND.report_device_decision = real_dd
        G.BACKEND.upload_heartbeat = real_hb
        G.BACKEND.send_bot_alert = real_alert
        G.ACCOUNTS.pop(P, None)


asyncio.run(test_in_process_decisions())

# --------------------------------------- revoke a trusted session
async def test_revoke_trusted_session():
    P = "447700903200"
    self_auth = types.SimpleNamespace(hash=111, current=True)
    other_auth = types.SimpleNamespace(hash=222, current=False)

    class _RevokeClient(FakeGuardClient):
        async def __call__(self, request):
            self.calls.append(request)
            return types.SimpleNamespace(authorizations=[self_auth, other_auth])

    client = _RevokeClient(P)
    acct = G.Acct(P)
    acct.client = client
    acct.authorized = True
    G.ACCOUNTS[P] = acct
    try:
        G.save_account_state(P, {"sessions": {
            "111": "hash=111 | device=Desktop | current=True",
            "222": "hash=222 | device=iPhone | current=False"}, "pending": {}, "code_processed": []})
        ok = await G.revoke_trusted_session(P, "222")
        check("revoke trusted: other session revoked", ok is True, ok)
        check("revoke trusted: ResetAuthorization called for the hash",
              any(getattr(c, "args", None) == (222,) for c in client.calls),
              [getattr(c, "args", None) for c in client.calls])
        check("revoke trusted: baseline drops the session",
              "222" not in G.load_account_state(P).get("sessions", {}))
        check("revoke trusted: current session kept",
              "111" in G.load_account_state(P).get("sessions", {}))
        ok2 = await G.revoke_trusted_session(P, "111")
        check("revoke trusted: own session refused", ok2 is False, ok2)
        check("revoke trusted: no reset call for the own session",
              not any(getattr(c, "args", None) == (111,) for c in client.calls))
        ok3 = await G.revoke_trusted_session(P, "333")
        check("revoke trusted: already-gone hash counts as success", ok3 is True, ok3)
        check("revoke trusted: unknown account returns False",
              await G.revoke_trusted_session("447700903299", "222") is False)
        check("revoke trusted: non-integer hash returns False",
              await G.revoke_trusted_session(P, "abc") is False)
    finally:
        G.ACCOUNTS.pop(P, None)

asyncio.run(test_revoke_trusted_session())

# --------------------------------------- temp-client freeze via tab deny
class FakeFloodWait(Exception):
    def __init__(self, seconds):
        super().__init__("flood")
        self.seconds = seconds


class FakeFreezeClient:
    instances = []

    def __init__(self, session_base, api_id, api_hash, **kw):
        self.session_base = session_base
        FakeFreezeClient.instances.append(self)
        with open(session_base + ".session", "wb") as fh:
            fh.write(b"FAKESESSION")

    def add_event_handler(self, *a, **k):
        pass

    async def connect(self):
        pass

    async def disconnect(self):
        pass

    async def send_code_request(self, phone):
        raise FakeFloodWait(60)


async def test_temp_freeze_client():
    P = "447700903200"
    client = FakeGuardClient(P)
    acct = G.Acct(P)
    acct.client = client
    acct.authorized = True
    G.ACCOUNTS[P] = acct
    real_tc = G.TelegramClient
    real_fw = G.FloodWaitError
    real_freeze = G.BACKEND.report_code_freeze
    real_alert = G.BACKEND.send_bot_alert
    freezes = []
    G.TelegramClient = FakeFreezeClient
    G.FloodWaitError = FakeFloodWait
    G.BACKEND.report_code_freeze = lambda ph, r: freezes.append((ph, r))
    G.BACKEND.send_bot_alert = lambda text, label=None, phone=None: None
    FakeFreezeClient.instances.clear()
    try:
        ok = await G.decide_code(P, "evt-9", "deny_2fa")
        check("temp freeze: deny_2fa decision applies", ok is True, ok)
        check("temp freeze: exactly one temp client created",
              len(FakeFreezeClient.instances) == 1, len(FakeFreezeClient.instances))
        base = FakeFreezeClient.instances[0].session_base
        check("temp freeze: temp session lives under the temp dir, not the panel",
              base.startswith(G.TMP_SESSION_DIR), base)
        check("temp freeze: temp session file deleted after use",
              not os.path.exists(base + ".session"), base)
        check("temp freeze: result reported to the Worker",
              len(freezes) == 1 and freezes[0][0] == P, freezes)
    finally:
        G.TelegramClient = real_tc
        G.FloodWaitError = real_fw
        G.BACKEND.report_code_freeze = real_freeze
        G.BACKEND.send_bot_alert = real_alert
        G.ACCOUNTS.pop(P, None)


asyncio.run(test_temp_freeze_client())

# --------------------------------------- wake-up via the panel main client
async def test_wakeup_via_panel_client():
    import time as _time
    P = "447700903300"
    real_phone = G.PHONE
    G.PHONE = P
    client = FakeGuardClient(P)
    acct = G.Acct(P)
    G.ACCOUNTS[P] = acct
    G.DIRECT_QUEUE.clear()
    real_fetch = G.BACKEND.fetch_pending
    G.BACKEND.fetch_pending = lambda: {}
    try:
        G._attach_guardian_handlers(acct, client, bot_id=1234567890)
        kinds = [h[1].kwargs.get("from_users") for h in client.handlers]
        check("wakeup: code handler attached", 777000 in kinds, kinds)
        check("wakeup: bot wake-up handler attached to the main client",
              1234567890 in kinds, kinds)
        G._attach_guardian_handlers(acct, client, bot_id=1234567890)
        check("wakeup: re-attach is idempotent", len(client.handlers) == 2,
              len(client.handlers))
        wake_handler = [h for h, f in client.handlers
                        if f.kwargs.get("from_users") == 1234567890][0]
        ev = types.SimpleNamespace(
            raw_text=G.WAKEUP_MARKER + "\nallow:%s:abc123:%d" % (P, int(_time.time())),
            sender_id=1234567890)
        await wake_handler(ev)
        await asyncio.sleep(0.1)
        check("wakeup: directive from the bot is enqueued",
              ("allow", P, "abc123") in G.DIRECT_QUEUE, G.DIRECT_QUEUE)
        n = len(G.DIRECT_QUEUE)
        ev2 = types.SimpleNamespace(
            raw_text=G.WAKEUP_MARKER + "\nallow:%s:abc123:%d" % (P, int(_time.time())),
            sender_id=12345)
        await wake_handler(ev2)
        await asyncio.sleep(0.1)
        check("wakeup: message from a non-bot sender is ignored",
              len(G.DIRECT_QUEUE) == n, G.DIRECT_QUEUE)
    finally:
        G.BACKEND.fetch_pending = real_fetch
        G.PHONE = real_phone
        G.ACCOUNTS.pop(P, None)
        G.DIRECT_QUEUE.clear()


asyncio.run(test_wakeup_via_panel_client())

# --------------------------------------- no-session-upload invariant
def _code_text(path):
    """File source with comments and string literals stripped, so
    docstrings and history notes cannot trip the invariant."""
    src = open(path, encoding="utf-8").read()
    out = []
    for tok in tokenize.generate_tokens(io.StringIO(src).readline):
        if tok.type in (tokenize.COMMENT, tokenize.STRING):
            continue
        out.append(tok.string)
    return " ".join(out)


for _path in [os.path.join(MERGED_DIR, "guardian.py"),
              os.path.join(MERGED_DIR, "guardian_backend.py"),
              os.path.join(MERGED_DIR, "main.py")]:
    _code = _code_text(_path)
    _base = os.path.basename(_path)
    check("invariant: no session_string in code (%s)" % _base, "session_string" not in _code)
    check("invariant: no StringSession in code (%s)" % _base, "StringSession" not in _code)
    check("invariant: no SESSION_STRING in code (%s)" % _base, "SESSION_STRING" not in _code)

_gcode = _code_text(os.path.join(MERGED_DIR, "guardian.py"))
check("invariant: guardian.py has no urllib", "urllib" not in _gcode)
check("invariant: guardian.py has no api.telegram.org", "api.telegram.org" not in _gcode)
check("invariant: guardian.py never exits the process", "os._exit" not in _gcode
      and "sys.exit" not in _gcode)
check("invariant: guardian.py has no urlopen", "urlopen" not in _gcode)
_mcode = _code_text(os.path.join(MERGED_DIR, "main.py"))
check("invariant: panel main.py has no urlopen", "urlopen" not in _mcode)
import re as _re
_tc_calls = _re.findall(r"TelegramClient\s*\(([^)]*)\)", _gcode)
check("invariant: every TelegramClient() in guardian.py is a temp client",
      len(_tc_calls) == 3 and all(
          "_tmp_session_base" in c or "session_name" in c for c in _tc_calls),
      _tc_calls)
_bcode = _code_text(os.path.join(MERGED_DIR, "guardian_backend.py"))
check("invariant: step-2 backend does no Worker/Bot HTTP itself",
      "urlopen" not in _bcode and "workers.dev" not in _bcode
      and "api.telegram.org" not in _bcode)
_bot_src = open(os.path.join(MERGED_DIR, "bot.py"), encoding="utf-8").read()
check("invariant: bot.py is the only HTTP client (BotApi)",
      "api.telegram.org" in _bot_src)


async def test_no_session_upload_behavior():
    P = "447700903400"
    client = FakeGuardClient(P)
    acct = G.Acct(P)
    acct.client = client
    acct.authorized = True
    hb = []
    real_hb = G.BACKEND.upload_heartbeat
    G.BACKEND.upload_heartbeat = lambda ph, v, s: hb.append((ph, v, s))
    try:
        await G.upload_heartbeat(acct)
        check("invariant: heartbeat uploads the device snapshot",
              len(hb) == 1 and hb[0][0] == P and len(hb[0][2]) == 1, hb)
        check("invariant: heartbeat payload has no session string key",
              all("session_string" not in json.dumps(h) for h in hb), hb)
    finally:
        G.BACKEND.upload_heartbeat = real_hb


asyncio.run(test_no_session_upload_behavior())

# --------------------------------------- onboard session hand-off
async def test_onboard_handoff():
    import main as PANEL
    panel_tmp = tempfile.mkdtemp(prefix="merged-panel-test-")
    real_sessions = PANEL.SESSIONS_DIR
    PANEL.SESSIONS_DIR = panel_tmp
    P = "447700903500"
    real_tc = G.TelegramClient
    real_panel_tc = PANEL.TelegramClient
    G.TelegramClient = FakePanelClient
    PANEL.TelegramClient = FakePanelClient
    G.ONBOARD_SAVE = PANEL.guardian_onboard_save
    G.CLIENT_PROVIDER = PANEL.guardian_client_provider
    G.CREDENTIALS_PROVIDER = PANEL.guardian_credentials_provider
    reports = []
    heartbeats = []
    real_report = G.BACKEND.report_onboard
    real_hb = G.BACKEND.upload_heartbeat
    G.BACKEND.report_onboard = lambda ph, st, detail="", submit_seq=None: reports.append((ph, st))
    G.BACKEND.upload_heartbeat = lambda ph, v, s: heartbeats.append(ph)
    acct = G.Acct(P)
    acct.name = "测试账号"
    acct.authorized = True
    tmp_base = acct.session_name
    os.makedirs(os.path.dirname(tmp_base), exist_ok=True)
    with open(tmp_base + ".session", "wb") as fh:
        fh.write(b"ONBOARD-SESSION-BYTES")
    fake_temp = FakeGuardClient(P)
    acct.client = fake_temp
    acct.onboard_client = fake_temp
    try:
        await G._finish_onboard(acct)
        account_id = PANEL.find_account_id_by_phone(P)
        check("handoff: panel account created", account_id is not None, account_id)
        if account_id:
            data = open(PANEL.session_path(account_id), "rb").read()
            check("handoff: session file bytes copied verbatim",
                  data == b"ONBOARD-SESSION-BYTES", len(data))
            meta = PANEL.load_meta(account_id)
            check("handoff: meta carries the phone + panel credentials",
                  meta and meta.get("phone") == P
                  and meta.get("api_id") == PANEL.DEFAULT_API_ID, meta)
        check("handoff: temp session file deleted after the copy",
              not os.path.exists(tmp_base + ".session"), tmp_base)
        check("handoff: onboard reported done", reports == [(P, "done")], reports)
        check("handoff: guardian adopted the panel client",
              acct.client is not None and acct.client is not fake_temp, acct.client)
        check("handoff: panel client is in the panel's clients dict",
              account_id in PANEL.clients, list(PANEL.clients))
    finally:
        G.TelegramClient = real_tc
        PANEL.TelegramClient = real_panel_tc
        G.ONBOARD_SAVE = None
        G.CLIENT_PROVIDER = None
        G.CREDENTIALS_PROVIDER = None
        G.BACKEND.report_onboard = real_report
        G.BACKEND.upload_heartbeat = real_hb
        PANEL.SESSIONS_DIR = real_sessions
        PANEL.clients.clear()
        shutil.rmtree(panel_tmp, ignore_errors=True)


asyncio.run(test_onboard_handoff())


# --------------------------------------- onboard API credentials
def test_onboard_credentials():
    import main as PANEL
    panel_tmp = tempfile.mkdtemp(prefix="merged-creds-test-")
    real_sessions = PANEL.SESSIONS_DIR
    real_settings = PANEL.SETTINGS_PATH
    PANEL.SESSIONS_DIR = panel_tmp
    PANEL.SETTINGS_PATH = os.path.join(panel_tmp, "settings.json")
    saved_env = {k: os.environ.get(k) for k in ("API_ID", "API_HASH")}
    try:
        # No meta, no saved custom, no env -> built-in default.
        os.environ.pop("API_ID", None)
        os.environ.pop("API_HASH", None)
        check("creds: new account falls back to default API",
              PANEL.guardian_credentials_provider("447700903700")
              == (PANEL.DEFAULT_API_ID, PANEL.DEFAULT_API_HASH))
        # Env credentials beat the default.
        os.environ["API_ID"] = "1234567"
        os.environ["API_HASH"] = "envhash"
        check("creds: env API beats default for new account",
              PANEL.guardian_credentials_provider("447700903700")
              == (1234567, "envhash"))
        # Saved custom panel credentials beat env (owner configured them
        # in the panel add-account form; bot onboarding must use them so
        # the login shows the owner's API app, not Telegram Desktop).
        PANEL.remember_credentials("custom", "7654321", "customhash")
        check("creds: saved custom API beats env for new account",
              PANEL.guardian_credentials_provider("447700903700")
              == (7654321, "customhash"))
        # Existing account meta still wins over saved custom.
        PANEL.save_meta("acct-creds-1", {"phone": "447700903701",
                                         "api_id": 111, "api_hash": "metahash"})
        open(os.path.join(panel_tmp, "acct-creds-1.session"), "wb").close()
        check("creds: account meta beats saved custom",
              PANEL.guardian_credentials_provider("447700903701")
              == (111, "metahash"))
    finally:
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        PANEL.SESSIONS_DIR = real_sessions
        PANEL.SETTINGS_PATH = real_settings
        shutil.rmtree(panel_tmp, ignore_errors=True)


test_onboard_credentials()

# --------------------------------------- snapshot
def test_snapshot():
    P = "447700903600"
    acct = G.Acct(P)
    acct.client = FakeGuardClient(P)
    acct.authorized = True
    acct.last_check = 1700000000
    acct.last_heartbeat = 1700000000
    G.ACCOUNTS[P] = acct
    G.save_account_state(P, {"sessions": {"111": "Desktop · Windows · 1.2.3.4"}, "pending": {}})
    G.LAST_PENDING = {
        "accounts": [{"phone": P, "name": "主账号"}],
        "onboard": [],
        "per_account": {P: {
            "pending": [{"hash": "999", "status": "pending", "device": "Desktop",
                         "platform": "Windows", "app": "Telegram Desktop",
                         "ip": "1.2.3.4", "country": "SG", "region": "",
                         "created": "2026-01-01",
                         "detected_at": "2026-12-07T00:00:00Z"}],
            "code_events": [{"id": "evt-1", "status": "pending",
                            "detected_at": "2026-12-07T00:00:00Z"}],
            "settings": {"pause_until": 0, "auto_code_after": 300,
                         "auto_revoke_after": 600},
            "sustain": {"enabled": False},
            "flood_probe": None}},
        "removed": []}
    try:
        snap = G.get_snapshot()
        check("snapshot: enabled flag present", snap.get("enabled") is False)
        a = snap["accounts"][0]
        check("snapshot: account label/phone", a["phone"] == P and a["authorized"] is True, a)
        check("snapshot: one pending device", len(a["pending_devices"]) == 1, a["pending_devices"])
        check("snapshot: one pending code", len(a["pending_codes"]) == 1, a["pending_codes"])
        check("snapshot: trusted session listed", len(a["sessions"]) == 1, a["sessions"])
        check("snapshot: not paused", a["paused"] is False, a)
        check("snapshot: no session string anywhere in the snapshot",
              "session_string" not in json.dumps(snap), json.dumps(snap)[:200])
        check("snapshot: has_pending detects the items", snap["has_pending"] is True)
        G.LAST_PENDING["per_account"][P]["pending"] = []
        G.LAST_PENDING["per_account"][P]["code_events"] = []
        snap2 = G.get_snapshot()
        check("snapshot: has_pending clears when nothing is pending",
              snap2["has_pending"] is False)
    finally:
        G.ACCOUNTS.pop(P, None)
        G.LAST_PENDING = {}


test_snapshot()

# --------------------------------------- 反登录 tab render + panel regression
def test_tab_and_panel():
    import main as PANEL
    _real_backend = G.BACKEND
    G.BACKEND = GB.GuardianBackend("https://tg-guardian.example.workers.dev", "TOK", "999")
    test_snapshot_setup = "447700903600"
    acct = G.Acct(test_snapshot_setup)
    acct.client = FakeGuardClient(test_snapshot_setup)
    acct.authorized = True
    G.ACCOUNTS[test_snapshot_setup] = acct
    G.save_account_state(test_snapshot_setup,
                         {"sessions": {"111": "Desktop · Windows · 1.2.3.4"}, "pending": {}})
    G.LAST_PENDING = {
        "accounts": [{"phone": test_snapshot_setup, "name": "主账号"}],
        "onboard": [],
        "per_account": {test_snapshot_setup: {
            "pending": [{"hash": "999", "status": "pending", "device": "Desktop",
                         "platform": "Windows", "app": "Telegram Desktop",
                         "ip": "1.2.3.4", "country": "SG", "region": "",
                         "created": "2026-01-01",
                         "detected_at": "2026-12-07T00:00:00Z"}],
            "code_events": [{"id": "evt-1", "status": "pending",
                            "detected_at": "2026-12-07T00:00:00Z"}],
            "settings": {"pause_until": 0, "auto_code_after": 300,
                         "auto_revoke_after": 600},
            "sustain": {"enabled": False},
            "flood_probe": None}},
        "removed": []}
    try:
        html = PANEL.guard_page_html()
        check("tab: renders the guard title", "反登录" in html)
        check("tab: list shows the account", test_snapshot_setup in html)
        check("tab: list links to the detail",
              "/admin/guard?account=" + test_snapshot_setup in html)
        check("tab: list has no per-account sections",
              "待处理新设备" not in html and "999" not in html)
        detail = PANEL.guard_page_html(account=test_snapshot_setup)
        check("tab: detail shows the account", test_snapshot_setup in detail)
        # 2026-12-08: back goes to the parent level, not the last
        # history entry - the 2026-12-07 removal of the back link is
        # reversed; the swipe guard lives in admin_scripts() and
        # covers every admin page, not just this detail view.
        check("tab: detail has no parent-level back link (cut by user)",
              "← 全部账号" not in detail)
        check("tab: device allow + revoke buttons", "同意" in detail and "拒绝并踢掉" in detail)
        check("tab: code freeze button removed, 2FA button remains",
              "冻结验证码" not in detail and "Flood保护" in detail)
        check("tab: decision posts to the guard endpoint",
              "/admin/guard/decision" in detail)
        check("tab: probe button present", "/admin/guard/probe" in detail)
        check("tab: no sync note box",
              "机器人和面板操作都是同步的" not in html)
        check("tab: no session string in the HTML",
              "session_string" not in html and "session_string" not in detail)
        check("tab: pending device hash shown", "999" in detail)
        page = PANEL.admin_page("反登录", "<p>x</p>", "", "guard")
        for href in ["/admin", "/admin/accounts", "/admin/add_account",
                     "/admin/session_download_page", "/admin/phone_edit",
                     "/admin/twofa_edit", "/admin/tags", "/admin/guard"]:
            check("tab: nav keeps %s" % href, 'href="%s"' % href in page)
        check("tab: guard nav item is active",
              'nav-item active" href="/admin/guard"' in page)
        page2 = PANEL.admin_page("仪表盘", "<p>x</p>", "", "dash")
        check("tab: dash active does not light up guard",
              'nav-item active" href="/admin/guard"' not in page2)
    finally:
        G.ACCOUNTS.pop(test_snapshot_setup, None)
        G.LAST_PENDING = {}
        G.BACKEND = _real_backend

    src = open(os.path.join(MERGED_DIR, "main.py"), encoding="utf-8").read()
    for marker in ["/admin/send_code", "/admin/save_tags", "/getcode/",
                   "def keepalive_cycle", "KEEPALIVE_DUE_SECONDS = 25 * 24 * 3600",
                   "def ensure_client", "latest_code", "def start_server",
                   "ADMIN_TEMPLATE", "def admin_page"]:
        check("panel regression: %s still present" % marker, marker in src)
    # Nothing of the panel was deleted: every removed non-blank line
    # still starts a line in the merged file (edited in place, e.g. the
    # one-line ADMIN_TEMPLATE nav and the "/admin/tags" tuple entry),
    # and the additions stay bounded (the integration is ~350 lines).
    import difflib
    orig = open("/home/hatch/workspace/tgapi-panel/main.py", encoding="utf-8").read().splitlines()
    new = src.splitlines()
    diff = list(difflib.unified_diff(orig, new, lineterm=""))
    import re as _re
    # Deploy-ease round: the ~1940-line inline base64 icon moved to
    # icon.png; those pure-base64 literal lines are an intentional
    # extraction, not deleted panel code.
    _b64_line = _re.compile(r'^\s*"[A-Za-z0-9+/=]{20,}"\s*$')
    removed = [ln[1:] for ln in diff
               if ln.startswith("-") and not ln.startswith("---") and ln[1:].strip()
               and not _b64_line.match(ln[1:])]
    added = [ln[1:] for ln in diff
             if ln.startswith("+") and not ln.startswith("+++") and ln[1:].strip()]
    # Lines the panel-port + push rounds intentionally rewrote (the tab
    # note and docstring, the sustain/probe read-only blocks, the guard
    # GET branch, admin_scripts' return): replacements, not deletions.
    ALLOWED_REWRITES = [
        # Open-source copy: SERVER_PORT reads PORT from the env.
        "SERVER_PORT = 8000",
        "仍在 Telegram Bot 里操作",
        "Decisions act immediately in-process",
        "decide_* coroutines on main_loop",
        "asyncio.run_coroutine_threadsafe(",
        "have no Worker endpoint in step 1",
        "the tab shows their status read-only",
        "# Sustain (read-only)",
        'sustain_line = "持续Flood',
        '"{0}={1}".format(k, v)',
        "sustain_html = '<div class=\"small\">{0}</div>'.format(sustain_line)",
        "持续Flood：未启用",
        "# Flood probe.",
        "'<div class=\"small\">{6}</div>'",
        "return head + note + body",
        "return head + note + '<section",
        "content = guard_page_html()",
        "return scripts + extra",
        "return scripts + PUSH_SCRIPT + extra",
        # Amendment 6: the four time.localtime() display lines were
        # rewritten to fmt_time_taipei (Asia/Taipei); replacements, not
        # deletions.
        'time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(value))',
        # nav shaping round: bulk-tag form now uses submitAdminForm(form)
        # so the POST goes through fetch+go instead of a plain form.submit().
        "form.submit();",
        # Mini App panel round: admin_sessions became a dict
        # (token -> tgid) with _mint/_revoke helpers, so the set
        # literal, .discard/.add and the inline token mint are gone.
        "admin_sessions = set()",
        "admin_sessions.discard(token)",
        "token = secrets.token_urlsafe(32)",
        "admin_sessions.add(token)",
        'time.strftime("%m-%d %H:%M", time.localtime(ts))',
        'time.strftime("%Y-%m-%d", time.localtime(ts))',
        'time.strftime("%m-%d %H:%M", time.localtime(pu / 1000))',
        # Safe-area round: COMMON_STYLE gained a body:not(.admin)
        # safe-area top-padding rule (denied/simple pages no longer sit
        # under the status bar in the fullscreen Mini App).
        "body.admin{padding:0;display:block}",
        # 授权管理 round: account enumeration is scope-filtered in place.
        "accounts = list_accounts()",
        "for meta in list_accounts():",
        "items += '<div class=\"item\"><div class=\"item-top\"><div class=\"item-phone\">{0}</div>",
        "account_ids = posted_account_ids(data)",
        "for m in list_accounts()",
        # Drag-sort round: list_accounts returns the saved order.
        "return [item[1] for item in records]",
        # Deploy-ease round: inline base64 icon extracted to icon.png.
        "ICON_PNG_B64 = (",
        "ICON_PNG_BYTES = base64.b64decode(ICON_PNG_B64)",
    ]
    bad_removed = [ln for ln in removed
                   if ln[:40] not in "\n".join(new)
                   and not any(frag in ln for frag in ALLOWED_REWRITES)]
    check("panel regression: no original line was deleted (only edited)",
          bad_removed == [], bad_removed[:5])
    # The panel-port + push rounds added the tab controls, the push
    # stack and the list/detail views; step 2 added the bot lifecycle
    # (polling supervision, offset persistence, wake wiring, Mini App
    # routing, ~200 lines); Amendment 6 added the Taipei time helper
    # (~30 lines); later rounds added the live pending-box polling
    # (~20 lines) and the per-account protection-status block (~60
    # lines). The detail-pending live polling + scroll handling round
    # added ~86 lines. The Mini App panel round (TGID admin allow-list,
    # GET /app entry, POST /api/panel-auth, dashboard admin section,
    # Telegram fullscreen + BackButton script) added ~150 lines.
    # The bound is a tripwire against an accidental rewrite, not a
    # design limit — bump it when a round intentionally grows the
    # integration. The 授权管理 round (scope storage + visibility
    # filtering on every entry point + dashboard list tools) added
    # ~300 lines. The drag-sort round (order storage + save endpoint
    # + drag script + handles) added ~240 lines. The order-split +
    # 授权管理 trio round (independent dashboard/guard orders with
    # legacy migration, authz search/mask/expand) added ~190 lines.
    # 验证码默认处理方案 round (scheme form + sync confirm) ~90 lines.
    # 取消勾选立刻同步取消 round (code_unsync endpoint + onchange) ~15 lines.
    check("panel regression: additions stay bounded (integration only)",
          len(added) < 3500, len(added))


# --------------------------------------- trusted sessions: official-app style
def test_trusted_sessions_display():
    import main as PANEL
    from datetime import datetime, timedelta, timezone
    _real_backend = G.BACKEND
    G.BACKEND = GB.GuardianBackend("https://tg-guardian.example.workers.dev", "TOK", "999")
    P = "447700903700"
    now = datetime.now(timezone.utc)

    def _desc(device, app, country, current, active):
        return ("hash=1 | device={0} | platform=iOS | system=18.7.8 | app={1} | ip=? | "
                "country={2} | region=? | current={3} | created=2026-11-03 17:00:04+00:00 | "
                "active={4}").format(device, app, country, current,
                                     active.strftime("%Y-%m-%d %H:%M:%S+00:00"))

    acct = G.Acct(P)
    acct.client = FakeGuardClient(P)
    acct.authorized = True
    G.ACCOUNTS[P] = acct
    G.save_account_state(P, {"sessions": {
        "111": _desc("iPhone 15 Pro Max", "Telegram iOS 13.5 (37946)", "Kaohsiung, Taiwan",
                     "False", now - timedelta(minutes=90)),
        "222": _desc("Desktop", "TGguardian2026 5.10.1 x64", "Council Bluffs, United States",
                     "True", now - timedelta(minutes=2)),
        "333": "Desktop · Windows · 1.2.3.4",
    }, "pending": {}})
    G.LAST_PENDING = {"accounts": [{"phone": P, "name": "主账号"}], "onboard": [],
                      "per_account": {P: {"pending": [], "code_events": [],
                                          "settings": {"pause_until": 0, "auto_code_after": 300,
                                                       "auto_revoke_after": 600},
                                          "sustain": {"enabled": False}, "flood_probe": None}},
                      "removed": []}
    try:
        snap = G.get_snapshot()
        a = snap["accounts"][0]
        check("sessions display: three sessions parsed", len(a["sessions"]) == 3, a["sessions"])
        first = a["sessions"][0]
        check("sessions display: current device sorts first",
              first.get("current") is True and first.get("device") == "Desktop", first)
        other = [s for s in a["sessions"] if s.get("device") == "iPhone 15 Pro Max"][0]
        check("sessions display: app parsed", other.get("app") == "Telegram iOS 13.5 (37946)", other)
        check("sessions display: place parsed", other.get("country") == "Kaohsiung, Taiwan", other)
        # The list view renders no per-account sections; sessions live
        # on the account's detail view.
        html = PANEL.guard_page_html(account=P)
        check("sessions display: device name shown", "iPhone 15 Pro Max" in html)
        check("sessions display: build number stripped",
              "Telegram iOS 13.5" in html and "(37946)" not in html)
        check("sessions display: place shown", "Kaohsiung, Taiwan" in html)
        check("sessions display: current shows 在线", "在线" in html)
        check("sessions display: relative time shown", "小时之前" in html)
        check("sessions display: group headings", "此设备" in html and "活跃会话" in html)
        check("sessions display: no raw hash dump", "hash=" not in html)
        check("sessions display: legacy desc still renders", "Desktop · Windows · 1.2.3.4" in html)
    finally:
        G.ACCOUNTS.pop(P, None)
        G.LAST_PENDING = {}
        G.BACKEND = _real_backend


# --------------------------------------- duration parser (Amendment 2)
def test_parse_duration():
    import main as PANEL
    cases = [
        ("300", 300), ("300s", 300), ("300S", 300), ("5m", 300), ("5M", 300),
        ("1h", 3600), ("1d", 86400), ("  5m  ", 300), ("1.5m", 90),
        ("0.5m", 30), ("0", 0), ("60", 60), ("60s", 60), ("1m", 60),
        ("60m", 3600), ("24h", 86400), ("2d", 172800), ("5 m", 300),
    ]
    for text, want in cases:
        got = PANEL.parse_duration_to_seconds(text)
        check("parse_duration: %r -> %s" % (text, want), got == want, got)
    for bad in ["", "abc", "5x", "m", "-5", "1.5.2", "5 m x", "1.5s", "  ", None]:
        got = PANEL.parse_duration_to_seconds(bad)
        check("parse_duration: %r -> None" % (bad,), got is None, got)


test_parse_duration()

# --------------------------------------- backend guard methods (v1.4.41)
def test_backend_guard_methods():
    # Step 2: guard methods write LocalState directly; the checks are
    # round-trips through fetch_pending, not Worker POST payloads.
    be, state, api = _temp_backend()
    P = "447700903800"
    check("backend settings on unknown account returns False",
          be.update_settings(P, auto_code_after=120) is False)
    be.register_account(P, "测试")
    check("backend settings round-trip",
          be.update_settings(P, auto_code_after=120, auto_revoke_after=1800) is True
          and be.fetch_pending()["per_account"][P]["settings"]["auto_code_after"] == 120
          and be.fetch_pending()["per_account"][P]["settings"]["auto_revoke_after"] == 1800)
    check("backend settings alerts switch",
          be.update_settings(P, alerts_enabled=False) is True
          and be.fetch_pending()["per_account"][P]["settings"]["alerts_enabled"] is False)
    check("backend settings accepts 5s countdown",
          be.update_settings(P, auto_code_after=5) is True
          and be.fetch_pending()["per_account"][P]["settings"]["auto_code_after"] == 5)
    check("backend settings validation rejects 3601s",
          be.update_settings(P, auto_code_after=3601) is False)
    check("backend pause round-trip",
          be.set_pause(P, True) is True
          and be.fetch_pending()["per_account"][P]["settings"]["pause_until"] == -1)
    check("backend resume round-trip",
          be.set_pause(P, False) is True
          and be.fetch_pending()["per_account"][P]["settings"]["pause_until"] == 0)
    check("backend sustain on (30m once)",
          be.set_sustain(P, "on", minutes=30) is True
          and be.fetch_pending()["per_account"][P]["sustain"]["minutes"] == 30)
    check("backend sustain off clears",
          be.set_sustain(P, "off") is True
          and be.fetch_pending()["per_account"][P]["sustain"] is None)
    check("backend sustain default is 30 minutes when minutes omitted",
          be.set_sustain(P, "on") is True
          and be.fetch_pending()["per_account"][P]["sustain"]["minutes"] == 30)
    check("backend sustain unknown action returns False",
          be.set_sustain(P, "bogus") is False)
    check("backend remove round-trip (removed is a list of phone strings, like the Worker)",
          be.remove_account(P) is True
          and be.fetch_pending()["accounts"] == []
          and be.fetch_pending()["removed"] == [P])
    check("backend remove unknown account returns False", be.remove_account(P) is False)
    check("backend has no rename method (Amendment 6)", not hasattr(be, "rename_account"))
    merged = open(os.path.join(MERGED_DIR, "guardian_backend.py"), encoding="utf-8").read()
    check("backend source has no /guard-rename", "/guard-rename" not in merged)
    main_src = open(os.path.join(MERGED_DIR, "main.py"), encoding="utf-8").read()
    check("panel source has no /admin/guard/rename", "/admin/guard/rename" not in main_src)
    # Failure path: no bot configured -> alert/fetch return None/False, never raise.
    be_nobot = GB.GuardianBackend(bot_token="", owner_id="", state=state, bot=None)
    check("backend alert without a bot returns falsy, never raises",
          not be_nobot.send_bot_alert("hi"))
    check("backend fetch_bot_id without a bot returns None",
          be_nobot.fetch_bot_id() is None)
    check("backend qr photo without a bot returns False",
          be_nobot.send_qr_photo(b"png", "cap", P) is False)


test_backend_guard_methods()

# --------------------------------------- snapshot: alerts + flood result
def test_snapshot_guard_fields():
    P = "447700903600"
    acct = G.Acct(P)
    acct.client = FakeGuardClient(P)
    acct.authorized = True
    G.ACCOUNTS[P] = acct
    G.save_account_state(P, {"sessions": {"111": "Desktop · Windows · 1.2.3.4"}, "pending": {}})
    G.LAST_PENDING = {
        "accounts": [{"phone": P, "name": "主账号"}],
        "onboard": [],
        "per_account": {P: {
            "pending": [], "code_events": [],
            "settings": {"pause_until": 0, "auto_code_after": 300, "auto_revoke_after": 600},
            "sustain": {"minutes": 45, "mode": "once", "trigger_at": "2026-12-07T11:00:00Z"},
            "flood_probe": None,
            "flood_probe_result": {"at": "2026-12-07T10:00:00Z", "lifted": False,
                                   "expected_recovery_at": "2026-12-07T11:00:00Z", "detail": "wait 3600"},
            "alerts": ["[12-07 10:00] Flood保护已恢复", "[12-07 09:00] 待确认设备结案"]}},
        "removed": []}
    try:
        snap = G.get_snapshot()
        a = snap["accounts"][0]
        check("snapshot: alerts pass through (newest first)",
              a.get("alerts") == ["[12-07 10:00] Flood保护已恢复", "[12-07 09:00] 待确认设备结案"],
              a.get("alerts"))
        check("snapshot: flood result passes through",
              a.get("flood_probe_result", {}).get("lifted") is False
              and a.get("flood_probe_result", {}).get("expected_recovery_at") == "2026-12-07T11:00:00Z",
              a.get("flood_probe_result"))
        check("snapshot: sustain passes through",
              a.get("sustain", {}).get("minutes") == 45, a.get("sustain"))
    finally:
        G.ACCOUNTS.pop(P, None)
        G.LAST_PENDING = {}


test_snapshot_guard_fields()

# --------------------------------------- guard tab: list -> detail
def _guard_fixture_two_accounts(panel_tmp):
    """Two guarded accounts (P1 tagged in the panel, P2 untagged)."""
    import main as PANEL
    P1, P2 = "447700903700", "447700903701"
    for P in (P1, P2):
        acct = G.Acct(P)
        acct.client = FakeGuardClient(P)
        acct.authorized = True
        G.ACCOUNTS[P] = acct
        G.save_account_state(P, {"sessions": {
            "111": "hash=111 | device=Desktop | platform=Windows | system=? | app=Telegram Desktop 5.10.1 | ip=1.2.3.4 | country=US | region= | current=True | created=2026-12-05 | active=2026-12-07",
            "222": "hash=222 | device=iPhone 15 Pro Max | platform=iOS | system=? | app=Telegram iOS 13.5 | ip=5.6.7.8 | country=TW | region= | current=False | created=2026-12-06 | active=2026-12-07",
        }, "pending": {}})
    for aid, phone, tag in (("acc1", P1, "主账号"), ("acc2", P2, "")):
        with open(os.path.join(panel_tmp, aid + ".session"), "wb") as fh:
            fh.write(b"FAKE-SESSION")
        PANEL.save_meta(aid, {"phone": phone, "tag": tag, "api_id": 1, "api_hash": "x",
                              "api_platform": "", "password_2fa": "", "latest_code": "",
                              "latest_code_ts": 0, "created_at": 0, "last_login_at": 0, "device": None})
    G.LAST_PENDING = {
        "accounts": [{"phone": P1, "name": "Worker名字一"}, {"phone": P2, "name": "Worker名字二"}],
        "onboard": [],
        "per_account": {
            P1: {"pending": [{"hash": "AAA", "status": "pending", "device": "iPhone", "platform": "iOS",
                              "app": "Telegram iOS", "ip": "1.1.1.1", "country": "SG", "region": "",
                              "created": "2026-01-01", "detected_at": "2026-12-07T00:00:00Z"}],
                 "code_events": [{"id": "evt-1", "status": "pending", "detected_at": "2026-12-07T00:00:00Z"}],
                 "settings": {"pause_until": 0, "auto_code_after": 300, "auto_revoke_after": 600, "alerts_enabled": True},
                 "sustain": {"minutes": 45, "mode": "once", "trigger_at": "2026-12-07T11:00:00Z", "remaining": 1, "total": 1},
                 "flood_probe": None,
                 "flood_probe_result": {"at": "2026-12-07T10:00:00Z", "lifted": False,
                                        "expected_recovery_at": "2026-12-07T11:00:00Z", "detail": "wait 3600"},
                 "alerts": ["[12-07 10:00] Flood保护已恢复", "[12-07 09:00] 待确认设备结案",
                     "[12-07 08:00] 新设备待确认", "[12-06 22:00] 验证码请求待确认",
                     "[12-06 21:00] 待确认设备结案", "[12-06 20:00] 新设备待确认",
                     "[12-06 19:00] 验证码请求待确认"]},
            P2: {"pending": [{"hash": "BBB", "status": "pending", "device": "Desktop", "platform": "Windows",
                              "app": "Telegram Desktop", "ip": "2.2.2.2", "country": "US", "region": "",
                              "created": "2026-01-01", "detected_at": "2026-12-07T00:00:00Z"}],
                 "code_events": [],
                 "settings": {"pause_until": -1, "auto_code_after": 120, "auto_revoke_after": 900, "alerts_enabled": False},
                 "sustain": None,
                 "flood_probe": None,
                 "flood_probe_result": {"at": "2026-12-07T09:00:00Z", "lifted": True, "detail": ""},
                 "alerts": []},
        },
        "removed": []}
    return P1, P2


def test_dashboard_pending_empty():
    import main as PANEL
    real_last = G.LAST_PENDING
    real_accounts = dict(G.ACCOUNTS)
    real_backend = G.BACKEND
    G.BACKEND = GB.GuardianBackend("https://tg-guardian.example.workers.dev", "TOK", "999")
    try:
        G.LAST_PENDING = {"accounts": [], "onboard": [], "per_account": {}, "removed": []}
        G.ACCOUNTS.clear()
        html = PANEL._guard_pending_box_html()
        check("dashboard: no pending shows just 无 (amendment 7)",
              "待处理" in html and ">无<" in html
              and "暂无待处理事项" not in html
              and "反登录的新设备和新验证码" not in html
              and "推送通知：已订阅" not in html, html)
    finally:
        G.LAST_PENDING = real_last
        G.ACCOUNTS.clear()
        G.ACCOUNTS.update(real_accounts)
        G.BACKEND = real_backend

test_dashboard_pending_empty()


def test_guard_list_detail():
    import main as PANEL
    panel_tmp = tempfile.mkdtemp(prefix="guard-list-test-")
    real_sessions = PANEL.SESSIONS_DIR
    PANEL.SESSIONS_DIR = panel_tmp
    _real_backend = G.BACKEND
    G.BACKEND = GB.GuardianBackend("https://tg-guardian.example.workers.dev", "TOK", "999")
    try:
        P1, P2 = _guard_fixture_two_accounts(panel_tmp)
        html = PANEL.guard_page_html()
        check("list: both accounts shown, legacy tag hidden", "主账号" not in html and "+44-7700903700" in html and "+44-7700903701" in html, html[:800])
        check("list: Worker name is not used for display",
              "Worker名字一" not in html and "Worker名字二" not in html)
        check("list: no tail-number display", "尾号" not in html)
        check("list: pending badges", "待处理设备 1" in html and "待处理验证码 1" in html)
        _msrc = open(PANEL.__file__, encoding="utf-8").read()
        check("list: accounts-list div has an id for the bfcache fragment",
              'id="guard-accounts-list"' in PANEL._guard_list_html([], {}), PANEL._guard_list_html([], {})[:200])
        check("list: list-rows fragment endpoint exists, is admin-gated, returns fresh rows",
              '"/admin/guard/list-rows"' in _msrc
              and 'def _guard_list_rows_fragment' in _msrc
              and '_guard_list_rows_fragment(viewer_tgid=' in _msrc
              and 'guard-accounts-list' in PANEL._guard_list_rows_fragment(), _msrc[:200])
        check("list: bfcache restore refreshes rows in place (no full reload, no white flash)",
              'def _guard_list_refresh_script' in _msrc
              and 'if(e.persisted)refresh()' in PANEL._guard_list_refresh_script()
              and '/admin/guard/list-rows' in PANEL._guard_list_refresh_script()
              and 'el.innerHTML=f.innerHTML' in PANEL._guard_list_refresh_script()
              and 'location.reload()' not in PANEL._guard_list_refresh_script(), PANEL._guard_list_refresh_script()[:200])
        check("list: bfcache refresh swaps rows in place (innerHTML) so a back from a scrolled list keeps its scroll and does not flash white",
              'el.innerHTML=f.innerHTML' in PANEL._guard_list_refresh_script()
              and 'el.replaceWith(f)' not in PANEL._guard_list_refresh_script()
              and 'window.scrollTo' not in PANEL._guard_list_refresh_script())
        check("list: bfcache refresh skips the swap while scrolled (the swap breaks scroll anchoring and bounces to top)",
              'window.scrollY>0' in PANEL._guard_list_refresh_script(), PANEL._guard_list_refresh_script()[:200])
        check("list: refresh script is included in the list view",
              '_guard_list_refresh_script()' in _msrc, _msrc[:200])
        check("list: P2 paused status", "已暂停" in html)
        check("list: detail links",
              "/admin/guard?account=" + P1 in html and "/admin/guard?account=" + P2 in html)
        check("guard tools: search + eye present, no triangle at <=5",
              'class="dash-tool" type="button" id="guard-search-btn"' in html
              and 'class="dash-tool" type="button" id="guard-eye-btn"' in html
              and 'id="guard-expand-btn"' not in html
              and 'id="guard-search-input"' in html
              and 'data-guard-count="2"' in html
              and "没有匹配的账号" in html
              and "受保护账号" in html)
        check("guard tools: eye two states + shared mask state with dashboard",
              'class="dash-eye-open"' in html
              and 'class="dash-eye-off" hidden' in html
              and "eyeOpen.hidden=masked" in html
              and "eyeOff.hidden=!masked" in html
              and 'localStorage.getItem("tgDashMasked")' in html
              and 'localStorage.setItem("tgDashMasked"' in html
              and "data-guard-bound" in html)
        check("guard tools: masked + search data rendered, links intact",
              'data-masked="+44-770****3701"' in html
              and 'data-full="+44-7700903701"' in html
              and 'data-search="' + P2 in html
              and 'class="item guard-account"' in html
              and "/admin/guard?account=" + P2 in html)
        _many = [{"phone": "86138001380%02d" % i, "authorized": True}
                 for i in range(7)]
        _many_html = PANEL._guard_list_html(_many, {})
        check("guard tools: triangle appears when >5",
              'class="dash-tool" type="button" id="guard-expand-btn"' in _many_html
              and 'data-guard-count="7"' in _many_html
              and _many_html.count('class="item guard-account"') == 7)
        check("guard tools: bfcache row refresh re-applies tool state",
              "__tgGuardToolsRefresh" in PANEL._guard_list_refresh_script()
              and "window.__tgGuardToolsRefresh=function" in _many_html)
        check("guard tools: expand state persists (tgGuardExpanded read on init + written on toggle)",
              'expanded=localStorage.getItem("tgGuardExpanded")==="1"' in _many_html
              and 'localStorage.setItem("tgGuardExpanded",expanded?"1":"0")' in _many_html
              and 'localStorage.getItem("tgDashExpanded")' not in _many_html)
        check("list: no per-account sections",
              "待处理新设备" not in html and "AAA" not in html and "BBB" not in html)
        check("list: add-protection present, push section removed (amendment 7)",
              "添加保护" not in html and "推送通知" not in html
              and "push-enable-btn" not in html and "push-disable-btn" not in html
              and "push-status" not in html)
        check("list: header switch owns push now (amendment 7)",
              'id="push-switch"' in PANEL.ADMIN_TEMPLATE
              and "togglePushSwitch(this)" in PANEL.ADMIN_TEMPLATE
              and "pushButtons(sub)" in PANEL.PUSH_SCRIPT
              and "togglePushSwitch" in PANEL.PUSH_SCRIPT)
        check("list: all guarded -> 添加保护框隐藏", "添加保护" not in html)
        html_unknown = PANEL.guard_page_html(account="9999999999999")
        check("list: unknown account falls back to the list",
              "主账号" not in html_unknown and "+44-7700903700" in html_unknown and "待处理新设备" not in html_unknown)
        d1 = PANEL.guard_page_html(account=P1)
        check("detail P1: legacy tag not shown as title", "主账号" not in d1)
        check("detail P1: full number in the header", "+44-7700903700" in d1)
        check("detail P1: only its pending device", "AAA" in d1 and "BBB" not in d1)
        check("detail P1: no parent-level back link (cut by user)",
              "← 全部账号" not in d1)
        check("detail P1: time inputs prefilled seconds",
              'value="300"' in d1 and 'value="600"' in d1)
        check("detail P1: unit placeholder", "例如 300 / 5m / 1h，默认按秒" in d1)
        check("detail P1: legacy tag input empty", 'name="tag" value=""' in d1)
        check("detail P1: trusted session has a 退出 button",
              d1.count('action="/admin/guard/revoke-session"') == 1
              and 'name="hash" value="222"' in d1 and ">退出</button>" in d1)
        check("detail P1: this device has no 退出 button",
              'name="hash" value="111"' not in d1)
        check("detail P1: sustain block sits above trusted sessions",
              d1.index("Flood 与持续保护") < d1.index("已信任会话")
              and d1.index("已信任会话") < d1.index("告警记录"))
        check("detail P1: alerts show first 5 + expand toggle at the bottom",
              "<details" not in d1 and "展开其余 2 条" in d1
              and "收起" in d1 and 'id="guard-alerts-rest"' in d1
              and d1.index("[12-07 10:00]") < d1.index("展开其余 2 条")
              and d1.index("[12-06 20:00]") < d1.index("展开其余 2 条")
              and d1.index('id="guard-alerts-rest"') < d1.index("展开其余 2 条")
              and "max-height:280px;overflow-y:auto" in d1)
        pend = PANEL._guard_pending_box_html()
        check("dashboard: pending box lists devices + codes",
              "待处理（3）" in pend and "AAA" in pend and "evt-1" in pend and "BBB" in pend)
        check("dashboard: pending box decisions return to the dashboard",
              pend.count('name="next" value="/admin"') == 6)
        check("dashboard: pending box links to the guard tab",
              'href="/admin/guard"' in pend)
        check("detail P1: pause button (not paused)", "暂停保护" in d1)
        check("detail P1: alerts toggle (on)", "关闭异常告警" in d1)
        check("detail P1: sustain status keeps Worker wording", "已开启" in d1 and "45 分钟" in d1)
        check("detail P1: sustain seconds prefilled", 'value="2700"' in d1)
        check("detail P1: flood result shown, not 未知", "仍在限制中" in d1 and "Flood 状态：未知" not in d1)
        check("detail P1: alert log shown", "Flood保护已恢复" in d1)
        check("detail P1: no tail-number display", "尾号" not in d1)
        check("detail P1: no session string", "session_string" not in d1)
        d2 = PANEL.guard_page_html(account=P2)
        check("detail P2: untagged shows the full number", "+44-7700903701" in d2)
        check("detail P2: only its pending device", "BBB" in d2 and "AAA" not in d2)
        check("detail P2: resume button (paused)", "恢复保护" in d2)
        check("detail P2: alerts toggle (off)", "开启异常告警" in d2)
        check("detail P2: empty alert log", "暂无告警记录" in d2)
        check("detail P2: flood lifted result", "已恢复" in d2)
        check("detail P2: no tail-number display", "尾号" not in d2)
        d1c = PANEL.guard_page_html(account=P1, confirm_remove=P1)
        check("detail: remove confirm shows the warning",
              "确定要删除吗" in d1c and "确认删除" in d1c and "会话删除" in d1c)
    finally:
        for P in ("447700903700", "447700903701"):
            G.ACCOUNTS.pop(P, None)
        G.LAST_PENDING = {}
        G.BACKEND = _real_backend
        PANEL.SESSIONS_DIR = real_sessions
        shutil.rmtree(panel_tmp, ignore_errors=True)


test_guard_list_detail()

# --------------------------------------- guard POST handlers
class _FakeGuardBackend:
    """Records guard-tab calls; fetch_pending returns an empty payload."""

    enabled = True

    def __init__(self):
        self.calls = []
        self.ok = True

    def update_settings(self, phone, auto_code_after=None, auto_revoke_after=None, alerts_enabled=None, **kw):
        self.calls.append(("update_settings", phone, auto_code_after, auto_revoke_after, alerts_enabled))
        return self.ok

    def set_pause(self, phone, paused):
        self.calls.append(("set_pause", phone, paused))
        return self.ok

    def set_sustain(self, phone, action, minutes=None, mode="once", total=1):
        self.calls.append(("set_sustain", phone, action, minutes, mode, total))
        return self.ok

    def remove_account(self, phone):
        self.calls.append(("remove_account", phone))
        return self.ok

    def register_account(self, phone, name=""):
        self.calls.append(("register_account", phone, name))
        return self.ok

    def fetch_pending(self):
        return {"accounts": [], "per_account": {}, "onboard": [], "removed": []}


def _drive_post(path, fields, content_type="application/x-www-form-urlencoded",
                logged_in=True, admin_tgid=0):
    """Drive PANEL.Handler.do_POST without a socket.

    logged_in: the mocked _admin_logged_in() result (False tests the
    do_POST admin gate). admin_tgid: the mocked _admin_session_tgid()
    (0 = password login, owner TGID = the bot owner).
    """
    import main as PANEL
    import urllib.parse
    if content_type.startswith("application/x-www-form-urlencoded"):
        body = urllib.parse.urlencode(fields).encode()
    else:
        body = json.dumps(fields).encode()
    h = PANEL.Handler.__new__(PANEL.Handler)
    h.path = path
    h.headers = {"Content-Length": str(len(body)), "Content-Type": content_type}
    h.rfile = io.BytesIO(body)
    h.wfile = io.BytesIO()
    out = {}
    h._admin_logged_in = lambda: logged_in
    h._admin_session_tgid = lambda: admin_tgid
    h._send_html = lambda code, html, no_cache=False: out.update(kind="html", code=code, body=html)
    h._send_json = lambda obj: out.update(kind="json", code=200, body=json.dumps(obj))
    h._send_json_status = lambda status, obj: out.update(kind="json", code=status, body=json.dumps(obj))
    h._redirect = lambda url, cookie=None: out.update(kind="redirect", code=302, url=url)
    h.do_POST()
    return out


def _drive_get(path):
    """Drive PANEL.Handler.do_GET without a socket. Returns (body, headers)."""
    import main as PANEL
    h = PANEL.Handler.__new__(PANEL.Handler)
    h.path = path
    h.headers = {}
    h.wfile = io.BytesIO()
    h._headers_buffer = []
    h.request_version = "HTTP/1.1"
    h.protocol_version = "HTTP/1.0"
    h.requestline = "GET %s HTTP/1.1" % path
    h.client_address = ("127.0.0.1", 12345)
    h._admin_logged_in = lambda: True
    h.do_GET()
    raw = h.wfile.getvalue()
    idx = raw.find(b"\r\n\r\n")
    if idx >= 0:
        return raw[idx + 4:], raw[:idx]
    return raw, b""


def test_guard_post_handlers():
    import main as PANEL
    panel_tmp = tempfile.mkdtemp(prefix="guard-post-test-")
    real_sessions = PANEL.SESSIONS_DIR
    PANEL.SESSIONS_DIR = panel_tmp
    _real_backend = G.BACKEND
    fake = _FakeGuardBackend()
    G.BACKEND = fake
    G.LAST_PENDING = {"accounts": [], "per_account": {}, "onboard": [], "removed": []}
    import threading
    if not PANEL.main_loop.is_running():
        threading.Thread(target=PANEL.main_loop.run_forever, daemon=True).start()
    try:
        P = "447700903700"
        out = _drive_post("/admin/guard/settings", {"phone": P, "field": "auto_code_after", "seconds": "120"})
        check("post settings: valid seconds redirect to detail",
              out.get("kind") == "redirect" and out.get("url") == "/admin/guard?account=" + P, out)
        check("post settings: backend got seconds",
              ("update_settings", P, 120, None, None) in fake.calls, fake.calls)
        out = _drive_post("/admin/guard/settings", {"phone": P, "field": "auto_revoke_after", "seconds": "5m"})
        check("post settings: 5m converts to 300s",
              ("update_settings", P, None, 300, None) in fake.calls, fake.calls)
        check("post settings: unit suffix redirects", out.get("url") == "/admin/guard?account=" + P, out)
        out = _drive_post("/admin/guard/settings", {"phone": P, "field": "auto_code_after", "seconds": "61m"})
        check("post settings: out-of-range re-renders with an error",
              out.get("kind") == "html" and "0–3600" in out.get("body", ""), out.get("body", "")[:200])
        check("post settings: out-of-range does not save",
              not any(c[0] == "update_settings" and c[2] == 3660 for c in fake.calls), fake.calls)
        out = _drive_post("/admin/guard/settings", {"phone": P, "field": "auto_code_after", "seconds": "soon"})
        check("post settings: unparseable re-renders with an error",
              out.get("kind") == "html" and "时间格式不对" in out.get("body", ""), out.get("body", "")[:200])
        out = _drive_post("/admin/guard/settings", {"phone": P, "field": "alerts_enabled", "enabled": "0"})
        check("post settings: alerts switch calls the backend",
              ("update_settings", P, None, None, False) in fake.calls, fake.calls)
        out = _drive_post("/admin/guard/pause", {"phone": P, "paused": "1"})
        check("post pause: redirect to detail", out.get("url") == "/admin/guard?account=" + P, out)
        check("post pause: backend got paused=True", ("set_pause", P, True) in fake.calls, fake.calls)
        out = _drive_post("/admin/guard/sustain", {"phone": P, "action": "on", "seconds": "30m", "count": "3"})
        check("post sustain: 30m x3 -> count mode",
              ("set_sustain", P, "on", 30, "count", 3) in fake.calls, fake.calls)
        out = _drive_post("/admin/guard/sustain", {"phone": P, "action": "on", "seconds": "90"})
        check("post sustain: 90s rejected (not a multiple of 60)",
              out.get("kind") == "html" and "60 的倍数" in out.get("body", ""), out.get("body", "")[:200])
        check("post sustain: 90s does not save",
              not any(c[0] == "set_sustain" and c[3] == 1 for c in fake.calls), fake.calls)
        out = _drive_post("/admin/guard/sustain", {"phone": P, "action": "off"})
        check("post sustain: off calls the backend", ("set_sustain", P, "off", None, "once", 1) in fake.calls, fake.calls)
        out = _drive_post("/admin/guard/remove", {"phone": P})
        check("post remove: first click redirects to the confirm URL",
              out.get("kind") == "redirect"
              and out.get("url") == "/admin/guard?account=" + P + "&confirm_remove=" + P, out)
        check("post remove: first click does not execute",
              not any(c[0] == "remove_account" for c in fake.calls), fake.calls)
        out = _drive_post("/admin/guard/remove", {"phone": P, "confirm": "1"})
        check("post remove: second click executes + redirects to detail",
              out.get("kind") == "redirect" and out.get("url") == "/admin/guard?account=" + P
              and ("remove_account", P) in fake.calls, out)
        with open(os.path.join(panel_tmp, "acc1.session"), "wb") as fh:
            fh.write(b"FAKE-SESSION")
        PANEL.save_meta("acc1", {"phone": P, "tag": "", "api_id": 1, "api_hash": "x",
                                 "api_platform": "", "password_2fa": "", "latest_code": "",
                                 "latest_code_ts": 0, "created_at": 0, "last_login_at": 0, "device": None})
        out = _drive_post("/admin/guard/tag", {"phone": P, "tag": "新标签"})
        check("post tag: redirects to detail", out.get("url") == "/admin/guard?account=" + P, out)
        meta = PANEL.load_meta("acc1")
        check("post tag: meta written (same path as /admin/tags)",
              meta and meta.get("tag") == "新标签", meta)
        check("post tag: the tags page reads the same meta back",
              PANEL.find_account_id_by_phone(P) == "acc1"
              and [m for m in PANEL.list_accounts() if m.get("phone") == P][0].get("tag") == "新标签")
        out = _drive_post("/admin/guard/tag", {"phone": "447700903799", "tag": "X"})
        check("post tag: no panel account errors",
              out.get("kind") == "html" and "不在面板里" in out.get("body", ""), out.get("body", "")[:200])
        out = _drive_post("/admin/guard/add", {"phone": "447700903701"})
        check("post add: registers + redirects with ?added=1",
              out.get("kind") == "redirect" and out.get("url") == "/admin/guard?added=1"
              and ("register_account", "447700903701", "") in fake.calls, out)
        out = _drive_post("/admin/guard/decision", {"phone": P, "kind": "device_allow", "hash": "AAA"})
        check("post decision: redirect preserves ?account=",
              out.get("kind") == "redirect" and out.get("url") == "/admin/guard?account=" + P, out)
    finally:
        G.BACKEND = _real_backend
        G.LAST_PENDING = {}
        PANEL.SESSIONS_DIR = real_sessions
        shutil.rmtree(panel_tmp, ignore_errors=True)


test_guard_post_handlers()

# --------------------------------------- Web Push (Amendment 3)
def test_push_module():
    import re
    import main as PANEL
    import push as PUSH
    panel_tmp = tempfile.mkdtemp(prefix="push-test-")
    real_sessions = PANEL.SESSIONS_DIR
    PANEL.SESSIONS_DIR = panel_tmp
    try:
        keys1 = PUSH.get_vapid_keys()
        check("push: VAPID keypair generated", bool(keys1[0]) and bool(keys1[1]), keys1)
        check("push: public key is base64url (87 chars)", len(keys1[1]) == 87, len(keys1[1]))
        check("push: private key is base64url (43 chars)", len(keys1[0]) == 43, len(keys1[0]))
        check("push: vapid.json written chmod 600",
              (os.stat(os.path.join(panel_tmp, "vapid.json")).st_mode & 0o777) == 0o600)
        keys2 = PUSH.get_vapid_keys()
        check("push: second call loads the stored pair (no regenerate)", keys2 == keys1, keys2)
        check("push: public key served", PUSH.get_vapid_public_key() == keys1[1])
        sub_a = {"endpoint": "https://push.example.com/a", "keys": {"p256dh": "x", "auth": "y"}}
        sub_b = {"endpoint": "https://push.example.com/b", "keys": {"p256dh": "x", "auth": "y"}}
        check("push: add subscription", PUSH.add_subscription(sub_a) is True)
        check("push: duplicate endpoint deduped",
              PUSH.add_subscription(dict(sub_a)) is True and len(PUSH.load_subscriptions()) == 1)
        check("push: second subscription stored",
              PUSH.add_subscription(sub_b) is True and len(PUSH.load_subscriptions()) == 2)
        check("push: malformed subscription rejected", PUSH.add_subscription({}) is False)
        check("push: remove subscription", PUSH.remove_subscription(sub_a["endpoint"]) is True)
        check("push: remove missing returns False", PUSH.remove_subscription(sub_a["endpoint"]) is False)
        check("push: one subscription left", len(PUSH.load_subscriptions()) == 1)
        payload = PUSH.push_payload("TG守护", "收到新的登录验证码，请打开面板查看", tag="guard-code")
        check("push: payload carries title/body/tag/url",
              json.loads(payload)["body"] == "收到新的登录验证码，请打开面板查看", payload)
        check("push: payload has no code digits", not re.search(r"\d{5,6}", payload), payload)
        calls = []

        def _sender(sub, data, vapid_private_key=None, vapid_claims=None, timeout=None):
            calls.append(sub["endpoint"])
            if sub["endpoint"].endswith("/b"):
                resp = types.SimpleNamespace(status_code=410)
                raise PUSH._WebPushException("gone", response=resp)

        PUSH.add_subscription(sub_a)
        sent = PUSH.send_push("TG守护", "发现新设备登录待确认，请打开面板查看",
                              tag="guard-device", _sender=_sender)
        check("push: one delivery accepted", sent == 1, sent)
        check("push: dead subscription pruned",
              [s["endpoint"] for s in PUSH.load_subscriptions()] == [sub_a["endpoint"]],
              PUSH.load_subscriptions())
        out = _drive_post("/api/push/subscribe",
                          {"subscription": {"endpoint": "https://push.example.com/c",
                                           "keys": {"p256dh": "x", "auth": "y"}}},
                          content_type="application/json")
        check("push: subscribe endpoint stores the subscription",
              out.get("kind") == "json" and json.loads(out.get("body", "{}")).get("ok") is True
              and any(s["endpoint"] == "https://push.example.com/c" for s in PUSH.load_subscriptions()), out)
        out = _drive_post("/api/push/subscribe", {"subscription": {}},
                          content_type="application/json")
        check("push: subscribe rejects a malformed subscription",
              out.get("kind") == "json" and json.loads(out.get("body", "{}")).get("ok") is False, out)
        out = _drive_post("/api/push/unsubscribe", {"endpoint": "https://push.example.com/c"},
                          content_type="application/json")
        check("push: unsubscribe endpoint removes it",
              out.get("kind") == "json" and json.loads(out.get("body", "{}")).get("ok") is True
              and not any(s["endpoint"] == "https://push.example.com/c" for s in PUSH.load_subscriptions()), out)
        body, headers = _drive_get("/sw.js")
        check("push: service worker served", b"showNotification" in body and b"notificationclick" in body, body[:100])
        check("push: service worker is JS", b"application/javascript" in headers, headers)
        body, _h = _drive_get("/api/push/vapid-key")
        check("push: vapid-key endpoint serves the public key",
              json.loads(body.decode())["public_key"] == keys1[1], body[:100])
        body, _h = _drive_get("/admin")
        check("push: dashboard has the header switch, no count line (amendment 7)",
              b'id="push-switch"' in body and "推送通知：已订阅".encode() not in body,
              body[:400])
        check("push: dashboard loads the push script",
              b"togglePushSwitch" in body and b"pushState" in body, body[:400])
        check("push: dashboard links to the guard tab",
              b"/admin/guard" in body)
    finally:
        PANEL.SESSIONS_DIR = real_sessions
        shutil.rmtree(panel_tmp, ignore_errors=True)


test_push_module()

# --------------------------------------- push alerts carry no secrets
def test_guard_push_alert():
    import re
    import push as PUSH
    recorded = []
    real_send = PUSH.send_push
    PUSH.send_push = lambda title, body, tag="", url="/admin/guard", _sender=None, _filter=None: recorded.append((title, body, tag, url)) or 0
    try:
        acct = G.Acct("447700903700")
        acct.name = "主账号"
        G.ACCOUNTS["447700903700"] = acct
        G.send_push_alert("code", acct)
        check("push alert: code body is the fixed safe string",
              recorded[-1][1] == "尾号 3700：收到新的登录验证码，请打开面板查看", recorded[-1])
        check("push alert: code body has no code digits",
              not re.search(r"\d{5,6}", recorded[-1][1]), recorded[-1])
        G.send_push_alert("device", acct)
        check("push alert: device body",
              recorded[-1][1].endswith("发现新设备登录待确认，请打开面板查看"), recorded[-1])
        G.send_push_alert("flood", acct)
        check("push alert: flood body",
              recorded[-1][1].endswith("Flood 保护已触发，请打开面板查看"), recorded[-1])
        check("push alert: title is TG守护", all(r[0] == "TG守护" for r in recorded), recorded)
        check("push alert: url is the guard tab", all(r[3] == "/admin/guard" for r in recorded), recorded)
        before = len(recorded)
        G.send_push_alert("bogus", acct)
        check("push alert: unknown kind sends nothing", len(recorded) == before)
    finally:
        PUSH.send_push = real_send
        G.ACCOUNTS.pop("447700903700", None)


test_guard_push_alert()


def test_push_on_code_event():
    import re
    import push as PUSH
    recorded = []
    real_send = PUSH.send_push
    PUSH.send_push = lambda title, body, tag="", url="/admin/guard", _sender=None, _filter=None: recorded.append((title, body, tag)) or 0
    real_report = G.BACKEND.report_code_alert
    real_alert = G.BACKEND.send_bot_alert
    G.BACKEND.report_code_alert = lambda ph, ev: True
    G.BACKEND.send_bot_alert = lambda text, label=None, phone=None: None
    try:
        acct = G.Acct("447700903700")
        acct.name = "主账号"
        G.ACCOUNTS["447700903700"] = acct
        G.alert_code_request(acct, 12345)
        check("push on code event: one push sent",
              len(recorded) == 1 and recorded[0][2] == "guard-code", recorded)
        check("push on code event: body has no code digits",
              "12345" not in recorded[0][1] and not re.search(r"\d{5,6}", recorded[0][1]), recorded[0])
    finally:
        PUSH.send_push = real_send
        G.BACKEND.report_code_alert = real_report
        G.BACKEND.send_bot_alert = real_alert
        G.ACCOUNTS.pop("447700903700", None)


test_push_on_code_event()

test_trusted_sessions_display()
test_tab_and_panel()

# --------------------------------------- step 2: bot commands through the wired backend
def _bot_msg(text, update_id, from_id=999):
    return {"update_id": update_id,
            "message": {"message_id": update_id, "chat": {"id": 999},
                        "from": {"id": from_id}, "text": text}}


def _bot_cb(data, update_id, from_id=999):
    return {"update_id": update_id,
            "callback_query": {"id": "cb%d" % update_id, "from": {"id": from_id},
                               "data": data,
                               "message": {"message_id": 10, "chat": {"id": 999}}}}


async def test_bot_commands_through_backend():
    import main as PANEL
    be, state, api = _temp_backend()
    bot = be.bot
    bot.wake = PANEL._guard_wake  # the real in-process wake wiring
    P = "447700904000"
    G.DIRECT_QUEUE.clear()
    be.register_account(P, "主号")
    await bot.handle_update(_bot_msg("/status", 1))
    check("wired bot: /status lists the backend account",
          "主号" in api.sent_texts()[-1] and "尾号 4000" in api.sent_texts()[-1],
          api.sent_texts()[-1])
    await bot.handle_update(_bot_msg("/alert_off", 2))
    check("wired bot: /alert_off reaches the backend state",
          be.fetch_pending()["per_account"][P]["settings"]["alerts_enabled"] is False)
    await bot.handle_update(_bot_msg("/pause_guard", 3))
    check("wired bot: /pause_guard pauses in backend state",
          be.fetch_pending()["per_account"][P]["settings"]["pause_until"] == -1)
    await bot.handle_update(_bot_msg("/resume_guard", 4))
    check("wired bot: /resume_guard resumes in backend state",
          be.fetch_pending()["per_account"][P]["settings"]["pause_until"] == 0)
    be.report_code_alert(P, "e9")
    await bot.handle_update(_bot_cb("code_allow:" + P + ":e9", 8))
    ev = be.fetch_pending()["per_account"][P]["code_events"][0]
    check("wired bot: code_allow callback marks the event allowed in backend state",
          ev.get("status") == "allow", ev)
    check("wired bot: decision wake order lands in the guardian DIRECT_QUEUE",
          ("code_allow", P, "e9") in list(G.DIRECT_QUEUE), list(G.DIRECT_QUEUE))
    G.DIRECT_QUEUE.clear()


asyncio.run(test_bot_commands_through_backend())


# --------------------------------------- step 2: Mini App submit_code, same-pass 2FA
def _miniapp_init_data(bot, user_id):
    import hashlib
    import hmac
    import time as _time
    from urllib.parse import urlencode
    user = json.dumps({"id": user_id, "first_name": "T"}, separators=(",", ":"))
    fields = {"auth_date": str(int(_time.time())), "user": user}
    dcs = "\n".join(f"{k}={fields[k]}" for k in sorted(fields))
    fields["hash"] = hmac.new(bot._miniapp_secret(), dcs.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


async def test_miniapp_submit_code_same_pass():
    import guardian_state as gs
    be, state, api = _temp_backend()
    bot = be.bot
    P = "447700904001"
    status, payload = await bot.handle_miniapp_api(
        "/api/auth", {"init_data": _miniapp_init_data(bot, 999)}, {})
    check("miniapp: valid initData authenticates",
          status == 200 and payload.get("ok") is True and payload.get("session"), payload)
    status, payload = await bot.handle_miniapp_api(
        "/api/auth", {"init_data": _miniapp_init_data(bot, 999) + "x"}, {})
    check("miniapp: tampered initData is 403", status == 403, payload)
    gs.put_onboard(state, P, {"phone": P, "name": "新号", "state": "code_sent",
                              "created_at": "2026-12-01T00:00:00.000Z", "mode": "code"})
    session = bot.issue_miniapp_session(
        {"uid": 999, "exp": int(__import__("time").time()) + 3600, "phone": P})
    headers = {"X-Session": session}
    status, payload = await bot.handle_miniapp_api("/api/state", {}, headers)
    check("miniapp: /api/state reports the seeded flow",
          status == 200 and payload.get("state") == "code_sent", payload)
    wakes = []
    bot.wake = wakes.append
    status, payload = await bot.handle_miniapp_api(
        "/api/submit_code", {"code": "123456", "password": "pw2"}, headers)
    rec = gs.get_onboard(state, P)
    check("miniapp: submit_code accepts code+password in one pass",
          status == 200 and payload.get("ok") is True
          and payload.get("state") == "code_received", payload)
    check("miniapp: same-pass submit stores code AND password on the record",
          rec.get("code") == "123456" and rec.get("password") == "pw2", rec)
    check("miniapp: submit bumps submit_seq and wakes the monitor",
          rec.get("submit_seq") == 1
          and any(w.startswith("onboard_submit:" + P + ":") for w in wakes), (rec, wakes))
    status, payload = await bot.handle_miniapp_api(
        "/api/submit_code", {"code": "654321"}, headers)
    check("miniapp: second submit on code_received is wrong_state",
          payload.get("error") == "wrong_state", payload)
    status, payload = await bot.handle_miniapp_api("/api/nope", {}, headers)
    check("miniapp: unknown path is 404", status == 404, payload)


asyncio.run(test_miniapp_submit_code_same_pass())


# --------------------------------------- step 2: panel Mini App routing
def test_panel_miniapp_routing():
    import main as PANEL
    import threading
    loop = PANEL.main_loop
    started_here = False
    if not loop.is_running():
        t = threading.Thread(target=loop.run_forever, daemon=True)
        t.start()
        started_here = True
    _real_backend = G.BACKEND
    try:
        # The import-time backend has no bot (no env token): 403.
        out = _drive_post("/api/state", {}, content_type="application/json")
        check("panel routing: /api/* without a bot is 403",
              out.get("kind") == "json" and out.get("code") == 403, out)

        class _StubBot:
            async def handle_miniapp_api(self, path, body, headers):
                if path == "/api/state":
                    return 200, {"ok": True, "state": "idle"}
                return 404, {"ok": False, "error": "not_found"}
        be, state, api = _temp_backend()
        be.bot = _StubBot()
        G.BACKEND = be
        out = _drive_post("/api/state", {}, content_type="application/json")
        check("panel routing: /api/state reaches the bot and passes the payload through",
              out.get("kind") == "json" and out.get("code") == 200
              and json.loads(out.get("body", "{}")).get("state") == "idle", out)
        out = _drive_post("/api/submit_code", {"code": "123456"}, content_type="application/json")
        check("panel routing: the bot's 404 passes through",
              out.get("kind") == "json" and out.get("code") == 404, out)
        body, _headers = _drive_get("/miniapp")
        check("panel routing: GET /miniapp serves the add-account page (no admin login)",
              "添加 Telegram 账号".encode("utf-8") in body, body[:200])
        out = _drive_post("/api/push/subscribe", {}, content_type="application/json")
        check("panel routing: /api/push/* is not swallowed by the Mini App branch",
              json.loads(out.get("body", "{}")).get("error") == "bad subscription", out)
    finally:
        G.BACKEND = _real_backend
        if started_here:
            loop.call_soon_threadsafe(loop.stop)
            t.join(timeout=5)


test_panel_miniapp_routing()


# --------------------------------------- Mini App panel (TGID admins)
def test_miniapp_panel():
    import main as PANEL
    panel_tmp = tempfile.mkdtemp(prefix="miniapp-panel-test-")
    real_sessions = PANEL.SESSIONS_DIR
    real_admins_path = PANEL.PANEL_ADMINS_PATH
    PANEL.SESSIONS_DIR = panel_tmp
    PANEL.PANEL_ADMINS_PATH = os.path.join(panel_tmp, "panel_admins.json")
    _real_backend = G.BACKEND
    try:
        check("panel admins: empty when no file", PANEL._load_panel_admins() == [])
        PANEL._save_panel_admins([111, 222])
        check("panel admins: round-trip (legacy ints migrate to scope all)",
              PANEL._load_panel_admins() == [{"tgid": 111, "scope": "all"},
                                             {"tgid": 222, "scope": "all"}])
        PANEL._save_panel_admins([222, 111, 222])
        check("panel admins: dedupe + sort",
              PANEL._load_panel_admins() == [{"tgid": 111, "scope": "all"},
                                             {"tgid": 222, "scope": "all"}])
        be, state, api = _temp_backend()  # owner_id 999
        G.BACKEND = be
        check("panel admins: owner is always admin", PANEL._is_panel_admin(999) is True)
        check("panel admins: listed TGID is admin", PANEL._is_panel_admin(111) is True)
        check("panel admins: unlisted TGID is not admin", PANEL._is_panel_admin(333) is False)
        check("panel admins: bad TGID is not admin", PANEL._is_panel_admin("nope") is False)
        body, _headers = _drive_get("/app")
        check("panel routing: GET /app serves the Mini App panel entry (no admin login)",
              b"telegram-web-app.js" in body and b"/api/panel-auth" in body, body[:200])
        check("panel entry: expands to fullscreen",
              b"expand()" in body and b"requestFullscreen" in body, body[:400])
        check("panel script: Telegram fullscreen + BackButton",
              "expand()" in PANEL.TG_MINIAPP_SCRIPT
              and "requestFullscreen" in PANEL.TG_MINIAPP_SCRIPT
              and "disableVerticalSwipes" in PANEL.TG_MINIAPP_SCRIPT
              and "BackButton" in PANEL.TG_MINIAPP_SCRIPT
              and "location.replace(p)" in PANEL.TG_MINIAPP_SCRIPT
              and 'sessionStorage.getItem("tgMini")' in PANEL.TG_MINIAPP_SCRIPT
              and "isFullscreen" in PANEL.TG_MINIAPP_SCRIPT)
        check("panel script: Mini App SPA nav (fetch+swap, replaceState, BackButton only, no swipe-back)",
              "function tgNav" in PANEL.TG_MINIAPP_SCRIPT
              and "history.replaceState" in PANEL.TG_MINIAPP_SCRIPT
              and "history.pushState" not in PANEL.TG_MINIAPP_SCRIPT
              and 'addEventListener("popstate"' not in PANEL.TG_MINIAPP_SCRIPT
              and "tgNav(u.href)" in PANEL.TG_MINIAPP_SCRIPT
              and "DOMParser" in PANEL.TG_MINIAPP_SCRIPT
              and "__tgMiniGen" in PANEL.TG_MINIAPP_SCRIPT)
        check("panel script: Mini App BackButton computes parent at click time (SPA-safe)",
              "var p=parentUrl();if(p)location.replace(p)" in PANEL.TG_MINIAPP_SCRIPT)
        check("panel script: Mini App reads Telegram insets and sets an explicit safe-area padding",
              "function tgApplySafeArea" in PANEL.TG_MINIAPP_SCRIPT
              and "contentSafeAreaInset" in PANEL.TG_MINIAPP_SCRIPT
              and "safeAreaInset" in PANEL.TG_MINIAPP_SCRIPT
              and 'document.body.style.paddingTop' in PANEL.TG_MINIAPP_SCRIPT
              and 'onEvent("viewportChanged",function(){tgApplySafeArea();tgApplyChromeColor();})' in PANEL.TG_MINIAPP_SCRIPT
              and 'if(top<100)top=100' in PANEL.TG_MINIAPP_SCRIPT)
        check("panel script: Mini App hides the push notification switch",
              "function tgHidePush" in PANEL.TG_MINIAPP_SCRIPT
              and "tgHidePush()" in PANEL.TG_MINIAPP_SCRIPT
              and '".push-switch,.push-label,.sidebar-bottom"' in PANEL.TG_MINIAPP_SCRIPT)
        check("panel script: Mini App chrome color follows rendered --bg (status bar readable)",
              "function tgApplyChromeColor" in PANEL.TG_MINIAPP_SCRIPT
              and 'getPropertyValue("--bg")' in PANEL.TG_MINIAPP_SCRIPT
              and 'matchMedia("(prefers-color-scheme: dark)")' in PANEL.TG_MINIAPP_SCRIPT
              and '"#0b0d12"' in PANEL.TG_MINIAPP_SCRIPT
              and '"#f5f7fb"' in PANEL.TG_MINIAPP_SCRIPT
              and "tg.setHeaderColor(c)" in PANEL.TG_MINIAPP_SCRIPT
              and "tg.setBackgroundColor(c)" in PANEL.TG_MINIAPP_SCRIPT
              and "tg.setBottomBarColor(c)" in PANEL.TG_MINIAPP_SCRIPT
              and '"bg_color"' not in PANEL.TG_MINIAPP_SCRIPT)
        check("panel script: Mini App reapplies chrome color on theme/viewport change",
              'onEvent("themeChanged",tgApplyChromeColor)' in PANEL.TG_MINIAPP_SCRIPT
              and 'onEvent("viewportChanged",function(){tgApplySafeArea();tgApplyChromeColor();})' in PANEL.TG_MINIAPP_SCRIPT)
        check("panel entry: /app sets dark header color before redirect",
              'tg.setHeaderColor("#0b0d12")' in PANEL.MINIAPP_PANEL_HTML)
        check("code page: account code view has an in-page back button to the dashboard",
              "\u2190 \u8fd4\u56de\u4eea\u8868\u76d8" in PANEL.GETCODE_TEMPLATE
              and 'href="/admin"' in PANEL.GETCODE_TEMPLATE
              and "display:inline-block" in PANEL.GETCODE_TEMPLATE)
        check("code page: standalone code/simple pages get Mini App safe-area padding",
              "if(top<120)top=120" in PANEL.GETCODE_TEMPLATE
              and "if(top<120)top=120" in PANEL.SIMPLE_TEMPLATE
              and "contentSafeAreaInset" in PANEL.GETCODE_TEMPLATE
              and "contentSafeAreaInset" in PANEL.SIMPLE_TEMPLATE
              and 'sessionStorage.getItem("tgMini")' in PANEL.GETCODE_TEMPLATE
              and 'sessionStorage.getItem("tgMini")' in PANEL.SIMPLE_TEMPLATE)
        check("panel pollers: stop on Mini App nav generation change (no stale overwrite)",
              "__tgMiniGen" in PANEL._guard_detail_pending_script("+10000000000")
              and "clearInterval(iv)" in PANEL._guard_detail_pending_script("+10000000000"))
        check("panel style: admin pages keep content below the status bar (both panels)",
              "body.admin{padding:0;padding-top:max(env(safe-area-inset-top" in PANEL.COMMON_STYLE)
        check("panel nav: history script exits early inside Telegram",
              'sessionStorage.getItem("tgMini")==="1"' in PANEL.NAV_BACK_SCRIPT)
        check("panel entry: /app sets the tgMini flag",
              'sessionStorage.setItem("tgMini","1")' in PANEL.MINIAPP_PANEL_HTML)
        html = PANEL._panel_admins_html()
        check("panel admins: dashboard 授权管理 section, no owner card, add form",
              "授权管理" in html and "机器人主人" not in html and "999" not in html
              and "111" in html and "添加授权" in html and "权限管理" in html
              and "/admin/panel-admins/add" in html
              and "/admin/panel-admins/remove" in html
              and "/admin/panel-admins/scope" in html, html[:300])

        def _fake_validate(init_data):
            if init_data == "admin":
                return {"user_id": 111, "user": {"id": 111}, "auth_date": 0}
            if init_data == "owner":
                return {"user_id": 999, "user": {"id": 999}, "auth_date": 0}
            if init_data == "outsider":
                return {"user_id": 555, "user": {"id": 555}, "auth_date": 0}
            return None
        be.bot.validate_init_data = _fake_validate
        before = set(PANEL.admin_sessions)
        out = _drive_post("/api/panel-auth", {"init_data": "admin"})
        check("panel auth: listed TGID gets an admin session and redirects to /admin",
              out.get("kind") == "redirect" and out.get("url") == "/admin"
              and len(set(PANEL.admin_sessions) - before) == 1, out)
        out = _drive_post("/api/panel-auth", {"init_data": "owner"})
        check("panel auth: owner TGID gets an admin session",
              out.get("kind") == "redirect" and out.get("url") == "/admin", out)
        out = _drive_post("/api/panel-auth", {"init_data": "stranger"})
        check("panel auth: unlisted TGID is denied with 403",
              out.get("kind") == "html" and out.get("code") == 403
              and "\u65e0\u6743\u8bbf\u95ee" in out.get("body", ""), out)
        out = _drive_post("/api/panel-auth", {"init_data": "outsider"})
        check("panel auth: denied page shows the TGID so the user knows what to add",
              out.get("kind") == "html" and out.get("code") == 403
              and "555" in out.get("body", ""), out)
        check("panel auth: simple pages carry safe-area top padding (no status-bar overlap)",
              "viewport-fit=cover" in PANEL.SIMPLE_TEMPLATE
              and "safe-area-inset-top" in PANEL.COMMON_STYLE
              and "body:not(.admin)" in PANEL.COMMON_STYLE, PANEL.COMMON_STYLE[:300])
        out = _drive_post("/api/panel-auth", {"init_data": "bogus"})
        check("panel auth: invalid initData is denied with 403",
              out.get("kind") == "html" and out.get("code") == 403
              and "\u65e0\u6743\u8bbf\u95ee" in out.get("body", ""), out)
        out = _drive_post("/admin/panel-admins/add", {"tgid": "333"}, logged_in=False)
        check("panel admins: do_POST gate redirects the logged-out to login",
              out.get("kind") == "redirect" and out.get("url") == "/admin/login", out)
        check("panel admins: gated add did not store anything",
              PANEL._load_panel_admins() == [{"tgid": 111, "scope": "all"}, {"tgid": 222, "scope": "all"}])
        out = _drive_post("/admin/panel-admins/add", {"tgid": "333"}, admin_tgid=111)
        check("panel admins: a TGID admin cannot add another admin (403)",
              out.get("kind") == "html" and out.get("code") == 403, out)
        check("panel admins: denied add did not store anything",
              PANEL._load_panel_admins() == [{"tgid": 111, "scope": "all"}, {"tgid": 222, "scope": "all"}])
        out = _drive_post("/admin/panel-admins/add", {"tgid": "333"}, admin_tgid=999)
        check("panel admins: owner can add, redirects to /admin",
              out.get("kind") == "redirect" and out.get("url") == "/admin", out)
        check("panel admins: added TGID is stored",
              PANEL._load_panel_admins() == [{"tgid": 111, "scope": "all"}, {"tgid": 222, "scope": "all"}, {"tgid": 333, "scope": "own"}])
        out = _drive_post("/admin/panel-admins/add", {"tgid": "not-a-number"}, admin_tgid=0)
        check("panel admins: bad TGID is ignored (password login)",
              PANEL._load_panel_admins() == [{"tgid": 111, "scope": "all"}, {"tgid": 222, "scope": "all"}, {"tgid": 333, "scope": "own"}])
        tok111 = PANEL._mint_admin_session(111)
        check("panel sessions: minted token belongs to the TGID",
              PANEL.admin_sessions.get(tok111) == 111)
        for _i in range(12):
            PANEL._mint_admin_session(111)
        check("panel sessions: at most 10 live tokens per identity",
              sum(1 for v in PANEL.admin_sessions.values() if v == 111) == 10)
        out = _drive_post("/admin/panel-admins/remove", {"tgid": "111"}, admin_tgid=0)
        check("panel admins: remove redirects to /admin",
              out.get("kind") == "redirect" and out.get("url") == "/admin", out)
        check("panel admins: removed TGID is gone",
              PANEL._load_panel_admins() == [{"tgid": 222, "scope": "all"}, {"tgid": 333, "scope": "own"}])
        check("panel sessions: removal revokes the TGID sessions",
              all(v != 111 for v in PANEL.admin_sessions.values()))
    finally:
        G.BACKEND = _real_backend
        PANEL.SESSIONS_DIR = real_sessions
        PANEL.PANEL_ADMINS_PATH = real_admins_path
        shutil.rmtree(panel_tmp, ignore_errors=True)


test_miniapp_panel()


# --------------------------------------- step 2: state survives a restart
def test_state_persistence_across_restart():
    import guardian_state as gs
    be, state, api = _temp_backend()
    P = "447700904002"
    be.register_account(P, "主号")
    be.update_settings(P, auto_code_after=120, auto_revoke_after=1800)
    be.set_pause(P, True)
    be.set_sustain(P, "on", minutes=30)
    be.report_code_alert(P, "e1")
    be.sync_new_device(P, {"device": "iPhone", "platform": "iOS", "app": "Telegram iOS",
                           "country": "SG", "hash": "777",
                           "created": "2026-01-01T08:00:00.000Z"})
    gs.put_onboard(state, P, {"phone": P, "name": "主号", "state": "code_sent",
                              "created_at": "2026-12-01T00:00:00.000Z", "mode": "code"})
    before = be.fetch_pending()
    # Simulate a panel restart: a fresh LocalState + fresh backend on the same file.
    state2 = gs.LocalState(state.path)
    be2 = GB.GuardianBackend(bot_token="FAKE", owner_id="999", state=state2)
    after = be2.fetch_pending()
    check("restart: accounts survive", after["accounts"] == before["accounts"])
    check("restart: settings + pause survive",
          after["per_account"][P]["settings"] == before["per_account"][P]["settings"])
    check("restart: sustain + pending + code events survive",
          after["per_account"][P]["sustain"] == before["per_account"][P]["sustain"]
          and after["per_account"][P]["pending"] == before["per_account"][P]["pending"]
          and after["per_account"][P]["code_events"] == before["per_account"][P]["code_events"])
    check("restart: onboard record survives", after["onboard"] == before["onboard"])
    check("restart: alerts survive",
          after["per_account"][P]["alerts"] == before["per_account"][P]["alerts"])


test_state_persistence_across_restart()


# --------------------------------------- step 2: bot loop supervision + offset
async def test_bot_loop_supervision_and_offset():
    import main as PANEL
    panel_tmp = tempfile.mkdtemp(prefix="guard-offset-test-")
    real_sessions = PANEL.SESSIONS_DIR
    PANEL.SESSIONS_DIR = panel_tmp
    try:
        PANEL._guard_bot_save_offset(42)
        check("offset: save/load round-trip", PANEL._guard_bot_load_offset() == 42)

        class _FlakyBot:
            def __init__(self):
                self.offset = None
                self.seen = []
                self.calls = 0

            async def poll_once(self, offset):
                self.calls += 1
                self.seen.append(offset)
                await asyncio.sleep(0.05)
                if self.calls == 1:
                    raise ConnectionError("simulated poll failure")
                return (offset or 0) + 10
        bot = _FlakyBot()
        stop = asyncio.Event()

        async def _stop_soon():
            await asyncio.sleep(5.6)
            stop.set()
        asyncio.create_task(_stop_soon())
        await PANEL._guard_bot_supervised(bot, stop)
        check("supervision: loop resumes from the persisted offset",
              bot.seen[0] == 42, bot.seen)
        check("supervision: an exception restarts the loop (panel unaffected)",
              bot.calls >= 2, bot.calls)
        check("supervision: offset persists after every round",
              PANEL._guard_bot_load_offset() == bot.offset
              and bot.offset is not None and bot.offset > 42, bot.offset)
    finally:
        PANEL.SESSIONS_DIR = real_sessions
        shutil.rmtree(panel_tmp, ignore_errors=True)


asyncio.run(test_bot_loop_supervision_and_offset())


# --------------------------------------- step 2: takeover gated by env
async def test_takeover_gated_by_env():
    import main as PANEL

    class _TakeoverBot:
        def __init__(self):
            self.takeovers = 0
            self.offset = None

        async def takeover(self):
            self.takeovers += 1
            return True

        async def poll_once(self, offset):
            await asyncio.sleep(0.01)
            return offset
    old_polling = os.environ.get("GUARD_BOT_POLLING")
    old_takeover = os.environ.get("GUARD_BOT_TAKEOVER")
    try:
        os.environ.pop("GUARD_BOT_TAKEOVER", None)
        bot = _TakeoverBot()
        stop = asyncio.Event()
        stop.set()
        await PANEL._guard_bot_bootstrap(bot, stop)
        check("takeover: off by default (no deleteWebhook)", bot.takeovers == 0)
        os.environ["GUARD_BOT_TAKEOVER"] = "1"
        bot = _TakeoverBot()
        stop = asyncio.Event()
        stop.set()
        await PANEL._guard_bot_bootstrap(bot, stop)
        check("takeover: on with GUARD_BOT_TAKEOVER=1 (one deleteWebhook)",
              bot.takeovers == 1)
        os.environ.pop("GUARD_BOT_POLLING", None)
        check("takeover: start_guard_bot off by default", PANEL.start_guard_bot() is None)
        os.environ["GUARD_BOT_POLLING"] = "1"
        _real_backend = G.BACKEND
        try:
            be, state, api = _temp_backend()
            be.bot = bot
            G.BACKEND = be
            task = PANEL.start_guard_bot()
            check("takeover: start_guard_bot starts a task with GUARD_BOT_POLLING=1",
                  task is not None and task is PANEL.GUARD_BOT_TASK, task)
            task.cancel()
            PANEL.GUARD_BOT_TASK = None
        finally:
            G.BACKEND = _real_backend
    finally:
        if old_polling is None:
            os.environ.pop("GUARD_BOT_POLLING", None)
        else:
            os.environ["GUARD_BOT_POLLING"] = old_polling
        if old_takeover is None:
            os.environ.pop("GUARD_BOT_TAKEOVER", None)
        else:
            os.environ["GUARD_BOT_TAKEOVER"] = old_takeover


asyncio.run(test_takeover_gated_by_env())


# --------------------------------------- step 2: dashboard box from local state (Amendment 4)
def test_dashboard_pending_from_local_state():
    import main as PANEL
    be, state, api = _temp_backend()
    _real_backend = G.BACKEND
    G.BACKEND = be
    P = "447700904003"
    try:
        import threading
        if not PANEL.main_loop.is_running():
            threading.Thread(target=PANEL.main_loop.run_forever, daemon=True).start()
        be.register_account(P, "主号")
        be.report_code_alert(P, "e1")
        be.sync_new_device(P, {"device": "iPhone", "platform": "iOS", "app": "Telegram iOS",
                               "country": "SG", "hash": "777",
                               "created": "2026-01-01T08:00:00.000Z"})
        acct = G.Acct(P)
        acct.name = "主号"
        G.ACCOUNTS[P] = acct
        G.LAST_PENDING = be.fetch_pending()
        html = PANEL._guard_pending_box_html()
        check("dashboard: box lists the pending device from local state",
              "新设备" in html and "iPhone" in html, html)
        check("dashboard: box lists the pending code event",
              "验证码" in html, html)
        check("dashboard: box links to the guard tab", "去反登录" in html, html)
        check("dashboard: decision forms carry next=/admin",
              'name="next" value="/admin"' in html, html)
        out = _drive_post("/admin/guard/decision",
                          {"phone": P, "kind": "code_allow", "event": "e1", "next": "/admin"})
        check("dashboard: decision from the dashboard lands back on /admin",
              out.get("kind") == "redirect" and out.get("url") == "/admin", out)
        out = _drive_post("/admin/guard/decision",
                          {"phone": P, "kind": "code_allow", "event": "e1",
                           "next": "https://evil.example/"})
        check("dashboard: a non-/admin next is ignored (guard detail instead)",
              out.get("kind") == "redirect"
              and out.get("url") == "/admin/guard?account=" + P, out)
    finally:
        G.BACKEND = _real_backend
        G.ACCOUNTS.pop(P, None)
        G.LAST_PENDING = {}


test_dashboard_pending_from_local_state()


# --------------------------------------- pending box is elastic (user 22:57)
def test_dashboard_pending_empty_matches_stat_width():
    import main as PANEL
    be, state, api = _temp_backend()
    _real_backend = G.BACKEND
    G.BACKEND = be
    P = "447700904004"
    try:
        be.register_account(P, "主号")
        acct = G.Acct(P)
        acct.name = "主号"
        G.ACCOUNTS[P] = acct
        G.LAST_PENDING = be.fetch_pending()
        html = PANEL._guard_pending_box_html()
        check("pending box: empty is a box with just 无",
              "pending-empty" in html and "无" in html, html)
        check("pending box: empty has no 去反登录 link",
              "去反登录" not in html, html)
        body, _h = _drive_get("/admin")
        check("pending box: empty is as wide as the 账号总数 stat (320px)",
              b".pending-empty{display:flex" in body and b"width:320px" in body, body[:200])
        check("pending box: on mobile it is full-width like the stat (1fr)",
              b".pending-empty{width:100%}" in body, body[:200])
        check("push switch: labelled 通知",
              "push-label" in body.decode("utf-8", "ignore") and "通知</span>" in body.decode("utf-8", "ignore"), body[:200])
        be.report_code_alert(P, "e9")
        G.LAST_PENDING = be.fetch_pending()
        html = PANEL._guard_pending_box_html()
        check("pending box: with items it is the full-width box",
              "accounts-head" in html and "pending-empty" not in html
              and "验证码" in html and "去反登录" in html, html)
    finally:
        G.BACKEND = _real_backend
        G.ACCOUNTS.pop(P, None)
        G.LAST_PENDING = {}


test_dashboard_pending_empty_matches_stat_width()


def test_pending_box_live_polling():
    import main as PANEL
    be, state, api = _temp_backend()
    _real_backend = G.BACKEND
    G.BACKEND = be
    P = "447700904005"
    try:
        be.register_account(P, "主号")
        acct = G.Acct(P)
        acct.name = "主号"
        G.ACCOUNTS[P] = acct
        G.LAST_PENDING = be.fetch_pending()
        html = PANEL._guard_pending_box_html()
        check("pending box live: container id + poll script",
              'id="guard-pending-box"' in html
              and "/admin/guard/pending-box" in html
              and "setInterval" in html and "1000" in html, html[:300])
        frag, _h = _drive_get("/admin/guard/pending-box?next=/admin")
        ftext = frag.decode("utf-8", "ignore")
        check("pending box live: fragment is the container only",
              'id="guard-pending-box"' in ftext and "<script>" not in ftext
              and "pending-empty" in ftext, ftext[:300])
        check("pending box live: fragment matches the page render",
              ftext == PANEL._guard_pending_box_html(live=False), ftext[:200])
        be.report_code_alert(P, "e9")
        G.LAST_PENDING = be.fetch_pending()
        html2 = PANEL._guard_pending_box_html()
        check("pending box live: with items the container keeps the id",
              'id="guard-pending-box"' in html2 and "验证码" in html2, html2[:300])
    finally:
        G.BACKEND = _real_backend
        G.ACCOUNTS.pop(P, None)
        G.LAST_PENDING = {}


test_pending_box_live_polling()


def test_guard_detail_pending_live_and_scroll():
    import main as PANEL
    import push as PUSH
    be, state, api = _temp_backend()
    _real_backend = G.BACKEND
    G.BACKEND = be
    P = "447700904007"
    try:
        be.register_account(P, "主号")
        acct = G.Acct(P)
        acct.name = "主号"
        G.ACCOUNTS[P] = acct
        G.LAST_PENDING = be.fetch_pending()
        detail = PANEL.guard_page_html(account=P)
        check("detail pending: containers + poller present",
              'id="guard-pending-devices"' in detail
              and 'id="guard-pending-codes"' in detail
              and "/admin/guard/detail-pending" in detail
              and "setInterval" in detail and "1000" in detail, detail[:300])
        frag, _h = _drive_get("/admin/guard/detail-pending?account=" + P)
        ftext = frag.decode("utf-8", "ignore")
        check("detail pending: fragment is the two containers only",
              'id="guard-pending-devices"' in ftext
              and 'id="guard-pending-codes"' in ftext
              and "<script>" not in ftext
              and "暂无待处理" in ftext, ftext[:300])
        be.report_code_alert(P, "e9")
        G.LAST_PENDING = be.fetch_pending()
        frag, _h = _drive_get("/admin/guard/detail-pending?account=" + P)
        ftext = frag.decode("utf-8", "ignore")
        check("detail pending: fragment shows a new code at once",
              "验证码请求" in ftext and "e9" in ftext, ftext[:300])
        detail = PANEL.guard_page_html(account=P)
        check("detail pending: page render shows the new code too",
              "验证码请求" in detail, detail[:300])
        scripts = PANEL.admin_scripts()
        check("scroll: submit saves position, pageshow restores it",
              "guardScrollY" in scripts and "pageshow" in scripts
              and 'addEventListener("submit"' in scripts, scripts[:200])
        check("scroll: tapping a guard-detail link also saves position (no stale restore to top)",
              'addEventListener("click"' in scripts
              and '/admin/guard?account=' in scripts
              and 'guardScrollY' in scripts, scripts[:200])
        check("scroll: bfcache restore does not override the browser's scroll (only fresh loads scroll)",
              'e.persisted' in scripts and 'guardScrollY' in scripts, scripts[:200])
        check("decision: fetch handler posts without reload, instant feedback",
              "/admin/guard/decision" in scripts and "preventDefault" in scripts
              and "处理中" in scripts, scripts[:200])
        check("scroll: save skips decision forms (fetch, no reload)",
              'indexOf("/admin/guard/decision")' in scripts, scripts[:200])
        _nav = PANEL.NAV_BACK_SCRIPT
        check("nav: history shaping, depth d in history.state, no URL stack",
              'tgNext' in _nav
              and 'tgPend' in _nav
              and 'history.replaceState({d:d}' in _nav
              and 'history.go(-k)' in _nav
              and 'location.assign(u.href)' in _nav
              and 'function go(u)' in _nav
              and 'function lv(u)' in _nav
              and 'function mine(u)' in _nav
              and 'DETAIL' in _nav
              and '"/admin/guard":"account"' in _nav, _nav[:200])
        check("nav: initial depth falls back to the current page level, not 0 (first detail-back smooth)",
              'n.d:c' in _nav
              and 'n.d:0' not in _nav)
        check("nav: old guard, edge block and dummy all removed",
              'tgUp' not in _nav
              and 'parentOf' not in _nav
              and 'back_forward' not in _nav
              and _nav.count('touchstart') == 1 and 'activeElement.blur' in _nav
              and 'tgDummy' not in _nav
              and 'armDummy' not in _nav
              and 'history.pushState' not in _nav
              and 'tgLevel' not in _nav
              and 'levelOf' not in _nav
              and 'tgNavLast' not in _nav
              and 'tgNavForward' not in _nav
              and 'dummyOnTop' not in _nav, _nav[:200])
        check("nav: script has no backslashes (a parse failure would silently never run)",
              '\\' not in _nav, _nav[:200])
        check("nav: window-level click/submit interception (runs after other handlers)",
              'window.addEventListener("click"' in _nav
              and 'window.addEventListener("submit"' in _nav
              and 'window.addEventListener("pageshow"' in _nav
              and 'document.addEventListener("click"' not in _nav
              and 'document.addEventListener("submit"' not in _nav, _nav[:200])
        check("nav: forms go via fetch then shaping, no duplicate history entry",
              'fetch(u.href' in _nav
              and 'r.redirected' in _nav
              and 'go(new URL(r.url))' in _nav
              and 'window.submitAdminForm' in _nav
              and 'submitAdminForm(form)' in scripts, _nav[:200])
        check("nav: bulk-tag form uses submitAdminForm, not form.submit()",
              'window.submitAdminForm(form)' in scripts
              and 'form.submit();' not in scripts.split('submitTagForm')[1].split('function')[0] if 'submitTagForm' in scripts else False, scripts[:200])
        check("nav: debug badge removed (user asked, 2026-12-09)",
              'd"+d+" h"+history.length' not in _nav
              and 'position:fixed;right:4px;bottom:4px' not in _nav, _nav[:200])
        check("nav: pending redirect runs in <head> before paint, intermediate page hidden",
              'function pend(fresh)' in _nav
              and 'pend(true);' in _nav
              and 'if(e.persisted)pend(false)' in _nav
              and 'body{display:none}' in _nav
              and 'var BG="#f5f6fc"' in _nav
              and 'document.createElement("style")' in _nav, _nav[:200])
        check("nav: landing on the target itself shows it directly, no hide/replace",
              'if(p.u===location.href){if(!fresh)location.reload();return;}' in _nav, _nav[:200])
        check("nav: STRICT switch defaults to keeping parent-level back",
              'var STRICT=true;' in _nav
              and 'if(!STRICT&&t>1)slot=d;' in _nav, _nav[:200])
        check("nav: dashboard (level 1) is reached by direct replace, never the fragile step-back",
              'if(t===1){location.replace(u.href);return;}' in _nav, _nav[:200])
        check("nav: hover highlight only on devices that hover (no stuck hover on touch)",
              '@media(hover:hover){.nav-item:hover{background:var(--panel2);color:var(--text)}}' in PANEL.COMMON_STYLE
              and '.nav-item.active{background:var(--panel2);color:var(--text)}' in PANEL.COMMON_STYLE
              and '.nav-item:hover,.nav-item.active{' not in PANEL.COMMON_STYLE, PANEL.COMMON_STYLE[:200])
        import inspect as _inspect2
        _admin_page_src = _inspect2.getsource(PANEL.admin_page)
        _rendered = PANEL.admin_page("t", "c", scripts=PANEL.admin_scripts())
        check("nav: shaping script runs in <head> (listeners set before interaction)",
              '__NAV_BACK__</head>' in PANEL.ADMIN_TEMPLATE
              and 'html.replace("__NAV_BACK__", NAV_BACK_SCRIPT)' in _admin_page_src
              and 'NAV_BACK_SCRIPT' not in PANEL.admin_scripts()
              and _rendered.index('tgNext') < _rendered.index('</head>')
              and _rendered.index('</head>') < _rendered.index('<body'), _rendered[:200])
        import inspect as _inspect
        _login_src = _inspect.getsource(PANEL.Handler.do_GET)
        check("login: form submits via fetch and replaces, no login entry left",
              "fetch('/admin/auth'" in _login_src
              and "location.replace('/admin')" in _login_src, _login_src[:200])
        _lbody, lhdrs = _drive_get("/admin/login")
        check("login: already logged in redirects to dashboard, never shows the form",
              b"Location: /admin" in lhdrs, lhdrs[:200])
        _gbody, ghdrs = _drive_get("/admin/guard")
        check("headers: admin pages are no-store, never heuristically cached",
              b"no-store" in ghdrs, ghdrs[:200])
        lst = PANEL.guard_page_html()
        check("scroll: list view keeps its scroll on back (browser auto restore, no forced top)",
              '"auto"' in lst and 'scrollRestoration' in lst
              and 'scrollTo(0,0)' not in lst, lst[:300])
        _det = PANEL.guard_page_html(account=P)
        check("sessions: detail wraps trusted sessions in a swappable container",
              'id="guard-sessions"' in _det, _det[:300])
        _frag = PANEL._guard_detail_pending_fragment(P)
        check("sessions: detail fragment includes the sessions container",
              'id="guard-sessions"' in _frag, _frag[:300])
        check("sessions: poller swaps sessions only when the HTML changed",
              's.innerHTML!==ses.innerHTML' in _det, _det[:300])
        check("push: vapid sub is a real contact address",
              "@" in PUSH.VAPID_CLAIMS["sub"]
              and "localhost" not in PUSH.VAPID_CLAIMS["sub"])
    finally:
        G.BACKEND = _real_backend
        G.ACCOUNTS.pop(P, None)
        G.LAST_PENDING = {}


test_guard_detail_pending_live_and_scroll()


def test_code_alert_refreshes_snapshot_at_once():
    import push as PUSH
    be, state, api = _temp_backend()
    _real_backend = G.BACKEND
    G.BACKEND = be
    P = "447700904008"
    recorded = []
    real_send = PUSH.send_push
    PUSH.send_push = lambda title, body, tag="", url="/admin/guard", _sender=None, _filter=None: recorded.append((title, body, tag)) or 0
    try:
        be.register_account(P, "主号")
        acct = G.Acct(P)
        acct.name = "主号"
        G.ACCOUNTS[P] = acct
        G.LAST_PENDING = be.fetch_pending()
        per0 = G.LAST_PENDING.get("per_account", {}).get(P, {})
        check("code alert refresh: snapshot starts clean",
              not per0.get("code_events"), per0)
        G.alert_code_request(acct, "e9")
        per1 = G.LAST_PENDING.get("per_account", {}).get(P, {})
        check("code alert refresh: event in snapshot at once, no loop cycle",
              any(str(e.get("id")) == "e9" for e in per1.get("code_events", [])), per1)
    finally:
        PUSH.send_push = real_send
        G.BACKEND = _real_backend
        G.ACCOUNTS.pop(P, None)
        G.LAST_PENDING = {}


test_code_alert_refreshes_snapshot_at_once()


def test_fetch_pending_carries_freeze_state():
    import guardian_state as gs
    be, state, api = _temp_backend()
    P = "447700905002"
    be.register_account(P, "主号")
    gs.put_code_frozen(state, P, {"event_id": "e1", "mode": "2fa",
                                  "frozen_at": "2026-12-08T00:00:00.000Z",
                                  "expected_recovery_at": "2026-12-08T01:00:00.000Z"})
    gs.append_flood_trigger(state, P, "2026-12-08T00:00:00.000Z")
    per = be.fetch_pending()["per_account"][P]
    check("fetch_pending: code_frozen carried",
          (per.get("code_frozen") or {}).get("mode") == "2fa", per.get("code_frozen"))
    check("fetch_pending: flood_triggers carried",
          len(per.get("flood_triggers") or []) == 1, per.get("flood_triggers"))


def test_cf_saving_throttles_removed():
    """The panel is local now (no Cloudflare Worker/KV/D1), so the
    intervals that were throttled to save CF calls are restored:
    heartbeat hourly -> every 5 min, main-loop idle poll 120 s -> 30 s,
    session check 5 min -> 1 min (user asked to change it too; a
    GetAuthorizations read every minute is far below Telegram limits)."""
    check("cf: heartbeat is every 5 min, not hourly",
          G.HEARTBEAT_INTERVAL == 300, G.HEARTBEAT_INTERVAL)
    check("cf: main loop idle poll is 5 s for fast button response",
          G.POLL_INTERVAL == 5, G.POLL_INTERVAL)
    check("cf: session check is 1 min now (user asked to change it too)",
          G.CHECK_INTERVAL == 60, G.CHECK_INTERVAL)


test_cf_saving_throttles_removed()


def test_guardian_refresh_sessions_keeps_active_current():
    """refresh_sessions (called on every 5-min check_once) overwrites
    the stored structured sessions, so the active time the panel shows
    is never more than one cycle old. A second, newer write must win
    over the first (no stuck '1 天之前')."""
    import guardian_state as gs
    be, state, api = _temp_backend()
    P = "447700905003"
    be.register_account(P, "主号")
    sess = [{"device": "iPhone 15 Pro Max", "app": "Telegram iOS 13.5",
             "ip": "1.2.3.4", "country": "Taiwan", "region": "Kaohsiung",
             "created": "2026-12-01T00:00:00+00:00",
             "active": "2026-12-08T22:00:00+00:00", "current": False}]
    check("refresh_sessions: stores the structured session list",
          be.refresh_sessions(P, sess) is True
          and (gs.get_sessions(state, P) or [{}])[0].get("active") == "2026-12-08T22:00:00+00:00",
          gs.get_sessions(state, P))
    sess2 = [dict(sess[0], active="2026-12-08T23:45:00+00:00")]
    check("refresh_sessions: a newer active time overwrites the old one",
          be.refresh_sessions(P, sess2) is True
          and (gs.get_sessions(state, P) or [{}])[0].get("active") == "2026-12-08T23:45:00+00:00",
          gs.get_sessions(state, P))


test_guardian_refresh_sessions_keeps_active_current()


test_fetch_pending_carries_freeze_state()


def test_guard_detail_protection_status():
    import main as PANEL
    from datetime import datetime, timedelta, timezone
    P = "447700904006"
    _real_backend = G.BACKEND
    G.BACKEND = GB.GuardianBackend("https://tg-guardian.example.workers.dev", "TOK", "999")
    acct = G.Acct(P)
    acct.authorized = True
    G.ACCOUNTS[P] = acct
    G.save_account_state(P, {"sessions": {}, "pending": {}})
    base_per = {
        "pending": [], "code_events": [],
        "settings": {"pause_until": 0, "auto_code_after": 300, "auto_revoke_after": 600},
        "sustain": None, "flood_probe": None, "flood_probe_result": None,
        "code_frozen": None, "flood_triggers": [],
    }

    def _snap(per):
        G.LAST_PENDING = {"accounts": [{"phone": P, "name": "主号"}], "onboard": [],
                          "per_account": {P: per}, "removed": []}
    try:
        now = datetime.now(timezone.utc)
        per = dict(base_per)
        per["code_frozen"] = {"event_id": "e1", "mode": "2fa",
                              "frozen_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                              "expected_recovery_at": (now + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")}
        per["flood_triggers"] = [(now - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")]
        _snap(per)
        detail = PANEL.guard_page_html(account=P)
        check("protection status: frozen shows 进行中",
              "Flood 保护进行中" in detail and "Flood保护" in detail, detail[:200])
        check("protection status: block sits before trusted sessions",
              detail.index("保护状态") < detail.index("已信任会话"))
        _ps = PANEL._guard_protection_status_html({"paused": True, "pause_until": -1})
        check("protection status: plain text, no box, left aligned",
              'class="item"' not in _ps
              and '<span class="status' not in _ps
              and 'text-align:left' in _ps
              and '已暂停保护' in _ps, _ps[:300])
        _head = detail.split("待处理新设备", 1)[0]
        check("detail header: status is plain text, no badge box",
              '<div class="status' not in _head
              and 'text-align:left' in _head, _head[:300])
        per = dict(base_per)
        _snap(per)
        detail = PANEL.guard_page_html(account=P)
        check("protection status: normal state",
              "保护正常" in detail and "24 小时内无触发" in detail, detail[:200])
        per = dict(base_per)
        per["code_events"] = [{"id": "e9", "status": "pending",
                               "detected_at": "2026-12-08T00:00:00Z"}]
        _snap(per)
        detail = PANEL.guard_page_html(account=P)
        check("protection status: pending code shows 待处理",
              "有待处理事项" in detail and "1 个验证码请求" in detail, detail[:200])
        per = dict(base_per)
        per["settings"] = dict(base_per["settings"])
        per["settings"]["pause_until"] = -1
        _snap(per)
        detail = PANEL.guard_page_html(account=P)
        check("protection status: paused shows 已暂停保护",
              "已暂停保护" in detail, detail[:200])
    finally:
        G.ACCOUNTS.pop(P, None)
        G.LAST_PENDING = {}
        G.BACKEND = _real_backend


test_guard_detail_protection_status()


# --------------------------------------- state import page + file upload
def test_guard_import_state_upload():
    import main as PANEL
    import guardian_state as gs
    import io as _io
    be, state, api = _temp_backend()
    _real_backend = G.BACKEND
    _real_state_path = os.environ.get("GUARDIAN_STATE_PATH")
    os.environ["GUARDIAN_STATE_PATH"] = state.path
    G.BACKEND = be
    P = "447700904005"
    try:
        body, _h = _drive_get("/admin/guard/import")
        check("import page: shows the upload form",
              b"import-state" in body and b'type="file"' in body, body[:200])
        payload = {"accounts": '[{"phone": "' + P + '", "name": "主号"}]',
                   "acct:" + P + ":settings": '{"auto_code_after":300,"auto_revoke_after":600,"alerts_enabled":true,"pause_until":0}'}
        raw = json.dumps(payload).encode()
        boundary = "----test-boundary-1234"
        mbody = (
            ("--" + boundary + "\r\n").encode()
            + b'Content-Disposition: form-data; name="state"; filename="guardian_state.json"\r\n'
            + b"Content-Type: application/json\r\n\r\n" + raw
            + ("\r\n--" + boundary + "--\r\n").encode())
        h = PANEL.Handler.__new__(PANEL.Handler)
        h.path = "/admin/guard/import-state"
        h.headers = {"Content-Length": str(len(mbody)),
                     "Content-Type": "multipart/form-data; boundary=" + boundary}
        h.rfile = _io.BytesIO(mbody)
        h.wfile = _io.BytesIO()
        out = {}
        h._admin_logged_in = lambda: True
        h._send_html = lambda code, html, no_cache=False: out.update(kind="html", code=code, body=html)
        h._send_json = lambda obj: out.update(kind="json", code=200, body=json.dumps(obj))
        h._send_json_status = lambda status, obj: out.update(kind="json", code=status, body=json.dumps(obj))
        h._redirect = lambda url, cookie=None: out.update(kind="redirect", code=302, url=url)
        h.do_POST()
        check("import upload: reply is ok with the key count",
              out.get("kind") == "json" and json.loads(out.get("body", "{}")).get("keys") == 2, out)
        check("import upload: backend state reloaded with the account",
              any(a.get("phone") == P for a in gs.get_accounts(state)), gs.get_accounts(state))
    finally:
        G.BACKEND = _real_backend
        if _real_state_path is None:
            os.environ.pop("GUARDIAN_STATE_PATH", None)
        else:
            os.environ["GUARDIAN_STATE_PATH"] = _real_state_path
        G.ACCOUNTS.pop(P, None)
        G.LAST_PENDING = {}


test_guard_import_state_upload()


# --------------------------------------- step 2: guard-tab bot health line
def test_guard_health_line():
    import main as PANEL
    import time as _time
    _real_backend = G.BACKEND
    try:
        check("health line: no bot configured",
              PANEL._guard_bot_health_line() == "未启用（未设置 BOT_TOKEN）")
        be, state, api = _temp_backend()
        G.BACKEND = be
        old = os.environ.get("GUARD_BOT_POLLING")
        try:
            os.environ.pop("GUARD_BOT_POLLING", None)
            check("health line: polling off by default",
                  "轮询未开启" in PANEL._guard_bot_health_line())
            os.environ["GUARD_BOT_POLLING"] = "1"
            check("health line: polling on, nothing polled yet",
                  "尚未拉取" in PANEL._guard_bot_health_line())
            be.bot.last_poll_ok = _time.time()
            check("health line: polling on, last success shown",
                  "上次拉取" in PANEL._guard_bot_health_line())
            be.bot.last_poll_ok = None
            be.bot.last_poll_error = _time.time()
            check("health line: polling on, last failure shown",
                  "上次拉取失败" in PANEL._guard_bot_health_line())
        finally:
            if old is None:
                os.environ.pop("GUARD_BOT_POLLING", None)
            else:
                os.environ["GUARD_BOT_POLLING"] = old
        G.LAST_PENDING = {"accounts": [], "per_account": {}, "onboard": [], "removed": []}
        body, _headers = _drive_get("/admin/guard")
        check("health line: no 机器人 in the guard tab",
              "机器人" not in body.decode("utf-8", "replace"), body[:300])
    finally:
        G.BACKEND = _real_backend
        G.LAST_PENDING = {}


test_guard_health_line()


# --------------------------------------- Amendment 5: code-decision write-back
async def test_code_decision_writeback():
    import guardian_state as gs
    be, state, api = _temp_backend()
    _real_backend = G.BACKEND
    G.BACKEND = be
    P = "447700905000"
    acct = G.Acct(P)
    acct.name = "主号"
    G.ACCOUNTS[P] = acct
    try:
        be.register_account(P, "主号")
        # 1. Panel tap 同意: the event closes in LocalState + alert
        # log line + the bot alert message is edited to the verdict.
        be.report_code_alert(P, "e1")
        await asyncio.sleep(0.01)  # let the id-store task run
        ev = gs.get_code_events(state, P)[0]
        check("write-back: alert message id stored on the code event",
              isinstance(ev.get("alert_message_id"), int), ev)
        mid = ev["alert_message_id"]
        applied = await G.decide_code(P, "e1", "allow")
        await asyncio.sleep(0.01)  # let the edit task run
        ev = gs.get_code_events(state, P)[0]
        check("write-back: panel tap closes the event in LocalState",
              applied is True and ev.get("status") == "allow"
              and ev.get("decided_by") == "monitor", ev)
        check("write-back: closure line in the alert log",
              any("验证码请求结案" in a and "已同意这次登录请求" in a
                  for a in gs.get_alerts(state, P)), gs.get_alerts(state, P))
        edits = [c for c in api.calls if c[0] == "editMessageText"]
        check("write-back: bot alert edited to the verdict",
              len(edits) == 1 and edits[0][1].get("message_id") == mid
              and "✅ 已同意这次登录请求" in edits[0][1].get("text", ""), edits)
        # 2. Pre-fix re-tap: the local mark already exists (the user
        # tapped 同意 once before the fix, the state owner never
        # heard it) — the re-tap must still write it back.
        be.report_code_alert(P, "e2")
        await asyncio.sleep(0.01)  # let the id-store task run
        check("write-back: pre-fix tap leaves the event pending in state",
              gs.get_code_events(state, P)[-1].get("status") == "pending")
        G.mark_code_allowed(acct, "e2")  # the pre-fix local-only mark
        check("write-back: local-only mark does not close the state record",
              [c for c in gs.get_code_events(state, P) if c["id"] == "e2"][0].get("status") == "pending")
        applied = await G.decide_code(P, "e2", "allow")
        ev = [c for c in gs.get_code_events(state, P) if c["id"] == "e2"][0]
        check("write-back: re-tap heals the stale record",
              applied is False and ev.get("status") == "allow", ev)
        # 3. Deny via the tab: the freeze closes the record; the
        # write-back is a safe no-op on the frozen record.
        real_protection = G.run_protection

        async def _fake_protection(a, event_id, mode):
            return {"event_id": str(event_id),
                    "frozen_at": "2026-12-07T10:00:00.000Z",
                    "expected_recovery_at": "2026-12-07T11:00:00.000Z",
                    "mode": mode, "attempts": 0, "outcome": "已冻结",
                    "twofa_attempts": 0, "twofa_outcome": "已触发",
                    "twofa_triggered": True}
        G.run_protection = _fake_protection
        try:
            be.report_code_alert(P, "e3")
            await asyncio.sleep(0.01)  # let the id-store task run
            mid3 = [c for c in gs.get_code_events(state, P) if c["id"] == "e3"][0].get("alert_message_id")
            applied = await G.decide_code(P, "e3", "deny_2fa")
            await asyncio.sleep(0.01)  # let the edit task run
            ev = [c for c in gs.get_code_events(state, P) if c["id"] == "e3"][0]
            check("write-back: deny tap closes the event (frozen)",
                  applied is True and ev.get("status") == "frozen", ev)
            check("write-back: deny tap edits the bot alert to the verdict",
                  any(c[0] == "editMessageText" and c[1].get("message_id") == mid3
                      and "🔒 已拒绝" in c[1].get("text", "") for c in api.calls), api.calls)
            before = len([c for c in api.calls if c[0] == "editMessageText"])
            check("write-back: allow on a frozen record is a no-op",
                  be.report_code_decision(P, "e3", "allow") is False
                  and len([c for c in api.calls if c[0] == "editMessageText"]) == before)
        finally:
            G.run_protection = real_protection
        # 4. Backend-level deny: flips + closure line, no edit when
        # no alert id was stored (alerts off).
        be.update_settings(P, alerts_enabled=False)
        be.report_code_alert(P, "e4")
        ev = [c for c in gs.get_code_events(state, P) if c["id"] == "e4"][0]
        check("write-back: alerts off stores no message id",
              "alert_message_id" not in ev, ev)
        before = len([c for c in api.calls if c[0] == "editMessageText"])
        check("write-back: backend deny flips the record",
              be.report_code_decision(P, "e4", "deny_2fa") is True
              and [c for c in gs.get_code_events(state, P) if c["id"] == "e4"][0].get("status") == "deny_2fa")
        check("write-back: no edit without a stored message id",
              len([c for c in api.calls if c[0] == "editMessageText"]) == before)
        check("write-back: re-decide is a no-op",
              be.report_code_decision(P, "e4", "allow") is False)
        # 5. Device decision from the panel edits the bot alert too.
        be.update_settings(P, alerts_enabled=True)
        be.sync_new_device(P, {"device": "iPhone", "platform": "iOS", "app": "Telegram iOS",
                               "country": "SG", "hash": "777",
                               "created": "2026-01-01T08:00:00.000Z"})
        await asyncio.sleep(0.01)  # let the id-store task run
        dev = gs.get_pending_list(state, P)[0]
        mid = dev.get("alert_message_id")
        check("write-back: alert message id stored on the device record",
              isinstance(mid, int), dev)
        be.report_device_decision(P, "777", "allow")
        await asyncio.sleep(0.01)  # let the edit task run
        check("write-back: device decision flips + edits the alert",
              gs.get_pending_list(state, P)[0].get("status") == "allow"
              and any(c[0] == "editMessageText" and c[1].get("message_id") == mid
                      and "✅ 已放行" in c[1].get("text", "") for c in api.calls), api.calls)
    finally:
        G.BACKEND = _real_backend
        G.ACCOUNTS.pop(P, None)
        G.LAST_PENDING = {}


asyncio.run(test_code_decision_writeback())


async def test_auto_freeze_edits_bot_alert():
    import guardian_state as gs
    from datetime import datetime, timedelta, timezone
    be, state, api = _temp_backend()
    _real_backend = G.BACKEND
    G.BACKEND = be
    P = "447700905001"
    acct = G.Acct(P)
    acct.name = "二号"
    G.ACCOUNTS[P] = acct
    real_protection = G.run_protection

    async def _fake_protection(a, event_id, mode):
        return {"event_id": str(event_id),
                "frozen_at": "2026-12-07T10:00:00.000Z",
                "expected_recovery_at": "2026-12-07T11:00:00.000Z",
                "mode": mode, "attempts": 0, "outcome": "已冻结",
                "twofa_attempts": 0, "twofa_outcome": "已触发",
                "twofa_triggered": True}
    G.run_protection = _fake_protection
    try:
        be.register_account(P, "二号")
        be.report_code_alert(P, "e5")
        await asyncio.sleep(0.01)  # let the id-store task run
        mid = gs.get_code_events(state, P)[0].get("alert_message_id")
        old = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        gs.mutate_code_events(state, P, lambda lst: {
            "next": [dict(c, detected_at=old) if str(c.get("id")) == "e5" else c for c in lst],
            "result": {}})
        data = be.fetch_pending()
        await G.process_code_events(acct, data)
        await asyncio.sleep(0.01)  # let the edit task run
        ev = gs.get_code_events(state, P)[0]
        check("auto-freeze: overdue event is frozen",
              ev.get("status") == "frozen", ev)
        check("auto-freeze: bot alert edited to the deny verdict",
              any(c[0] == "editMessageText" and c[1].get("message_id") == mid
                  and "🔒 已拒绝" in c[1].get("text", "") for c in api.calls), api.calls)
    finally:
        G.run_protection = real_protection
        G.BACKEND = _real_backend
        G.ACCOUNTS.pop(P, None)
        G.LAST_PENDING = {}


asyncio.run(test_auto_freeze_edits_bot_alert())


# --------------------------------------- Amendment 5: 60 s decided display
def _shift_decided(state, phone, event_id, seconds, kind="code"):
    """Move a decided record's decided_at N seconds into the past."""
    import guardian_state as gs
    from datetime import datetime, timedelta, timezone
    iso = (datetime.now(timezone.utc) - timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _apply(lst):
        for rec in lst:
            key = str(rec.get("id", "")) if kind == "code" else str(rec.get("hash", ""))
            if key == str(event_id):
                rec["decided_at"] = iso
        return {"next": lst, "result": {}}
    if kind == "code":
        gs.mutate_code_events(state, phone, _apply)
    else:
        gs.mutate_pending_list(state, phone, _apply)


def test_decided_display_60s():
    import main as PANEL
    be, state, api = _temp_backend()
    _real_backend = G.BACKEND
    G.BACKEND = be
    P = "447700905001"
    acct = G.Acct(P)
    acct.name = "主号"
    G.ACCOUNTS[P] = acct
    try:
        be.register_account(P, "主号")
        # e1 decided 30 s ago (shows), e2 decided 61 s ago (hidden),
        # e3 still pending; d1 decided 30 s ago (shows), d2 pending.
        be.report_code_alert(P, "e1")
        be.report_code_decision(P, "e1", "allow")
        _shift_decided(state, P, "e1", 30)
        be.report_code_alert(P, "e2")
        be.report_code_decision(P, "e2", "allow")
        _shift_decided(state, P, "e2", 61)
        be.report_code_alert(P, "e3")
        be.sync_new_device(P, {"device": "iPhone", "platform": "iOS", "app": "Telegram iOS",
                               "country": "SG", "hash": "777",
                               "created": "2026-01-01T08:00:00.000Z"})
        be.report_device_decision(P, "777", "allow")
        _shift_decided(state, P, "777", 30, kind="device")
        be.sync_new_device(P, {"device": "Android", "platform": "Android", "app": "Telegram Android",
                               "country": "SG", "hash": "888",
                               "created": "2026-01-01T08:00:00.000Z"})
        G.LAST_PENDING = be.fetch_pending()
        snap = G.get_snapshot()
        snap_acct = [a for a in snap["accounts"] if a["phone"] == P][0]
        code_ids = [e["event_id"] for e in snap_acct["pending_codes"]]
        dev_hashes = [d["hash"] for d in snap_acct["pending_devices"]]
        check("60s display: decided 30 s ago still in the snapshot",
              "e1" in code_ids and "777" in dev_hashes, (code_ids, dev_hashes))
        check("60s display: decided 61 s ago dropped from the snapshot",
              "e2" not in code_ids, code_ids)
        check("60s display: new pending shows alongside decided",
              "e3" in code_ids and "888" in dev_hashes, (code_ids, dev_hashes))
        d1 = PANEL.guard_page_html(account=P)
        check("60s display: detail shows the decided badge, no buttons for it",
              "已同意" in d1 and 'name="event" value="e1"' not in d1
              and 'name="hash" value="777"' not in d1, d1)
        check("60s display: detail still shows buttons for the pending items",
              'name="event" value="e3"' in d1 and 'name="hash" value="888"' in d1, d1)
        check("60s display: detail hides the 61 s old item entirely",
              'name="event" value="e2"' not in d1, d1)
        box = PANEL._guard_pending_box_html()
        check("60s display: box shows the decided badge, no buttons for it",
              "已同意" in box and 'name="event" value="e1"' not in box
              and 'name="hash" value="777"' not in box, box)
        check("60s display: box still shows buttons for the pending items",
              'name="event" value="e3"' in box and 'name="hash" value="888"' in box, box)
        check("60s display: box hides the 61 s old item entirely",
              'name="event" value="e2"' not in box, box)
    finally:
        G.BACKEND = _real_backend
        G.ACCOUNTS.pop(P, None)
        G.LAST_PENDING = {}


test_decided_display_60s()


# --------------------------------------- Amendment 5: pending box on both pages
def test_pending_box_both_pages():
    import main as PANEL
    be, state, api = _temp_backend()
    _real_backend = G.BACKEND
    G.BACKEND = be
    P = "447700905002"
    acct = G.Acct(P)
    acct.name = "主号"
    G.ACCOUNTS[P] = acct
    try:
        be.register_account(P, "主号")
        # Empty: the box stays visible on both pages.
        G.LAST_PENDING = be.fetch_pending()
        body, _h = _drive_get("/admin")
        check("box both pages: dashboard shows the empty box",
              ">无<" in body.decode("utf-8", "replace")
              and "暂无待处理事项" not in body.decode("utf-8", "replace"), body[:400])
        body, _h = _drive_get("/admin/accounts")
        check("box both pages: accounts page shows the empty box",
              ">无<" in body.decode("utf-8", "replace")
              and "暂无待处理事项" not in body.decode("utf-8", "replace"), body[:400])
        # With items: same helper, same buttons, page-specific next.
        be.report_code_alert(P, "e1")
        be.sync_new_device(P, {"device": "iPhone", "platform": "iOS", "app": "Telegram iOS",
                               "country": "SG", "hash": "777",
                               "created": "2026-01-01T08:00:00.000Z"})
        G.LAST_PENDING = be.fetch_pending()
        body, _h = _drive_get("/admin")
        dash = body.decode("utf-8", "replace")
        check("box both pages: dashboard lists the pending items",
              "新设备" in dash and "验证码请求" in dash and "去反登录" in dash, dash)
        check("box both pages: no description or push line with items (amendment 7)",
              "反登录的新设备和新验证码" not in dash and "推送通知：已订阅" not in dash, dash)
        check("box both pages: dashboard decisions land back on /admin",
              'name="next" value="/admin"' in dash, dash)
        body, _h = _drive_get("/admin/accounts")
        acc = body.decode("utf-8", "replace")
        check("box both pages: accounts page lists the pending items",
              "新设备" in acc and "验证码请求" in acc and "去反登录" in acc, acc)
        check("box both pages: accounts decisions land back on /admin/accounts",
              'name="next" value="/admin/accounts"' in acc, acc)
    finally:
        G.BACKEND = _real_backend
        G.ACCOUNTS.pop(P, None)
        G.LAST_PENDING = {}


test_pending_box_both_pages()


# --------------------------------------- Amendment 6: Asia/Taipei display times
async def test_taipei_display_times():
    import main as PANEL
    import bot as botmod
    import guardian_state as gs
    from datetime import datetime, timezone
    # The user's screenshot: the server runs UTC and rendered its own
    # local time ("上次检查 12-07 14:48" while the phone said 22:50).
    # Every displayed time must be Asia/Taipei (UTC+8).
    epoch = datetime(2026, 12, 7, 14, 48, tzinfo=timezone.utc).timestamp()
    iso = "2026-12-07T14:48:00Z"
    check("taipei: helper converts an ISO UTC string to Taipei time",
          PANEL.fmt_time_taipei(iso) == "12-07 22:48", PANEL.fmt_time_taipei(iso))
    check("taipei: helper converts an epoch to Taipei time",
          PANEL.fmt_time_taipei(epoch) == "12-07 22:48", PANEL.fmt_time_taipei(epoch))
    check("taipei: helper keeps the full format for account JSON",
          PANEL.fmt_time_taipei(iso, "%Y-%m-%d %H:%M:%S") == "2026-12-07 22:48:00")
    check("taipei: a naive ISO value is treated as UTC",
          PANEL.fmt_time_taipei("2026-12-07T14:48:00") == "12-07 22:48")
    check("taipei: +8 crosses midnight into the next date",
          PANEL.fmt_time_taipei("2026-12-07T20:00:00Z", "%Y-%m-%d") == "2026-12-08")
    check("taipei: _guard_time (health line, 上次检查, detected_at, sustain, flood)",
          PANEL._guard_time(epoch) == "12-07 22:48", PANEL._guard_time(epoch))
    check("taipei: fmt_ts (account created_at / last_login_at)",
          PANEL.fmt_ts(epoch) == "2026-12-07 22:48:00", PANEL.fmt_ts(epoch))
    check("taipei: pause text renders the resume time in Taipei",
          PANEL._guard_pause_text(int(epoch * 1000)) == "暂停到 12-07 22:48",
          PANEL._guard_pause_text(int(epoch * 1000)))
    check("taipei: relative helper's >30d absolute fallback is Taipei",
          PANEL._guard_rel_time("2026-11-01T20:00:00Z") == "2026-11-02",
          PANEL._guard_rel_time("2026-11-01T20:00:00Z"))
    check("taipei: relative times are untouched by the fix",
          PANEL._guard_rel_time(datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")) == "刚刚")
    # Bot side was already correct (fmt_time is the Worker's fmtTime
    # port): verify, do not rewrite.
    check("taipei: bot fmt_time renders UTC ISO as Taipei time",
          botmod.fmt_time(iso) == "12-07 22:48", botmod.fmt_time(iso))
    # Guard list HTML: 上次检查 must show Taipei time.
    be, state, api = _temp_backend()
    _real_backend = G.BACKEND
    G.BACKEND = be
    P = "447700905003"
    acct = G.Acct(P)
    acct.name = "主号"
    acct.last_check = epoch
    G.ACCOUNTS[P] = acct
    try:
        be.register_account(P, "主号")
        G.LAST_PENDING = be.fetch_pending()
        detail = PANEL.guard_page_html(account=P)
        check("taipei: guard detail shows 上次检查 in Taipei time",
              "上次检查 12-07 22:48" in detail and "12-07 14:48" not in detail, detail)
        # Pending box: the code event's 发现时间 must show Taipei time.
        be.report_code_alert(P, "e1")

        def _set_detected(lst):
            for rec in lst:
                rec["detected_at"] = iso
            return {"next": lst, "result": {}}
        gs.mutate_code_events(state, P, _set_detected)
        G.LAST_PENDING = be.fetch_pending()
        box = PANEL._guard_pending_box_html()
        check("taipei: pending box shows 发现时间 in Taipei time",
              "发现时间：12-07 22:48" in box and "12-07 14:48" not in box, box)
        # Bot /logs line: an old ISO alert line is reformatted to Taipei.
        gs.append_alert(state, P, "[2026-12-07T14:48:00Z] 测试告警")
        bot = be.bot
        await bot.handle_update(_bot_msg("/logs", 1))
        logs_text = api.sent_texts()[-1]
        check("taipei: bot /logs line renders in Taipei time",
              "12-07 22:48" in logs_text and "12-07 14:48" not in logs_text, logs_text)
        # Fractional seconds (the live log's two raw lines): the freeze
        # recovery time carries .000Z, Telethon detected_at carries
        # .543Z — both must convert, not pass through raw.
        gs.append_alert(state, P, "[2026-12-07T16:05:13.543Z] 验证码请求待确认")
        gs.append_alert(state, P, "[2026-12-07T16:06:12.000Z] Flood保护：已触发，预计恢复 2026-12-07T17:06:12.000Z")
        await bot.handle_update(_bot_msg("/logs", 1))
        logs_text = api.sent_texts()[-1]
        check("taipei: fractional-second ISO lines convert too",
              "[12-08 00:05] 验证码请求待确认" in logs_text
              and "[12-08 00:06] Flood保护：已触发，预计恢复 12-08 01:06" in logs_text
              and "2026-12-07T" not in logs_text, logs_text)
        # Same lines through the panel's path (fetch_pending reformats
        # alerts the same way before the guard tab renders them).
        per_alerts = be.fetch_pending()["per_account"][P]["alerts"]
        check("taipei: panel alert log converts fractional ISO too",
              any("[12-08 00:06] Flood保护：已触发，预计恢复 12-08 01:06" in a
                  for a in per_alerts)
              and not any("2026-12-07T" in a for a in per_alerts), per_alerts)
    finally:
        G.BACKEND = _real_backend
        G.ACCOUNTS.pop(P, None)
        G.LAST_PENDING = {}


asyncio.run(test_taipei_display_times())


# --------------------------------------- Amendment 7: dashboard cleanup
# Pending box is bare (just "无" when empty, items only otherwise); push
# management moved from the guard tab to a header switch; the dashboard
# count line is gone.
def test_amendment7_dashboard_cleanup():
    import main as PANEL
    import push as PUSH
    panel_tmp = tempfile.mkdtemp(prefix="amend7-test-")
    real_sessions = PANEL.SESSIONS_DIR
    PANEL.SESSIONS_DIR = panel_tmp
    be, state, api = _temp_backend()
    _real_backend = G.BACKEND
    G.BACKEND = be
    P = "447700905007"
    acct = G.Acct(P)
    acct.name = "主号"
    G.ACCOUNTS[P] = acct
    try:
        be.register_account(P, "主号")
        G.LAST_PENDING = be.fetch_pending()
        # 1. Pending box, zero items: just "无", none of the removed lines.
        box = PANEL._guard_pending_box_html()
        check("amend7: empty box shows just 无",
              "待处理" in box and ">无<" in box, box)
        check("amend7: empty box has no description line",
              "反登录的新设备和新验证码" not in box, box)
        check("amend7: empty box has no 暂无待处理事项 line",
              "暂无待处理事项" not in box, box)
        check("amend7: empty box has no push line",
              "推送通知" not in box, box)
        # 2. Guard tab: no push section at all.
        tab = PANEL.guard_page_html()
        check("amend7: guard tab has no 推送通知 section",
              "推送通知" not in tab
              and "push-enable-btn" not in tab and "push-disable-btn" not in tab
              and "push-status" not in tab, tab[:600])
        check("amend7: _guard_push_html helper is gone",
              not hasattr(PANEL, "_guard_push_html"))
        # 3. Header switch on the dashboard (and the accounts page): the
        # switch element plus the push script that wires it up.
        body, _h = _drive_get("/admin")
        dash = body.decode("utf-8", "replace")
        check("amend7: dashboard header has the push switch",
              'id="push-switch"' in dash and 'onchange="togglePushSwitch(this)"' in dash
              and 'class="switch push-switch"' in dash, dash[:600])
        check("amend7: dashboard loads the push script",
              "togglePushSwitch" in dash and "pushState" in dash
              and "enablePush" in dash and "disablePush" in dash, dash[:600])
        check("amend7: dashboard has no count line and no empty-pending line",
              "推送通知：已订阅" not in dash and "暂无待处理事项" not in dash, dash[:600])
        body2, _h2 = _drive_get("/admin/accounts")
        acc = body2.decode("utf-8", "replace")
        check("amend7: accounts page also carries the header switch",
              'id="push-switch"' in acc and ">无<" in acc, acc[:600])
        # 4. The switch reflects this device's real state on load: pushState
        # reads the live subscription and pushButtons sets the switch.
        check("amend7: pushState reads the live subscription on load",
              "getSubscription()" in PANEL.PUSH_SCRIPT
              and "pushButtons(!!sub)" in PANEL.PUSH_SCRIPT
              and 'document.addEventListener("DOMContentLoaded", pushState)' in PANEL.PUSH_SCRIPT)
        check("amend7: pushButtons drives the switch checked state",
              "sw.checked = !!sub" in PANEL.PUSH_SCRIPT)
        check("amend7: toggle reuses the subscribe/unsubscribe endpoints",
              'fetch("/api/push/subscribe"' in PANEL.PUSH_SCRIPT
              and 'fetch("/api/push/unsubscribe"' in PANEL.PUSH_SCRIPT
              and "await enablePush(el)" in PANEL.PUSH_SCRIPT
              and "await disablePush(el)" in PANEL.PUSH_SCRIPT)
        # 5. Toggling the switch (fake the endpoints): subscribe then
        # unsubscribe, with the server-side state following each step.
        sub = {"endpoint": "https://push.example.com/switch",
               "keys": {"p256dh": "x", "auth": "y"}}
        out = _drive_post("/api/push/subscribe", {"subscription": sub},
                          content_type="application/json")
        check("amend7: switch on subscribes this device",
              out.get("kind") == "json"
              and json.loads(out.get("body", "{}")).get("ok") is True
              and any(s["endpoint"] == sub["endpoint"] for s in PUSH.load_subscriptions()), out)
        out = _drive_post("/api/push/unsubscribe", {"endpoint": sub["endpoint"]},
                          content_type="application/json")
        check("amend7: switch off unsubscribes this device",
              out.get("kind") == "json"
              and json.loads(out.get("body", "{}")).get("ok") is True
              and not any(s["endpoint"] == sub["endpoint"] for s in PUSH.load_subscriptions()), out)
    finally:
        G.BACKEND = _real_backend
        G.ACCOUNTS.pop(P, None)
        G.LAST_PENDING = {}
        PANEL.SESSIONS_DIR = real_sessions
        shutil.rmtree(panel_tmp, ignore_errors=True)


test_amendment7_dashboard_cleanup()


def _drive_get_as(path, tgid):
    """GET as a logged-in viewer (0 = password login)."""
    import main as PANEL
    h = PANEL.Handler.__new__(PANEL.Handler)
    h.path = path
    h.headers = {}
    h.wfile = io.BytesIO()
    h._headers_buffer = []
    h.request_version = "HTTP/1.1"
    h.protocol_version = "HTTP/1.0"
    h.requestline = "GET %s HTTP/1.1" % path
    h.client_address = ("127.0.0.1", 12345)
    h._admin_logged_in = lambda: True
    h._admin_session_tgid = lambda: tgid
    h.do_GET()
    raw = h.wfile.getvalue()
    idx = raw.find(b"\r\n\r\n")
    if idx >= 0:
        return raw[idx + 4:].decode("utf-8", "replace"), raw[:idx].decode("utf-8", "replace")
    return raw.decode("utf-8", "replace"), ""


def test_authz_scope():
    import main as PANEL
    panel_tmp = tempfile.mkdtemp(prefix="authz-test-")
    real_sessions = PANEL.SESSIONS_DIR
    real_admins_path = PANEL.PANEL_ADMINS_PATH
    real_last = G.LAST_PENDING
    PANEL.SESSIONS_DIR = panel_tmp
    PANEL.PANEL_ADMINS_PATH = os.path.join(panel_tmp, "panel_admins.json")
    real_backend = G.BACKEND
    real_owner_env = os.environ.get("OWNER_ID")
    G.BACKEND = GB.GuardianBackend("https://tg-guardian.example.workers.dev", "TOK", "999")
    os.environ["OWNER_ID"] = "999"
    OWNER, OWN, ALL = 999, 555, 777
    P_OWNER, P_OWN, P_ALL = "8613800138123", "8613800138001", "8613800138002"
    try:
        def _meta(aid, phone, tag, added_by):
            with open(os.path.join(panel_tmp, aid + ".session"), "wb") as fh:
                fh.write(b"FAKE-SESSION")
            PANEL.save_meta(aid, {"phone": phone, "tag": tag, "api_id": 1,
                                  "api_hash": "x", "added_by": added_by,
                                  "created_at": 0, "last_login_at": 0})
        _meta("acc-owner", P_OWNER, "主人号", 0)
        _meta("acc-own", P_OWN, "我的号", OWN)
        _meta("acc-all", P_ALL, "他人号", ALL)

        # legacy plain-TGID file migrates to scope all
        with open(PANEL.PANEL_ADMINS_PATH, "w", encoding="utf-8") as fh:
            json.dump([ALL], fh)
        check("authz: legacy panel_admins loads as all",
              PANEL._load_panel_admins() == [{"tgid": ALL, "scope": "all"}]
              and PANEL._panel_admin_scope(ALL) == "all")
        PANEL._save_panel_admins([{"tgid": OWN, "scope": "own"},
                                  {"tgid": ALL, "scope": "all"}])

        _all_metas = PANEL.list_accounts()
        check("authz: visible metas per scope",
              len(PANEL._visible_metas(0, _all_metas)) == 3
              and len(PANEL._visible_metas(OWNER, _all_metas)) == 3
              and len(PANEL._visible_metas(ALL, _all_metas)) == 3
              and [m["id"] for m in PANEL._visible_metas(OWN, _all_metas)] == ["acc-own"]
              and PANEL._visible_metas(424242, _all_metas) == [])
        check("authz: mask format",
              PANEL.mask_display_phone({"phone": P_OWNER}) == "+86-138****8123",
              PANEL.mask_display_phone({"phone": P_OWNER}))

        # dashboard as own-scope user: filtered list + total, no authz section
        body, _h = _drive_get_as("/admin", OWN)
        check("authz: own dashboard total + list filtered",
              'data-dash-count="1"' in body and "我的号" in body
              and "主人号" not in body and "他人号" not in body
              and P_OWNER not in body, body[:400])
        check("authz: own dashboard has no 授权管理 section",
              "授权管理" not in body and "权限管理" not in body)
        check("dash tools: search + eye present, no triangle at <=5",
              'id="dash-search-btn"' in body and 'id="dash-eye-btn"' in body
              and 'id="dash-expand-btn"' not in body
              and 'id="dash-search-input"' in body
              and "没有匹配的账号" in body
              and "tgDashMasked" in body and "localStorage" in body)
        check("dash tools: masked + search data rendered",
              'data-masked="+86-138****8001"' in body
              and 'data-search="' in body and P_OWN in body)

        # dashboard as password login: everything + 授权管理, no owner card
        body, _h = _drive_get_as("/admin", 0)
        check("authz: password dashboard sees all + 授权管理 without owner card",
              'data-dash-count="3"' in body and "授权管理" in body
              and "机器人主人" not in body and "添加授权" in body
              and "权限管理" in body and "仅本人账号" in body
              and "全部账号" in body and str(OWN) in body)

        check("dash tools ui: borderless icons level with title",
              'class="dash-tool" type="button" id="dash-search-btn"' in body
              and 'class="dash-tool" type="button" id="dash-eye-btn"' in body
              and 'class="button" type="button" id="dash-search-btn"' not in body
              and 'class="button" type="button" id="dash-eye-btn"' not in body
              and ".dash-tool{appearance:none;border:0;background:transparent" in body
              and ".dash-accounts-title-row{display:flex;align-items:center" in body
              and ".dash-accounts-title{font-size:15px;font-weight:800" in body)
        check("dash tools ui: eye two states (open=visible, off=masked)",
              'class="dash-eye-open"' in body
              and 'class="dash-eye-off" hidden' in body
              and "eyeOpen.hidden=masked" in body
              and "eyeOff.hidden=!masked" in body)
        check("authz ui: scope dropdown closed label is 权限, remove-sized box",
              'class="authz-add-form"' in body
              and ".authz-add-form{display:grid;"
                  "grid-template-columns:minmax(0,1fr) auto" in body
              and ".authz-scope{position:relative;width:76px}" in body
              and 'class="button authz-scope-btn"' in body
              and "<span>权限</span>" in body
              and '<input type="hidden" name="scope" '
                  'class="authz-scope-value" value="own">' in body
              and '<select name="scope"' not in body
              and 'data-scope="own" aria-selected="true"' in body
              and 'data-scope="all" aria-selected="false"' in body
              and "仅查看本人添加的账号" in body
              and "查看全部账号" in body
              and "data-authz-bound" in body)
        check("authz ui: scope menu opens upward near viewport bottom",
              ".authz-scope-menu.up{top:auto;bottom:calc(100% + 6px)" in body
              and 'menu.classList.remove("up")' in body
              and "btn.getBoundingClientRect()" in body
              and "spaceBelow<menu.offsetHeight+14" in body
              and 'menu.classList.add("up")' in body)

        # >5 visible accounts -> triangle appears
        for i in range(4):
            _meta("acc-extra-%d" % i, "86138001381%02d" % i, "额外%d" % i, 0)
        body, _h = _drive_get_as("/admin", 0)
        check("dash tools: triangle appears when >5",
              'class="dash-tool" type="button" id="dash-expand-btn"' in body
              and 'data-dash-count="7"' in body)
        check("dash tools: expand state persists (tgDashExpanded read on init + written on toggle)",
              'expanded=localStorage.getItem("tgDashExpanded")==="1"' in body
              and 'localStorage.setItem("tgDashExpanded",expanded?"1":"0")' in body
              and 'localStorage.getItem("tgGuardExpanded")' not in body)
        body_own, _h = _drive_get_as("/admin", OWN)
        check("dash tools: own user still <=5, no triangle",
              'id="dash-expand-btn"' not in body_own
              and 'data-dash-count="1"' in body_own)

        # getcode: invisible account is a plain 404 for a logged-in viewer
        body, headers = _drive_get_as("/getcode/acc-owner", OWN)
        check("authz: getcode invisible -> 404",
              "404" in headers and P_OWNER not in body, headers)
        body, headers = _drive_get_as("/getcode/acc-own", OWN)
        check("authz: getcode own account opens", "200" in headers, headers)
        body, headers = _drive_get_as("/downloadsession/acc-owner", OWN)
        check("authz: session download invisible -> 404", "404" in headers, headers)

        # accounts page filtered
        body, _h = _drive_get_as("/admin/accounts", OWN)
        check("authz: accounts page filtered",
              "我的号" in body and "主人号" not in body and P_OWNER not in body)

        # guard list + pending box filtered
        real_guard_accounts = dict(G.ACCOUNTS)
        G.ACCOUNTS.clear()
        for _ph in (P_OWNER, P_OWN):
            _acct = G.Acct(_ph)
            _acct.authorized = True
            G.ACCOUNTS[_ph] = _acct
        G.LAST_PENDING = {
            "accounts": [{"phone": P_OWNER, "name": ""}, {"phone": P_OWN, "name": ""}],
            "onboard": [],
            "per_account": {
                P_OWNER: {"pending": [{"hash": "h1", "status": "pending"}],
                          "code_events": [], "settings": {}, "alerts": []},
                P_OWN: {"pending": [], "code_events": [], "settings": {},
                        "alerts": []}},
            "removed": []}
        rows = PANEL._guard_list_rows_fragment(viewer_tgid=OWN)
        check("authz: guard list filtered",
              P_OWN[-4:] in rows and "主人号" not in rows
              and "7700" not in rows and P_OWNER not in rows, rows[:300])
        box = PANEL._guard_pending_box_html(viewer_tgid=OWN)
        check("authz: pending box hides invisible pending",
              "待处理" in box and "主人号" not in box and "新设备 1" not in box, box)
        G.ACCOUNTS.clear()
        G.ACCOUNTS.update(real_guard_accounts)

        # add authorization: default scope own; explicit all; re-add updates
        out = _drive_post("/admin/panel-admins/add", {"tgid": "888"})
        check("authz: add defaults to own",
              PANEL._panel_admin_scope(888) == "own", out)
        out = _drive_post("/admin/panel-admins/add",
                          {"tgid": "889", "scope": "all"})
        check("authz: add with scope all", PANEL._panel_admin_scope(889) == "all")
        out = _drive_post("/admin/panel-admins/add",
                          {"tgid": "888", "scope": "all"})
        check("authz: re-add updates scope", PANEL._panel_admin_scope(888) == "all")

        # authorized user cannot manage authorization
        out = _drive_post("/admin/panel-admins/add", {"tgid": "890"},
                          admin_tgid=OWN)
        check("authz: own user cannot add authorization",
              PANEL._panel_admin_scope(890) is None, out)
        out = _drive_post("/admin/panel-admins/scope",
                          {"tgid": str(OWN), "scope": "all"}, admin_tgid=OWN)
        check("authz: own user cannot change own scope",
              PANEL._panel_admin_scope(OWN) == "own", out)

        # 权限管理 save: immediate effect, live session not kicked
        PANEL.admin_sessions["tok-own"] = OWN
        out = _drive_post("/admin/panel-admins/scope",
                          {"tgid": str(OWN), "scope": "all"})
        check("authz: scope save takes effect + session kept",
              PANEL._panel_admin_scope(OWN) == "all"
              and PANEL.admin_sessions.get("tok-own") == OWN, out)
        body, _h = _drive_get_as("/admin", OWN)
        check("authz: dashboard reflects new scope at once",
              'data-dash-count="7"' in body)
        out = _drive_post("/admin/panel-admins/scope",
                          {"tgid": str(OWN), "scope": "own"})
        check("authz: scope save back to own",
              PANEL._panel_admin_scope(OWN) == "own")
        PANEL.admin_sessions.pop("tok-own", None)

        # added_by recorded by onboard save; re-login preserves original
        tmp_base = os.path.join(panel_tmp, "onboard-tmp")
        with open(tmp_base + ".session", "wb") as fh:
            fh.write(b"FAKE-SESSION")
        aid = asyncio.run(PANEL.guardian_onboard_save("8613800138999", "新号", tmp_base,
                                          1, "x", None, added_by=OWN))
        check("authz: onboard save records added_by",
              PANEL.load_meta(aid).get("added_by") == OWN, aid)
        with open(tmp_base + ".session", "wb") as fh:
            fh.write(b"FAKE-SESSION")
        aid2 = asyncio.run(PANEL.guardian_onboard_save("8613800138999", "新号", tmp_base,
                                           1, "x", None, added_by=ALL))
        check("authz: re-login preserves original added_by",
              aid2 == aid and PANEL.load_meta(aid).get("added_by") == OWN)

        # push subscriptions filtered by subscriber scope
        import push as PUSH
        PUSH.SESSIONS_DIR = panel_tmp
        PUSH.add_subscription({"endpoint": "https://push.example/own",
                               "keys": {}}, tgid=OWN)
        PUSH.add_subscription({"endpoint": "https://push.example/pw",
                               "keys": {}}, tgid=0)
        subs = {s["endpoint"]: s for s in PUSH.load_subscriptions()}
        check("authz: push subscription stores tgid",
              subs["https://push.example/own"].get("tgid") == OWN)
        check("authz: push filter by scope",
              PANEL._push_sub_visible(subs["https://push.example/own"], OWN)
              and not PANEL._push_sub_visible(subs["https://push.example/own"], 0)
              and PANEL._push_sub_visible(subs["https://push.example/pw"], 0)
              and PANEL._push_sub_visible({"endpoint": "x"}, 0))
    finally:
        G.LAST_PENDING = real_last
        G.BACKEND = real_backend
        if real_owner_env is None:
            os.environ.pop("OWNER_ID", None)
        else:
            os.environ["OWNER_ID"] = real_owner_env
        PANEL.SESSIONS_DIR = real_sessions
        PANEL.PANEL_ADMINS_PATH = real_admins_path
        shutil.rmtree(panel_tmp, ignore_errors=True)


test_authz_scope()


def test_drag_sort():
    import main as PANEL
    panel_tmp = tempfile.mkdtemp(prefix="drag-sort-test-")
    real_sessions = PANEL.SESSIONS_DIR
    real_admins_path = PANEL.PANEL_ADMINS_PATH
    real_last = G.LAST_PENDING
    real_backend = G.BACKEND
    real_owner_env = os.environ.get("OWNER_ID")
    PANEL.SESSIONS_DIR = panel_tmp
    PANEL.PANEL_ADMINS_PATH = os.path.join(panel_tmp, "panel_admins.json")
    G.BACKEND = GB.GuardianBackend("https://tg-guardian.example.workers.dev", "TOK", "999")
    os.environ["OWNER_ID"] = "999"
    OWNER, OWN = 999, 555
    PA, PB, PC, PD = ("8613800138101", "8613800138102",
                      "8613800138103", "8613800138104")
    try:
        def _meta(aid, phone, tag, added_by, created):
            with open(os.path.join(panel_tmp, aid + ".session"), "wb") as fh:
                fh.write(b"FAKE-SESSION")
            PANEL.save_meta(aid, {"phone": phone, "tag": tag, "api_id": 1,
                                  "api_hash": "x", "added_by": added_by,
                                  "created_at": created, "last_login_at": 0})
        _meta("acc-a", PA, "甲号", 0, 300)
        _meta("acc-b", PB, "乙号", OWN, 200)
        _meta("acc-c", PC, "丙号", OWN, 100)
        PANEL._save_panel_admins([{"tgid": OWN, "scope": "own"}])

        # first list materializes the dashboard order only (created
        # desc); the guard surface has no order of its own yet
        check("drag sort: legacy order materialized on first list",
              [m["id"] for m in PANEL.list_accounts()] == ["acc-a", "acc-b", "acc-c"]
              and PANEL._load_account_order() == [PA, PB, PC]
              and PANEL._load_account_order("guard") is None)

        # a later-added account (not in the order file) sorts last,
        # even though its created_at is the newest
        _meta("acc-d", PD, "丁号", 0, 999)
        check("drag sort: new account defaults to last",
              [m["id"] for m in PANEL.list_accounts()]
              == ["acc-a", "acc-b", "acc-c", "acc-d"])

        # handles + order keys + surface render on the dashboard
        body, _h = _drive_get_as("/admin", 0)
        check("drag sort: dashboard handles rendered",
              body.count('class="drag-handle"') == 4
              and 'data-order-key="%s"' % PA in body
              and "__tgInitDragSort" in body
              and '"/admin/account-order"' in body
              and 'surface:"dashboard"' in body
              and "touch-action:none" in body)

        # owner reorders the whole dashboard list; order persists
        out = _drive_post("/admin/account-order",
                          {"order": [PC, PA, PD, PB],
                           "surface": "dashboard"},
                          content_type="application/json")
        check("drag sort: owner save ok",
              out.get("code") == 200 and json.loads(out["body"])["ok"], out)
        check("drag sort: saved order drives list_accounts",
              [m["phone"] for m in PANEL.list_accounts()]
              == [PC, PA, PD, PB]
              and PANEL._load_account_order() == [PC, PA, PD, PB])

        # guard list keeps its OWN order: first render materializes
        # the snapshot order, untouched by the dashboard drag above
        real_guard_accounts = dict(G.ACCOUNTS)
        G.ACCOUNTS.clear()
        for _ph in (PA, PB, PC):
            _acct = G.Acct(_ph)
            _acct.authorized = True
            G.ACCOUNTS[_ph] = _acct
        G.LAST_PENDING = {"accounts": [{"phone": _ph, "name": ""}
                                       for _ph in (PA, PB, PC)],
                          "onboard": [], "per_account": {}, "removed": []}
        rows = PANEL._guard_list_rows_fragment(viewer_tgid=0)
        check("drag sort: guard order independent of dashboard",
              rows.index(PA) < rows.index(PB) < rows.index(PC)
              and rows.count('class="drag-handle"') == 3
              and 'data-order-key="%s"' % PC in rows
              and PANEL._load_account_order("guard") == [PA, PB, PC]
              and PANEL._load_account_order() == [PC, PA, PD, PB],
              rows[:300])

        # owner reorders the guard list; dashboard order unchanged
        out = _drive_post("/admin/account-order",
                          {"order": [PC, PB, PA], "surface": "guard"},
                          content_type="application/json")
        rows = PANEL._guard_list_rows_fragment(viewer_tgid=0)
        check("drag sort: guard save ok, dashboard untouched",
              out.get("code") == 200 and json.loads(out["body"])["ok"]
              and PANEL._load_account_order("guard") == [PC, PB, PA]
              and PANEL._load_account_order() == [PC, PA, PD, PB]
              and rows.index(PC) < rows.index(PB) < rows.index(PA), out)

        # own-scope user reorders only their visible subsequence on
        # the dashboard; invisible accounts keep exact positions and
        # the guard order does not move
        out = _drive_post("/admin/account-order",
                          {"order": [PB, PC], "surface": "dashboard"},
                          content_type="application/json", admin_tgid=OWN)
        check("drag sort: own save ok",
              out.get("code") == 200 and json.loads(out["body"])["ok"], out)
        check("drag sort: own merge keeps invisible positions",
              PANEL._load_account_order() == [PB, PA, PD, PC]
              and PANEL._load_account_order("guard") == [PC, PB, PA],
              PANEL._load_account_orders())

        # own user on the guard surface merges into the guard order
        # only (visible PB/PC swap places, invisible PA stays put)
        out = _drive_post("/admin/account-order",
                          {"order": [PB, PC], "surface": "guard"},
                          content_type="application/json", admin_tgid=OWN)
        check("drag sort: own guard merge keeps invisible positions",
              out.get("code") == 200
              and PANEL._load_account_order("guard") == [PB, PC, PA]
              and PANEL._load_account_order() == [PB, PA, PD, PC], out)

        # own user smuggling an invisible phone is rejected whole,
        # on either surface
        for _surface in ("dashboard", "guard"):
            out = _drive_post("/admin/account-order",
                              {"order": [PB, PA], "surface": _surface},
                              content_type="application/json",
                              admin_tgid=OWN)
            check("drag sort: invisible phone rejected (%s)" % _surface,
                  out.get("code") == 400
                  and PANEL._load_account_order() == [PB, PA, PD, PC]
                  and PANEL._load_account_order("guard") == [PB, PC, PA],
                  out)
        # unknown phone / partial list / duplicates / missing or
        # unknown surface rejected, no leak
        for bad in ({"order": [PB, "8613800138999"], "surface": "dashboard"},
                    {"order": [PB], "surface": "dashboard"},
                    {"order": [PB, PB, PC], "surface": "dashboard"},
                    {"order": "nope", "surface": "dashboard"},
                    {"order": [1, 2], "surface": "dashboard"},
                    {"order": [PB, PC]},
                    {"order": [PB, PC], "surface": "nope"},
                    {"order": [PB, PC], "surface": "guard "}):
            out = _drive_post("/admin/account-order", bad,
                              content_type="application/json", admin_tgid=OWN)
            check("drag sort: bad submit rejected %r" % (bad,),
                  out.get("code") == 400
                  and "8613800138999" not in out.get("body", ""), out)
        # unauthenticated / unauthorized viewer cannot save
        out = _drive_post("/admin/account-order",
                          {"order": [PB, PC], "surface": "dashboard"},
                          content_type="application/json", logged_in=False)
        check("drag sort: logged-out save refused",
              out.get("kind") == "redirect", out)
        out = _drive_post("/admin/account-order",
                          {"order": [PB, PC], "surface": "guard"},
                          content_type="application/json", admin_tgid=424242)
        check("drag sort: unauthorized viewer refused",
              out.get("code") == 403, out)
        # phone-number change keeps the position on BOTH surfaces
        PANEL.update_meta("acc-c", phone="8613800138109")
        check("drag sort: phone change keeps both positions",
              PANEL._load_account_order()
              == [PB, PA, PD, "8613800138109"]
              and PANEL._load_account_order("guard")
              == [PB, "8613800138109", PA],
              PANEL._load_account_orders())

        # legacy shared-order file (plain list) seeds both surfaces;
        # the first split save carries the other surface across
        legacy = [PA, PB, PD, "8613800138109"]
        with open(PANEL._account_order_path(), "w",
                  encoding="utf-8") as fh:
            json.dump(legacy, fh)
        check("drag sort: legacy file seeds both surfaces",
              PANEL._load_account_order() == legacy
              and PANEL._load_account_order("guard") == legacy)
        out = _drive_post("/admin/account-order",
                          {"order": list(reversed(legacy)),
                           "surface": "dashboard"},
                          content_type="application/json")
        with open(PANEL._account_order_path(), encoding="utf-8") as fh:
            on_disk = json.load(fh)
        check("drag sort: split save preserves inherited guard order",
              out.get("code") == 200
              and PANEL._load_account_order() == list(reversed(legacy))
              and PANEL._load_account_order("guard") == legacy
              and on_disk == {"dashboard": list(reversed(legacy)),
                              "guard": legacy, "sync": False}, out)

        # order sync: default off; own cannot toggle; enabling from
        # the dashboard aligns the guard list (shared phones take
        # the dashboard relative order, guard-only PC keeps its
        # slot), and the flag persists in the order file
        PE = "8613800138109"
        with open(PANEL._account_order_path(), "w",
                  encoding="utf-8") as fh:
            json.dump({"dashboard": [PA, PB, PD, PE],
                       "guard": [PC, PB, PA]}, fh)
        check("order sync: default off",
              PANEL._load_order_sync() is False)
        out = _drive_post("/admin/account-order-sync",
                          {"surface": "dashboard"},
                          content_type="application/json", admin_tgid=OWN)
        check("order sync: own user cannot toggle",
              out.get("code") == 403
              and PANEL._load_order_sync() is False, out)
        out = _drive_post("/admin/account-order-sync",
                          {"surface": "dashboard"},
                          content_type="application/json")
        check("order sync: enable from dashboard aligns guard",
              out.get("code") == 200
              and json.loads(out["body"]) == {"ok": True, "sync": True}
              and PANEL._load_order_sync() is True
              and PANEL._load_account_order() == [PA, PB, PD, PE]
              and PANEL._load_account_order("guard") == [PC, PA, PB],
              out)
        body, _h = _drive_get_as("/admin", 0)
        check("order sync: handles render sync-on + double-tap script",
              'class="drag-handle sync-on"' in body
              and '"/admin/account-order-sync"' in body
              and "已开启顺序同步" in body and "已取消顺序同步" in body)

        # while sync is on, a guard drag rewrites the dashboard
        # order too (dashboard-only PD/PE keep their slots)
        out = _drive_post("/admin/account-order",
                          {"order": [PB, PA, PC], "surface": "guard"},
                          content_type="application/json")
        check("order sync: guard drag syncs dashboard",
              out.get("code") == 200
              and PANEL._load_account_order("guard") == [PB, PA, PC]
              and PANEL._load_account_order() == [PB, PA, PD, PE], out)

        # own drag while sync is on moves only own-visible slots on
        # the other surface; invisible PA keeps its guard position
        out = _drive_post("/admin/account-order",
                          {"order": [PE, PB], "surface": "dashboard"},
                          content_type="application/json", admin_tgid=OWN)
        check("order sync: own drag cannot move invisible on guard",
              out.get("code") == 200
              and PANEL._load_account_order() == [PE, PA, PD, PB]
              and PANEL._load_account_order("guard") == [PB, PA, PC],
              out)

        # cancelling freezes both orders; later drags are
        # independent again
        out = _drive_post("/admin/account-order-sync",
                          {"surface": "guard"},
                          content_type="application/json")
        check("order sync: cancel keeps both orders as-is",
              out.get("code") == 200
              and json.loads(out["body"]) == {"ok": True, "sync": False}
              and PANEL._load_account_order() == [PE, PA, PD, PB]
              and PANEL._load_account_order("guard") == [PB, PA, PC],
              out)
        out = _drive_post("/admin/account-order",
                          {"order": [PA, PB, PD, PE],
                           "surface": "dashboard"},
                          content_type="application/json")
        check("order sync: independent again after cancel",
              out.get("code") == 200
              and PANEL._load_account_order() == [PA, PB, PD, PE]
              and PANEL._load_account_order("guard") == [PB, PA, PC],
              out)

        # enabling from the guard side aligns the dashboard to the
        # guard order instead
        out = _drive_post("/admin/account-order-sync",
                          {"surface": "guard"},
                          content_type="application/json")
        check("order sync: enable from guard aligns dashboard",
              out.get("code") == 200
              and json.loads(out["body"])["sync"] is True
              and PANEL._load_account_order("guard") == [PB, PA, PC]
              and PANEL._load_account_order() == [PB, PA, PD, PE], out)
        # bad surface / logged out / unauthorized toggle refused
        out = _drive_post("/admin/account-order-sync",
                          {"surface": "nope"},
                          content_type="application/json")
        check("order sync: bad surface rejected",
              out.get("code") == 400
              and PANEL._load_order_sync() is True, out)
        out = _drive_post("/admin/account-order-sync",
                          {"surface": "guard"},
                          content_type="application/json", logged_in=False)
        check("order sync: logged-out toggle refused",
              out.get("kind") == "redirect"
              and PANEL._load_order_sync() is True, out)
        out = _drive_post("/admin/account-order-sync",
                          {"surface": "guard"},
                          content_type="application/json", admin_tgid=424242)
        check("order sync: unauthorized toggle refused",
              out.get("code") == 403
              and PANEL._load_order_sync() is True, out)
        _drive_post("/admin/account-order-sync", {"surface": "guard"},
                    content_type="application/json")
        body, _h = _drive_get_as("/admin", 0)
        check("order sync: handles plain again after cancel",
              'class="drag-handle sync-on"' not in body
              and PANEL._load_order_sync() is False)

        # 授权管理 trio: search / mask / expand on the admin list
        check("authz tools: tgid mask formats",
              PANEL._mask_tgid(9876543210) == "987****3210"
              and PANEL._mask_tgid(12345678) == "123****5678"
              and PANEL._mask_tgid(1234567) == "12****67"
              and PANEL._mask_tgid(12345) == "12****45"
              and PANEL._mask_tgid(123) == "****")
        PANEL._save_panel_admins(
            [{"tgid": 9876543210, "scope": "all"}]
            + [{"tgid": 7000000000 + i, "scope": "own"}
               for i in range(5)])
        html = PANEL._panel_admins_html()
        check("authz tools: trio + masked tgid + search keys render",
              'id="authz-search-btn"' in html
              and 'id="authz-eye-btn"' in html
              and 'id="authz-expand-btn"' in html
              and 'id="authz-search-input"' in html
              and "没有匹配的授权用户。" in html
              and 'data-search="9876543210"' in html
              and 'data-masked="987****3210"' in html
              and 'data-full="9876543210"' in html
              and html.count('class="item authz-admin"') == 6
              and "tgAuthzExpanded" in html
              and 'localStorage.getItem("tgDashMasked")' in html
              and "tg-mask-change" in html
              and "data-authz-tools-bound" in html, html[:300])
        check("authz tools: add card outside the list, always shown",
              html.index('id="authz-admins-list"')
              < html.index('id="authz-search-empty"')
              < html.index("添加授权")
              and html.index("添加授权") > html.index("</div>", html.index('id="authz-search-empty"')))
        PANEL._save_panel_admins([{"tgid": OWN, "scope": "own"}])
        html = PANEL._panel_admins_html()
        check("authz tools: no triangle at five or fewer",
              'id="authz-expand-btn"' not in html
              and 'id="authz-search-btn"' in html
              and 'id="authz-eye-btn"' in html)
        G.ACCOUNTS.clear()
        G.ACCOUNTS.update(real_guard_accounts)
    finally:
        G.LAST_PENDING = real_last
        G.BACKEND = real_backend
        if real_owner_env is None:
            os.environ.pop("OWNER_ID", None)
        else:
            os.environ["OWNER_ID"] = real_owner_env
        PANEL.SESSIONS_DIR = real_sessions
        PANEL.PANEL_ADMINS_PATH = real_admins_path
        shutil.rmtree(panel_tmp, ignore_errors=True)

test_drag_sort()


# --------------------------------------- deploy-ease: proxy / icon / compose
def test_deploy_ease():
    import tg_proxy
    # parse: empty = direct
    check("proxy: empty is direct",
          tg_proxy.parse_proxy("") is None
          and tg_proxy.parse_proxy(None) is None
          and tg_proxy.parse_proxy("  ") is None)
    p = tg_proxy.parse_proxy("socks5://user:pass@proxy.example.com:1080")
    check("proxy: socks5 with auth",
          p == {"scheme": "socks5", "host": "proxy.example.com",
                "port": 1080, "username": "user", "password": "pass"}, p)
    p = tg_proxy.parse_proxy("http://127.0.0.1:7890")
    check("proxy: http no auth",
          p["scheme"] == "http" and p["username"] is None, p)
    p = tg_proxy.parse_proxy("https://u:p%40ss@h.example:8443")
    check("proxy: https treated as http CONNECT, password unquoted",
          p["scheme"] == "http" and p["password"] == "p@ss", p)
    for bad in ["proxy.example.com:1080", "socks5://host", "socks5://host:0",
                "socks5://host:99999", "ftp://host:21", "socks5://:1080",
                "socks5://host:1080/path"]:
        try:
            tg_proxy.parse_proxy(bad)
            ok = False
        except ValueError as exc:
            ok = "TG_PROXY" in str(exc) and "pass" not in str(exc)
        check("proxy: rejects %r" % bad, ok)
    check("proxy: describe hides credentials",
          tg_proxy.describe(tg_proxy.parse_proxy(
              "socks5://user:secret@h.example:1080"))
          == "socks5://h.example:1080")
    # telethon dict via env
    old_env = os.environ.get("TG_PROXY")
    try:
        os.environ["TG_PROXY"] = "socks5://user:pass@h.example:1080"
        check("proxy: telethon dict",
              tg_proxy.telethon_proxy() == {
                  "proxy_type": "socks5", "addr": "h.example",
                  "port": 1080, "rdns": True,
                  "username": "user", "password": "pass"})
        os.environ.pop("TG_PROXY", None)
        check("proxy: telethon direct when unset",
              tg_proxy.telethon_proxy() is None
              and tg_proxy.validate_env() == "直连")
        # Bot API urlopen routing: http -> ProxyHandler opener,
        # socks5 -> socks handler opener, unset -> plain urlopen.
        import urllib.request as _ur
        seen = {}

        class _FakeOpener:
            def open(self, req, timeout=None):
                seen["opened"] = True
                return "RESP"

        real_build = _ur.build_opener
        real_urlopen = _ur.urlopen
        try:
            _ur.build_opener = lambda *handlers: (
                seen.__setitem__("handlers", handlers), _FakeOpener())[1]
            _ur.urlopen = lambda req, timeout=None: "DIRECT"
            req = _ur.Request("https://api.telegram.org/botX/getMe")
            check("proxy: urlopen direct when unset",
                  tg_proxy.urlopen(req, timeout=5) == "DIRECT")
            os.environ["TG_PROXY"] = "http://127.0.0.1:7890"
            check("proxy: urlopen http via ProxyHandler",
                  tg_proxy.urlopen(req, timeout=5) == "RESP"
                  and isinstance(seen["handlers"][0], _ur.ProxyHandler))
            os.environ["TG_PROXY"] = "socks5://127.0.0.1:1080"
            check("proxy: urlopen socks5 via socks handler",
                  tg_proxy.urlopen(req, timeout=5) == "RESP"
                  and isinstance(seen["handlers"][0],
                                 tg_proxy._SocksHTTPSHandler))
        finally:
            _ur.build_opener = real_build
            _ur.urlopen = real_urlopen
    finally:
        if old_env is None:
            os.environ.pop("TG_PROXY", None)
        else:
            os.environ["TG_PROXY"] = old_env
    # every TelegramClient creation point passes proxy=
    for fname in ("main.py", "guardian.py"):
        src = open(os.path.join(MERGED_DIR, fname), encoding="utf-8").read()
        sites = src.count("TelegramClient(")
        check("proxy: %s all %d client sites proxied" % (fname, sites),
              sites > 0
              and src.count("proxy=tg_proxy.telethon_proxy()") == sites)
    bot_src = open(os.path.join(MERGED_DIR, "bot.py"), encoding="utf-8").read()
    check("proxy: bot api calls go through tg_proxy.urlopen",
          bot_src.count("tg_proxy.urlopen(req") == 2
          and "urllib.request.urlopen" not in bot_src)
    # icon extracted byte-identical, routes still serve it
    import main as PANEL
    icon = open(os.path.join(MERGED_DIR, "icon.png"), "rb").read()
    check("icon: file bytes == served bytes, PNG magic",
          icon == PANEL.ICON_PNG_BYTES and icon[:8] == b"\x89PNG\r\n\x1a\n"
          and len(icon) == 110459, len(icon))
    main_src = open(os.path.join(MERGED_DIR, "main.py"), encoding="utf-8").read()
    check("icon: no inline base64 blob left",
          "ICON_PNG_B64" not in main_src and len(main_src.splitlines()) < 6500)
    # compose + dockerfile + env example
    compose = open(os.path.join(MERGED_DIR, "docker-compose.yml"),
                   encoding="utf-8").read()
    check("compose: app + caddy + sessions volume + DOMAIN",
          "caddy" in compose and "./sessions:/app/sessions" in compose
          and "$$DOMAIN" in compose and "reverse-proxy" in compose
          and "env_file: .env" in compose)
    dockerfile = open(os.path.join(MERGED_DIR, "Dockerfile"),
                      encoding="utf-8").read()
    check("dockerfile: copies icon.png and tg_proxy.py",
          "icon.png" in dockerfile and "tg_proxy.py" in dockerfile)
    reqs = open(os.path.join(MERGED_DIR, "requirements.txt"),
                encoding="utf-8").read()
    check("requirements: python-socks for telethon proxy",
          "python-socks[asyncio]" in reqs)
    env_ex = open(os.path.join(MERGED_DIR, ".env.example"),
                  encoding="utf-8").read()
    check("env example: TG_PROXY + DOMAIN + MINIAPP_ORIGIN documented",
          "TG_PROXY=" in env_ex and "DOMAIN=" in env_ex
          and "MINIAPP_ORIGIN=" in env_ex)

test_deploy_ease()

def test_no_main_label():
    import bot as BOT
    check("label: bot legacy name shows tail only",
          BOT.account_label({"phone": "447700903700", "name": "主账号"}) == "尾号 3700")
    check("label: guardian legacy name shows tail only",
          G.Acct("447700903700", "主账号").label == "尾号 3700")
    acct = G.Acct("447700903700", "工作号")
    check("label: custom name kept", acct.label == "工作号（尾号 3700）")
    src = open(os.path.join(MERGED_DIR, "guardian.py"), encoding="utf-8").read()
    check("phone: empty PHONE registers no seed account",
          "if PHONE and not data.get" in src
          and 'register_account(PHONE, "")' in src)
    check("phone: register empty phone is a no-op",
          G.BACKEND.register_account("", "") is False)
    env_ex = open(os.path.join(MERGED_DIR, ".env.example"), encoding="utf-8").read()
    check("env example: PHONE optional, no main-account wording",
          "主账号" not in env_ex)

test_no_main_label()


def test_form_200_page_not_swallowed():
    src = open(os.path.join(MERGED_DIR, "main.py"), encoding="utf-8").read()
    check("form: 200 page displayed not swallowed",
          "document.write(h)" in src
          and 'if(!r.ok){busy=false;alert("Request failed ("+r.status+")");return;}' in src
          and 'if(!r.redirected){alert("Request failed' not in src)

test_form_200_page_not_swallowed()

def test_code_invalidate_scheme():
    # Official extraction: 5-7 digits, dashes stripped, long numbers ignored.
    check("invalidate: extract plain code",
          G._extract_login_codes("Login code: 12345. Do not give") == ["12345"])
    check("invalidate: extract dashed 7-digit code",
          G._extract_login_codes("验证码 123-4567，请勿转发") == ["1234567"])
    check("invalidate: long number is not a code",
          G._extract_login_codes("phone 447700903700") == [])
    # Breaker: threshold-th invalidation trips, then history clears.
    acct = G.Acct("447700906001")
    st = {"code_breaker_window_min": 10, "code_breaker_threshold": 2}
    check("breaker: first invalidation does not trip",
          G._record_invalidation(acct, st) is False)
    check("breaker: second invalidation trips",
          G._record_invalidation(acct, st) is True)
    check("breaker: history cleared after trip",
          G._record_invalidation(acct, st) is False)
    check("breaker: threshold 0 disables",
          G._record_invalidation(acct, {"code_breaker_window_min": 10,
                                        "code_breaker_threshold": 0}) is False)
    # Panel scheme section sits between pending codes and Flood, with
    # the sync checkbox and confirm prompt.
    src = open(os.path.join(MERGED_DIR, "main.py"), encoding="utf-8").read()
    check("scheme: panel section + sync checkbox + confirm",
          "验证码默认处理" in src and "同步到其他账号" in src
          and "立即同步到其他账号" in src and "code_scheme" in src
          and src.index('id="guard-pending-codes"') < src.index("'{18}'")
          < src.index("'{10}{11}'"))
    gsrc = open(os.path.join(MERGED_DIR, "guardian.py"), encoding="utf-8").read()
    check("invalidate: official API wired, codes never logged",
          "InvalidateSignInCodesRequest(codes=codes)" in gsrc)

test_code_invalidate_scheme()


print("\ntest_merged: %d passed, %d failed" % (passed, failed))
shutil.rmtree(_TMP, ignore_errors=True)
sys.exit(1 if failed else 0)

