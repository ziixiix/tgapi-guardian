"""test_bot.py — 机器人前端测试

Tests for bot.py — the step-2 Telegram bot frontend.

FakeApi records Bot API calls and returns canned responses; FakeState
is an in-memory string-key store (the raw KV-layout surface bot.py
falls back to). A fake token only — never the real BOT_TOKEN, never
the network. Scenarios are ported from
tg-guardian-miniapp/tests/worker_harness.mjs (commands /
callbacks / Mini App sections) plus the step-2 polling/takeover/wake
contract.

Run: python3 -m unittest discover -s tests -p "test_bot.py" -v
"""

import asyncio
import hashlib
import hmac
import json
import math
import os
import re
import sys
import time
import unittest
from urllib.parse import urlencode

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

_REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

import bot as botmod
from bot import Bot, BotApi

OWNER_ID = 111222333
OTHER_ID = 999888777
TOKEN = "FAKE-TOKEN-FOR-TESTS-ONLY"
CHAT = OWNER_ID
A = "8613800138999"   # main account
B = "8613800138888"   # second account


class FakeState:
    """In-memory string-key store with the raw get/put/delete/cas surface."""

    def __init__(self):
        self.store = {}

    def get(self, key):
        return self.store.get(key)

    def put(self, key, value):
        self.store[key] = value
        return True

    def delete(self, key):
        self.store.pop(key, None)
        return True

    def cas(self, key, expected, nxt):
        if self.store.get(key) != expected:
            return False
        if nxt is None:
            self.store.pop(key, None)
        else:
            self.store[key] = nxt
        return True

    # convenience for seeding
    def set_json(self, key, value):
        self.store[key] = json.dumps(value, ensure_ascii=False)

    def get_json(self, key):
        raw = self.store.get(key)
        if not raw:
            return None
        try:
            return json.loads(raw)
        except Exception:
            return None


class FakeApi:
    """Records calls; canned getMe/getWebhookInfo/updates."""

    def __init__(self):
        self.calls = []
        self.updates_queue = []
        self.raise_on_get_updates = False

    async def call(self, method, params):
        self.calls.append((method, params))
        if method == "getUpdates":
            if self.raise_on_get_updates:
                raise ConnectionError("simulated poll failure")
            await asyncio.sleep(0.01)
            if self.updates_queue:
                return {"ok": True, "result": self.updates_queue.pop(0)}
            return {"ok": True, "result": []}
        if method == "getMe":
            return {"ok": True, "result": {"id": 123456, "username": "testbot", "is_bot": True}}
        if method == "getWebhookInfo":
            return {"ok": True, "result": {"url": "", "pending_update_count": 0}}
        if method == "sendMessage":
            return {"ok": True, "result": {"message_id": len(self.calls)}}
        return {"ok": True, "result": True}

    async def upload(self, method, fields, files):
        self.calls.append((method, fields, files))
        return {"ok": True, "result": {"message_id": 1}}

    def methods(self, name):
        return [p for m, p in self.calls if m == name]

    def sent_texts(self):
        return [p.get("text", "") for m, p in self.calls if m == "sendMessage"]

    def last_sent(self):
        for m, p in reversed(self.calls):
            if m == "sendMessage":
                return p
        return None


def make_bot(state=None, api=None, wake_log=None, owner_id=OWNER_ID, panel_admins_path=None):
    state = state if state is not None else FakeState()
    api = api if api is not None else FakeApi()
    wake_log = wake_log if wake_log is not None else []
    b = Bot(TOKEN, state, api, owner_id, wake=wake_log.append, miniapp_origin="https://panel.example", panel_admins_path=panel_admins_path)
    return b, state, api, wake_log


def seed_accounts(state, accounts):
    state.set_json("accounts", accounts)


def seed_pending(state, phone, items):
    state.set_json(f"acct:{phone}:pending_index", [i["hash"] for i in items])
    for i in items:
        state.set_json(f"acct:{phone}:pending:{i['hash']}", i)


def seed_codes(state, phone, items):
    state.set_json(f"acct:{phone}:code_index", [i["id"] for i in items])
    for i in items:
        state.set_json(f"acct:{phone}:code:{i['id']}", i)


def msg_update(text, from_id=OWNER_ID, update_id=1, chat_id=CHAT):
    return {"update_id": update_id,
            "message": {"message_id": update_id, "chat": {"id": chat_id},
                        "from": {"id": from_id}, "text": text}}


def cb_update(data, from_id=OWNER_ID, update_id=2, message_id=10):
    return {"update_id": update_id,
            "callback_query": {"id": f"cb{update_id}", "from": {"id": from_id},
                               "data": data,
                               "message": {"message_id": message_id, "chat": {"id": CHAT}}}}


def init_data_for(token, user_id, auth_date=None):
    """Build a valid Telegram WebApp initData string (HMAC like the Worker)."""
    auth_date = auth_date if auth_date is not None else int(time.time())
    user = json.dumps({"id": user_id, "first_name": "T"}, separators=(",", ":"))
    fields = {"auth_date": str(auth_date), "user": user}
    dcs = "\n".join(f"{k}={fields[k]}" for k in sorted(fields))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    digest = hmac.new(secret, dcs.encode(), hashlib.sha256).hexdigest()
    fields["hash"] = digest
    return urlencode(fields)


