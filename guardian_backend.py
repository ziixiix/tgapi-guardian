"""guardian_backend.py — 守护后端接口：连接守护逻辑、面板与本地状态

GuardianBackend — the single narrow interface between the guardian
logic (guardian.py) and the panel tab (main.py) on one side, and the
bot frontend + local state on the other.

Step 2 (this build): fully in-process. There is NO Cloudflare Worker
any more and NO Worker HTTP anywhere in this file: every method below
works against guardian_state.LocalState (the panel's
sessions/guardian_state.json, the D1 kv_store replacement) and, for
owner-facing Telegram messages, against the in-process Bot (bot.py:
Bot + BotApi — the only HTTP client left, stdlib urllib to
api.telegram.org).

What each method now does (Worker endpoint it replaces):
- fetch_pending()          GET /pending — builds the same payload
                           shape (accounts, removed, onboard,
                           per_account with pending / code_events /
                           settings / flood_probe / flood_probe_result
                           / alerts / sustain / session_string; plus
                           the legacy top-level fields for the first
                           account).
- register_account()       POST /register-account
- update_settings()        POST /guard-settings
- set_pause()              POST /guard-pause
- set_sustain()            POST /guard-sustain
- remove_account()         POST /guard-remove
- report_onboard()         POST /onboard-status (monotonic guard +
                           submit_seq verdicts + terminal side
                           effects, verbatim from worker.js v1.4.43)
- report_onboard_qr()      POST /onboard-status with qr_image
- report_code_alert()      POST /code-alert (stores the event and
                           sends the owner alert with the three
                           buttons)
- sync_new_device()        POST /sync (stores the device and sends
                           the owner alert with allow/revoke buttons)
- report_device_decision() POST /device-decision (monitor write-back)
- report_code_freeze()     POST /code-freeze (flood count + recovery
                           estimate + sustain reschedule; returns the
                           Worker's response dict)
- report_flood_probe()     POST /flood-probe
- upload_heartbeat()       POST /heartbeat
- send_bot_alert()         Bot API sendMessage to the owner
- send_qr_photo()          Bot API sendPhoto (multipart) with the
                           "停止扫码登录" button
- fetch_bot_id()           Bot API getMe (cached; see below)

Session-string decision (step 2): this module NEVER writes a session
string into the store, and fetch_pending() always reports the field
as "" (present but empty, so consumers of the payload shape do not
break). Sessions live in the panel's session files — that IS the
persistence. A D1 migration may copy old session-string keys into the
state file verbatim; nothing in this codebase reads them.

Bot calls from sync code: guardian.py and the tab handlers call these
methods synchronously, while Bot methods are coroutines, so _run()
schedules them: on a running loop it creates a task
(fire-and-forget); from a sync thread with the panel loop available
it uses run_coroutine_threadsafe; with no loop at all (tests) it runs
the coroutine inline with asyncio.run. Nothing here ever blocks the
panel loop, and a failed bot call is logged, never raised.

Wake-ups: after a state write the Worker used to send a Telegram
wake-up message; here the Bot's injected wake callable is invoked
directly (bot._wake(order)) — no Telegram round trip. The callable is
wired by main.py to the guardian's in-process wake handler.

Invariants:
- No other module in this codebase performs Bot API HTTP except
  bot.py's BotApi. guardian.py contains no urllib / api.telegram.org
  usage at all.
- This class NEVER sends a Telegram session string anywhere.
- Every method is synchronous and never raises: failures are logged
  and return None / False / {}, matching the step-1 behavior of never
  letting a failed report kill the loop.
- WORKER_URL is gone: the constructor still accepts worker_url for
  call compatibility, but it is ignored — nothing in step 2 reads it.
  backend_from_env() builds the in-process backend from BOT_TOKEN /
  OWNER_ID / MINIAPP_ORIGIN only.
"""
import asyncio
import base64
import json
import logging
import math
import os
import re
import time
from datetime import datetime, timezone

import guardian_state as gs
from bot import (
    Bot,
    BotApi,
    account_label,
    code_triggered,
    describe_pending,
    fmt_time,
    is_paused,
    pause_line,
    reformat_old_line,
    short_twofa_outcome,
    twofa_triggered,
)

log = logging.getLogger("tg-guardian-backend")

# Onboard transition ranks (Worker v1.4.39, verbatim).
_ONBOARD_RANK = {
    "choose_method": 0, "qr_pending": 0, "pending_send": 0,
    "code_sent": 1, "code_received": 2, "code_invalid": 3,
    "awaiting_2fa": 3, "password_invalid": 3, "password_received": 4,
    "cancelled": 6,
}
_ONBOARD_CONSUMING = ("code_invalid", "awaiting_2fa", "password_invalid")
_ONBOARD_TERMINAL = ("done", "failed", "send_failed", "flood", "cancelled_done")
_QR_IMAGE_MAX_CHARS = 140000  # Worker /onboard-status cap


def _iso_from_ms(ms):
    """ms epoch -> JS new Date(ms).toISOString()."""
    dt = datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S") + ".%03dZ" % (int(ms) % 1000)


def _iso_now():
    return _iso_from_ms(int(time.time() * 1000))


def _ms_from_iso(s):
    """JS Date.parse for an ISO string -> ms epoch, or None."""
    if not s:
        return None
    try:
        text = str(s).strip().replace("Z", "+00:00").replace("z", "+00:00")
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(round(dt.timestamp() * 1000))
    except ValueError:
        return None


def _js_number(v):
    """Approximate JS Number(v) (mirrors guardian_state._js_number)."""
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


async def _guarded(coro):
    """Await a bot coroutine without ever raising (fire-and-forget
    path: an unretrieved task exception must not spam the loop)."""
    try:
        return await coro
    except Exception as exc:  # noqa: BLE001
        log.warning("bot call failed: %s", exc)
        return None


async def _guarded_capture(coro, store_fn):
    """Like _guarded, but persists the coroutine's result (the
    Telegram message id) via store_fn once the send completes.
    Amendment 5: the panel-side decision path edits the alert
    message to the verdict, so its id must be stored on the record."""
    try:
        res = await coro
    except Exception as exc:  # noqa: BLE001
        log.warning("bot call failed: %s", exc)
        return None
    try:
        store_fn(res)
    except Exception:  # noqa: BLE001
        pass
    return res