class BotTestCase(unittest.IsolatedAsyncioTestCase):
    # -- /start (v1.4.43 START STATUS) -------------------------------------
    async def test_start_no_accounts(self):
        b, state, api, wakes = make_bot()
        await b.handle_update(msg_update("/start"))
        await asyncio.sleep(0.05)
        text = api.last_sent()["text"]
        self.assertEqual(text, "✅ TG Guardian 已启动，监控正在运行。\n\n👥 还没有账号。点下面的「➕ 添加账号」按钮添加第一个账号。")
        self.assertNotIn("/accounts —", text)
        # /start must not call ensure_menu: the menu button and command
        # list are set in BotFather, so the bot makes no API calls here.
        self.assertEqual(len(api.methods("setMyCommands")), 0)
        self.assertEqual(len(api.methods("deleteMyCommands")), 0)
        self.assertEqual(len(api.methods("setChatMenuButton")), 0)

    async def test_start_help_do_not_call_ensure_menu(self):
        # The menu button and command list are set in BotFather, so the
        # bot must not call ensure_menu on /start or /help at all — its
        # 4 sequential Telegram API calls delayed the reply by seconds.
        import inspect as _inspect
        src = _inspect.getsource(Bot.run_command)
        self.assertNotIn("ensure_menu", src)

    async def test_ensure_menu_sets_webapp_panel_button(self):
        b, state, api, wakes = make_bot()
        await b.ensure_menu()
        calls = api.methods("setChatMenuButton")
        self.assertEqual(len(calls), 1)
        mb = calls[0]["menu_button"]
        self.assertEqual(mb["type"], "web_app")
        self.assertEqual(mb["text"], "打开面板")
        self.assertEqual(mb["web_app"]["url"], "https://panel.example/app")

    async def test_panel_admin_can_use_bot(self):
        import json as _json
        import os as _os
        import tempfile as _tf
        admin_id = 777001
        with _tf.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as fh:
            _json.dump([admin_id], fh)
            path = fh.name
        try:
            b, state, api, wakes = make_bot(panel_admins_path=path)
            await b.handle_update(msg_update("/start", from_id=admin_id))
            await asyncio.sleep(0.05)
            text = api.last_sent()["text"]
            self.assertNotIn("只接受管理员指令", text)
            self.assertIn("TG Guardian 已启动", text)
            # /start must not set the menu button: it is set in BotFather.
            self.assertEqual(len(api.methods("setChatMenuButton")), 0)
        finally:
            _os.unlink(path)

    async def test_non_admin_non_owner_still_rejected(self):
        b, state, api, wakes = make_bot()
        await b.handle_update(msg_update("/start", from_id=999999))
        self.assertIn("只接受管理员指令", api.last_sent()["text"])

    async def test_start_with_accounts_summary(self):
        b, state, api, wakes = make_bot()
        seed_accounts(state, [{"phone": A, "name": "主号"}, {"phone": B, "name": "小号"}])
        state.set_json(f"acct:{A}:settings", {"auto_code_after": 300, "auto_revoke_after": 600,
                                               "alerts_enabled": True, "pause_until": -1})
        seed_pending(state, A, [{"hash": "h1", "device": "iPhone", "platform": "iOS", "app": "Telegram iOS",
                                 "ip": "1.2.3.4", "country": "SG", "region": "", "created": "2026-12-07T10:00:00Z",
                                 "detected_at": "2026-12-07T10:00:00Z", "status": "pending"}])
        seed_codes(state, B, [{"id": "e1", "detected_at": "2026-12-07T10:00:00Z", "status": "pending"}])
        await b.handle_update(msg_update("/start"))
        text = api.last_sent()["text"]
        self.assertIn("🛡️ 受保护账号：2 个（1 个已暂停）", text)
        self.assertIn("🚨 待处理：新设备 1 · 验证码 1", text)
        self.assertIn("发 /help 看全部指令。", text)
        self.assertNotIn("/accounts —", text)

    async def test_start_with_accounts_none_pending(self):
        b, state, api, wakes = make_bot()
        seed_accounts(state, [{"phone": A, "name": "主号"}])
        await b.handle_update(msg_update("/start"))
        text = api.last_sent()["text"]
        self.assertIn("🛡️ 受保护账号：1 个", text)
        self.assertNotIn("已暂停", text)
        self.assertIn("🚨 待处理：无", text)

    # -- help / ping / unknown / owner gating -------------------------------
    async def test_help_is_full_text(self):
        b, state, api, wakes = make_bot()
        await b.handle_update(msg_update("/help"))
        self.assertEqual(api.last_sent()["text"], botmod.HELP_TEXT)
        self.assertIn("/set_guard <秒> [账号]", api.last_sent()["text"])
        # simplified help: no parameter syntax, no em-dash separators,
        # no tips; the "other" section ends with /usage
        text = api.last_sent()["text"]
        self.assertNotIn("—", text)
        self.assertNotIn("💡", text)
        self.assertNotIn("多账号时需指定账号", text)
        self.assertNotIn("暂停保护（不填", text)
        self.assertTrue(text.endswith("/usage - 指令用法"))
        self.assertIn("/start - 启动机器人\n/help - 显示本帮助\n/usage - 指令用法", text)

    async def test_bot_commands_order(self):
        names = [c["command"] for c in botmod.BOT_COMMANDS]
        self.assertEqual(names[:3], ["start", "help", "usage"])
        self.assertIn("change_phone", names)
        self.assertEqual(len(names), len(set(names)))  # no duplicates
        self.assertEqual(len(names), 25)
        self.assertNotIn("security", names)
        descs = {c["command"]: c["description"] for c in botmod.BOT_COMMANDS}
        self.assertEqual(descs["usage"], "指令用法")
        self.assertEqual(descs["help"], "显示本帮助")
        self.assertEqual(descs["set_guard"], "设置自动冻结时间（秒）")

    async def test_usage_command(self):
        b, state, api, wakes = make_bot()
        await b.handle_update(msg_update("/usage"))
        text = api.last_sent()["text"]
        self.assertEqual(text, botmod.USAGE_TEXT)
        self.assertIn("📖 指令用法", text)
        self.assertIn("用法：/rename_account [手机号或名字] <新名字>", text)
        self.assertIn("支持 300、5m、1h 这样的写法", text)
        self.assertIn("暂停保护（不填=所有账号一直暂停；填分钟=到点自动恢复）", text)
        self.assertIn("不填账号默认改全部账号", text)

    async def test_parse_duration(self):
        secs = botmod.parse_duration_to_seconds
        self.assertEqual(secs("300"), 300)
        self.assertEqual(secs("300s"), 300)
        self.assertEqual(secs("5m"), 300)
        self.assertEqual(secs("1h"), 3600)
        self.assertEqual(secs("1d"), 86400)
        self.assertEqual(secs("1H"), 3600)
        self.assertEqual(secs(" 5m "), 300)
        self.assertEqual(secs("1.5m"), 90)
        self.assertIsNone(secs("0.5s"))
        self.assertIsNone(secs("abc"))
        self.assertIsNone(secs("5x"))
        self.assertIsNone(secs(""))
        self.assertIsNone(secs(None))
        self.assertIsNone(secs("-5m"))
        mins = botmod.parse_duration_to_minutes
        self.assertEqual(mins("60"), 60)
        self.assertEqual(mins("60m"), 60)
        self.assertEqual(mins("1h"), 60)
        self.assertEqual(mins("90s"), 2)   # rounded up, never shorter than asked
        self.assertEqual(mins("30s"), 1)   # rounded up
        self.assertEqual(mins("60s"), 1)
        self.assertEqual(mins("1.5h"), 90)
        self.assertEqual(mins("1d"), 1440)
        self.assertEqual(mins("0"), 0)
        self.assertIsNone(mins("5x"))
        self.assertIsNone(mins("abc"))

    async def test_ping_verbatim(self):
        b, state, api, wakes = make_bot()
        await b.handle_update(msg_update("/ping"))
        self.assertEqual(api.last_sent()["text"], "🏓 在线。面板、长轮询、本地存储都正常。")

    async def test_unknown_command_hint(self):
        b, state, api, wakes = make_bot()
        seed_accounts(state, [{"phone": A, "name": "主号"}])
        await b.handle_update(msg_update("/frobnicate"))
        self.assertEqual(api.last_sent()["text"], "没这个指令，点左下角菜单或发 /help 查看全部指令。")

    async def test_retired_commands_fall_through_to_hint(self):
        b, state, api, wakes = make_bot()
        seed_accounts(state, [{"phone": A, "name": "主号"}])
        for cmd in ("/code 123456", "/2fa secret", "/add_account 8613800138000",
                    "/cancel_add 8613800138000", "/stop_qr"):
            await b.handle_update(msg_update(cmd))
            self.assertEqual(api.last_sent()["text"], "没这个指令，点左下角菜单或发 /help 查看全部指令。", cmd)

    async def test_non_owner_rejected(self):
        b, state, api, wakes = make_bot()
        seed_accounts(state, [{"phone": A, "name": "主号"}])
        await b.handle_update(msg_update("/status", from_id=OTHER_ID))
        self.assertEqual(api.last_sent()["text"], "⛔ 这个机器人只接受管理员指令。")
        self.assertEqual(wakes, [])

    async def test_non_owner_callback_rejected(self):
        b, state, api, wakes = make_bot()
        await b.handle_update(cb_update("cmd:/status", from_id=OTHER_ID))
        answered = api.methods("answerCallbackQuery")
        self.assertEqual(len(answered), 1)
        self.assertEqual(answered[0]["text"], "只有管理员才可以操作")
        self.assertEqual(api.sent_texts(), [])

    async def test_edited_message_runs_command(self):
        b, state, api, wakes = make_bot()
        upd = msg_update("/ping")
        upd["edited_message"] = upd.pop("message")
        await b.handle_update(upd)
        self.assertEqual(api.last_sent()["text"], "🏓 在线。面板、长轮询、本地存储都正常。")

    async def test_command_with_botname_suffix(self):
        b, state, api, wakes = make_bot()
        await b.handle_update(msg_update("/ping@testbot"))
        self.assertEqual(api.last_sent()["text"], "🏓 在线。面板、长轮询、本地存储都正常。")

    # -- /status / /set_guard / bounds --------------------------------------
    async def test_status_single_account(self):
        b, state, api, wakes = make_bot()
        seed_accounts(state, [{"phone": A, "name": "主号"}])
        await b.handle_update(msg_update("/status"))
        text = api.last_sent()["text"]
        self.assertIn("🛡️ TG Guardian 整体状态", text)
        self.assertIn("【主号（尾号 8999）】", text)
        self.assertIn("待确认的新设备：无", text)
        self.assertIn("异常告警：开 ✅", text)

    async def test_status_no_accounts(self):
        b, state, api, wakes = make_bot()
        await b.handle_update(msg_update("/status"))
        self.assertIn("还没有账号", api.last_sent()["text"])

    async def test_set_guard_bounds(self):
        b, state, api, wakes = make_bot()
        seed_accounts(state, [{"phone": A, "name": "主号"}])
        for bad in ("/set_guard 59", "/set_guard 3601", "/set_guard abc", "/set_guard"):
            await b.handle_update(msg_update(bad))
            self.assertIn("用法：/set_guard <秒> [账号]", api.last_sent()["text"], bad)
        await b.handle_update(msg_update("/set_guard 60"))
        self.assertIn("改成 60 秒", api.last_sent()["text"])
        self.assertEqual(state.get_json(f"acct:{A}:settings")["auto_code_after"], 60)
        await b.handle_update(msg_update("/set_guard 3600"))
        self.assertEqual(state.get_json(f"acct:{A}:settings")["auto_code_after"], 3600)
        await b.handle_update(msg_update("/set_revoke 300"))
        self.assertEqual(state.get_json(f"acct:{A}:settings")["auto_revoke_after"], 300)
        self.assertEqual(wakes, ["", "", ""])  # one bare wake per successful set

    async def test_set_guard_account_first_order(self):
        b, state, api, wakes = make_bot()
        seed_accounts(state, [{"phone": A, "name": "主号"}, {"phone": B, "name": "小号"}])
        # account by name first, seconds second — the Worker's documented either-order form
        await b.handle_update(msg_update("/set_guard 小号 120"))
        self.assertEqual(state.get_json(f"acct:{B}:settings")["auto_code_after"], 120)
        self.assertIsNone(state.get_json(f"acct:{A}:settings"))
        # a bare-digit phone as FIRST arg is swallowed as "seconds" by the Worker too
        # (Number("8613800138888") is an integer) and fails the 60-3600 bound check
        await b.handle_update(msg_update(f"/set_guard {B} 120"))
        self.assertIn("用法：/set_guard <秒> [账号]", api.last_sent()["text"])

    async def test_set_guard_no_account_sets_all(self):
        # /set_guard / /set_revoke with no account: applies to ALL accounts,
        # no choice prompt (changed 2026-12-12; other commands still prompt).
        b, state, api, wakes = make_bot()
        seed_accounts(state, [{"phone": A, "name": "主号"}, {"phone": B, "name": "小号"}])
        await b.handle_update(msg_update("/set_guard 300"))
        text = api.last_sent()["text"]
        self.assertIn("全部 2 个账号", text)
        self.assertIn("改成 300 秒", text)
        self.assertNotIn("请指定一个", text)
        self.assertIn("【主号（尾号 8999）】冻结 300 秒", text)
        self.assertIn("【小号（尾号 8888）】冻结 300 秒", text)
        self.assertEqual(state.get_json(f"acct:{A}:settings")["auto_code_after"], 300)
        self.assertEqual(state.get_json(f"acct:{B}:settings")["auto_code_after"], 300)
        self.assertEqual(wakes, [""])
        # with an account given: only that one changes
        await b.handle_update(msg_update("/set_guard 小号 120"))
        self.assertEqual(state.get_json(f"acct:{B}:settings")["auto_code_after"], 120)
        self.assertEqual(state.get_json(f"acct:{A}:settings")["auto_code_after"], 300)
        self.assertIn("账号【小号", api.last_sent()["text"])
        # no accounts at all: still the "no accounts" hint
        b2, _s2, api2, _w2 = make_bot()
        await b2.handle_update(msg_update("/set_guard 300"))
        self.assertIn("还没有账号", api2.last_sent()["text"])

    async def test_set_guard_units(self):
        b, state, api, wakes = make_bot()
        seed_accounts(state, [{"phone": A, "name": "主号"}])
        await b.handle_update(msg_update("/set_guard 5m"))
        self.assertEqual(state.get_json(f"acct:{A}:settings")["auto_code_after"], 300)
        await b.handle_update(msg_update("/set_guard 1h"))
        self.assertEqual(state.get_json(f"acct:{A}:settings")["auto_code_after"], 3600)
        await b.handle_update(msg_update("/set_guard 61s"))
        self.assertEqual(state.get_json(f"acct:{A}:settings")["auto_code_after"], 61)
        await b.handle_update(msg_update("/set_revoke 10m"))
        self.assertEqual(state.get_json(f"acct:{A}:settings")["auto_revoke_after"], 600)
        for bad in ("/set_guard 5x", "/set_guard 1d", "/set_guard 59s", "/set_guard 1h30m"):
            await b.handle_update(msg_update(bad))
            self.assertIn("用法：/set_guard <秒> [账号]", api.last_sent()["text"], bad)
            self.assertIn("支持 300、5m、1h", api.last_sent()["text"], bad)
            self.assertIn("不填账号默认改全部账号", api.last_sent()["text"], bad)

    async def test_choice_button_64_byte_cap(self):
        # the cap applies to callback_data ("cmd:" + command); a long display
        # name alone never overflows it, so exercise the builder directly
        accounts = [{"phone": A, "name": "主号"}, {"phone": B, "name": "小号"}]
        kb = botmod.account_choice_keyboard(
            accounts, lambda a: "/set_guard 300 " + a["phone"] + " " + "x" * 60)
        self.assertIsNone(kb)  # both buttons overflow -> plain-text prompt
        kb = botmod.account_choice_keyboard(
            accounts, lambda a: "/set_guard 300 " + a["phone"] if a["phone"] == A
            else "/set_guard 300 " + a["phone"] + " " + "y" * 60)
        self.assertEqual(len(kb["inline_keyboard"]), 1)
        self.assertIn(A, kb["inline_keyboard"][0][0]["callback_data"])
        # and the real prompt keeps both buttons (callback_data is phone-only)
        b, state, api, wakes = make_bot()
        seed_accounts(state, accounts)
        await b.handle_update(msg_update("/clear_alerts"))
        prompt = api.last_sent()
        self.assertEqual(len(prompt["reply_markup"]["inline_keyboard"]), 2)

    # -- pause / resume -------------------------------------------------------
    async def test_pause_resume(self):
        b, state, api, wakes = make_bot()
        seed_accounts(state, [{"phone": A, "name": "主号"}, {"phone": B, "name": "小号"}])
        await b.handle_update(msg_update("/pause_guard"))
        self.assertEqual(state.get_json(f"acct:{A}:settings")["pause_until"], -1)
        self.assertEqual(state.get_json(f"acct:{B}:settings")["pause_until"], -1)
        self.assertIn("已暂停所有账号的保护：手动恢复前不自动处理", api.last_sent()["text"])
        await b.handle_update(msg_update(f"/pause_guard {A} 60"))
        self.assertGreater(state.get_json(f"acct:{A}:settings")["pause_until"], 0)
        self.assertEqual(state.get_json(f"acct:{B}:settings")["pause_until"], -1)
        self.assertIn("60 分钟", api.last_sent()["text"])
        await b.handle_update(msg_update("/resume_guard"))
        self.assertEqual(state.get_json(f"acct:{A}:settings")["pause_until"], 0)
        self.assertEqual(state.get_json(f"acct:{B}:settings")["pause_until"], 0)
        self.assertIn("已恢复所有账号的保护", api.last_sent()["text"])
        self.assertEqual(len(wakes), 3)
        self.assertEqual(wakes, ["", "", ""])

    async def test_pause_bounds_and_usage(self):
        b, state, api, wakes = make_bot()
        seed_accounts(state, [{"phone": A, "name": "主号"}])
        await b.handle_update(msg_update("/pause_guard 0"))
        self.assertIn("分钟数要在 1–10080 之间", api.last_sent()["text"])
        await b.handle_update(msg_update("/pause_guard 10081"))
        self.assertIn("分钟数要在 1–10080 之间", api.last_sent()["text"])
        await b.handle_update(msg_update("/pause_guard 不存在"))
        self.assertIn("没找到账号", api.last_sent()["text"])
        await b.handle_update(msg_update(f"/pause_guard {A} 30 extra"))
        self.assertIn("用法：/pause_guard", api.last_sent()["text"])

    async def test_pause_guard_units(self):
        b, state, api, wakes = make_bot()
        seed_accounts(state, [{"phone": A, "name": "主号"}])
        now = int(time.time() * 1000)
        await b.handle_update(msg_update("/pause_guard 1h"))
        pu = state.get_json(f"acct:{A}:settings")["pause_until"]
        self.assertAlmostEqual(pu, now + 60 * 60000, delta=5000)
        await b.handle_update(msg_update(f"/pause_guard {A} 90s"))
        pu = state.get_json(f"acct:{A}:settings")["pause_until"]
        self.assertAlmostEqual(pu, now + 2 * 60000, delta=5000)  # 90s rounds up to 2 min
        await b.handle_update(msg_update("/pause_guard 30s"))
        pu = state.get_json(f"acct:{A}:settings")["pause_until"]
        self.assertAlmostEqual(pu, now + 1 * 60000, delta=5000)  # 30s rounds up to 1 min
        await b.handle_update(msg_update("/pause_guard 5x"))
        self.assertIn("用法：/pause_guard", api.last_sent()["text"])
        self.assertIn("支持 60、60m、1h", api.last_sent()["text"])

    # -- sustain ---------------------------------------------------------------
    async def test_sustain_on_off_and_pickers(self):
        b, state, api, wakes = make_bot()
        seed_accounts(state, [{"phone": A, "name": "主号"}])
        await b.handle_update(msg_update("/sustain_flood_on"))
        prompt = api.last_sent()
        self.assertIn("持续Flood保护：已关闭", prompt["text"])
        dur_btns = prompt["reply_markup"]["inline_keyboard"][0]
        self.assertEqual([d["callback_data"] for d in dur_btns],
                         [f"sustain_flood_on:{m}:{A}" for m in (30, 60, 360, 720)])
        # picker: 30 min
        await b.handle_update(cb_update(f"sustain_flood_on:30:{A}", update_id=3))
        answered = api.methods("answerCallbackQuery")
        self.assertEqual(answered[-1]["text"], "已开启，30 分钟后触发")
        self.assertIn(f"持续Flood保护已开启【+{A}】", api.last_sent()["text"])
        s = state.get_json(f"acct:{A}:sustain")
        self.assertEqual(s["minutes"], 30)
        self.assertEqual(s["mode"], "once")
        self.assertEqual(wakes[-1], "")
        # mode -> loop
        await b.handle_update(cb_update(f"sustain_mode:loop:{A}", update_id=4))
        self.assertEqual(api.methods("answerCallbackQuery")[-1]["text"], "已改成循环")
        self.assertIn("已改成循环", api.last_sent()["text"])
        self.assertEqual(state.get_json(f"acct:{A}:sustain")["mode"], "loop")
        # mode -> count picker, then count 3
        await b.handle_update(cb_update(f"sustain_mode:count:{A}", update_id=5))
        self.assertEqual(api.methods("answerCallbackQuery")[-1]["text"], "选次数")
        count_kb = api.last_sent()["reply_markup"]["inline_keyboard"][0]
        self.assertEqual([d["callback_data"] for d in count_kb],
                         [f"sustain_count:{n}:{A}" for n in (1, 3, 5, 10)])
        await b.handle_update(cb_update(f"sustain_count:3:{A}", update_id=6))
        self.assertEqual(api.methods("answerCallbackQuery")[-1]["text"], "共 3 次")
        self.assertIn("共 3 次", api.last_sent()["text"])
        self.assertEqual(state.get_json(f"acct:{A}:sustain")["mode"], "count")
        self.assertEqual(state.get_json(f"acct:{A}:sustain")["remaining"], 3)
        # off via callback, then on via command with minutes
        await b.handle_update(cb_update(f"sustain_flood_off:{A}", update_id=7))
        self.assertEqual(api.methods("answerCallbackQuery")[-1]["text"], "已关闭")
        self.assertIsNone(state.get_json(f"acct:{A}:sustain"))
        await b.handle_update(msg_update("/sustain_flood_on 60"))
        self.assertEqual(state.get_json(f"acct:{A}:sustain")["minutes"], 60)
        await b.handle_update(msg_update("/sustain_flood_off"))
        self.assertIn("持续Flood保护已关闭", api.last_sent()["text"])
        self.assertIsNone(state.get_json(f"acct:{A}:sustain"))

    async def test_sustain_invalid_callbacks(self):
        b, state, api, wakes = make_bot()
        seed_accounts(state, [{"phone": A, "name": "主号"}])
        await b.handle_update(cb_update(f"sustain_flood_on:0:{A}"))
        self.assertEqual(api.methods("answerCallbackQuery")[-1]["text"], "时间无效")
        await b.handle_update(cb_update(f"sustain_mode:loop:{A}"))
        self.assertEqual(api.methods("answerCallbackQuery")[-1]["text"], "先设置一个时间")
        await b.handle_update(cb_update(f"sustain_count:3:{A}"))
        self.assertEqual(api.methods("answerCallbackQuery")[-1]["text"], "次数无效")

    async def test_sustain_flood_on_units(self):
        b, state, api, wakes = make_bot()
        seed_accounts(state, [{"phone": A, "name": "主号"}])
        await b.handle_update(msg_update("/sustain_flood_on 1h"))
        self.assertEqual(state.get_json(f"acct:{A}:sustain")["minutes"], 60)
        await b.handle_update(msg_update("/sustain_flood_on 90s"))
        self.assertEqual(state.get_json(f"acct:{A}:sustain")["minutes"], 2)  # rounded up
        await b.handle_update(msg_update("/sustain_flood_on 2000"))
        self.assertIn("用法：/sustain_flood_on", api.last_sent()["text"])
        await b.handle_update(msg_update("/sustain_flood_on 5x"))
        self.assertIn("用法：/sustain_flood_on", api.last_sent()["text"])

    # -- decision callbacks -----------------------------------------------------
    async def test_device_decisions(self):
        b, state, api, wakes = make_bot()
        seed_accounts(state, [{"phone": A, "name": "主号"}])
        seed_pending(state, A, [
            {"hash": "h1", "device": "iPhone", "platform": "iOS", "app": "Telegram iOS",
             "ip": "1.2.3.4", "country": "SG", "region": "", "created": "2026-12-07T10:00:00Z",
             "detected_at": "2026-12-07T10:00:00Z", "status": "pending"},
            {"hash": "h2", "device": "PC", "platform": "Windows", "app": "Telegram Desktop",
             "ip": "5.6.7.8", "country": "US", "region": "", "created": "2026-12-07T10:00:00Z",
             "detected_at": "2026-12-07T10:00:00Z", "status": "pending"}])
        await b.handle_update(cb_update(f"allow:{A}:h1", update_id=3))
        self.assertEqual(api.methods("answerCallbackQuery")[-1]["text"], "已放行该设备")
        edits = api.methods("editMessageText")
        self.assertIn("✅ 已放行", edits[-1]["text"])
        recs = state.get_json(f"acct:{A}:pending_index")
        self.assertEqual(state.get_json(f"acct:{A}:pending:h1")["status"], "allow")
        self.assertTrue(wakes[-1].startswith(f"allow:{A}:h1:"))
        # repeat tap: already decided
        await b.handle_update(cb_update(f"allow:{A}:h1", update_id=4))
        self.assertIn("已经是「已放行」状态", api.last_sent()["text"])
        # revoke
        await b.handle_update(cb_update(f"revoke:{A}:h2", update_id=5))
        self.assertIn("⛔ 已注销", api.methods("editMessageText")[-1]["text"])
        self.assertIn("正在注销该设备", api.last_sent()["text"])
        self.assertEqual(state.get_json(f"acct:{A}:pending:h2")["status"], "revoke")
        self.assertTrue(wakes[-1].startswith(f"revoke:{A}:h2:"))
        # missing record
        await b.handle_update(cb_update(f"allow:{A}:nope", update_id=6))
        self.assertIn("没找到这条待确认记录", api.last_sent()["text"])

    async def test_code_decisions(self):
        b, state, api, wakes = make_bot()
        seed_accounts(state, [{"phone": A, "name": "主号"}])
        seed_codes(state, A, [
            {"id": "e1", "detected_at": "2026-12-07T10:00:00Z", "status": "pending"},
            {"id": "e2", "detected_at": "2026-12-07T10:00:00Z", "status": "pending"},
            {"id": "e3", "detected_at": "2026-12-07T10:00:00Z", "status": "pending"},
            {"id": "e4", "detected_at": "2026-12-07T10:00:00Z", "status": "pending"}])
        await b.handle_update(cb_update(f"code_allow:{A}:e1", update_id=3))
        self.assertEqual(api.methods("answerCallbackQuery")[-1]["text"], "已同意这次登录")
        self.assertIn("✅ 已同意这次登录请求", api.methods("editMessageText")[-1]["text"])
        self.assertEqual(state.get_json(f"acct:{A}:code:e1")["status"], "allow")
        self.assertTrue(wakes[-1].startswith(f"code_allow:{A}:e1:"))
        # Removed button (old alerts only): a stale deny_code tap runs
        # the 2FA protection instead.
        await b.handle_update(cb_update(f"code_deny_code:{A}:e2", update_id=4))
        self.assertEqual(state.get_json(f"acct:{A}:code:e2")["status"], "deny_2fa")
        self.assertIn("正在冻结二级密码", api.last_sent()["text"])
        self.assertTrue(wakes[-1].startswith(f"code_deny_2fa:{A}:e2:"))
        await b.handle_update(cb_update(f"code_deny_2fa:{A}:e3", update_id=5))
        self.assertEqual(state.get_json(f"acct:{A}:code:e3")["status"], "deny_2fa")
        self.assertIn("正在冻结二级密码", api.last_sent()["text"])
        await b.handle_update(cb_update(f"code_deny:{A}:e4", update_id=6))
        # legacy deny: stored status stays literally "deny"
        self.assertEqual(state.get_json(f"acct:{A}:code:e4")["status"], "deny")
        self.assertIn("正在冻结二级密码", api.last_sent()["text"])
        # repeat tap on a decided record
        await b.handle_update(cb_update(f"code_allow:{A}:e1", update_id=7))
        self.assertIn("已经是「已同意」状态", api.last_sent()["text"])
        # missing record
        await b.handle_update(cb_update(f"code_allow:{A}:gone", update_id=8))
        self.assertIn("没找到这条验证码记录", api.last_sent()["text"])

    # -- account management -----------------------------------------------------
    async def test_remove_account_two_step(self):
        b, state, api, wakes = make_bot()
        seed_accounts(state, [{"phone": A, "name": "主号"}, {"phone": B, "name": "小号"}])
        state.set_json(f"acct:{A}:settings", {"auto_code_after": 300, "auto_revoke_after": 600,
                                               "alerts_enabled": True, "pause_until": 0})
        await b.handle_update(msg_update(f"/remove_account {A}"))
        self.assertIn("确定要删除账号", api.last_sent()["text"])
        self.assertIn("确认删除请再发一次", api.last_sent()["text"])
        self.assertEqual(len(state.get_json("accounts")), 2)
        await b.handle_update(msg_update(f"/remove_account {A} 确认"))
        self.assertIn("已删除账号", api.last_sent()["text"])
        self.assertEqual(state.get_json("accounts"), [{"phone": B, "name": "小号"}])
        self.assertIsNone(state.get_json(f"acct:{A}:settings"))
        removed = state.get_json("removed_accounts")
        self.assertEqual([r["phone"] for r in removed], [A])
        self.assertEqual(wakes, [""])

    async def test_remove_account_confirm_expired(self):
        b, state, api, wakes = make_bot()
        seed_accounts(state, [{"phone": A, "name": "主号"}])
        state.set_json("pending_removal", {"phone": A, "at": int(time.time() * 1000) - 6 * 60 * 1000})
        await b.handle_update(msg_update(f"/remove_account {A} 确认"))
        self.assertIn("确认已过期", api.last_sent()["text"])
        self.assertEqual(len(state.get_json("accounts")), 1)

    async def test_rename_account(self):
        b, state, api, wakes = make_bot()
        seed_accounts(state, [{"phone": A, "name": "主号"}, {"phone": B, "name": "小号"}])
        await b.handle_update(msg_update(f"/rename_account {A} 大号"))
        self.assertIn("已改名", api.last_sent()["text"])
        self.assertEqual(state.get_json("accounts")[0]["name"], "大号")
        self.assertEqual(wakes, [""])
        await b.handle_update(msg_update("/rename_account 大号 小号"))
        self.assertIn("已经被", api.last_sent()["text"])
        await b.handle_update(msg_update("/rename_account 12345"))
        self.assertIn("不能是纯数字", api.last_sent()["text"])
        await b.handle_update(msg_update("/rename_account"))
        self.assertIn("用法：/rename_account", api.last_sent()["text"])

    async def test_change_phone(self):
        b, state, api, wakes = make_bot()
        seed_accounts(state, [{"phone": A, "name": "主号"}])
        state.set_json(f"acct:{A}:settings", {"auto_code_after": 123, "auto_revoke_after": 600,
                                               "alerts_enabled": True, "pause_until": 0})
        seed_pending(state, A, [{"hash": "h1", "device": "iPhone", "platform": "iOS", "app": "TG",
                                 "ip": "?", "country": "?", "region": "", "created": "?",
                                 "detected_at": "2026-12-07T10:00:00Z", "status": "pending"}])
        new = "447700900123"
        await b.handle_update(msg_update(f"/change_phone {A} {new}"))
        self.assertIn("已把账号", api.last_sent()["text"])
        self.assertEqual(state.get_json("accounts"), [{"phone": new, "name": "主号"}])
        self.assertEqual(state.get_json(f"acct:{new}:settings")["auto_code_after"], 123)
        self.assertIsNone(state.get_json(f"acct:{A}:settings"))
        self.assertEqual(state.get_json(f"acct:{new}:pending:h1")["hash"], "h1")
        self.assertEqual(wakes, [""])

    async def test_alert_on_off(self):
        b, state, api, wakes = make_bot()
        seed_accounts(state, [{"phone": A, "name": "主号"}])
        await b.handle_update(msg_update("/alert_off"))
        self.assertIn("告警已关闭", api.last_sent()["text"])
        self.assertFalse(state.get_json(f"acct:{A}:settings")["alerts_enabled"])
        self.assertEqual(wakes, [])  # alert_on/off never wakes
        await b.handle_update(msg_update("/alert_on"))
        self.assertTrue(state.get_json(f"acct:{A}:settings")["alerts_enabled"])

    async def test_clear_alerts_flood_and_check(self):
        b, state, api, wakes = make_bot()
        seed_accounts(state, [{"phone": A, "name": "主号"}])
        state.put(f"acct:{A}:alerts", "[2026-12-07T10:00:00Z] 验证码请求待确认\n[2026-12-07T10:01:00Z] 新设备待确认：iPhone")
        state.set_json(f"acct:{A}:code_frozen", {"event_id": "e1", "frozen_at": "2026-12-07T09:00:00Z",
                                                 "expected_recovery_at": "2026-12-07T10:00:00Z",
                                                 "mode": "2fa", "attempts": 0, "outcome": "",
                                                 "twofa_attempts": 1, "twofa_outcome": "已触发",
                                                 "triggered": True, "twofa_triggered": True})
        await b.handle_update(msg_update("/clear_flood"))
        self.assertIn("已手动清除", api.last_sent()["text"])
        self.assertIsNone(state.get_json(f"acct:{A}:code_frozen"))
        self.assertEqual(wakes, [""])
        await b.handle_update(msg_update("/clear_flood"))
        self.assertIn("没有已记录的 Flood", api.last_sent()["text"])
        await b.handle_update(msg_update("/check_flood"))
        self.assertIn("已安排检查", api.last_sent()["text"])
        self.assertIn("可能会收到一次验证码，忽略即可", api.last_sent()["text"])
        self.assertIsNotNone(state.get_json(f"acct:{A}:flood_probe"))
        await b.handle_update(msg_update("/check_flood"))
        self.assertIn("已经在检查了", api.last_sent()["text"])
        await b.handle_update(msg_update("/clear_alerts"))
        self.assertIn("共清掉 3 条", api.last_sent()["text"])
        await b.handle_update(msg_update("/clear_alerts"))
        self.assertIn("最近没有告警记录", api.last_sent()["text"])

    async def test_invalid_account_usage_reminder(self):
        b, state, api, wakes = make_bot()
        seed_accounts(state, [{"phone": A, "name": "主号"}])
        await b.handle_update(msg_update("/status 不存在"))
        self.assertIn("没找到账号", api.last_sent()["text"])
        self.assertIn("用法：/status [账号]", api.last_sent()["text"])
        await b.handle_update(msg_update("/resume_guard 不存在"))
        self.assertIn("没找到账号", api.last_sent()["text"])
        self.assertIn("用法：/resume_guard [账号]", api.last_sent()["text"])
        await b.handle_update(msg_update("/clear_alerts 不存在"))
        self.assertIn("用法：/clear_alerts [账号]", api.last_sent()["text"])
        await b.handle_update(msg_update("/alert_on 不存在"))
        self.assertIn("用法：/alert_on [账号]", api.last_sent()["text"])

    async def test_login_guard_and_flood_status(self):
        b, state, api, wakes = make_bot()
        seed_accounts(state, [{"phone": A, "name": "主号"}])
        state.set_json(f"acct:{A}:code_frozen", {"event_id": "e1", "frozen_at": "2026-12-07T09:00:00Z",
                                                 "expected_recovery_at": "2099-12-07T10:00:00Z",
                                                 "mode": "2fa", "attempts": 2, "outcome": "",
                                                 "twofa_attempts": 1, "twofa_outcome": "已触发",
                                                 "triggered": True, "twofa_triggered": True,
                                                 "flood_count": 1})
        await b.handle_update(msg_update("/login_guard"))
        text = api.last_sent()["text"]
        self.assertIn("验证码自动保护：300 秒无回复", text)
        self.assertIn("Flood 状态：Flood保护已触发", text)
        await b.handle_update(msg_update("/flood_status"))
        text = api.last_sent()["text"]
        self.assertIn("最近一次保护：Flood保护", text)
        self.assertIn("触发次数（24 小时内）：第 1 次", text)
        self.assertIn("验证码输错：2 次", text)

    async def test_devices_and_logs(self):
        b, state, api, wakes = make_bot()
        seed_accounts(state, [{"phone": A, "name": "主号"}])
        state.set_json(f"acct:{A}:sessions", [{"device": "iPhone 15", "platform": "iOS", "app": "Telegram iOS",
                                               "country": "SG", "region": "", "created": "2026-12-01T10:00:00Z",
                                               "active": "2026-12-07T10:00:00Z", "current": True}])
        state.put(f"acct:{A}:alerts", "[2026-12-07T10:00:00Z] 验证码请求待确认")
        await b.handle_update(msg_update("/devices"))
        self.assertIn("iPhone 15", api.last_sent()["text"])
        self.assertIn("（监控本身）", api.last_sent()["text"])
        await b.handle_update(msg_update("/logs"))
        self.assertIn("验证码请求待确认", api.last_sent()["text"])
        await b.handle_update(msg_update("/security_check"))
        text = api.last_sent()["text"]
        self.assertIn("防护系统检查", text)
        self.assertIn("轮询模式 ✅（本机直连）", text)  # polling mode: no webhook is the healthy state

    async def test_accounts_shows_onboard_progress(self):
        b, state, api, wakes = make_bot()
        seed_accounts(state, [{"phone": A, "name": "主号"}])
        state.set_json("onboard", [{"phone": "447700900999", "name": "", "state": "code_sent",
                                    "mode": "code", "created_at": "2026-12-07T10:00:00Z", "via": "miniapp"}])
        await b.handle_update(msg_update("/accounts"))
        text = api.last_sent()["text"]
        self.assertIn("正在添加：", text)
        self.assertIn("验证码已发出，等你在添加页面填写", text)


class MiniAppTestCase(unittest.IsolatedAsyncioTestCase):
    def make(self):
        return make_bot()

    async def _auth_session(self, b, user_id=OWNER_ID):
        status, body = await b.handle_miniapp_api("/api/auth", {"init_data": init_data_for(TOKEN, user_id)}, {})
        self.assertEqual(status, 200, body)
        self.assertTrue(body["ok"])
        return body["session"]

    async def test_page_verbatim_markers(self):
        html = botmod.miniapp_page("https://panel.example")
        self.assertIn("添加 Telegram 账号", html)
        self.assertIn("telegram.org/js/telegram-web-app.js", html)
        self.assertIn("可带 + 和空格", html)
        self.assertIn('id="code"', html)
        self.assertIn('id="password"', html)
        self.assertIn("二级密码（没有可不填）", html)
        self.assertIn("提交登录", html)
        self.assertIn("}, 1000);", html)
        self.assertNotIn('id="platform"', html)
        self.assertNotIn('id="device"', html)
        self.assertNotIn(".disabled", html)
        self.assertNotIn("codeSubmitted", html)

    async def test_main_keyboard_panel_button(self):
        b, _state, _api, _wakes = self.make()
        self.assertEqual(b.miniapp_panel_url(), "https://panel.example/app")
        kb = b.main_keyboard()["inline_keyboard"]
        flat = [btn for row in kb for btn in row]
        panel = [btn for btn in flat if btn.get("text") == "\u6253\u5f00\u9762\u677f" or btn.get("text") == "\U0001f4f1 \u6253\u5f00\u9762\u677f"]
        self.assertEqual(len(panel), 1)
        self.assertEqual(panel[0].get("web_app", {}).get("url"), "https://panel.example/app")
        self.assertNotIn("cmd:/security",
                         [btn.get("callback_data") for btn in flat])

    async def test_auth_guards(self):
        b, state, api, wakes = self.make()
        # non-owner user id
        status, body = await b.handle_miniapp_api(
            "/api/auth", {"init_data": init_data_for(TOKEN, OTHER_ID)}, {})
        self.assertEqual(status, 403)
        self.assertFalse(body["ok"])
        # tampered initData
        good = init_data_for(TOKEN, OWNER_ID)
        bad = good.replace("first_name", "first_namf")
        status, body = await b.handle_miniapp_api("/api/auth", {"init_data": bad}, {})
        self.assertEqual(status, 403)
        # stale auth_date (>24h)
        stale = init_data_for(TOKEN, OWNER_ID, auth_date=int(time.time()) - 90000)
        status, body = await b.handle_miniapp_api("/api/auth", {"init_data": stale}, {})
        self.assertEqual(status, 403)
        # missing initData
        status, body = await b.handle_miniapp_api("/api/auth", {}, {})
        self.assertEqual(status, 403)
        # unknown session token on a protected path
        status, body = await b.handle_miniapp_api("/api/state", {}, {"X-Session": "bogus.token"})
        self.assertEqual(status, 403)

    async def test_sms_flow_submit_code_with_password(self):
        b, state, api, wakes = self.make()
        sess = await self._auth_session(b)
        status, body = await b.handle_miniapp_api(
            "/api/start", {"phone": "+266 61 111 111", "name": "小号"}, {"X-Session": sess})
        self.assertEqual(status, 200, body)
        self.assertTrue(body["ok"], body)
        self.assertEqual(body["state"], "pending_send")
        self.assertEqual(body["phone"], "26661111111")
        self.assertNotEqual(body["session"], sess)
        phone_sess = body["session"]
        rec = state.get_json("onboard")[0]
        self.assertEqual(rec["mode"], "code")
        self.assertNotIn("code", rec)
        self.assertTrue(wakes[-1].startswith("onboard_code:26661111111:"))
        # monitor reports code_sent; page submits code + preemptive 2FA password
        rec["state"] = "code_sent"
        state.set_json("onboard", [rec])
        status, body = await b.handle_miniapp_api(
            "/api/submit_code", {"code": "123456", "password": "pw123"},
            {"X-Session": body["session"]})
        self.assertEqual(status, 200, body)
        self.assertEqual(body, {"ok": True, "state": "code_received"})
        rec = state.get_json("onboard")[0]
        self.assertEqual(rec["code"], "123456")
        self.assertEqual(rec["password"], "pw123")
        self.assertEqual(rec["state"], "code_received")
        self.assertEqual(rec["submit_seq"], 1)
        self.assertTrue(wakes[-1].startswith("onboard_submit:26661111111:"))
        # monitor asks for 2FA (consuming transition clears the code), page submits password alone
        rec["state"] = "awaiting_2fa"
        rec.pop("code", None)
        state.set_json("onboard", [rec])
        status, body = await b.handle_miniapp_api(
            "/api/submit_password", {"password": "pw456"}, {"X-Session": phone_sess})
        self.assertEqual(body, {"ok": True, "state": "password_received"})
        rec = state.get_json("onboard")[0]
        self.assertEqual(rec["password"], "pw456")
        self.assertEqual(rec["submit_seq"], 2)

    async def test_submit_code_validation(self):
        b, state, api, wakes = self.make()
        sess = await self._auth_session(b)
        status, body = await b.handle_miniapp_api(
            "/api/start", {"phone": "447700900111", "name": ""}, {"X-Session": sess})
        phone_sess = body["session"]
        for bad in ("", "123", "123456789", "12ab"):
            status, body = await b.handle_miniapp_api(
                "/api/submit_code", {"code": bad}, {"X-Session": phone_sess})
            self.assertFalse(body["ok"])
            self.assertEqual(body["error"], "invalid_code")
        # no-flow session (fresh auth token, no phone bound)
        status, body = await b.handle_miniapp_api(
            "/api/submit_code", {"code": "123456"}, {"X-Session": sess})
        self.assertEqual(body["error"], "no_flow")

    async def test_start_conflicts_and_phone_forms(self):
        b, state, api, wakes = self.make()
        seed_accounts(state, [{"phone": A, "name": "主号"}])
        sess = await self._auth_session(b)
        status, body = await b.handle_miniapp_api(
            "/api/start", {"phone": A, "name": ""}, {"X-Session": sess})
        self.assertEqual(body["error"], "already_registered")
        for bad in ("26665abc000", "+44 12", "0044-ABC-900123", "123"):
            status, body = await b.handle_miniapp_api(
                "/api/start", {"phone": bad, "name": ""}, {"X-Session": sess})
            self.assertEqual(body["error"], "invalid_phone", bad)
        # flexible forms normalize to digits-only
        for form, want in (("+266 61 111 111", "26661111111"),
                           ("(+1) 587-373-7393", "15873737393"),
                           ("0044 7700 900123", "447700900123")):
            status, body = await b.handle_miniapp_api(
                "/api/start", {"phone": form, "name": ""}, {"X-Session": sess})
            self.assertTrue(body["ok"], (form, body))
            self.assertEqual(body["phone"], want)
            await b.handle_miniapp_api("/api/cancel", {}, {"X-Session": body["session"]})

    async def test_resend_rotation_and_rate_gates(self):
        b, state, api, wakes = self.make()
        sess = await self._auth_session(b)
        status, body = await b.handle_miniapp_api(
            "/api/start", {"phone": "8613800138111", "name": ""}, {"X-Session": sess})
        phone_sess = body["session"]
        rec = state.get_json("onboard")[0]
        rec["state"] = "code_sent"
        state.set_json("onboard", [rec])
        # pretend the start send happened >60 s ago
        log = state.get_json("miniapp_rl:8613800138111")
        log[0] = int(time.time() * 1000) - 61000
        state.set_json("miniapp_rl:8613800138111", log)
        rec["created_at"] = "2026-12-07T09:00:00.000Z"
        state.set_json("onboard", [rec])
        before = rec["created_at"]
        status, body = await b.handle_miniapp_api("/api/send_code", {}, {"X-Session": phone_sess})
        self.assertTrue(body["ok"], body)
        self.assertEqual(body["state"], "pending_send")
        after = state.get_json("onboard")[0]["created_at"]
        self.assertNotEqual(re.sub(r"\D", "", before), re.sub(r"\D", "", after))
        self.assertTrue(wakes[-1].startswith("onboard_code:8613800138111:"))
        # immediate resend: cooldown
        rec = state.get_json("onboard")[0]
        rec["state"] = "code_sent"
        state.set_json("onboard", [rec])
        status, body = await b.handle_miniapp_api("/api/send_code", {}, {"X-Session": phone_sess})
        self.assertEqual(body["error"], "rate_limited")
        self.assertIn("秒后再试", body["detail"])
        # hourly cap: 5 sends in the last hour, all >60 s old
        now_ms = int(time.time() * 1000)
        state.set_json("miniapp_rl:8613800138111", [now_ms - 61000 * i for i in range(1, 6)])
        status, body = await b.handle_miniapp_api("/api/send_code", {}, {"X-Session": phone_sess})
        self.assertEqual(body["error"], "rate_limited")
        self.assertIn("一小时内发送次数已达上限", body["detail"])

    async def test_qr_flow_and_cancel(self):
        b, state, api, wakes = self.make()
        sess = await self._auth_session(b)
        status, body = await b.handle_miniapp_api(
            "/api/qr_start", {"phone": "447700900222", "name": "扫码号"}, {"X-Session": sess})
        self.assertTrue(body["ok"], body)
        self.assertEqual(body["state"], "qr_pending")
        phone_sess = body["session"]
        self.assertTrue(wakes[-1].startswith("onboard_qr:447700900222:"))
        # monitor parks a QR image; page sees it
        state.set_json("onboard_qr:447700900222", {"image": "iVBORw0KGgo=", "at": int(time.time() * 1000)})
        status, body = await b.handle_miniapp_api("/api/qr_status", {}, {"X-Session": phone_sess})
        self.assertEqual(body["state"], "waiting")
        self.assertEqual(body["image_b64"], "iVBORw0KGgo=")
        # stale image is not shown
        state.set_json("onboard_qr:447700900222", {"image": "iVBORw0KGgo=", "at": int(time.time() * 1000) - 200000})
        status, body = await b.handle_miniapp_api("/api/qr_status", {}, {"X-Session": phone_sess})
        self.assertIsNone(body["image_b64"])
        # cancel
        status, body = await b.handle_miniapp_api("/api/cancel", {}, {"X-Session": phone_sess})
        self.assertEqual(body, {"ok": True, "state": "cancelled"})
        self.assertEqual(state.get_json("onboard")[0]["state"], "cancelled")
        self.assertIsNone(state.get_json("onboard_qr:447700900222"))
        self.assertTrue(wakes[-1].startswith("onboard_qr_stop:447700900222:stop:"))
        # resume: reopening the page for the same phone resumes the cancelled flow snapshot
        status, body = await b.handle_miniapp_api(
            "/api/qr_start", {"phone": "447700900222", "name": ""}, {"X-Session": sess})
        self.assertTrue(body.get("resumed"))

    async def test_state_endpoint_and_tombstone(self):
        b, state, api, wakes = self.make()
        sess = await self._auth_session(b)
        status, body = await b.handle_miniapp_api("/api/state", {}, {"X-Session": sess})
        self.assertEqual(body, {"ok": True, "flow": False, "state": "idle"})
        status, body = await b.handle_miniapp_api(
            "/api/start", {"phone": "447700900333", "name": ""}, {"X-Session": sess})
        phone_sess = body["session"]
        status, body = await b.handle_miniapp_api("/api/state", {}, {"X-Session": phone_sess})
        self.assertEqual(body["state"], "pending_send")
        self.assertTrue(body["flow"])
        # terminal tombstone after the record is gone
        state.set_json("onboard", [])
        state.set_json("onboard_result:447700900333",
                       {"state": "done", "detail": "", "at": int(time.time() * 1000)})
        status, body = await b.handle_miniapp_api("/api/state", {}, {"X-Session": phone_sess})
        self.assertEqual(body["state"], "done")
        self.assertTrue(body.get("result"))


class PollingTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_poll_once_advances_offset(self):
        b, state, api, wakes = make_bot()
        seed_accounts(state, [{"phone": A, "name": "主号"}])
        api.updates_queue.append([msg_update("/ping", update_id=10),
                                  cb_update("cmd:/ping", update_id=11, message_id=5)])
        nxt = await b.poll_once(None)
        self.assertEqual(nxt, 12)
        self.assertIsNotNone(b.last_poll_ok)
        self.assertEqual(api.sent_texts().count("🏓 在线。面板、长轮询、本地存储都正常。"), 2)
        nxt2 = await b.poll_once(nxt)
        self.assertEqual(nxt2, 12)

    async def test_poll_once_error_backoff(self):
        b, state, api, wakes = make_bot()
        b._poll_backoff = 0
        api.raise_on_get_updates = True
        nxt = await b.poll_once(7)
        self.assertEqual(nxt, 7)
        self.assertIsNotNone(b.last_poll_error)
        self.assertIsNone(b.last_poll_ok)

    async def test_poll_once_bad_body_backoff(self):
        b, state, api, wakes = make_bot()
        b._poll_backoff = 0
        api.updates_queue.append({"not": "a list"})
        nxt = await b.poll_once(7)
        self.assertEqual(nxt, 7)
        self.assertIsNotNone(b.last_poll_error)

    async def test_takeover_calls_delete_webhook_only(self):
        b, state, api, wakes = make_bot()
        await b.takeover()
        self.assertEqual([m for m, _ in api.calls], ["deleteWebhook"])
        self.assertEqual(api.calls[0][1], {"drop_pending_updates": True})

    async def test_run_loop_never_calls_delete_webhook(self):
        b, state, api, wakes = make_bot()
        stop = asyncio.Event()

        async def _stopper():
            await asyncio.sleep(0.05)
            stop.set()

        await asyncio.gather(b.run_loop(stop), _stopper())
        self.assertNotIn("deleteWebhook", [m for m, _ in api.calls])
        self.assertIsNotNone(b.last_poll_ok)
        self.assertGreaterEqual(len(api.methods("getUpdates")), 1)