class GuardianBackend:
    """All guardian state + owner messaging, in-process."""

    def __init__(self, worker_url="", bot_token="", owner_id="",
                 state=None, bot=None, loop=None):
        # worker_url is accepted for call compatibility only and is
        # IGNORED: step 2 never talks to the Worker.
        self.worker_url = (worker_url or "").rstrip("/")
        self.bot_token = (bot_token or "").strip()
        self.owner_id = (owner_id or "").strip()
        self.state = state if state is not None else gs.LocalState()
        self.bot = bot
        if self.bot is None and self.bot_token:
            self.bot = Bot(self.bot_token, self.state,
                           BotApi(self.bot_token), self.owner_id)
        self.loop = loop
        self._bot_id = None

    @property
    def enabled(self):
        """True when the guardian can run: bot token + owner id."""
        return bool(self.bot_token and self.owner_id)

    # ------------------------------------------------------------ helpers
    def _run(self, coro):
        """Run a Bot coroutine from sync code.

        Returns the coroutine's result when it can be awaited inline,
        a concurrent Future when it was scheduled on the panel loop
        from another thread, True when it was fire-and-forget scheduled
        on a running loop, or False when it could not run at all.
        Never raises."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None:
            loop.create_task(_guarded(coro))
            return True
        if self.loop is not None and self.loop.is_running():
            try:
                return asyncio.run_coroutine_threadsafe(coro, self.loop)
            except Exception as exc:  # noqa: BLE001
                log.warning("bot call could not be scheduled: %s", exc)
                return False
        try:
            return asyncio.run(coro)
        except Exception as exc:  # noqa: BLE001
            log.warning("bot call failed: %s", exc)
            return False

    def _run_capture(self, coro, store_fn):
        """Run a Bot coroutine like _run, but persist its result (the
        Telegram message id) via store_fn once the send completes.
        Inline path: the store happens before returning. Scheduled
        paths: it happens on the loop thread when the send finishes.
        Never raises."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None:
            loop.create_task(_guarded_capture(coro, store_fn))
            return
        if self.loop is not None and self.loop.is_running():
            try:
                asyncio.run_coroutine_threadsafe(
                    _guarded_capture(coro, store_fn), self.loop)
            except Exception as exc:  # noqa: BLE001
                log.warning("bot call could not be scheduled: %s", exc)
            return
        try:
            res = asyncio.run(coro)
        except Exception as exc:  # noqa: BLE001
            log.warning("bot call failed: %s", exc)
            return
        try:
            store_fn(res)
        except Exception:  # noqa: BLE001
            pass

    def _wake_bot(self, order=""):
        """Invoke the Bot's injected wake callable (bare "" = plain
        state write, like the Worker's sendWakeup with no payload).
        No-op when there is no bot; never raises."""
        if self.bot is None:
            return
        try:
            self.bot._wake(order)
        except Exception as exc:  # noqa: BLE001
            log.warning("wake failed: %s", exc)

    def _label(self, phone):
        """Owner-facing account label (Worker accountLabelFor)."""
        try:
            accounts = gs.get_accounts(self.state)
        except Exception:  # noqa: BLE001
            accounts = []
        acct = next((a for a in accounts if a.get("phone") == phone), None)
        return account_label(acct or {"phone": phone, "name": ""})

    def _account_exists(self, phone):
        try:
            return any(a.get("phone") == phone
                       for a in gs.get_accounts(self.state))
        except Exception:  # noqa: BLE001
            return False

    def _alert_recipients(self, phone=None):
        """Owner + authorized users whose scope covers the account
        (bot.alert_recipients); falls back to owner-only."""
        fn = getattr(self.bot, "alert_recipients", None)
        if callable(fn):
            try:
                got = [c for c in fn(phone) if c]
                if got:
                    return got
            except Exception:
                pass
        return [self.owner_id] if self.owner_id else []

    def _send_owner(self, text, keyboard=None, store_message_id=None,
                    phone=None):
        """Send an alert to the owner and every authorized user whose
        授权 scope covers the account (phone=None: global notice,
        owner + "all"-scope). Fire-and-forget; never raises. When
        store_message_id is given, the OWNER copy's Telegram id is
        passed to it once the send completes (Amendment 5: the alert
        id is stored on the event / device record so a panel-side
        decision can edit that message to the verdict; other copies
        keep their buttons and answer 已处理 if tapped late)."""
        if not self.bot or not self.owner_id:
            log.warning("BOT_TOKEN / OWNER_ID missing, alert not sent: %s",
                        str(text)[:120])
            return
        for chat_id in self._alert_recipients(phone):
            coro = self.bot.send_message(
                chat_id, text,
                custom_keyboard=keyboard) if keyboard is not None else \
                self.bot.send_message(chat_id, text)
            if store_message_id is not None and \
                    str(chat_id) == str(self.owner_id):
                self._run_capture(coro, store_message_id)
            else:
                self._run(coro)

    def _pause_note(self, settings):
        """Worker pauseNote: the pause line + the no-auto-action tail."""
        if not is_paused(settings):
            return ""
        tail = "" if settings.get("pause_until") == -1 else "，期间不会自动处理"
        return "\n\n%s%s。" % (pause_line(settings), tail)

    def _clear_flood_if_active(self, phone, notify=True, guard_recent=True):
        """Sync port of Worker clearFloodIfActive: a code arrival or a
        new session proves the flood lifted — unless the record is
        < 10 min old (the freeze's own throwaway client, not proof).
        Returns True when a record was cleared."""
        try:
            rec = gs.get_code_frozen(self.state, phone)
        except Exception as exc:  # noqa: BLE001
            log.warning("clear flood read failed: %s", exc)
            return False
        if rec is None:
            return False
        if not isinstance(rec, dict):
            rec = {"broken": True}
        if guard_recent and not rec.get("broken"):
            frozen_ms = _ms_from_iso(rec.get("frozen_at"))
            if (frozen_ms is not None
                    and int(time.time() * 1000) - frozen_ms < gs.FLOOD_RECENT_MS):
                return False
        try:
            gs.clear_code_frozen(self.state, phone)
            gs.append_alert(self.state, phone,
                            "[%s] Flood保护已恢复" % _iso_now())
        except Exception as exc:  # noqa: BLE001
            log.warning("clear flood failed: %s", exc)
            return False
        if notify:
            self._send_owner("✅ TG Guardian【%s】：Flood保护已恢复。"
                             % self._label(phone), phone=phone)
        return True

    # ------------------------------------------------------------ /pending
    def fetch_pending(self):
        """Build the GET /pending payload from local state — the same
        shape the Worker returned (accounts, removed, onboard,
        per_account, plus the legacy top-level fields for the first
        account). Returns {} on any failure. The session_string field
        is present but always "" (step-2 decision: never written, never
        read — sessions live in the panel's session files)."""
        try:
            accounts = gs.get_accounts(self.state)
        except Exception as exc:  # noqa: BLE001
            log.warning("fetch_pending failed: %s", exc)
            return {}
        try:
            removed_all = gs.get_removed(self.state)
        except Exception:  # noqa: BLE001
            removed_all = []
        now_ms = int(time.time() * 1000)
        removed = [r["phone"] for r in removed_all
                   if not r.get("at")
                   or now_ms - r["at"] < gs.REMOVED_RETENTION_MS]
        try:
            onboard = gs.get_onboard_list(self.state)
        except Exception:  # noqa: BLE001
            onboard = []
        per_account = {}
        for acct in accounts:
            phone = acct.get("phone")
            try:
                per_account[phone] = {
                    "pending": gs.get_pending_list(self.state, phone),
                    "code_events": gs.get_code_events(self.state, phone),
                    "settings": gs.get_settings(self.state, phone),
                    "flood_probe": gs.get_flood_probe(self.state, phone),
                    "flood_probe_result": gs.get_flood_probe_result(
                        self.state, phone),
                    "alerts": [reformat_old_line(line) for line in
                               gs.get_alerts(self.state, phone)],
                    "sustain": gs.get_sustain(self.state, phone),
                    "code_frozen": gs.get_code_frozen(self.state, phone),
                    "flood_triggers": gs.get_flood_triggers(self.state, phone),
                    "session_string": "",
                }
            except Exception as exc:  # noqa: BLE001
                log.warning("fetch_pending failed for %s: %s", phone, exc)
                per_account[phone] = {
                    "pending": [], "code_events": [],
                    "settings": dict(gs.DEFAULT_SETTINGS),
                    "flood_probe": None, "flood_probe_result": None,
                    "alerts": [], "sustain": None,
                    "code_frozen": None, "flood_triggers": [],
                    "session_string": "",
                }
        first = accounts[0] if accounts else None
        first_per = per_account.get(first["phone"]) if first else None
        return {
            "ok": True,
            "accounts": accounts,
            "removed": removed,
            "onboard": onboard,
            "per_account": per_account,
            "pending": list(first_per["pending"]) if first_per else [],
            "code_events": list(first_per["code_events"])
            if first_per else [],
            "settings": dict(first_per["settings"]) if first_per
            else dict(gs.DEFAULT_SETTINGS),
        }

    # ------------------------------------------------------------ accounts
    def register_account(self, phone, name=""):
        """Register a monitored account (Worker /register-account).
        The first-registration legacy-key migration is skipped: live
        accounts are long past it, and the D1 migration tool copies
        every key verbatim. Returns True on success."""
        phone = gs.normalize_phone(phone)
        if not phone:
            return False
        name = str(name or "").strip()

        def _upsert(lst):
            existing = next((a for a in lst if a.get("phone") == phone),
                            None)
            if existing is not None:
                if name:
                    existing["name"] = name
            else:
                lst.append({"phone": phone, "name": name})
            return {"next": lst, "result": True}

        try:
            gs.clear_removed(self.state, phone)  # 重新添加清掉删除墓碑
            res = gs.mutate_accounts(self.state, _upsert)
        except Exception as exc:  # noqa: BLE001
            log.warning("register_account failed: %s", exc)
            return False
        return bool(res.get("ok"))

    # ------------------------------------------------------------ guard tab
    def update_settings(self, phone, auto_code_after=None,
                        auto_revoke_after=None, alerts_enabled=None,
                        code_action=None, code_breaker_window_min=None,
                        code_breaker_threshold=None, code_sync=None,
                        sync_to_others=False, sync_phones=None):
        """Save auto times (seconds, 0-3600; 0 = act immediately
        for the emergency state), the alerts switch and/or the code
        scheme (default action + breaker + sync flag). With
        sync_to_others, the whole code scheme (countdown, action,
        breaker) is copied to the other guarded accounts (restricted
        to sync_phones when given, i.e. the viewer's visible set) and
        they are marked code_sync. Unknown account or invalid value
        -> False; otherwise True."""
        phone = gs.normalize_phone(phone)
        if not phone or not self._account_exists(phone):
            return False
        updates = {}
        for k, v in (("auto_code_after", auto_code_after),
                     ("auto_revoke_after", auto_revoke_after),
                     ("alerts_enabled", alerts_enabled),
                     ("code_action", code_action),
                     ("code_breaker_window_min", code_breaker_window_min),
                     ("code_breaker_threshold", code_breaker_threshold),
                     ("code_sync", code_sync)):
            if v is not None:
                updates[k] = v
        # 取消同步是整组动作：任意账号保存时没勾选同步，
        # 其他账号的同步勾选一起取消，免得逐个取消。
        was_synced = bool(code_sync is False and not sync_to_others)
        try:
            settings = gs.apply_settings_update(self.state, phone, updates)
            if was_synced:
                allowed = None
                if sync_phones is not None:
                    allowed = {gs.normalize_phone(p) for p in sync_phones}
                for acct in gs.get_accounts(self.state):
                    other = gs.normalize_phone(acct.get("phone"))
                    if not other or other == phone:
                        continue
                    if allowed is not None and other not in allowed:
                        continue
                    if gs.get_settings(self.state, other).get("code_sync"):
                        gs.apply_settings_update(
                            self.state, other, {"code_sync": False})
            if sync_to_others:
                scheme = {k: settings[k] for k in (
                    "auto_code_after", "code_action",
                    "code_breaker_window_min", "code_breaker_threshold")}
                scheme["code_sync"] = True
                allowed = None
                if sync_phones is not None:
                    allowed = {gs.normalize_phone(p) for p in sync_phones}
                for acct in gs.get_accounts(self.state):
                    other = gs.normalize_phone(acct.get("phone"))
                    if not other or other == phone:
                        continue
                    if allowed is not None and other not in allowed:
                        continue
                    gs.apply_settings_update(self.state, other, dict(scheme))
        except ValueError as exc:
            log.warning("update_settings %s rejected: %s", phone, exc)
            return False
        except Exception as exc:  # noqa: BLE001
            log.warning("update_settings %s failed: %s", phone, exc)
            return False
        self._wake_bot("")
        return True

    def set_pause(self, phone, paused):
        """Pause (True, indefinite) or resume (False) protection
        (Worker /guard-pause)."""
        phone = gs.normalize_phone(phone)
        if not phone or not self._account_exists(phone):
            return False
        try:
            settings = gs.get_settings(self.state, phone)
            settings["pause_until"] = -1 if paused else 0
            gs.save_settings(self.state, phone, settings)
        except Exception as exc:  # noqa: BLE001
            log.warning("set_pause %s failed: %s", phone, exc)
            return False
        self._wake_bot("")
        return True

    def set_sustain(self, phone, action, minutes=None, mode="once", total=1):
        """Start (action "on", minutes, mode once) or stop ("off") the
        sustained Flood timer (Worker /guard-sustain). Minutes are
        clamped 1..1440 by the state helper; a missing value defaults
        to 30, exactly like the Worker endpoint."""
        phone = gs.normalize_phone(phone)
        if not phone or not self._account_exists(phone):
            return False
        if action == "off":
            try:
                gs.clear_sustain(self.state, phone)
            except Exception as exc:  # noqa: BLE001
                log.warning("set_sustain off %s failed: %s", phone, exc)
                return False
            self._wake_bot("")
            return True
        if action != "on":
            return False
        try:
            gs.set_sustain(self.state, phone,
                           30 if minutes is None else minutes,
                           mode or "once", total)
        except Exception as exc:  # noqa: BLE001
            log.warning("set_sustain on %s failed: %s", phone, exc)
            return False
        self._wake_bot("")
        return True

    def remove_account(self, phone):
        """Remove a guarded account (Worker /guard-remove): delete its
        records (delete_account_data removes ALL acct:<phone>: keys,
        including sustain/flood — the step-2 fix over the Worker's
        fixed list), drop it from the accounts list and write the
        tombstone; the guardian then drops the panel session via
        cleanup_accounts."""
        phone = gs.normalize_phone(phone)
        if not phone or not self._account_exists(phone):
            return False
        try:
            gs.delete_account_data(self.state, phone)

            def _drop(lst):
                return {"next": [a for a in lst if a.get("phone") != phone],
                        "result": True}

            gs.mutate_accounts(self.state, _drop)
            gs.add_removed(self.state, phone)
        except Exception as exc:  # noqa: BLE001
            log.warning("remove_account %s failed: %s", phone, exc)
            return False
        self._wake_bot("")
        return True

    # ------------------------------------------------------------ onboard
    def _onboard_report_applies(self, rec, state, report_seq):
        """Worker /onboard-status reportApplies (v1.4.39): the
        monotonic guard + submit_seq verdict rule."""
        s0 = rec.get("state") or ""
        if s0 == "cancelled" or s0 in _ONBOARD_TERMINAL:
            return state == "cancelled_done" and s0 == "cancelled"
        if state in _ONBOARD_TERMINAL:
            return True
        if state == "qr_pending":
            return _ONBOARD_RANK.get(s0, 0) == 0
        stored_seq = _js_number(rec.get("submit_seq"))
        stored_seq = stored_seq if math.isfinite(stored_seq) else 0
        if report_seq is not None and report_seq < stored_seq:
            return False
        if _ONBOARD_RANK.get(state, 0) >= _ONBOARD_RANK.get(s0, 0):
            return True
        if report_seq is not None:
            return True
        return not rec.get("code") and not rec.get("password")

    def _onboard_message(self, state, phone, name, detail):
        """Owner reminder for an onboard transition (Worker messages
        map, v1.4.38: plain text, no main-menu keyboard)."""
        if name == "主账号":
            name = ""
        label = ("%s（尾号 %s）" % (name, phone[-4:]) if name
                 else "尾号 %s" % phone[-4:])
        messages = {
            "code_sent": "📩 验证码已发到账号【%s】，请在添加页面里输入验证码" % label,
            "code_invalid": "⚠️ 账号【%s】的验证码不对或已过期，请在添加页面里重新输入" % label,
            "awaiting_2fa": "🔐 账号【%s】需要二级密码，请在添加页面里输入" % label,
            "password_invalid": "⚠️ 账号【%s】的二级密码不对，请在添加页面里重新输入" % label,
            "done": "✅ 账号【%s】已添加并开始监控。" % label,
            "failed": "❌ 账号【%s】添加失败：%s，可点下面的「➕ 添加账号」按钮重新添加。"
            % (label, detail or "未知原因"),
            "send_failed": "❌ 账号【%s】验证码发送失败：%s，请过一会儿点下面的「➕ 添加账号」按钮再试。"
            % (label, detail or "未知原因"),
            "flood": "⏳ 账号【%s】请求验证码太频繁，被 Telegram 限流%s，过一会儿点下面的「➕ 添加账号」按钮重试。"
            % (label, ("：" + detail) if detail else ""),
            "cancelled_done": "🗑️ 已取消添加账号【%s】。" % label,
        }
        return messages.get(state)

    def report_onboard(self, phone, state, detail="", submit_seq=None):
        """Report add-account progress (Worker /onboard-status).
        submit_seq names the submission this verdict is for (v0.5.33).
        The transition is computed inside a CAS that re-checks the
        guard on the fresh record, exactly like the Worker's
        mutateOnboard (v1.4.40); terminal side effects (tombstone, QR
        cleanup, account registration) run only after the transition
        has committed. No return value (the step-1 method returned
        None too)."""
        phone = gs.normalize_phone(phone)
        state = str(state or "")
        detail = str(detail or "")
        if not phone or not state:
            return
        item = gs.get_onboard(self.state, phone)
        if item is None:
            return
        report_seq = None
        if submit_seq is not None:
            n = _js_number(submit_seq)
            if math.isfinite(n):
                report_seq = n
        if not self._onboard_report_applies(item, state, report_seq):
            return

        def _apply(lst):
            target = next((o for o in lst
                           if isinstance(o, dict) and o.get("phone") == phone),
                          None)
            if target is None:
                return {"result": {"applied": False}}
            if not self._onboard_report_applies(target, state, report_seq):
                return {"result": {"applied": False}}
            if state == "code_sent" and target.get("state") == "code_sent":
                return {"result": {"applied": False}}  # 同状态重复上报不重复通知
            if state in _ONBOARD_TERMINAL:
                kept = [o for o in lst
                        if not (isinstance(o, dict)
                                and o.get("phone") == phone)]
                return {"next": kept,
                        "result": {"applied": True,
                                   "name": target.get("name") or ""}}
            prev_rank = _ONBOARD_RANK.get(target.get("state") or "", 0)
            target["state"] = state
            if detail:
                target["detail"] = detail
            if (state in _ONBOARD_CONSUMING
                    or (state == "code_sent" and prev_rank >= 2)):
                target.pop("code", None)
                target.pop("password", None)
            return {"next": lst,
                    "result": {"applied": True,
                               "name": target.get("name") or ""}}

        try:
            res = gs.mutate_onboard_list(self.state, _apply)
        except Exception as exc:  # noqa: BLE001
            log.warning("report_onboard %s failed: %s", phone, exc)
            return
        result = res.get("result") or {}
        if not result.get("applied"):
            return
        name = result.get("name") or ""
        if state in _ONBOARD_TERMINAL:
            try:
                gs.put_onboard_result(self.state, phone, {
                    "state": state, "detail": detail,
                    "at": int(time.time() * 1000)})
                gs.put_onboard_qr(self.state, phone, None)
            except Exception as exc:  # noqa: BLE001
                log.warning("report_onboard tombstone failed: %s", exc)
            if state == "done":
                try:
                    gs.clear_removed(self.state, phone)  # 添加成功清墓碑，防 cleanup 删新会话
                except Exception:  # noqa: BLE001
                    pass
                def _add(lst):
                    if any(a.get("phone") == phone for a in lst):
                        return {"result": {}}
                    lst.append({"phone": phone, "name": name})
                    return {"next": lst, "result": {}}

                try:
                    gs.mutate_accounts(self.state, _add)
                except Exception as exc:  # noqa: BLE001
                    log.warning("report_onboard done: account add failed: %s",
                                exc)
        msg = self._onboard_message(state, phone, name, detail)
        if msg:
            self._send_owner(msg, phone=phone)

    def report_onboard_qr(self, phone, png):
        """Hand a QR PNG to the Mini App page (Worker /onboard-status
        with qr_image): park it under its own key for /api/qr_status
        (140000-char cap, exactly like the Worker), then report the
        qr_pending liveness transition."""
        phone = gs.normalize_phone(phone)
        if not phone:
            return
        try:
            b64 = base64.b64encode(png).decode("ascii")
        except Exception:  # noqa: BLE001
            return
        if b64 and len(b64) <= _QR_IMAGE_MAX_CHARS:
            try:
                gs.put_onboard_qr(self.state, phone, b64)
            except Exception as exc:  # noqa: BLE001
                log.warning("report_onboard_qr store failed: %s", exc)
        self.report_onboard(phone, "qr_pending")

    # ------------------------------------------------------------ code / device events
    def report_code_alert(self, phone, event_id):
        """Report a login-code request (Worker /code-alert): store the
        event and send the owner an alert with allow / freeze buttons.
        Returns True when the event is stored (or was already pending).
        The plain fallback alert in guardian.py only fires when this
        returns False."""
        phone = gs.normalize_phone(phone)
        if not phone or event_id is None or str(event_id) == "":
            return False
        self._clear_flood_if_active(phone)
        detected_at = _iso_now()
        item = {"id": str(event_id), "detected_at": detected_at,
                "status": "pending"}
        holder = {}

        def _apply(events):
            existing = next((c for c in events
                             if str(c.get("id")) == str(event_id)), None)
            if existing is not None:  # 已处理过的验证码不再重复弹（重启重扫）
                holder["already"] = True
                return {"result": {"already": True}}
            nxt = [c for c in events if str(c.get("id")) != str(event_id)]
            nxt.append(item)
            return {"next": nxt, "result": {"already": False}}

        try:
            gs.mutate_code_events(self.state, phone, _apply)
        except Exception as exc:  # noqa: BLE001
            log.warning("report_code_alert failed: %s", exc)
            return False
        if holder.get("already"):
            return True
        label = self._label(phone)
        try:
            gs.append_alert(self.state, phone,
                            "[%s] 验证码请求待确认" % detected_at)
        except Exception:  # noqa: BLE001
            pass
        settings = gs.get_settings(self.state, phone)
        guard_sec = settings.get("auto_code_after", 300)
        action_word = ("让验证码失效" if settings.get("code_action") == "invalidate"
                       else "Flood保护")
        paused = is_paused(settings)
        if paused:
            alert_text = (
                "⚠️ TG Guardian【%s】：有人正在请求登录验证码！\n\n"
                "是你本人在登录吗？\n\n"
                "🚫 拒绝·让验证码失效：这个验证码立刻作废，对方拿到也没用。\n"
                "🔒 拒绝·Flood保护：恢复时间按触发次数估算，期间谁都登不上去。%s"
                % (label, self._pause_note(settings)))
        elif guard_sec == 0:
            alert_text = (
                "⚠️ TG Guardian【%s】：有人正在请求登录验证码！\n\n"
                "🚨 紧急状态（倒计时 0）：已立刻按默认处理「%s」执行。\n"
                "是你本人登录的话，去面板把倒计时改回大于 0 再重新请求验证码。"
                % (label, action_word))
        else:
            alert_text = (
                "⚠️ TG Guardian【%s】：有人正在请求登录验证码！\n\n"
                "是你本人在登录吗？\n\n"
                "🚫 拒绝·让验证码失效：这个验证码立刻作废，对方拿到也没用。\n"
                "🔒 拒绝·Flood保护：恢复时间按触发次数估算，期间谁都登不上去。\n"
                "%s 秒内没回复会自动%s。"
                % (label, guard_sec, action_word))
        kb = {"inline_keyboard": [
            [{"text": "✅ 同意",
              "callback_data": "code_allow:%s:%s" % (phone, item["id"])}],
            [{"text": "🚫 拒绝·让验证码失效",
              "callback_data": "code_deny_invalidate:%s:%s" % (phone, item["id"])}],
            [{"text": "🔒 拒绝·Flood保护",
              "callback_data": "code_deny_2fa:%s:%s" % (phone, item["id"])}],
        ]}
        if guard_sec == 0 and not paused:
            kb = None  # 紧急状态已立刻执行，不再给同意/拒绝按钮
        if settings.get("alerts_enabled") is not False:
            self._send_owner(alert_text, keyboard=kb, phone=phone,
                             store_message_id=self._store_code_msg_id(phone, item["id"]))
        return True

    def _store_code_msg_id(self, phone, event_id):
        """Store a sent alert's Telegram message id on its code event
        (Amendment 5). Only integer ids are stored; True/False/None
        results (API answered without an id, or the send failed) are
        ignored, and the edit is then skipped silently."""
        def _store(mid):
            if not isinstance(mid, int):
                return
            def _apply(events):
                rec = next((c for c in events
                            if str(c.get("id")) == str(event_id)), None)
                if rec is None or rec.get("status") != "pending":
                    return {"result": {}}
                rec["alert_message_id"] = mid
                return {"next": events, "result": {}}
            try:
                gs.mutate_code_events(self.state, phone, _apply)
            except Exception:  # noqa: BLE001
                pass
        return _store

    def _store_device_msg_id(self, phone, hash_str):
        """Store a sent alert's Telegram message id on its device
        record (Amendment 5; same contract as _store_code_msg_id)."""
        def _store(mid):
            if not isinstance(mid, int):
                return
            def _apply(pending):
                rec = next((p for p in pending
                            if str(p.get("hash")) == str(hash_str)), None)
                if rec is None or rec.get("status") != "pending":
                    return {"result": {}}
                rec["alert_message_id"] = mid
                return {"next": pending, "result": {}}
            try:
                gs.mutate_pending_list(self.state, phone, _apply)
            except Exception:  # noqa: BLE001
                pass
        return _store

    def sync_new_device(self, phone, device):
        """Report a new session (Worker /sync): store it and send the
        owner an alert with allow/revoke buttons. `device` carries
        hash, device, platform, app, ip, country, region, created,
        detected_at. Returns True when stored (or already pending)."""
        phone = gs.normalize_phone(phone)
        if not phone or not isinstance(device, dict) or not device.get("hash"):
            return False
        self._clear_flood_if_active(phone)
        item = {
            "hash": str(device.get("hash")),
            "device": device.get("device") or "?",
            "platform": device.get("platform") or "?",
            "app": device.get("app") or "?",
            "ip": device.get("ip") or "?",
            "country": device.get("country") or "?",
            "region": device.get("region") or "",
            "created": device.get("created") or "?",
            "detected_at": device.get("detected_at") or _iso_now(),
            "status": "pending",
        }
        holder = {}

        def _apply(pending):
            existing = next((p for p in pending
                             if str(p.get("hash")) == item["hash"]), None)
            if existing is not None and existing.get("status") == "pending":
                holder["already"] = True
                return {"result": {"already": True}}
            nxt = [p for p in pending
                   if str(p.get("hash")) != item["hash"]]
            nxt.append(item)
            return {"next": nxt, "result": {"already": False}}

        try:
            gs.mutate_pending_list(self.state, phone, _apply)
        except Exception as exc:  # noqa: BLE001
            log.warning("sync_new_device failed: %s", exc)
            return False
        if holder.get("already"):
            return True
        label = self._label(phone)
        try:
            gs.append_alert(self.state, phone,
                            "[%s] 新设备待确认：%s %s %s"
                            % (item["detected_at"], item["device"],
                               item["app"], item["country"]))
        except Exception:  # noqa: BLE001
            pass
        settings = gs.get_settings(self.state, phone)
        revoke_sec = settings.get("auto_revoke_after", 600)
        paused = is_paused(settings)
        if paused:
            alert_text = ("🚨 TG Guardian【%s】：新设备登录\n\n%s\n\n是你本人吗？%s"
                          % (label, describe_pending(item),
                             self._pause_note(settings)))
        else:
            alert_text = ("🚨 TG Guardian【%s】：新设备登录\n\n%s\n\n是你本人吗？%s 秒没回复自动注销。"
                          % (label, describe_pending(item), revoke_sec))
        kb = {"inline_keyboard": [[
            {"text": "✅ 是我本人",
             "callback_data": "allow:%s:%s" % (phone, item["hash"])},
            {"text": "⛔ 踢掉",
             "callback_data": "revoke:%s:%s" % (phone, item["hash"])},
        ]]}
        if settings.get("alerts_enabled") is not False:
            self._send_owner(alert_text, keyboard=kb, phone=phone,
                             store_message_id=self._store_device_msg_id(phone, item["hash"]))
        return True

    def report_device_decision(self, phone, hash_str, status):
        """Write a device record's outcome back (Worker /device-decision,
        v1.4.32): already-decided records are left untouched so a stale
        or duplicate report can never overwrite the owner's own button
        decision."""
        phone = gs.normalize_phone(phone)
        if not phone or str(status) not in ("allow", "revoke", "gone"):
            return
        try:
            pending = gs.get_pending_list(self.state, phone)
        except Exception:  # noqa: BLE001
            return
        item = next((p for p in pending
                     if str(p.get("hash")) == str(hash_str)), None)
        if item is None or item.get("status") != "pending":
            return
        decided_at = _iso_now()

        def _apply(lst):
            rec = next((p for p in lst
                        if str(p.get("hash")) == str(hash_str)), None)
            if rec is None or rec.get("status") != "pending":
                return {"result": {}}
            rec["status"] = status
            rec["decided_at"] = decided_at
            rec["decided_by"] = "monitor"
            return {"next": lst, "result": {}}

        try:
            gs.mutate_pending_list(self.state, phone, _apply)
        except Exception as exc:  # noqa: BLE001
            log.warning("report_device_decision failed: %s", exc)
            return
        word = {"allow": "已确认放行", "revoke": "已注销",
                "gone": "会话已不存在，结案"}[status]
        try:
            gs.append_alert(self.state, phone,
                            "[%s] 待确认设备结案：%s %s %s — %s（监控端回写）"
                            % (decided_at, item.get("device"),
                               item.get("app"), item.get("country"), word))
        except Exception:  # noqa: BLE001
            pass
        self._edit_device_alert(phone, item, status,
                                item.get("alert_message_id"))

    def _edit_device_alert(self, phone, item, status, msg_id):
        """Edit the bot's new-device alert to the verdict (the
        panel-side mirror of Bot.handle_decision's edit). Skipped
        silently when no alert message id was stored (alerts off).
        `item` is the pre-decision record (describe_pending fields)."""
        if not isinstance(msg_id, int) or not self.bot or not self.owner_id:
            return
        verdict = {"allow": "✅ 已放行", "revoke": "⛔ 已注销",
                   "gone": "⛔ 已注销"}[status]
        label = self._label(phone)
        text = ("🚨 TG Guardian【%s】：新设备登录\n\n%s\n\n%s"
                % (label, describe_pending(item), verdict))
        self._run(self.bot.edit_message(self.owner_id, msg_id, text))

    def report_code_decision(self, phone, event_id, status):
        """Write a code event's outcome back (local equivalent of
        Worker POST /code-decision, v1.4.44): flip a pending event to
        allow / deny_2fa / deny, append the closure line,
        and edit the bot's alert message to the verdict when its id
        was stored. Already-decided records are left untouched, so a
        stale or duplicate report can never overwrite the owner's own
        button decision. Returns True when the record was flipped."""
        phone = gs.normalize_phone(phone)
        if not phone or str(status) not in (
                "allow", "deny_2fa", "deny", "deny_invalidate"):
            return False
        try:
            events = gs.get_code_events(self.state, phone)
        except Exception:  # noqa: BLE001
            return False
        item = next((c for c in events
                     if str(c.get("id")) == str(event_id)), None)
        if item is None:
            return False
        cur = str(item.get("status") or "")
        if cur == "frozen":
            # The freeze already ran (report_code_freeze flips the
            # record before this write-back): an allow here would be a
            # lie, but a deny verdict is exactly what happened — still
            # close it out and edit the bot alert to it. The stored
            # status stays "frozen" (panel badge: 已拒绝·已冻结).
            if str(status) == "allow":
                return False
            keep_frozen = True
        elif cur != "pending":
            return False
        else:
            keep_frozen = False
        decided_at = _iso_now()
        msg_id = item.get("alert_message_id")

        def _apply(lst):
            rec = next((c for c in lst
                        if str(c.get("id")) == str(event_id)), None)
            if rec is None:
                return {"result": {}}
            if keep_frozen:
                if str(rec.get("status")) != "frozen":
                    return {"result": {}}
            elif rec.get("status") != "pending":
                return {"result": {}}
            if not keep_frozen:
                rec["status"] = status
            rec["decided_at"] = decided_at
            rec["decided_by"] = "monitor"
            return {"next": lst, "result": {}}

        try:
            gs.mutate_code_events(self.state, phone, _apply)
        except Exception as exc:  # noqa: BLE001
            log.warning("report_code_decision failed: %s", exc)
            return False
        word = {"allow": "已同意这次登录请求",
                "deny_2fa": "已拒绝·Flood保护",
                "deny": "已拒绝·Flood保护",
                "deny_invalidate": "已拒绝·验证码已失效"}[status]
        try:
            gs.append_alert(self.state, phone,
                            "[%s] 验证码请求结案：事件 %s — %s（监控端回写）"
                            % (decided_at, item.get("id"), word))
        except Exception:  # noqa: BLE001
            pass
        self._edit_code_alert(phone, status, msg_id)
        return True

    def _edit_code_alert(self, phone, status, msg_id):
        """Edit the bot's code alert to the verdict (the panel-side
        mirror of Bot.handle_code_decision's edit). Skipped silently
        when no alert message id was stored (alerts off)."""
        if not isinstance(msg_id, int) or not self.bot or not self.owner_id:
            return
        verdict = {"allow": "✅ 已同意这次登录请求",
                   "deny_2fa": "🔒 已拒绝，监控端正在处理，过程中会再收到验证码消息忽略即可。",
                   "deny": "🔒 已拒绝，监控端正在处理，过程中会再收到验证码消息忽略即可。",
                   "deny_invalidate": "🚫 已拒绝，验证码已失效。"}[status]
        label = self._label(phone)
        text = ("⚠️ TG Guardian【%s】：有人正在请求登录验证码！\n\n%s"
                % (label, verdict))
        self._run(self.bot.edit_message(self.owner_id, msg_id, text))

    def _sustain_after_trigger(self, phone):
        """CAS reschedule/clear of the sustain timer after a sustain:*
        trigger reports (Worker /code-freeze sustain block, v1.4.40).
        Returns the sustain summary dict, or None when no timer was
        set."""
        key = gs.acct_key(phone, "sustain")
        holder = {}

        def _apply(raw):
            try:
                s = json.loads(raw) if raw else None
            except ValueError:
                s = None
            if not isinstance(s, dict) or not s.get("trigger_at"):
                return None
            minutes = s.get("minutes") or gs.SUSTAIN_DEFAULT_MIN
            now_ms = int(time.time() * 1000)
            if s.get("mode") == "loop":
                s["trigger_at"] = _iso_from_ms(now_ms + minutes * 60 * 1000)
                holder["out"] = {"mode": "loop", "remaining": None,
                                 "total": None,
                                 "next_trigger_at": s["trigger_at"],
                                 "minutes": minutes}
                return (json.dumps(s, ensure_ascii=False), holder["out"])
            if s.get("mode") == "count":
                left = max(0, (s.get("remaining") or 1) - 1)
                if left > 0:
                    s["remaining"] = left
                    s["trigger_at"] = _iso_from_ms(
                        now_ms + minutes * 60 * 1000)
                    holder["out"] = {"mode": "count", "remaining": left,
                                     "total": s.get("total"),
                                     "next_trigger_at": s["trigger_at"],
                                     "minutes": minutes}
                    return (json.dumps(s, ensure_ascii=False), holder["out"])
                holder["out"] = {"mode": "count", "remaining": 0,
                                 "total": s.get("total"),
                                 "next_trigger_at": None, "minutes": minutes}
                return (None, holder["out"])
            holder["out"] = {"mode": "once", "remaining": 0, "total": 1,
                             "next_trigger_at": None, "minutes": minutes}
            return (None, holder["out"])

        try:
            self.state.cas(key, _apply)
        except Exception as exc:  # noqa: BLE001
            log.warning("sustain reschedule failed: %s", exc)
            return None
        return holder.get("out")

    def report_code_freeze(self, phone, result):
        """Report a code-protection run (Worker /code-freeze); returns
        the Worker's response dict (recovery estimate + sustain
        summary) or None. The Worker owns the estimate: the 2FA flood
        estimate follows how many times this account triggered in the
        last 24 h (1st-3rd 1 h, 4th 6 h, 5th+ 24 h)."""
        phone = gs.normalize_phone(phone)
        if not phone or not isinstance(result, dict) \
                or not result.get("event_id"):
            return None
        record = {
            "event_id": str(result.get("event_id")),
            "frozen_at": result.get("frozen_at") or _iso_now(),
            "expected_recovery_at": result.get("expected_recovery_at") or "",
            "mode": result.get("mode") or "",
            "attempts": result.get("attempts") or 0,
            "outcome": result.get("outcome") or "",
            "twofa_attempts": result.get("twofa_attempts") or 0,
            "twofa_outcome": result.get("twofa_outcome") or "",
        }
        if result.get("triggered") is not None:
            record["triggered"] = bool(result.get("triggered"))
        if result.get("twofa_triggered") is not None:
            record["twofa_triggered"] = bool(result.get("twofa_triggered"))
        flood_count = 0
        estimate_hours = 0
        if twofa_triggered(record):
            flood_count = gs.append_flood_trigger(self.state, phone, record)
            estimate_hours = gs.estimate_hours_for_count(flood_count)
            frozen_ms = _ms_from_iso(record.get("frozen_at"))
            if frozen_ms is None:
                frozen_ms = int(time.time() * 1000)
            record["expected_recovery_at"] = _iso_from_ms(
                frozen_ms + estimate_hours * 3600 * 1000)
            record["flood_count"] = flood_count
            record["estimate_hours"] = estimate_hours
        try:
            gs.put_code_frozen(self.state, phone, record)
        except Exception as exc:  # noqa: BLE001
            log.warning("report_code_freeze failed: %s", exc)
            return None
        sustain_out = None
        if str(record.get("event_id") or "").startswith("sustain:"):
            sustain_out = self._sustain_after_trigger(phone)

        def _mark_frozen(events):
            rec = next((c for c in events
                        if str(c.get("id")) == str(record["event_id"])), None)
            if rec is None:
                return {"result": {}}
            rec["status"] = "frozen"
            rec["frozen_at"] = record["frozen_at"]
            rec["expected_recovery_at"] = record["expected_recovery_at"]
            return {"next": events, "result": {}}

        try:
            gs.mutate_code_events(self.state, phone, _mark_frozen)
        except Exception:  # noqa: BLE001
            pass
        line = "[%s] Flood保护：%s" % (record["frozen_at"],
                                      short_twofa_outcome(record))
        if twofa_triggered(record) and record.get("expected_recovery_at"):
            line += "，预计恢复 %s" % record["expected_recovery_at"]
        try:
            gs.append_alert(self.state, phone, line)
        except Exception:  # noqa: BLE001
            pass
        resp = {"ok": True}
        if flood_count:
            resp["flood_count"] = flood_count
            resp["estimate_hours"] = estimate_hours
            resp["expected_recovery_at"] = record["expected_recovery_at"]
        if sustain_out is not None:
            resp["sustain"] = sustain_out
        return resp

    def report_flood_probe(self, phone, result):
        """Report a manual /check_flood probe result (Worker
        /flood-probe). `result` carries lifted / detail / flood_active
        / wait_seconds (see guardian.probe_flood)."""
        phone = gs.normalize_phone(phone)
        if not phone or not isinstance(result, dict):
            return
        try:
            gs.put_flood_probe(self.state, phone, None)
        except Exception:  # noqa: BLE001
            pass
        label = self._label(phone)
        now_ms = int(time.time() * 1000)
        now_iso = _iso_from_ms(now_ms)
        detail = str(result.get("detail") or "")
        probe_result = None
        if result.get("lifted"):
            probe_result = {"at": now_iso, "lifted": True, "detail": detail}
            try:
                gs.clear_code_frozen(self.state, phone)
                gs.append_alert(self.state, phone,
                                "[%s] Flood保护已恢复（手动检查）" % now_iso)
            except Exception:  # noqa: BLE001
                pass
            self._send_owner("✅ TG Guardian【%s】：Flood保护已恢复。" % label,
                             phone=phone)
        else:
            wait_num = _js_number(result.get("wait_seconds"))
            has_wait = math.isfinite(wait_num) and wait_num > 0
            if result.get("flood_active") is True:
                rec = gs.get_code_frozen(self.state, phone)
                if not isinstance(rec, dict):
                    rec = None
                if rec and not rec.get("broken"):
                    if has_wait:
                        rec["expected_recovery_at"] = _iso_from_ms(
                            now_ms + int(wait_num * 1000))
                        gs.put_code_frozen(self.state, phone, rec)
                else:
                    rec = {
                        "event_id": "probe:%s:%d" % (phone, now_ms // 1000),
                        "frozen_at": now_iso,
                        "expected_recovery_at": _iso_from_ms(
                            now_ms + int(wait_num * 1000)) if has_wait else "",
                        "mode": "2fa",
                        "attempts": 0,
                        "outcome": "仍在限制中（手动检查）",
                        "twofa_attempts": 0,
                        "twofa_outcome": "已触发（手动检查）",
                        "triggered": True,
                        "twofa_triggered": True,
                    }
                    gs.put_code_frozen(self.state, phone, rec)
                probe_result = {"at": now_iso, "lifted": False,
                                "detail": detail,
                                "expected_recovery_at":
                                    (rec.get("expected_recovery_at")
                                     if rec else "") or ""}
                rec_time = (fmt_time(rec["expected_recovery_at"])
                            if rec and rec.get("expected_recovery_at")
                            else "未知")
                try:
                    gs.append_alert(self.state, phone,
                                    "[%s] Flood检查：仍在限制中（%s）"
                                    % (now_iso, detail))
                except Exception:  # noqa: BLE001
                    pass
                self._send_owner("🌊 TG Guardian【%s】：Flood保护还在限制中，预计恢复 %s。"
                                 % (label, rec_time), phone=phone)
            elif result.get("flood_active") is False:
                probe_result = {"at": now_iso, "lifted": False,
                                "failed": True, "detail": detail}
                try:
                    gs.append_alert(self.state, phone,
                                    "[%s] Flood检查失败（%s）" % (now_iso, detail))
                except Exception:  # noqa: BLE001
                    pass
                self._send_owner("⚠️ TG Guardian【%s】：Flood 检查失败（%s），没有改动记录，稍后再试。"
                                 % (label, detail or "未知原因"), phone=phone)
            else:
                f = gs.get_code_frozen(self.state, phone)
                if not isinstance(f, dict):
                    f = None
                probe_result = {"at": now_iso, "lifted": False,
                                "detail": detail,
                                "expected_recovery_at":
                                    (f.get("expected_recovery_at")
                                     if f else "") or ""}
                rec = (fmt_time(f["expected_recovery_at"])
                       if f and f.get("expected_recovery_at") else "未知")
                try:
                    gs.append_alert(self.state, phone,
                                    "[%s] Flood检查：仍在限制中（%s）"
                                    % (now_iso, detail))
                except Exception:  # noqa: BLE001
                    pass
                self._send_owner("🌊 TG Guardian【%s】：Flood保护还在限制中，预计恢复 %s。"
                                 % (label, rec), phone=phone)
        if probe_result is not None:
            try:
                gs.put_flood_probe_result(self.state, phone, probe_result)
            except Exception as exc:  # noqa: BLE001
                log.warning("report_flood_probe store failed: %s", exc)

    def refresh_sessions(self, phone, sessions):
        """Refresh the stored structured session list (active times)
        from a fresh GetAuthorizations result. Called on every 5-min
        session check so the panel's trusted-session times stay
        current; the hourly heartbeat also writes them, but that is
        too slow for the times to look live. No heartbeat timestamp,
        no flood clearing, no log line. Returns True."""
        phone = gs.normalize_phone(phone)
        if not phone:
            return False
        try:
            if isinstance(sessions, list) and sessions:
                gs.put_sessions(self.state, phone, list(sessions))
            return True
        except Exception as exc:  # noqa: BLE001
            log.warning("[%s] Session refresh failed: %s", phone, exc)
            return False

    def upload_heartbeat(self, phone, version, sessions):
        """Upload a heartbeat + current device snapshot (Worker
        /heartbeat, hourly). Deliberately NO session string: panel
        sessions persist on the panel's volume and are never sent
        anywhere (red line). Also clears an expired flood record,
        like the Worker does on the heartbeat. Returns True."""
        phone = gs.normalize_phone(phone)
        if not phone:
            return False
        try:
            fr = gs.get_code_frozen(self.state, phone)
            if isinstance(fr, dict) and not fr.get("broken"):
                rec_ms = _ms_from_iso(fr.get("expected_recovery_at"))
                if (rec_ms is not None
                        and int(time.time() * 1000) > rec_ms
                        and (code_triggered(fr) or twofa_triggered(fr))):
                    self._clear_flood_if_active(phone)
            gs.put_heartbeat(self.state, phone, _iso_now())
            if isinstance(sessions, list) and sessions:
                gs.put_sessions(self.state, phone, list(sessions))
            count = len(sessions) if isinstance(sessions, list) else 0
            log.info("[%s] Heartbeat uploaded: %d session(s).", phone, count)
            return True
        except Exception as exc:  # noqa: BLE001
            log.warning("[%s] Heartbeat upload failed: %s", phone, exc)
            return False

    # ------------------------------------------------------------ Bot API
    def send_bot_alert(self, text, label=None, phone=None):
        """Send a message via the TG Guardian Bot (Bot API, no MTProto
        needed) to the owner + authorized users covering the account.
        `label` (e.g. "尾号 7663") is inserted after "TG Guardian"
        when several accounts are guarded, as before."""
        if not self.bot or not self.owner_id:
            log.warning("BOT_TOKEN / OWNER_ID missing, alert not sent: %s",
                        str(text)[:120])
            return
        if label:
            text = str(text).replace("TG Guardian",
                                     "TG Guardian【%s】" % label, 1)
        for chat_id in self._alert_recipients(phone):
            self._run(self.bot.send_message(chat_id, text))

    def send_qr_photo(self, png, caption, phone):
        """Send a QR-login photo to the owner via the Bot API (multipart
        sendPhoto), with a 停止扫码登录 button under it. The QR token
        is inside the image only; it is never logged. Returns True when
        the photo was accepted (or scheduled on a running loop)."""
        if not self.bot or not self.owner_id:
            log.warning("BOT_TOKEN / OWNER_ID missing, QR photo not sent.")
            return False
        keyboard = {"inline_keyboard": [[
            {"text": "🛑 停止扫码登录",
             "callback_data": "onboard:qr_stop:%s" % phone},
        ]]}
        fields = {"chat_id": str(self.owner_id),
                  "caption": caption or "",
                  "reply_markup": json.dumps(keyboard, ensure_ascii=False)}
        files = {"photo": ("qr.png", png, "image/png")}
        res = self._run(self.bot.api.upload("sendPhoto", fields, files))
        if isinstance(res, dict):
            return bool(res.get("ok"))
        if hasattr(res, "result"):
            # Scheduled on the panel loop from another thread: wait
            # briefly for the real outcome.
            try:
                done = res.result(timeout=15)
            except Exception:  # noqa: BLE001
                return False
            return bool(isinstance(done, dict) and done.get("ok"))
        return bool(res)

    def fetch_bot_id(self):
        """One-off Bot API getMe call so the guardian knows which
        Telegram user id is our own bot (only its messages may wake
        the poll loop). The id is cached: main.py refreshes it at
        startup (refresh_bot_id) before the guardian loop starts; this
        sync call only performs the request itself when no loop is
        running in this thread (tests / CLI), and otherwise returns
        the cached value (None = wake-up disabled, poll backstop still
        works). Returns None on failure."""
        if self._bot_id is not None:
            return self._bot_id
        if self.bot is None:
            return None
        try:
            asyncio.get_running_loop()
            return None
        except RuntimeError:
            pass
        try:
            me = asyncio.run(self.bot.get_me())
        except Exception as exc:  # noqa: BLE001
            log.warning("Bot getMe failed, wake-up disabled: %s", exc)
            return None
        if isinstance(me, dict) and me.get("id"):
            try:
                self._bot_id = int(me["id"])
            except (TypeError, ValueError):
                return None
            return self._bot_id
        return None

    async def refresh_bot_id(self):
        """Async getMe refresh (main.py startup calls this before the
        guardian loop starts, so fetch_bot_id() is warm)."""
        if self.bot is None:
            return None
        try:
            me = await self.bot.get_me()
        except Exception as exc:  # noqa: BLE001
            log.warning("Bot getMe failed: %s", exc)
            return None
        if isinstance(me, dict) and me.get("id"):
            try:
                self._bot_id = int(me["id"])
            except (TypeError, ValueError):
                pass
        return self._bot_id


def backend_from_env():
    """Construct the in-process backend from the panel service's
    environment: BOT_TOKEN / OWNER_ID for the bot, MINIAPP_ORIGIN for
    the Mini App page's absolute URL (the web_app button needs one;
    "" keeps the relative "/miniapp"). WORKER_URL is ignored in
    step 2. The state file defaults to sessions/guardian_state.json
    (GUARDIAN_STATE_PATH overrides it, for tests)."""
    import os as _os
    state = gs.LocalState(_os.environ.get(
        "GUARDIAN_STATE_PATH", "sessions/guardian_state.json"))
    token = _os.environ.get("BOT_TOKEN", "")
    owner = _os.environ.get("OWNER_ID", "")
    bot = None
    if token:
        bot = Bot(token, state, BotApi(token), owner,
                  miniapp_origin=_os.environ.get("MINIAPP_ORIGIN", ""))
    return GuardianBackend(bot_token=token, owner_id=owner,
                           state=state, bot=bot)