class DomainHelperTestCase(unittest.IsolatedAsyncioTestCase):
    """Method-style helpers on the state object are NOT used: the real
    contract is guardian_state's module-level helpers, which apply
    only when the state IS a LocalState. A duck-typed state is driven
    purely through the raw string-key surface."""

    async def test_method_style_helpers_are_ignored(self):
        class HelperState(FakeState):
            def __init__(self):
                super().__init__()
                self.helper_calls = []

            def get_accounts(self):
                self.helper_calls.append("get_accounts")
                return [{"phone": A, "name": "主号"}]

            def save_accounts(self, lst):
                self.helper_calls.append("save_accounts")
                self.set_json("accounts", lst)

            def get_settings(self, phone):
                self.helper_calls.append("get_settings")
                return {"auto_code_after": 300, "auto_revoke_after": 600,
                        "alerts_enabled": True, "pause_until": 0}

            def save_settings(self, phone, settings):
                self.helper_calls.append("save_settings")
                self.set_json(f"acct:{phone}:settings", settings)

        state = HelperState()
        seed_accounts(state, [{"phone": A, "name": "主号"}])
        b, _, api, wakes = make_bot(state=state)
        await b.handle_update(msg_update("/set_guard 200"))
        self.assertEqual(state.helper_calls, [])
        self.assertEqual(state.get_json(f"acct:{A}:settings")["auto_code_after"], 200)


@unittest.skipUnless(os.path.exists(os.path.join(_REPO_DIR, "guardian_state.py")),
                     "guardian_state.py not present")
class RealLocalStateTestCase(unittest.IsolatedAsyncioTestCase):
    """End-to-end against the real guardian_state.LocalState (temp file):
    proves the module-helper path, the LocalState.cas(key, fn) protocol
    and the shared KV key layout all work with bot.py."""

    def setUp(self):
        import tempfile
        import guardian_state as gs
        self._tmp = tempfile.mkdtemp()
        self.gs = gs
        self.state = gs.LocalState(path=os.path.join(self._tmp, "guardian_state.json"))

    def tearDown(self):
        import shutil
        shutil.rmtree(self._tmp, ignore_errors=True)

    def _bot(self):
        return make_bot(state=self.state)

    async def test_status_and_set_guard(self):
        b, state, api, wakes = self._bot()
        self.gs.save_accounts(state, [{"phone": A, "name": "主号"}])
        await b.handle_update(msg_update("/status"))
        self.assertIn("整体状态", api.last_sent()["text"])
        await b.handle_update(msg_update("/set_guard 200"))
        self.assertEqual(self.gs.get_settings(state, A)["auto_code_after"], 200)
        self.assertEqual(wakes, [""])

    async def test_decision_callback_via_module_mutate(self):
        b, state, api, wakes = self._bot()
        self.gs.save_accounts(state, [{"phone": A, "name": "主号"}])
        self.gs.save_pending_list(state, A, [
            {"hash": "h1", "device": "iPhone", "platform": "iOS", "app": "TG",
             "ip": "?", "country": "?", "region": "", "created": "?",
             "detected_at": "2026-12-07T10:00:00Z", "status": "pending"}])
        await b.handle_update(cb_update(f"allow:{A}:h1", update_id=3))
        self.assertEqual(self.gs.get_pending_list(state, A)[0]["status"], "allow")
        self.assertTrue(wakes[-1].startswith(f"allow:{A}:h1:"))

    async def test_miniapp_flow_and_rate_gate(self):
        b, state, api, wakes = self._bot()
        status, body = await b.handle_miniapp_api(
            "/api/auth", {"init_data": init_data_for(TOKEN, OWNER_ID)}, {})
        self.assertEqual(status, 200)
        sess = body["session"]
        status, body = await b.handle_miniapp_api(
            "/api/start", {"phone": "+266 61 111 111", "name": "小号"}, {"X-Session": sess})
        self.assertTrue(body["ok"], body)
        rec = self.gs.get_onboard_list(state)[0]
        self.assertEqual(rec["state"], "pending_send")
        self.assertTrue(wakes[-1].startswith("onboard_code:26661111111:"))
        # rate gate is the module helper now: the start consumed one send
        log = state.get("miniapp_rl:26661111111")
        self.assertIsNotNone(log)
        status, body = await b.handle_miniapp_api(
            "/api/submit_code", {"code": "123456", "password": "pw123"},
            {"X-Session": body["session"]})
        self.assertEqual(body, {"ok": True, "state": "code_received"})
        rec = self.gs.get_onboard_list(state)[0]
        self.assertEqual(rec["code"], "123456")
        self.assertEqual(rec["password"], "pw123")
        self.assertEqual(rec["submit_seq"], 1)

    async def test_remove_account_deletes_every_key(self):
        b, state, api, wakes = self._bot()
        self.gs.save_accounts(state, [{"phone": A, "name": "主号"}])
        self.gs.set_sustain(state, A, 30)
        self.gs.put_code_frozen(state, A, {"event_id": "e1", "frozen_at": "2026-12-07T09:00:00Z",
                                           "expected_recovery_at": "2026-12-07T10:00:00Z",
                                           "mode": "2fa", "attempts": 0, "outcome": "",
                                           "twofa_attempts": 1, "twofa_outcome": "已触发"})
        self.gs.put_flood_probe(state, A, {"requested_at": "2026-12-07T10:00:00Z"})
        await b.handle_update(msg_update(f"/remove_account {A}"))
        await b.handle_update(msg_update(f"/remove_account {A} 确认"))
        self.assertIn("已删除账号", api.last_sent()["text"])
        self.assertEqual(state.keys(f"acct:{A}:"), [])
        self.assertEqual(self.gs.get_accounts(state), [])

    async def test_append_alert_via_localstate_cas(self):
        b, state, api, wakes = self._bot()
        self.gs.save_accounts(state, [{"phone": A, "name": "主号"}])
        self.gs.put_code_frozen(state, A, {"event_id": "e1", "frozen_at": "2026-12-07T09:00:00Z",
                                           "expected_recovery_at": "2026-12-07T10:00:00Z",
                                           "mode": "2fa", "attempts": 0, "outcome": "",
                                           "twofa_attempts": 1, "twofa_outcome": "已触发",
                                           "triggered": True, "twofa_triggered": True})
        await b.handle_update(msg_update("/clear_flood"))
        self.assertIn("Flood保护已恢复", state.get(f"acct:{A}:alerts"))


if __name__ == "__main__":
    unittest.main()


class ExtraCoverageTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_send_message_returns_message_id(self):
        # Amendment 5: send_message returns the Telegram message id so
        # the panel-side decision path can edit the alert to the
        # verdict. (The FakeApi returns message_id len(calls).)
        b, state, api, wakes = make_bot()
        mid = await b.send_message(OWNER_ID, "hello")
        # The FakeApi answers sendMessage with message_id == len(calls)
        # (1 for this first call); the real BotApi returns the same field.
        self.assertEqual(mid, 1)
        self.assertEqual(api.calls[-1][0], "sendMessage")

    async def test_cas_lost_race_retries(self):
        class FlakyCasState(FakeState):
            def __init__(self):
                super().__init__()
                self.cas_calls = 0

            def cas(self, key, expected, nxt):
                self.cas_calls += 1
                if self.cas_calls == 1:
                    return False  # simulate a concurrent writer winning once
                return super().cas(key, expected, nxt)

        state = FlakyCasState()
        b, _, api, wakes = make_bot(state=state)
        seed_accounts(state, [{"phone": A, "name": "主号"}])
        state.set_json(f"acct:{A}:code_frozen", {"event_id": "e1", "frozen_at": "2026-12-07T09:00:00Z",
                                                 "expected_recovery_at": "2026-12-07T10:00:00Z",
                                                 "mode": "2fa", "attempts": 0, "outcome": "",
                                                 "twofa_attempts": 1, "twofa_outcome": "已触发",
                                                 "triggered": True, "twofa_triggered": True})
        await b.handle_update(msg_update("/clear_flood"))
        self.assertIn("Flood保护已恢复", state.get(f"acct:{A}:alerts"))
        self.assertGreaterEqual(state.cas_calls, 2)

    async def test_legacy_callback_without_phone_falls_back_to_first_account(self):
        b, state, api, wakes = make_bot()
        seed_accounts(state, [{"phone": A, "name": "主号"}, {"phone": B, "name": "小号"}])
        seed_pending(state, A, [{"hash": "h1", "device": "iPhone", "platform": "iOS", "app": "TG",
                                 "ip": "?", "country": "?", "region": "", "created": "?",
                                 "detected_at": "2026-12-07T10:00:00Z", "status": "pending"}])
        await b.handle_update(cb_update("allow:h1", update_id=3))
        self.assertEqual(state.get_json(f"acct:{A}:pending:h1")["status"], "allow")
        self.assertTrue(wakes[-1].startswith(f"allow:{A}:h1:"))


class FnProtocolCasTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_two_arg_cas_fn_protocol(self):
        """A duck-typed state exposing LocalState-style cas(key, fn)."""
        class FnCasState(FakeState):
            def cas(self, key, fn):
                old = self.store.get(key)
                out = fn(old)
                if out is None:
                    return {"ok": True, "result": None, "changed": False, "value": old}
                new, result = out
                if new is None:
                    self.store.pop(key, None)
                else:
                    self.store[key] = new
                return {"ok": True, "result": result, "changed": True, "value": new}

        state = FnCasState()
        b, _, api, wakes = make_bot(state=state)
        seed_accounts(state, [{"phone": A, "name": "主号"}])
        state.set_json(f"acct:{A}:code_frozen", {"event_id": "e1", "frozen_at": "2026-12-07T09:00:00Z",
                                                 "expected_recovery_at": "2026-12-07T10:00:00Z",
                                                 "mode": "2fa", "attempts": 0, "outcome": "",
                                                 "twofa_attempts": 1, "twofa_outcome": "已触发",
                                                 "triggered": True, "twofa_triggered": True})
        await b.handle_update(msg_update("/clear_flood"))
        self.assertIn("Flood保护已恢复", state.get(f"acct:{A}:alerts"))


class AuthzScopeTestCase(unittest.IsolatedAsyncioTestCase):
    """授权管理 scopes: own users only see/operate accounts they added."""

    OWN_ID = 555001
    ALL_ID = 555002

    def make_scoped(self, admins):
        import tempfile
        tmp = tempfile.mkdtemp(prefix="bot-authz-")
        with open(os.path.join(tmp, "panel_admins.json"), "w", encoding="utf-8") as fh:
            json.dump(admins, fh)
        # A was added by OWN_ID; B is owner-added (no added_by).
        with open(os.path.join(tmp, "accA.meta.json"), "w", encoding="utf-8") as fh:
            json.dump({"phone": A, "tag": "我的号", "added_by": self.OWN_ID}, fh)
        with open(os.path.join(tmp, "accB.meta.json"), "w", encoding="utf-8") as fh:
            json.dump({"phone": B, "tag": "主人号"}, fh)
        b, state, api, wakes = make_bot(
            panel_admins_path=os.path.join(tmp, "panel_admins.json"))
        seed_accounts(state, [{"phone": A, "name": "我的号"},
                              {"phone": B, "name": "主人号"}])
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        return b, state, api, wakes

    async def test_own_scope_accounts_and_start_filtered(self):
        b, state, api, wakes = self.make_scoped(
            [{"tgid": self.OWN_ID, "scope": "own"}])
        await b.handle_update(msg_update("/accounts", from_id=self.OWN_ID))
        text = api.last_sent()["text"]
        self.assertIn("我的号", text)
        self.assertNotIn("主人号", text)
        self.assertNotIn(B[-4:], text)
        await b.handle_update(msg_update("/start", from_id=self.OWN_ID, update_id=3))
        self.assertIn("受保护账号：1 个", api.last_sent()["text"])

    async def test_own_scope_invisible_account_refused_without_leak(self):
        b, state, api, wakes = self.make_scoped(
            [{"tgid": self.OWN_ID, "scope": "own"}])
        await b.handle_update(msg_update(f"/status {B}", from_id=self.OWN_ID))
        text = api.last_sent()["text"]
        self.assertIn("没找到账号", text)
        self.assertNotIn("主人号", text)
        await b.handle_update(msg_update(f"/pause_guard +{B}", from_id=self.OWN_ID, update_id=3))
        text = api.last_sent()["text"]
        self.assertNotIn("主人号", text)
        settings_b = state.get_json(f"acct:{B}:settings") or {}
        self.assertNotEqual(settings_b.get("pause_until"), -1)
        # no-arg pause only touches visible accounts
        await b.handle_update(msg_update("/pause_guard", from_id=self.OWN_ID, update_id=4))
        settings_b = state.get_json(f"acct:{B}:settings") or {}
        self.assertNotEqual(settings_b.get("pause_until"), -1)

    async def test_own_scope_callback_on_invisible_phone_refused(self):
        b, state, api, wakes = self.make_scoped(
            [{"tgid": self.OWN_ID, "scope": "own"}])
        seed_pending(state, B, [{"hash": "h1", "device": "iPhone", "status": "pending",
                                 "detected_at": "2026-12-07T10:00:00Z"}])
        await b.handle_update(cb_update(f"allow:{B}:h1", from_id=self.OWN_ID))
        answers = api.methods("answerCallbackQuery")
        self.assertTrue(answers)
        self.assertIn("不在你的授权范围内", answers[-1].get("text", ""))
        pending = state.get_json(f"acct:{B}:pending:h1") or {}
        self.assertEqual(pending.get("status"), "pending")

    async def test_legacy_plain_tgid_means_all(self):
        b, state, api, wakes = self.make_scoped([self.ALL_ID])
        self.assertEqual(b.panel_admin_scope(self.ALL_ID), "all")
        await b.handle_update(msg_update("/accounts", from_id=self.ALL_ID))
        text = api.last_sent()["text"]
        self.assertIn("我的号", text)
        self.assertIn("主人号", text)

    async def test_accounts_follow_saved_drag_order(self):
        b, state, api, wakes = self.make_scoped(
            [{"tgid": self.OWN_ID, "scope": "own"}])
        sessions_dir = os.path.dirname(b.panel_admins_path)
        # split order file: the bot follows the DASHBOARD order,
        # not the guard one
        with open(os.path.join(sessions_dir, "account_order.json"),
                  "w", encoding="utf-8") as fh:
            json.dump({"dashboard": [B, A], "guard": [A, B],
                       "sync": True}, fh)
        await b.handle_update(msg_update("/accounts"))
        text = api.last_sent()["text"]
        self.assertLess(text.index("主人号"), text.index("我的号"))
        # legacy plain-list file still reads as the dashboard order
        with open(os.path.join(sessions_dir, "account_order.json"),
                  "w", encoding="utf-8") as fh:
            json.dump([B, A], fh)
        self.assertEqual(
            [a["phone"] for a in b.visible_accounts(
                OWNER_ID, [{"phone": A}, {"phone": B}])], [B, A])
        # own scope still filtered, order applied within the subset
        self.assertEqual(
            [a["phone"] for a in b.visible_accounts(
                self.OWN_ID, [{"phone": A}, {"phone": B}])], [A])
        # no order file -> registry order unchanged
        os.remove(os.path.join(sessions_dir, "account_order.json"))
        self.assertEqual(
            [a["phone"] for a in b.visible_accounts(
                OWNER_ID, [{"phone": A}, {"phone": B}])], [A, B])

    async def test_miniapp_add_records_added_by(self):
        b, state, api, wakes = self.make_scoped(
            [{"tgid": self.OWN_ID, "scope": "own"}])
        status, body = await b.handle_miniapp_api(
            "/api/auth", {"init_data": init_data_for(TOKEN, self.OWN_ID)}, {})
        self.assertEqual(status, 200, body)
        status, body = await b.handle_miniapp_api(
            "/api/start", {"phone": "+266 65 000 001", "name": "新号"},
            {"X-Session": body["session"]})
        self.assertTrue(body["ok"], body)
        rec = state.get_json("onboard")[0]
        self.assertEqual(rec["added_by"], self.OWN_ID)


class MiniappOriginNormalizeTests(unittest.TestCase):
    def test_miniapp_origin_normalize(self):
        from bot import normalize_miniapp_origin as n
        self.assertEqual(n("mini.example.top"), "https://mini.example.top")
        self.assertEqual(n(' "https://a.example/" '), "https://a.example")
        self.assertEqual(n("'a.example'"), "https://a.example")
        self.assertEqual(n("https://a.example/"), "https://a.example")
        self.assertEqual(n(""), "")
        self.assertEqual(n(None), "")
        self.assertEqual(n("https://a.example"), "https://a.example")


class MiniappInternalFixTests(unittest.IsolatedAsyncioTestCase):
    async def test_send_gate_record_timing(self):
        b, state, api, wakes = make_bot()
        # 只检查不记账：连续两次都放行（首发失败重试不被冷却拦）
        self.assertTrue((await b._miniapp_send_gate("447700900001", record=False))["ok"])
        self.assertTrue((await b._miniapp_send_gate("447700900001", record=False))["ok"])
        # 记账后立刻再查被冷却拦
        self.assertTrue((await b._miniapp_send_gate("447700900001"))["ok"])
        verdict = await b._miniapp_send_gate("447700900001", record=False)
        self.assertFalse(verdict["ok"])
        self.assertEqual(verdict["error"], "rate_limited")

    async def test_miniapp_exception_returns_detail(self):
        b, state, api, wakes = make_bot()
        async def boom(sess, body, kind):
            raise RuntimeError("boom")
        b._miniapp_start = boom
        status, body = await b.handle_miniapp_api(
            "/api/auth", {"init_data": init_data_for(TOKEN, OWNER_ID)}, {})
        self.assertEqual(status, 200, body)
        with self.assertLogs("bot", level="ERROR"):
            status, body = await b.handle_miniapp_api(
                "/api/start", {"phone": "+447700900001"},
                {"X-Session": body["session"]})
        self.assertEqual(status, 500)
        self.assertIn("扫码", body["detail"])
