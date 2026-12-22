"""bot.py — 机器人前端：指令、键盘、告警发送与 Mini App 入口

TG Guardian bot frontend — step 2 of the TG Guardian x tgapi panel merge.

Ported from tg-guardian/worker.js v1.4.44 (md5
17374d62b3e2860dd7049f95be300064), the behavior source of truth.
Runs INSIDE the panel process; no Cloudflare, no KV, no webhook.

Scope of this module (bot frontend only):
  * Telegram Bot API transport (BotApi, stdlib urllib only).
  * All 25 commands (run_command), all callback branches, the
    account-picker prompts, the two-step /remove_account confirm.
  * The Mini App add-account page + POST /api/* (initData HMAC
    validation, owner-only, stateless HMAC session tokens).
  * Long-polling (poll_once / run_loop), takeover() (deleteWebhook
    only), ensure_menu().
NOT in scope here (owned by the guardian / panel side): the
monitor-facing Worker endpoints (/sync, /code-alert, /code-freeze,
/heartbeat, /onboard-status, /pending, /register-account,
/device-decision, /flood-probe, /guard-*). Their owner-facing
messages live in guardian.py / guardian_backend.py.

Wake-up contract: the Worker used to send a short Telegram message
(WAKEUP_TEXT, optionally carrying a decision/order on a second
line) so the monitor would poll /pending at once. The guardian is
in-process now, so the injected ``wake`` callable replaces it:
``wake(order: str)`` where ``order`` is exactly the order string
the Worker put on the wake-up's second line, e.g.
``code_allow:<phone>:<id>:<ts>`` or ``onboard_submit:<phone>:<digits>:<ts>``.
A bare wake-up (Worker's ``sendWakeup(env)`` with no payload, used
after plain state writes) is ``wake("")``. ``wake=None`` means no-op.
The wiring agent injects the guardian's wake function; this module
never sends wake-up Telegram messages itself.

State contract: ``state`` must be a ``guardian_state.LocalState``.
When it is, this module calls guardian_state's module-level domain
helpers (``get_accounts(state)``, ``get_settings(state, phone)``,
``get_sustain`` / ``set_sustain`` / ``clear_sustain`` /
``set_sustain_mode``, ``get_removed`` / ``add_removed``,
``append_alert``, ``get_onboard_list`` / ``save_onboard_list``,
``get_onboard_result`` / ``put_onboard_result``, ``get_onboard_qr`` /
``put_onboard_qr``, ``check_rate_limit``, ``get_pending_list`` /
``mutate_pending_list``, ``get_code_events`` / ``mutate_code_events``,
``delete_account_data``, ``migrate_account_data`` ...). Any other
duck-typed state falls back to the raw string-key surface
(``get``/``put``/``delete``/``cas``) on the Worker's KV key layout
(``accounts``, ``onboard``, ``acct:<phone>:settings``,
``acct:<phone>:pending_index`` + ``pending:<hash>``,
``acct:<phone>:code_index`` + ``code:<id>``, ``code_frozen``,
``alerts``, ``sessions``, ``mtproto_heartbeat``, ``flood_probe``,
``flood_triggers``, ``sustain``, ``removed_accounts``,
``pending_removal``, ``onboard_result:<phone>``,
``onboard_qr:<phone>``, ``miniapp_rl:<phone>``). State calls may be
sync or async; both are awaited-if-awaitable. ``cas`` is accepted
in both shapes — ``LocalState.cas(key, fn)`` and the stub form
``cas(key, expected, next)``.

Texts: every user-facing string is copied verbatim from worker.js
v1.4.44. HELP_TEXT, BOT_COMMANDS and MINIAPP_PAGE_HTML below were
extracted programmatically from worker.js (see tests/test_bot.py,
which re-checks them against the live file when it is present).
HELP_TEXT / BOT_COMMANDS were simplified 2026-12-12 per the user's
spec (no parameter syntax in /help; /usage carries the syntax; menu
reordered start/help/usage first) and are no longer verbatim worker.js.
Deliberately NOT modernized: /ping still says
"Worker、Webhook、KV 都正常" and /status still shows the
"Webhook：已连接 / KV 存储：正常" lines — the wording belongs
to the Worker and any step-2 rewording is a product decision
for the parent agent, not a silent port change. /test was
removed 2026-12-12 (Cloudflare KV era leftover); its
``kv_test`` probe key is deleted once at Bot startup.

/start (v1.4.43 START STATUS): SHORT — no command list. No
accounts: the short line + the "还没有账号" pointer. With
accounts: the short line + a compact summary built from
accountSummary() per account — protected-account count N, paused
count M in parentheses only when M > 0, pending totals
"新设备 X · 验证码 Y" (or "无" when X + Y == 0) — + the
"发 /help 看全部指令。" pointer. The full list lives only in
/help (HELP_TEXT simplified 2026-12-12; parameter syntax moved to /usage).

Security: no credentials, tokens, session strings, login codes or
2FA passwords are ever printed, logged or stored by this module.
Onboard code/password values pass through state only (the same
records the monitor consumes); they are never included in any
message, log line or wake-up order.
"""

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import math
import os
import re
import time
import urllib.error
import urllib.request

import tg_proxy
from datetime import datetime, timezone

try:
    import guardian_state as _guardian_state
except Exception:  # built in parallel; this module works with any duck-typed state
    _guardian_state = None

LocalState = getattr(_guardian_state, "LocalState", None)

logger = logging.getLogger(__name__)

VERSION = "1.4.44"
WAKEUP_TEXT = "⚡ TG Guardian：正在唤醒监控端…"
DEFAULT_SETTINGS = {"auto_code_after": 300, "auto_revoke_after": 600, "alerts_enabled": True, "pause_until": 0}
SUSTAIN_DEFAULT_MIN = 30
SUSTAIN_MAX_MIN = 1440
SUSTAIN_DURATIONS = [30, 60, 360, 720]
ALERT_RETENTION_MS = 30 * 24 * 3600 * 1000
FLOOD_HISTORY_WINDOW_MS = 24 * 3600 * 1000
FLOOD_RECENT_MS = 10 * 60 * 1000
MINIAPP_SESSION_TTL_S = 2 * 3600
MINIAPP_SEND_COOLDOWN_MS = 60 * 1000
MINIAPP_SEND_HOURLY_CAP = 10
MINIAPP_SEND_WINDOW_MS = 3600 * 1000
MINIAPP_RESULT_TTL_MS = 10 * 60 * 1000
MINIAPP_QR_FRESH_MS = 120 * 1000
START_NO_ACCOUNTS = "✅ TG Guardian 已启动，监控正在运行。\n\n👥 还没有账号。点下面的「➕ 添加账号」按钮添加第一个账号。"

HELP_TEXT = "🛡️ TG Guardian（多账号）\n\n👥 账号管理\n/accounts - 账号列表和状态\n/rename_account - 改账号名字\n/change_phone - 迁移记录\n/remove_account - 删除一个账号\n\n📋 状态查询\n/status - 整体状态\n/devices - 已登录设备\n/logs - 最近告警\n\n🛡️ 反登录防护\n/login_guard - 防护状态和当前设置\n/flood_status - 已记录的状态\n/security_check - 防护系统配置\n/alert_on - 开启安全异常告警\n/alert_off - 关闭安全异常告警\n/pause_guard - 暂停保护\n/resume_guard - 恢复保护\n/clear_alerts - 手动清空最近告警\n/clear_flood - 手动清除保护状态\n/check_flood - 手动检查保护状态\n\n⏱️ 时间设置（60–3600 秒，改完马上生效）\n/set_guard <秒> [账号] - 验证码无人确认后自动冻结二级密码的时间\n/set_revoke <秒> [账号] - 新设备无人确认后自动注销的时间\n\n⏰ 持续Flood保护（默认关）\n/sustain_flood_on [分钟] [账号] - 开启，到时间自动触发一次 Flood 保护（不填默认 30 分钟，最长 1440 分钟）\n/sustain_flood_off [账号] - 关闭\n\n🔧 自检\n/ping - 机器人是否在线\n\nℹ️ 其他\n/start - 启动机器人\n/help - 显示本帮助\n/usage - 指令用法"

BOT_COMMANDS = [{"command": "start", "description": "启动机器人"}, {"command": "help", "description": "显示本帮助"}, {"command": "usage", "description": "指令用法"}, {"command": "accounts", "description": "账号列表和状态"}, {"command": "rename_account", "description": "改账号名字"}, {"command": "change_phone", "description": "迁移记录"}, {"command": "remove_account", "description": "删除一个账号"}, {"command": "status", "description": "整体状态"}, {"command": "devices", "description": "已登录设备"}, {"command": "logs", "description": "最近告警"}, {"command": "login_guard", "description": "防护状态和当前设置"}, {"command": "flood_status", "description": "已记录的状态"}, {"command": "security_check", "description": "防护系统配置"}, {"command": "alert_on", "description": "开启安全异常告警"}, {"command": "alert_off", "description": "关闭安全异常告警"}, {"command": "pause_guard", "description": "暂停保护"}, {"command": "resume_guard", "description": "恢复保护"}, {"command": "clear_alerts", "description": "手动清空最近告警"}, {"command": "clear_flood", "description": "手动清除保护状态"}, {"command": "check_flood", "description": "手动检查保护状态"}, {"command": "set_guard", "description": "设置自动冻结时间（秒）"}, {"command": "set_revoke", "description": "设置自动注销时间（秒）"}, {"command": "sustain_flood_on", "description": "开启持续Flood保护"}, {"command": "sustain_flood_off", "description": "关闭持续Flood保护"}, {"command": "ping", "description": "机器人是否在线"}]

# Per-command usage lines: single source of truth for the inline usage
# reminders and the /usage command below.
COMMAND_USAGE = {
    "/rename_account": "用法：/rename_account [手机号或名字] <新名字>\n例如：/rename_account 0968 小号",
    "/change_phone": "用法：/change_phone <旧手机号> <新手机号>\n例如：/change_phone +8613800138000 +8613900139000",
    "/remove_account": "用法：/remove_account <手机号>\n例如：/remove_account +8613800138000",
    "/status": "用法：/status [账号]\n例如：/status +8613800138000",
    "/devices": "用法：/devices [账号]\n例如：/devices +8613800138000",
    "/logs": "用法：/logs [账号]\n例如：/logs +8613800138000",
    "/alert_on": "用法：/alert_on [账号]\n例如：/alert_on +8613800138000",
    "/alert_off": "用法：/alert_off [账号]\n例如：/alert_off +8613800138000",
    "/pause_guard": ("用法：/pause_guard [账号] [分钟]\n"
                     "例如：/pause_guard（所有账号一直暂停）\n"
                     "/pause_guard 60（所有账号暂停 60 分钟）\n"
                     "/pause_guard +8613800138000 60（只暂停这个账号 60 分钟）\n"
                     "支持 60、60m、1h 这样的写法，不带单位默认是分钟。\n"
                     "暂停保护（不填=所有账号一直暂停；填分钟=到点自动恢复）"),
    "/resume_guard": "用法：/resume_guard [账号]\n例如：/resume_guard +8613800138000",
    "/clear_alerts": "用法：/clear_alerts [账号]\n例如：/clear_alerts +8613800138000",
    "/clear_flood": "用法：/clear_flood [账号]\n例如：/clear_flood +8613800138000",
    "/check_flood": "用法：/check_flood [账号]\n例如：/check_flood +8613800138000",
    "/login_guard": "用法：/login_guard [账号]\n例如：/login_guard +8613800138000",
    "/flood_status": "用法：/flood_status [账号]\n例如：/flood_status +8613800138000",
    "/security_check": "用法：/security_check [账号]\n例如：/security_check +8613800138000",
    "/set_guard": ("用法：/set_guard <秒> [账号]，换算后是 60–3600 秒。\n"
                   "例如：/set_guard 300 就是把自动冻结二级密码的时间改成 300 秒。\n"
                   "支持 300、5m、1h 这样的写法，不带单位默认是秒；不填账号默认改全部账号。"),
    "/set_revoke": ("用法：/set_revoke <秒> [账号]，换算后是 60–3600 秒。\n"
                    "例如：/set_revoke 600 就是把自动注销新设备的时间改成 600 秒。\n"
                    "支持 300、5m、1h 这样的写法，不带单位默认是秒；不填账号默认改全部账号。"),
    "/sustain_flood_on": ("用法：/sustain_flood_on [分钟] [账号]\n"
                          "例如：/sustain_flood_on 60（60 分钟后触发一次）\n"
                          "支持 30、30m、1h 这样的写法，不带单位默认是分钟；不填默认 30 分钟，最长 1440 分钟。"),
    "/sustain_flood_off": "用法：/sustain_flood_off [账号]\n例如：/sustain_flood_off +8613800138000",
}
# Hidden aliases (not in the menu or /help): same usage as the canonical command.
COMMAND_USAGE["/check"] = COMMAND_USAGE["/status"]
COMMAND_USAGE["/sessions"] = COMMAND_USAGE["/devices"]
COMMAND_USAGE["/list"] = COMMAND_USAGE["/devices"]
COMMAND_USAGE["/alerts"] = COMMAND_USAGE["/logs"]
COMMAND_USAGE["/clear_logs"] = COMMAND_USAGE["/clear_alerts"]

USAGE_TEXT = (
    "📖 指令用法\n"
    "\n"
    "[账号] 不填时：/set_guard、/set_revoke、/pause_guard 默认改全部账号；/status、/devices、/logs、/security_check 默认看全部账号；其他指令有多个账号会让你选一个。\n"
    "\n"
    "👥 账号管理\n"
    + COMMAND_USAGE["/rename_account"] + "\n"
    + COMMAND_USAGE["/change_phone"] + "\n"
    + COMMAND_USAGE["/remove_account"] + "\n"
    "\n"
    "📋 状态查询\n"
    + COMMAND_USAGE["/status"] + "\n"
    + COMMAND_USAGE["/devices"] + "\n"
    + COMMAND_USAGE["/logs"] + "\n"
    "\n"
    "🛡️ 反登录防护\n"
    + COMMAND_USAGE["/alert_on"] + "\n"
    + COMMAND_USAGE["/alert_off"] + "\n"
    + COMMAND_USAGE["/pause_guard"] + "\n"
    + COMMAND_USAGE["/resume_guard"] + "\n"
    + COMMAND_USAGE["/clear_alerts"] + "\n"
    + COMMAND_USAGE["/clear_flood"] + "\n"
    + COMMAND_USAGE["/check_flood"] + "\n"
    "\n"
    "⏱️ 时间设置\n"
    + COMMAND_USAGE["/set_guard"] + "\n"
    + COMMAND_USAGE["/set_revoke"] + "\n"
    "\n"
    "⏰ 持续Flood保护\n"
    + COMMAND_USAGE["/sustain_flood_on"] + "\n"
    + COMMAND_USAGE["/sustain_flood_off"]
)

MINIAPP_PAGE_HTML = "<!DOCTYPE html>\n<html lang=\"zh-CN\">\n<head>\n<meta charset=\"utf-8\">\n<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">\n<title>添加账号</title>\n<script src=\"https://telegram.org/js/telegram-web-app.js\"></script>\n<style>\nbody{font-family:system-ui,sans-serif;margin:16px;color:var(--tg-theme-text-color,#222);background:var(--tg-theme-bg-color,#fff)}\nh2{font-size:18px;margin:4px 0 12px}\nlabel{display:block;font-size:13px;margin:10px 0 4px;opacity:.8}\ninput,select{width:100%;box-sizing:border-box;padding:10px;font-size:16px;border:1px solid #bbb;border-radius:8px;background:var(--tg-theme-secondary-bg-color,#f4f4f5);color:inherit}\nbutton{width:100%;padding:12px;margin-top:14px;font-size:16px;border:0;border-radius:8px;background:var(--tg-theme-button-color,#2481cc);color:var(--tg-theme-button-text-color,#fff)}\nbutton.ghost{background:transparent;color:#c0392b;border:1px solid #c0392b}\nbutton.alt{background:transparent;color:var(--tg-theme-button-color,#2481cc);border:1px solid var(--tg-theme-button-color,#2481cc)}\n#msg{margin-top:12px;font-size:14px;white-space:pre-wrap}\n#qrImg{display:block;margin:12px auto;max-width:260px;width:100%}\n.hidden{display:none}\n</style>\n</head>\n<body>\n<h2>添加 Telegram 账号</h2>\n<div id=\"authFail\" class=\"hidden\">身份校验失败，请从机器人里的按钮重新打开本页。</div>\n<div id=\"main\" class=\"hidden\">\n  <label>手机号（带国家区号，可带 + 和空格）</label>\n  <input id=\"phone\" inputmode=\"tel\" placeholder=\"例如 +44 1234 567890\">\n  <label>备注名（可空）</label>\n  <input id=\"name\" placeholder=\"例如 主号\">\n  <div id=\"smsBox\">\n    <button id=\"sendBtn\">发送验证码</button>\n    <label>验证码</label>\n    <input id=\"code\" inputmode=\"numeric\" placeholder=\"输入收到的验证码\">\n    <label>二级密码（没有可不填）</label>\n    <input id=\"password\" type=\"password\" placeholder=\"有二级密码就填，没有留空\">\n    <button id=\"submitBtn\">提交登录</button>\n    <button id=\"resendBtn\" class=\"alt\">重新发送验证码</button>\n  </div>\n  <div id=\"qrBox\">\n    <button id=\"qrBtn\" class=\"alt\">改用扫码登录</button>\n    <div id=\"qrView\" class=\"hidden\">\n      <img id=\"qrImg\" alt=\"登录二维码\">\n      <div id=\"qrState\" style=\"text-align:center;font-size:14px\">等待扫码…</div>\n    </div>\n  </div>\n  <button id=\"cancelBtn\" class=\"ghost\">取消添加</button>\n  <div id=\"msg\"></div>\n</div>\n<script>\nvar session = null, qrTimer = null, watchTimer = null, lastQrImage = null;\nvar needPassword = false, flowKind = \"sms\";\nvar $ = function(id){ return document.getElementById(id); };\nfunction show(text){ $(\"msg\").textContent = text || \"\"; }\nfunction api(path, body){\n  var headers = {\"Content-Type\": \"application/json\"};\n  if (session) headers[\"X-Session\"] = session;\n  return fetch(path, {method: \"POST\", headers: headers,\n    body: JSON.stringify(body || {})}).then(function(r){\n      if (r.status === 403) throw new Error(\"会话已过期，请重新打开本页\");\n      return r.json();\n    }).then(function(res){\n      if (res && res.session) session = res.session;\n      return res;\n    });\n}\nfunction stopQrPoll(){ if (qrTimer){ clearInterval(qrTimer); qrTimer = null; } }\nfunction stopWatch(){ if (watchTimer){ clearInterval(watchTimer); watchTimer = null; } }\nfunction showDone(){\n  stopQrPoll(); stopWatch();\n  $(\"smsBox\").classList.add(\"hidden\"); $(\"qrBox\").classList.add(\"hidden\");\n  show(\"添加成功，账号已开始监控。可以关闭本页。\");\n  if (window.Telegram && Telegram.WebApp) Telegram.WebApp.close();\n}\nfunction flowEnded(res){\n  stopQrPoll(); stopWatch();\n  $(\"qrView\").classList.add(\"hidden\");\n  $(\"smsBox\").classList.remove(\"hidden\"); $(\"qrBox\").classList.remove(\"hidden\");\n  needPassword = false;\n  show((res && (res.detail || res.error)) || \"添加流程已结束，请重新开始。\");\n}\nfunction watchState(){\n  stopWatch();\n  var tries = 0;\n  watchTimer = setInterval(function(){\n    tries += 1;\n    if (tries > 90){ stopWatch(); show(\"等待超时，请看机器人里的消息，或重新打开本页继续。\"); return; }\n    api(\"/api/state\", {}).then(function(res){\n      if (!res.ok) return;\n      var st = res.state;\n      if (st === \"code_sent\"){\n        stopWatch();\n        show(\"验证码已发送：填好验证码（有二级密码的一并填），点「提交登录」。\");\n      } else if (st === \"awaiting_2fa\"){\n        stopWatch();\n        needPassword = true;\n        show(\"这个账号有二级密码，请填写二级密码后点「提交登录」。\");\n      } else if (st === \"password_invalid\"){\n        stopWatch();\n        needPassword = true;\n        show(\"二级密码不对，请重新填写后点「提交登录」。\");\n      } else if (st === \"code_invalid\"){\n        stopWatch();\n        show(\"验证码不对或已过期，请重新输入后点「提交登录」。\");\n      } else if (st === \"done\"){\n        showDone();\n      } else if (st === \"failed\" || st === \"send_failed\" || st === \"flood\"){\n        flowEnded(res);\n      } else if (st === \"cancelled\" || st === \"idle\"){\n        stopWatch();\n      }\n    }).catch(function(){ /* transient errors keep polling */ });\n  }, 1000);\n}\nfunction pollQr(){\n  api(\"/api/qr_status\", {}).then(function(res){\n    if (res.state === \"done\"){ showDone(); return; }\n    if (res.state === \"awaiting_2fa\"){\n      stopQrPoll();\n      needPassword = true;\n      $(\"qrState\").textContent = \"已扫码，这个账号有二级密码\";\n      show(\"请在上面的二级密码框填写后，点「提交登录」。\");\n      watchState();\n      return;\n    }\n    if (!res.ok){ flowEnded(res); return; }\n    if (res.image_b64 && res.image_b64 !== lastQrImage){\n      lastQrImage = res.image_b64;\n      $(\"qrImg\").src = \"data:image/png;base64,\" + res.image_b64;\n      $(\"qrState\").textContent = \"等待扫码…\";\n    }\n  }).catch(function(e){ show(e.message); stopQrPoll(); });\n}\n$(\"sendBtn\").onclick = function(){\n  show(\"正在发送验证码…\");\n  api(\"/api/start\", {phone: $(\"phone\").value, name: $(\"name\").value}).then(function(res){\n    if (!res.ok){ show(res.detail || res.error || \"登记失败\"); return; }\n    if (res.resumed && res.state === \"code_sent\"){\n      show(\"验证码已发送：填好验证码（有二级密码的一并填），点「提交登录」。\");\n      return;\n    }\n    if (res.resumed && res.state === \"code_invalid\"){\n      show(\"验证码不对或已过期，请重新输入后点「提交登录」。\");\n      return;\n    }\n    if (res.resumed && res.state === \"awaiting_2fa\"){\n      needPassword = true;\n      show(\"这个账号有二级密码，请填写二级密码后点「提交登录」。\");\n      return;\n    }\n    if (res.resumed && res.state === \"password_invalid\"){\n      needPassword = true;\n      show(\"二级密码不对，请重新填写后点「提交登录」。\");\n      return;\n    }\n    if (res.resumed && res.state === \"code_received\"){\n      show(\"正在登录…\");\n      watchState();\n      return;\n    }\n    show(\"验证码发送中…\");\n    watchState();\n  }).catch(function(e){ show(e.message); });\n};\n$(\"resendBtn\").onclick = function(){\n  api(\"/api/send_code\", {}).then(function(res){\n    if (!res.ok){ show(res.detail || res.error || \"发送失败\"); return; }\n    needPassword = false;\n    $(\"code\").value = \"\";\n    show(\"验证码重新发送中…\");\n    watchState();\n  }).catch(function(e){ show(e.message); });\n};\n$(\"submitBtn\").onclick = function(){\n  if (needPassword){\n    api(\"/api/submit_password\", {password: $(\"password\").value}).then(function(res){\n      if (!res.ok){ show(res.detail || res.error || \"提交失败\"); return; }\n      show(\"正在验证…\");\n      watchState();\n    }).catch(function(e){ show(e.message); });\n    return;\n  }\n  if (flowKind === \"qr\"){\n    show(\"先扫码，扫完如果账号有二级密码，这里会提示你填。\");\n    return;\n  }\n  api(\"/api/submit_code\", {code: $(\"code\").value, password: $(\"password\").value}).then(function(res){\n    if (!res.ok){ show(res.detail || res.error || \"提交失败\"); return; }\n    show(\"正在登录…\");\n    watchState();\n  }).catch(function(e){ show(e.message); });\n};\n$(\"qrBtn\").onclick = function(){\n  api(\"/api/qr_start\", {phone: $(\"phone\").value, name: $(\"name\").value}).then(function(res){\n    if (!res.ok){ show(res.detail || res.error || \"二维码生成失败\"); return; }\n    flowKind = \"qr\";\n    lastQrImage = null;\n    $(\"qrImg\").removeAttribute(\"src\");\n    $(\"qrView\").classList.remove(\"hidden\");\n    $(\"qrState\").textContent = \"二维码生成中…\";\n    show(\"\");\n    stopQrPoll();\n    qrTimer = setInterval(pollQr, 3000);\n    pollQr();\n  }).catch(function(e){ show(e.message); });\n};\n$(\"cancelBtn\").onclick = function(){\n  stopQrPoll(); stopWatch();\n  api(\"/api/cancel\", {}).then(function(){\n    $(\"qrView\").classList.add(\"hidden\");\n    $(\"smsBox\").classList.remove(\"hidden\"); $(\"qrBox\").classList.remove(\"hidden\");\n    needPassword = false; flowKind = \"sms\";\n    show(\"已取消添加。\");\n  }).catch(function(e){ show(e.message); });\n};\ndocument.addEventListener(\"touchstart\",function(e){if(!e.target.closest(\"input,select,textarea,button\")){if(document.activeElement)document.activeElement.blur();}},{passive:true});\n(function init(){\n  var tg = window.Telegram && Telegram.WebApp;\n  if (tg) tg.ready();\n  fetch(\"/api/auth\", {method: \"POST\", headers: {\"Content-Type\": \"application/json\"},\n    body: JSON.stringify({init_data: tg ? tg.initData : \"\"})}).then(function(r){\n      if (!r.ok) throw new Error(\"auth\");\n      return r.json();\n    }).then(function(res){\n      session = res.session;\n      $(\"main\").classList.remove(\"hidden\");\n    }).catch(function(){\n      $(\"authFail\").classList.remove(\"hidden\");\n    });\n})();\n</script>\n</body>\n</html>\n"


# ---------------------------------------------------------------------------
# Pure helpers (ported from worker.js)
# ---------------------------------------------------------------------------

def _now_ms():
    return int(time.time() * 1000)


def _now_s():
    return int(time.time())


def _iso_now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _iso_from_ms(ms):
    return datetime.fromtimestamp(int(ms) / 1000.0, tz=timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _ms_from_iso(s):
    if not s:
        return None
    try:
        txt = str(s).strip()
        if txt.endswith("Z"):
            txt = txt[:-1] + "+00:00"
        dt = datetime.fromisoformat(txt)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except Exception:
        return None


def _js_round(x):
    """JavaScript Math.round: halves round toward +infinity."""
    return math.floor(x + 0.5)


def _js_number(s):
    """JavaScript Number(s) for the command parsers; NaN -> None."""
    if s is None:
        return None
    txt = str(s).strip()
    if not txt:
        return None
    if not re.fullmatch(r"[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?", txt):
        return None
    try:
        return float(txt)
    except ValueError:
        return None


_DURATION_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhdSMHD]?)\s*$")


def _parse_duration_seconds(text, default_unit):
    """Shared duration parser: '300' / '300s' / '5m' / '1h' / '1d' ->
    seconds (float), or None when unparsable. A bare number uses
    default_unit; the unit is case-insensitive; surrounding spaces
    are allowed. Same rules as the panel's parse_duration_to_seconds."""
    if text is None:
        return None
    m = _DURATION_RE.match(str(text))
    if not m:
        return None
    try:
        value = float(m.group(1))
    except ValueError:
        return None
    unit = (m.group(2) or default_unit).lower()
    mult = {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]
    seconds = value * mult
    if seconds < 0:
        return None
    return seconds


def parse_duration_to_seconds(text):
    """'300' / '300s' / '5m' / '1h' / '1d' -> seconds (int), or None
    when unparsable. A bare number defaults to seconds; the unit is
    case-insensitive. Same rules as the panel's parse_duration_to_seconds."""
    seconds = _parse_duration_seconds(text, "s")
    if seconds is None or seconds != int(seconds):
        return None
    return int(seconds)


def parse_duration_to_minutes(text):
    """'60' / '60m' / '1h' / '90s' -> minutes (int), or None when
    unparsable. A bare number defaults to minutes; the unit is
    case-insensitive. Seconds are rounded UP to whole minutes, so a
    pause or sustain is never shorter than the duration asked for."""
    seconds = _parse_duration_seconds(text, "m")
    if seconds is None:
        return None
    return math.ceil(seconds / 60)


def _looks_like_duration(s):
    """A token that starts like a duration ('5x', '1h30m', '-5m') but
    failed to parse — the caller should answer with usage instead of
    treating it as an account name."""
    if s is None:
        return False
    t = str(s).strip()
    return bool(re.match(r"^[+-]?\d", t) and re.search(r"[a-zA-Z]", t))


def normalize_phone(s):
    """Digits-only phone (5-15 digits) or None. Accepts +, spaces,
    dashes, parentheses, dots and a leading 00 prefix; anything else
    (letters etc.) rejects instead of being silently stripped."""
    if s is None:
        return None
    d = re.sub(r"[\s().+-]", "", str(s).strip())
    if d.startswith("00"):
        d = d[2:]
    if not re.fullmatch(r"\d+", d or ""):
        return None
    return d if 5 <= len(d) <= 15 else None


normalizePhone = normalize_phone


def display_phone(p):
    d = normalize_phone(p)
    return "+" + d if d else str(p or "")


displayPhone = display_phone


def account_label(a):
    if not a:
        return "未知账号"
    phone = a.get("phone") or ""
    tail = phone[-4:] if phone else "????"
    name = a.get("name") or ""
    if name == "主账号":  # legacy seed label: show tail only
        name = ""
    return f"{name}（尾号 {tail}）" if name else f"尾号 {tail}"


accountLabel = account_label


def fmt_time(iso):
    """ISO UTC -> 'MM-DD HH:mm' in SGT (+08). Tolerates a suffix."""
    if not iso:
        return "?"
    try:
        d = datetime.fromisoformat(str(iso)[:19] + "+00:00")
    except ValueError:
        return str(iso)
    sgt = d.timestamp() + 8 * 3600
    dt = datetime.fromtimestamp(sgt, tz=timezone.utc)
    return f"{dt.month:02d}-{dt.day:02d} {dt.hour:02d}:{dt.minute:02d}"


fmtTime = fmt_time


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(s: str) -> bytes:
    b64 = s.replace("-", "+").replace("_", "/")
    return base64.b64decode(b64 + "=" * ((4 - len(b64) % 4) % 4))


def fmt_session(s):
    dev = (s.get("device") or "?") + (" · " + s["platform"] if s.get("platform") and s.get("platform") != "?" else "")
    icon = "📱" if re.search(r"iphone|ipad|android", s.get("device") or "", re.I) else "🖥️"
    place = " ".join([x for x in (s.get("country"), s.get("region")) if x and x != "?"])
    lines = [f"{icon} {dev} · {s.get('app') or '?'}"]
    meta = []
    if place:
        meta.append(place)
    if s.get("created"):
        meta.append("登录 " + fmt_time(s["created"]))
    if s.get("active"):
        meta.append("活跃 " + fmt_time(s["active"]))
    if meta:
        lines.append(" · ".join(meta))
    if s.get("current"):
        lines.append("（监控本身）")
    return "\n".join(lines)


def describe_pending(item):
    place = " ".join([x for x in (item.get("country"), item.get("region")) if x and x != "?"])
    lines = [f"{item.get('device') or '?'} · {item.get('app') or '?'}"]
    if place:
        lines.append(place)
    if item.get("ip") and item.get("ip") != "?":
        lines.append("IP " + item["ip"])
    if item.get("created"):
        lines.append("创建 " + fmt_time(item["created"]))
    return "\n".join(lines)


def _not_triggered_text(t):
    return bool(re.search(r"未执行|未开始|中断|失败|^异常|已过期", str(t or "")))


def code_triggered(f):
    if f.get("triggered") is True:
        return True
    if f.get("triggered") is False:
        return False
    if not f.get("outcome"):
        return False
    return not _not_triggered_text(f["outcome"])


def twofa_triggered(f):
    if f.get("twofa_triggered") is True:
        return True
    if f.get("twofa_triggered") is False:
        return False
    if not f.get("twofa_outcome"):
        return False
    return not _not_triggered_text(f["twofa_outcome"])


def short_twofa_outcome(f):
    o = f.get("twofa_outcome") or ""
    if re.search(r"不需要二级密码|未设二级密码", o):
        return "未触发（账号未设二级密码）"
    if twofa_triggered(f) or re.search(r"已触发限制", o):
        return "已触发"
    if not o or o == "未执行":
        return "未触发"
    return o


def frozen_line(f, loop=False):
    if not f:
        return "循环保护中" if loop else "未冻结"
    if f.get("broken"):
        return "已冻结（记录损坏）"
    rec = fmt_time(f.get("expected_recovery_at"))
    rec_text = "循环保护中" if loop else f"预计恢复：{rec}"
    ct = code_triggered(f)
    tt = twofa_triggered(f)
    mode = f.get("mode") or ""
    if mode == "2fa":
        line = f"Flood保护已触发，{rec_text}" if tt else "Flood保护未触发"
    elif mode == "code":
        line = f"验证码已冻结，{rec_text}" if ct else "验证码冻结未触发"
    elif mode == "both":
        if ct and tt:
            line = f"验证码 + Flood保护已触发，{rec_text}"
        elif ct:
            line = f"验证码已冻结，{rec_text}；Flood保护未触发"
        elif tt:
            line = f"Flood保护已触发，{rec_text}；验证码冻结未触发"
        else:
            line = "验证码 + Flood保护均未触发"
    else:
        line = f"已冻结，{rec_text}"
    rec_ms = _ms_from_iso(f.get("expected_recovery_at"))
    if not loop and rec_ms is not None and _now_ms() > rec_ms and (ct or tt):
        line += "（已过预计恢复时间）"
    if f.get("twofa_outcome") and re.search(r"不需要二级密码|未设二级密码", f["twofa_outcome"]):
        line += "；账号未设二级密码"
    if not ct and f.get("outcome"):
        line += f"；验证码：{f['outcome']}"
    return line


def sustain_line(s):
    if not s:
        return "已关闭"
    if s.get("mode") == "loop":
        return f"已开启，每 {s.get('minutes')} 分钟触发一次（循环），下次 {fmt_time(s.get('trigger_at'))} 触发"
    if s.get("mode") == "count":
        return f"已开启，每 {s.get('minutes')} 分钟触发一次（还剩 {s.get('remaining')} 次，共 {s.get('total')} 次），下次 {fmt_time(s.get('trigger_at'))} 触发"
    return f"已开启，{fmt_time(s.get('trigger_at'))} 触发（{s.get('minutes')} 分钟）"


def sustain_picker_keyboard(phone, s):
    if not s:
        return {"inline_keyboard": [[
            {"text": f"{m // 60} 小时" if m >= 60 else f"{m} 分钟",
             "callback_data": f"sustain_flood_on:{m}:{phone}"}
            for m in SUSTAIN_DURATIONS
        ]]}
    return {"inline_keyboard": [
        [
            {"text": "🔁 循环", "callback_data": f"sustain_mode:loop:{phone}"},
            {"text": "🔢 选择次数", "callback_data": f"sustain_mode:count:{phone}"},
        ],
        [{"text": "❌ 关闭", "callback_data": f"sustain_flood_off:{phone}"}],
    ]}


def sustain_count_keyboard(phone):
    return {"inline_keyboard": [
        [{"text": f"{n} 次", "callback_data": f"sustain_count:{n}:{phone}"} for n in (1, 3, 5, 10)],
        [{"text": "❌ 关闭", "callback_data": f"sustain_flood_off:{phone}"}],
    ]}


def choice_text(accounts):
    return "有多个账号，请指定一个：\n" + "\n".join(
        f"· {account_label(a)} — {display_phone(a.get('phone'))}" for a in accounts)


def account_choice_keyboard(accounts, build_cmd):
    rows = []
    for a in accounts:
        data = "cmd:" + build_cmd(a)
        if len(data.encode("utf-8")) > 64:
            continue
        rows.append([{"text": f"{account_label(a)} · {display_phone(a.get('phone'))}",
                      "callback_data": data}])
    return {"inline_keyboard": rows} if rows else None


def estimate_hours_for_count(n):
    if n <= 3:
        return 1
    if n == 4:
        return 6
    return 24


def is_paused(settings):
    pu = settings.get("pause_until") if settings else None
    return pu == -1 or (isinstance(pu, (int, float)) and not isinstance(pu, bool) and pu > _now_ms())


def pause_line(settings):
    if not is_paused(settings):
        return ""
    if settings.get("pause_until") == -1:
        return "⏸ 已暂停保护（手动恢复前不自动处理）"
    return f"⏸ 已暂停保护，{fmt_time(_iso_from_ms(settings['pause_until']))} 自动恢复"


def prune_alert_lines(text):
    cutoff = _now_ms() - ALERT_RETENTION_MS
    out = []
    for line in str(text or "").split("\n"):
        if not line.strip():
            continue
        m = re.search(r"\[([^\]]+)\]", line)
        t = None
        if m:
            t = _ms_from_iso(m.group(1))
        if t is None or t >= cutoff:
            out.append(line)
    return "\n".join(out)


def reformat_old_line(line):
    def _repl(m):
        return fmt_time(m.group(0))
    line = re.sub(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z", _repl, line)
    return line.replace("（预计恢复时间见记录）", "")


async def _maybe_await(value):
    if asyncio.iscoroutine(value) or hasattr(value, "__await__"):
        return await value
    return value


def _parse_json_list(raw):
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, list) else []
    except Exception:
        return []


# ---------------------------------------------------------------------------
# Bot API transport (stdlib only)
# ---------------------------------------------------------------------------

_API_BASE = "https://api.telegram.org/bot"


class BotApi:
    """Minimal Telegram Bot API client.

    ``call(method, params)`` POSTs JSON and returns the parsed response
    body as a dict (``{"ok": False, ...}`` on transport/API failure —
    it never raises for a failed call, mirroring the Worker's
    sendMessage which only logs fetch errors). Tests inject a fake
    object with the same ``call`` surface; no network happens there.
    """

    def __init__(self, token, timeout=30):
        self.token = token
        self.timeout = timeout

    async def call(self, method: str, params: dict) -> dict:
        def _do():
            url = f"{_API_BASE}{self.token}/{method}"
            body = json.dumps(params or {}).encode("utf-8")
            req = urllib.request.Request(url, data=body, method="POST",
                                         headers={"Content-Type": "application/json"})
            http_timeout = 65 if method == "getUpdates" else self.timeout
            try:
                with tg_proxy.urlopen(req, timeout=http_timeout) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                try:
                    return json.loads(e.read().decode("utf-8"))
                except Exception:
                    return {"ok": False, "error_code": e.code, "description": str(e)}
            except Exception as e:  # network down, bad token shape, ...
                return {"ok": False, "description": str(e)}

        return await asyncio.to_thread(_do)

    async def upload(self, method: str, fields: dict, files: dict) -> dict:
        """Multipart POST for sendPhoto etc. files: {name: (filename, bytes, mime)}."""
        def _do():
            boundary = "----tgguardian" + _b64url_encode(hashlib.sha256(str(time.time()).encode()).digest()[:12])
            parts = []
            for k, v in (fields or {}).items():
                parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{ v}\r\n".encode())
            for k, (fname, data, mime) in (files or {}).items():
                parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"; filename=\"{fname}\"\r\nContent-Type: {mime}\r\n\r\n".encode() + data + b"\r\n")
            parts.append(f"--{boundary}--\r\n".encode())
            body = b"".join(parts)
            req = urllib.request.Request(
                f"{_API_BASE}{self.token}/{method}", data=body, method="POST",
                headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
            try:
                with tg_proxy.urlopen(req, timeout=self.timeout) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                try:
                    return json.loads(e.read().decode("utf-8"))
                except Exception:
                    return {"ok": False, "error_code": e.code, "description": str(e)}
            except Exception as e:
                return {"ok": False, "description": str(e)}

        return await asyncio.to_thread(_do)


def _result(body):
    """Full response body -> result object (or None), like the Worker."""
    if not isinstance(body, dict):
        return None
    if "ok" in body:
        return body.get("result") if body.get("ok") else None
    return body.get("result")


# ---------------------------------------------------------------------------
# State adapter: domain helpers when present, raw KV-layout keys otherwise
# ---------------------------------------------------------------------------

def _acct_key(phone, key):
    return f"acct:{phone}:{key}" if phone else key


class _Store:
    """Thin adapter over the injected state object.

    When the state is a real ``guardian_state.LocalState``, the
    module-level domain helpers in ``guardian_state`` are used
    (``get_accounts(state)``, ``get_settings(state, phone)`` ... —
    they take the state as their first argument and mirror the
    Worker helpers, including the step-2 fixes such as
    ``delete_account_data`` removing every ``acct:<phone>:`` key).
    Otherwise the adapter falls back to the raw string-key surface
    (``get``/``put``/``delete``/``cas``) on the Worker's KV key
    layout (``accounts``, ``onboard``, ``acct:<phone>:settings``,
    ``acct:<phone>:pending_index`` + ``pending:<hash>``,
    ``acct:<phone>:code_index`` + ``code:<id>``, ``code_frozen``,
    ``alerts``, ``sessions``, ``mtproto_heartbeat``, ``flood_probe``,
    ``flood_triggers``, ``sustain``, ``removed_accounts``,
    ``pending_removal``, ``onboard_result:<phone>``,
    ``onboard_qr:<phone>``, ``miniapp_rl:<phone>``).

    State calls may be sync or async; both are awaited-if-awaitable.
    ``cas`` comes in two shapes and both are supported: the
    LocalState form ``cas(key, fn)`` where ``fn(old)`` returns
    ``(new, result)`` or ``None`` to abort, and the stub form
    ``cas(key, expected, next)`` returning a bool. ``fn`` for the
    mutate helpers follows the Worker's mutateJsonValue protocol:
    fn(parsed) returns ``{"next": <raw string>, "result": ...}`` to
    write, ``{"next": None, "result": ...}`` to delete the key, or
    ``{"result": ...}`` (no ``next``) to abort without writing.
    """

    def __init__(self, state):
        self.s = state
        _ls = getattr(_guardian_state, "LocalState", None) if _guardian_state else None
        self._use_gs = bool(_ls is not None and isinstance(state, _ls))

    def _gs(self, name):
        """A guardian_state module helper, or None when the injected
        state is not a real LocalState."""
        if self._use_gs:
            return getattr(_guardian_state, name, None)
        return None

    # -- raw string-key surface -------------------------------------------
    async def raw_get(self, key):
        return await _maybe_await(self.s.get(key))

    async def raw_put(self, key, value):
        return await _maybe_await(self.s.put(key, value))

    async def raw_delete(self, key):
        delete = getattr(self.s, "delete", None)
        if delete is None:
            return await self.raw_put(key, None)
        return await _maybe_await(delete(key))

    async def _cas_once(self, key, expected, nxt):
        """One CAS attempt, either cas protocol. ``nxt=None`` deletes."""
        cas = getattr(self.s, "cas", None)
        if cas is None:
            return False
        try:
            return bool(await _maybe_await(cas(key, expected, nxt)))
        except TypeError:
            pass
        try:
            r = await _maybe_await(
                cas(key, lambda old: None if old != expected else (nxt, None)))
        except Exception:
            return False
        if isinstance(r, dict):
            return bool(r.get("ok")) and r.get("value") == nxt
        return False

    async def _cas_update(self, key, mutate, tries=8):
        for _ in range(tries):
            try:
                cur = await self.raw_get(key)
            except Exception:
                continue
            nxt = mutate(cur)
            if nxt is None:  # abort marker from the caller
                return {"ok": True, "changed": False, "value": cur}
            cas = getattr(self.s, "cas", None)
            if cas is None:
                try:
                    if nxt is False:
                        await self.raw_delete(key)
                    else:
                        await self.raw_put(key, nxt)
                    return {"ok": True, "changed": nxt != cur, "value": nxt}
                except Exception:
                    continue
            landed = await self._cas_once(key, cur, None if nxt is False else nxt)
            if landed:
                return {"ok": True, "changed": nxt != cur, "value": nxt}
        return {"ok": False, "changed": False, "value": None}

    def _mutate_json(self, key, parse, fn):
        """CAS read-modify-write of one whole value. Like the Worker's
        stateCasUpdate, fn(parsed) returns {"next": <raw string>,
        "result": ...} to write, {"next": None, ...} to delete the
        key, or {"result": ...} (no "next") to abort without writing.
        Callers that store JSON serialize the value themselves."""
        holder = {}

        def _mut(cur):
            out = fn(parse(cur))
            if not out or "next" not in out:
                holder["result"] = out.get("result") if out else None
                return None  # abort, no write
            holder["result"] = out.get("result")
            nxt = out["next"]
            if nxt is None:
                return False  # delete marker
            return nxt  # already the raw string to store

        return self._cas_update(key, _mut), holder

    async def mutate_json(self, key, parse, fn):
        coro, holder = self._mutate_json(key, parse, fn)
        r = await coro
        return {"ok": r["ok"], "result": holder.get("result")}

    # -- accounts ----------------------------------------------------------
    async def get_accounts(self):
        fn = self._gs("get_accounts")
        if fn is not None:
            return list(await _maybe_await(fn(self.s)) or [])
        raw = await self.raw_get("accounts")
        try:
            lst = json.loads(raw) if raw else []
        except Exception:
            return []
        return [a for a in lst if isinstance(a, dict) and a and normalize_phone(a.get("phone"))] if isinstance(lst, list) else []

    async def save_accounts(self, lst):
        fn = self._gs("save_accounts")
        if fn is not None:
            return await _maybe_await(fn(self.s, lst))
        return await self.raw_put("accounts", json.dumps(lst, ensure_ascii=False))

    def find_account(self, accounts, arg):
        if not arg:
            return None
        s = str(arg).strip()
        phone = normalize_phone(s)
        if phone:
            by_phone = next((a for a in accounts if a.get("phone") == phone), None)
            if by_phone:
                return by_phone
        by_name = next((a for a in accounts if a.get("name") and a.get("name") == s), None)
        if by_name:
            return by_name
        part = [a for a in accounts if a.get("name") and s in a["name"]]
        if len(part) == 1:
            return part[0]
        if re.fullmatch(r"\d{4,}", s or ""):
            tail = [a for a in accounts if (a.get("phone") or "").endswith(s)]
            if len(tail) == 1:
                return tail[0]
        return None

    async def resolve_account_arg(self, args, cmd=None, accounts=None):
        if accounts is None:
            accounts = await self.get_accounts()
        if not accounts:
            return {"none": True, "accounts": accounts}
        if not args:
            if len(accounts) == 1:
                return {"account": accounts[0], "accounts": accounts}
            return {"needChoice": True, "accounts": accounts}
        found = self.find_account(accounts, args[0]) or self.find_account(accounts, " ".join(args))
        if found:
            return {"account": found, "accounts": accounts}
        err = f"没找到账号「{' '.join(args)}」，发 /accounts 看看已有的账号。"
        if cmd and cmd in COMMAND_USAGE:
            err += "\n" + COMMAND_USAGE[cmd]
        return {"error": err, "accounts": accounts}

    async def resolve_view_targets(self, args, cmd=None, accounts=None):
        if accounts is None:
            accounts = await self.get_accounts()
        if not accounts:
            return {"none": True, "accounts": accounts}
        if not args:
            return {"targets": accounts, "accounts": accounts}
        found = self.find_account(accounts, args[0]) or self.find_account(accounts, " ".join(args))
        if found:
            return {"targets": [found], "accounts": accounts}
        err = f"没找到账号「{' '.join(args)}」，发 /accounts 看看已有的账号。"
        if cmd and cmd in COMMAND_USAGE:
            err += "\n" + COMMAND_USAGE[cmd]
        return {"error": err, "accounts": accounts}

    # -- settings ----------------------------------------------------------
    async def get_settings(self, phone):
        fn = self._gs("get_settings")
        if fn is not None:
            saved = await _maybe_await(fn(self.s, phone))
            return dict(saved) if isinstance(saved, dict) else dict(DEFAULT_SETTINGS)
        raw = await self.raw_get(_acct_key(phone, "settings"))
        if not raw:
            return dict(DEFAULT_SETTINGS)
        try:
            raw = json.loads(raw)
        except Exception:
            return dict(DEFAULT_SETTINGS)
        if not isinstance(raw, dict):
            return dict(DEFAULT_SETTINGS)
        out = dict(DEFAULT_SETTINGS)
        for k in ("auto_code_after", "auto_revoke_after"):
            try:
                v = float(raw.get(k))
            except (TypeError, ValueError):
                continue
            if math.isfinite(v) and 60 <= v <= 3600:
                out[k] = int(round(v))
        if isinstance(raw.get("alerts_enabled"), bool):
            out["alerts_enabled"] = raw["alerts_enabled"]
        try:
            pu = float(raw.get("pause_until"))
        except (TypeError, ValueError):
            pu = None
        if pu is not None and math.isfinite(pu) and (pu == -1 or pu >= 0):
            out["pause_until"] = int(round(pu))
        return out

    async def save_settings(self, phone, settings):
        fn = self._gs("save_settings")
        if fn is not None:
            return await _maybe_await(fn(self.s, phone, settings))
        return await self.raw_put(_acct_key(phone, "settings"), json.dumps(settings, ensure_ascii=False))

    # -- sustain -----------------------------------------------------------
    async def get_sustain(self, phone):
        fn = self._gs("get_sustain")
        if fn is not None:
            s = await _maybe_await(fn(self.s, phone))
            return s if isinstance(s, dict) and s.get("trigger_at") else None
        raw = await self.raw_get(_acct_key(phone, "sustain"))
        if not raw:
            return None
        try:
            s = json.loads(raw)
        except Exception:
            return None
        return s if isinstance(s, dict) and s.get("trigger_at") else None

    async def set_sustain(self, phone, minutes, mode="once", total=1):
        fn = self._gs("set_sustain")
        if fn is not None:
            s = await _maybe_await(fn(self.s, phone, minutes, mode, total))
            if isinstance(s, dict):
                return s
        now = _now_ms()
        s = {
            "trigger_at": _iso_from_ms(now + minutes * 60 * 1000),
            "set_at": _iso_from_ms(now),
            "minutes": minutes,
            "mode": mode,
            "remaining": None if mode == "loop" else total,
            "total": None if mode == "loop" else total,
        }
        await self.raw_put(_acct_key(phone, "sustain"), json.dumps(s, ensure_ascii=False))
        return s

    async def set_sustain_mode(self, phone, mode, total=1):
        fn = self._gs("set_sustain_mode")
        if fn is not None:
            s = await _maybe_await(fn(self.s, phone, mode, total))
            return s if isinstance(s, dict) else None
        s = await self.get_sustain(phone)
        if not s:
            return None
        s["mode"] = mode
        s["total"] = None if mode == "loop" else total
        s["remaining"] = None if mode == "loop" else total
        await self.raw_put(_acct_key(phone, "sustain"), json.dumps(s, ensure_ascii=False))
        return s

    async def clear_sustain(self, phone):
        fn = self._gs("clear_sustain")
        if fn is not None:
            return await _maybe_await(fn(self.s, phone))
        return await self.raw_delete(_acct_key(phone, "sustain"))

    # -- removed tombstones -------------------------------------------------
    async def get_removed(self):
        fn = self._gs("get_removed")
        if fn is not None:
            return list(await _maybe_await(fn(self.s)) or [])
        return _parse_json_list(await self.raw_get("removed_accounts"))

    async def add_removed(self, phone):
        fn = self._gs("add_removed")
        if fn is not None:
            return await _maybe_await(fn(self.s, phone))
        lst = _parse_json_list(await self.raw_get("removed_accounts"))
        norm = []
        for r in lst:
            if isinstance(r, str):
                r = {"phone": r, "at": 0}
            if isinstance(r, dict) and normalize_phone(r.get("phone")):
                norm.append(r)
        if not any(r.get("phone") == phone for r in norm):
            norm.append({"phone": phone, "at": _now_ms()})
            await self.raw_put("removed_accounts", json.dumps(norm, ensure_ascii=False))

    # -- alert log ----------------------------------------------------------
    # get_alerts keeps raw-string semantics: /logs renders the last 15
    # chronological lines itself, and /clear_alerts counts raw lines.
    # (guardian_state.get_alerts returns a newest-first list instead.)
    async def append_alert(self, phone, line):
        fn = self._gs("append_alert")
        if fn is not None:
            return await _maybe_await(fn(self.s, phone, line))
        await self.mutate_json(_acct_key(phone, "alerts"),
                               lambda raw: raw or "",
                               lambda prev: {"next": prune_alert_lines((prev + "\n" if prev else "") + line)})

    async def get_alerts(self, phone):
        return await self.raw_get(_acct_key(phone, "alerts")) or ""

    async def clear_alerts(self, phone):
        return await self.raw_put(_acct_key(phone, "alerts"), "")

    # -- pending devices / code events (index + item keys) ------------------
    async def _read_indexed(self, phone, index_key, prefix):
        raw_index = await self.raw_get(_acct_key(phone, index_key))
        if not raw_index:
            return []
        try:
            ids = json.loads(raw_index)
        except Exception:
            return []
        if not isinstance(ids, list):
            return []
        out = []
        for ident in ids:
            raw = await self.raw_get(_acct_key(phone, prefix + str(ident)))
            if not raw:
                continue
            try:
                out.append(json.loads(raw))
            except Exception:
                continue
        return out

    async def _save_indexed(self, phone, index_key, prefix, items, id_field):
        ids = [str(i.get(id_field)) for i in items]
        await self.raw_put(_acct_key(phone, index_key), json.dumps(ids, ensure_ascii=False))
        for item in items:
            await self.raw_put(_acct_key(phone, prefix + str(item.get(id_field))),
                               json.dumps(item, ensure_ascii=False))

    async def get_pending_list(self, phone):
        fn = self._gs("get_pending_list")
        if fn is not None:
            return list(await _maybe_await(fn(self.s, phone)) or [])
        return await self._read_indexed(phone, "pending_index", "pending:")

    async def save_pending_list(self, phone, items):
        fn = self._gs("save_pending_list")
        if fn is not None:
            return await _maybe_await(fn(self.s, phone, items))
        return await self._save_indexed(phone, "pending_index", "pending:", items, "hash")

    async def get_code_events(self, phone):
        fn = self._gs("get_code_events")
        if fn is not None:
            return list(await _maybe_await(fn(self.s, phone)) or [])
        return await self._read_indexed(phone, "code_index", "code:")

    async def save_code_events(self, phone, items):
        fn = self._gs("save_code_events")
        if fn is not None:
            return await _maybe_await(fn(self.s, phone, items))
        return await self._save_indexed(phone, "code_index", "code:", items, "id")

    async def mutate_indexed(self, phone, index_key, prefix, id_field, fn):
        """Worker mutatePendingList/mutateCodeEvents: fn(items) answers
        like mutateJsonValue; item payloads are written before the
        index CAS, up to 8 tries."""
        for _ in range(8):
            raw_index = await self.raw_get(_acct_key(phone, index_key))
            items = await self._read_indexed(phone, index_key, prefix)
            out = fn(items)
            if not out or "next" not in out:
                return {"ok": True, "result": out.get("result") if out else None}
            nxt = out["next"]
            for item in nxt:
                await self.raw_put(_acct_key(phone, prefix + str(item.get(id_field))),
                                   json.dumps(item, ensure_ascii=False))
            new_index = json.dumps([str(i.get(id_field)) for i in nxt], ensure_ascii=False)
            if await self._cas_once(_acct_key(phone, index_key), raw_index, new_index):
                return {"ok": True, "result": out.get("result")}
        return {"ok": False, "result": None}

    async def mutate_pending_list(self, phone, fn):
        gs_fn = self._gs("mutate_pending_list")
        if gs_fn is not None:
            r = await _maybe_await(gs_fn(self.s, phone, fn))
            return r if isinstance(r, dict) else {"ok": True, "result": None}
        return await self.mutate_indexed(phone, "pending_index", "pending:", "hash", fn)

    async def mutate_code_events(self, phone, fn):
        gs_fn = self._gs("mutate_code_events")
        if gs_fn is not None:
            r = await _maybe_await(gs_fn(self.s, phone, fn))
            return r if isinstance(r, dict) else {"ok": True, "result": None}
        return await self.mutate_indexed(phone, "code_index", "code:", "id", fn)

    # -- flood / sessions / heartbeat / probe ------------------------------
    async def get_frozen(self, phone):
        fn = self._gs("get_code_frozen")
        if fn is not None:
            return await _maybe_await(fn(self.s, phone))
        raw = await self.raw_get(_acct_key(phone, "code_frozen"))
        if not raw:
            return None
        try:
            return json.loads(raw)
        except Exception:
            return {"broken": True}

    async def put_frozen(self, phone, record):
        fn = self._gs("put_code_frozen")
        if fn is not None:
            return await _maybe_await(fn(self.s, phone, record))
        return await self.raw_put(_acct_key(phone, "code_frozen"), json.dumps(record, ensure_ascii=False))

    async def delete_frozen(self, phone):
        fn = self._gs("put_code_frozen")
        if fn is not None:
            return await _maybe_await(fn(self.s, phone, None))
        return await self.raw_delete(_acct_key(phone, "code_frozen"))

    async def get_flood_probe(self, phone):
        fn = self._gs("get_flood_probe")
        if fn is not None:
            return await _maybe_await(fn(self.s, phone))
        raw = await self.raw_get(_acct_key(phone, "flood_probe"))
        if not raw:
            return None
        try:
            return json.loads(raw)
        except Exception:
            return raw

    async def put_flood_probe(self, phone, record):
        fn = self._gs("put_flood_probe")
        if fn is not None:
            return await _maybe_await(fn(self.s, phone, record))
        return await self.raw_put(_acct_key(phone, "flood_probe"), json.dumps(record, ensure_ascii=False))

    async def get_sessions_raw(self, phone):
        return await self.raw_get(_acct_key(phone, "sessions"))

    async def get_heartbeat(self, phone):
        fn = self._gs("get_heartbeat")
        if fn is not None:
            return await _maybe_await(fn(self.s, phone))
        return await self.raw_get(_acct_key(phone, "mtproto_heartbeat"))

    # -- onboard ------------------------------------------------------------
    async def get_onboard(self):
        fn = self._gs("get_onboard_list")
        if fn is not None:
            return list(await _maybe_await(fn(self.s)) or [])
        return _parse_json_list(await self.raw_get("onboard"))

    async def save_onboard(self, lst):
        fn = self._gs("save_onboard_list")
        if fn is not None:
            return await _maybe_await(fn(self.s, lst))
        return await self.raw_put("onboard", json.dumps(lst, ensure_ascii=False))

    async def _get_prefixed_json(self, key):
        raw = await self.raw_get(key)
        if not raw:
            return None
        try:
            return json.loads(raw)
        except Exception:
            return None

    async def get_onboard_result(self, phone):
        fn = self._gs("get_onboard_result")
        if fn is not None:
            return await _maybe_await(fn(self.s, phone))
        return await self._get_prefixed_json(f"onboard_result:{phone}")

    async def put_onboard_result(self, phone, record):
        fn = self._gs("put_onboard_result")
        if fn is not None:
            return await _maybe_await(fn(self.s, phone, record))
        return await self.raw_put(f"onboard_result:{phone}", json.dumps(record, ensure_ascii=False))

    async def delete_onboard_result(self, phone):
        fn = self._gs("put_onboard_result")
        if fn is not None:
            return await _maybe_await(fn(self.s, phone, None))
        return await self.raw_delete(f"onboard_result:{phone}")

    async def get_onboard_qr(self, phone):
        fn = self._gs("get_onboard_qr")
        if fn is not None:
            return await _maybe_await(fn(self.s, phone))
        return await self._get_prefixed_json(f"onboard_qr:{phone}")

    async def delete_onboard_qr(self, phone):
        fn = self._gs("put_onboard_qr")
        if fn is not None:
            return await _maybe_await(fn(self.s, phone, None))
        return await self.raw_delete(f"onboard_qr:{phone}")

    async def put_onboard_qr(self, phone, record):
        fn = self._gs("put_onboard_qr")
        if fn is not None:
            png = record.get("image") if isinstance(record, dict) else record
            return await _maybe_await(fn(self.s, phone, png))
        return await self.raw_put(f"onboard_qr:{phone}", json.dumps(record, ensure_ascii=False))

    async def get_pending_removal(self):
        fn = self._gs("get_pending_removal")
        if fn is not None:
            return await _maybe_await(fn(self.s))
        raw = await self.raw_get("pending_removal")
        if not raw:
            return None
        try:
            return json.loads(raw)
        except Exception:
            return None

    async def put_pending_removal(self, record):
        fn = self._gs("set_pending_removal")
        if fn is not None:
            return await _maybe_await(fn(self.s, record))
        return await self.raw_put("pending_removal", json.dumps(record, ensure_ascii=False))

    async def delete_pending_removal(self):
        fn = self._gs("set_pending_removal")
        if fn is not None:
            return await _maybe_await(fn(self.s, None))
        return await self.raw_delete("pending_removal")


# ---------------------------------------------------------------------------
# Bot frontend
# ---------------------------------------------------------------------------

def normalize_miniapp_origin(v):
    """容错清洗 MINIAPP_ORIGIN：去空格引号、裸域名自动补 https://、去末尾斜杠。"""
    v = (v or "").strip().strip("\"'").strip().rstrip("/")
    if v and "://" not in v:
        v = "https://" + v
    return v


class Bot:
    """Telegram bot frontend running inside the panel process.

    ``token`` is the bot token, ``state`` a guardian_state.LocalState
    (or duck-typed equivalent), ``api`` a BotApi (or a fake with the
    same ``call`` surface), ``owner_id`` the owner's Telegram user id,
    ``wake`` the optional in-process wake callable (see module
    docstring), ``miniapp_origin`` the public origin the Mini App
    page is served from ("" -> relative "/miniapp").
    """

    def __init__(self, token, state, api, owner_id, wake=None, miniapp_origin="", panel_admins_path=None):
        self.token = token
        self.panel_admins_path = panel_admins_path or os.path.join(os.path.dirname(os.path.abspath(__file__)), "sessions", "panel_admins.json")
        self.store = _Store(state)
        self.state = state
        self.api = api
        self.owner_id = owner_id
        self.wake = wake
        self.miniapp_origin = normalize_miniapp_origin(miniapp_origin)
        self.offset = None
        self.last_poll_ok = None
        self.last_poll_error = None
        self._poll_backoff = 1.0
        self.panel_account_exists = None  # callable(phone)->bool，面板会话是否存在

        # One-time cleanup (2026-12-12): /test went away with the
        # Cloudflare KV era; drop the kv_test probe key it left in
        # the state, if any. No-op when the key is absent.
        try:
            _delete = getattr(state, "delete", None)
            if _delete is not None:
                _delete("kv_test")
        except Exception:  # noqa: BLE001 - cleanup must never break startup
            pass

    # -- wake ---------------------------------------------------------------
    def _wake(self, order=""):
        """Invoke the injected wake callable (no-op when None).

        ``order`` is the Worker wake-up order string; "" is a bare
        wake-up (state changed, no order to carry). Never raises:
        a failing wake must not break the command that triggered it.
        """
        if self.wake is None:
            return
        try:
            result = self.wake(order)
            if asyncio.iscoroutine(result) or hasattr(result, "__await__"):
                asyncio.ensure_future(result)
        except Exception as e:
            logger.warning("wake failed: %s", e)

    # -- low-level sends -----------------------------------------------------
    def miniapp_url(self):
        if self.miniapp_origin:
            return self.miniapp_origin.rstrip("/") + "/miniapp"
        return "/miniapp"

    def miniapp_panel_url(self):
        # Mini App panel entry (GET /app): the full panel inside
        # Telegram, gated by TGID (see main.py panel admins).
        if self.miniapp_origin:
            return self.miniapp_origin.rstrip("/") + "/app"
        return "/app"

    def main_keyboard(self):
        return {"inline_keyboard": [
            [{"text": "🌊 持续Flood保护", "callback_data": "cmd:/sustain_flood_on"}],
            [{"text": "📊 状态", "callback_data": "cmd:/status"}, {"text": "📱 设备", "callback_data": "cmd:/devices"}],
            [{"text": "📋 告警", "callback_data": "cmd:/logs"}, {"text": "👥 账号", "callback_data": "cmd:/accounts"}],
            [{"text": "➕ 添加账号", "web_app": {"url": self.miniapp_url()}}, {"text": "📱 打开面板", "web_app": {"url": self.miniapp_panel_url()}}],
            [{"text": "❓ 帮助", "callback_data": "cmd:/help"}],
        ]}

    async def send_message(self, chat_id, text, with_keyboard=False, custom_keyboard=None):
        """Send a text message. Returns the Telegram message id on
        success (the panel-side decision path needs it to edit the
        alert to the verdict later; step-2 Amendment 5), True when
        the API answered without one, False on failure. Callers only
        ever used the truthiness, so the id is a compatible change."""
        payload = {"chat_id": chat_id, "text": text}
        kb = custom_keyboard if custom_keyboard is not None else (self.main_keyboard() if with_keyboard else None)
        if kb is not None:
            payload["reply_markup"] = kb
        try:
            resp = await self.api.call("sendMessage", payload)
            result = resp.get("result") if isinstance(resp, dict) else None
            if isinstance(result, dict) and isinstance(result.get("message_id"), int):
                return result["message_id"]
            return True
        except Exception as e:
            logger.warning("sendMessage error: %s", e)
            return False

    async def edit_message(self, chat_id, message_id, text):
        try:
            await self.api.call("editMessageText", {"chat_id": chat_id, "message_id": message_id, "text": text})
        except Exception as e:
            logger.warning("editMessage error: %s", e)

    async def answer_callback(self, callback_query_id, text=""):
        try:
            await self.api.call("answerCallbackQuery", {"callback_query_id": callback_query_id, "text": text or ""})
        except Exception as e:
            logger.warning("answerCallback error: %s", e)

    async def send_photo(self, chat_id, png_bytes, caption=None):
        """sendPhoto (QR / images). Kept for the guardian's QR path;
        the Worker itself never sent photos."""
        fields = {"chat_id": str(chat_id)}
        if caption:
            fields["caption"] = caption
        try:
            await self.api.upload("sendPhoto", fields, {"photo": ("qr.png", png_bytes, "image/png")})
            return True
        except Exception as e:
            logger.warning("sendPhoto error: %s", e)
            return False

    async def get_me(self):
        return _result(await self.api.call("getMe", {}))

    async def get_webhook_info(self):
        try:
            body = await self.api.call("getWebhookInfo", {})
        except Exception as e:
            logger.warning("getWebhookInfo error: %s", e)
            return None
        return _result(body)

    async def ensure_menu(self):
        """setMyCommands (+ stale-scope cleanup + menu button).
        Best-effort like the Worker: failures are logged, never raised."""
        calls = [
            ("deleteMyCommands", {"scope": {"type": "all_private_chats"}}),
            ("deleteMyCommands", {"scope": {"type": "chat", "chat_id": int(self.owner_id)}}),
            ("setMyCommands", {"commands": BOT_COMMANDS}),
            ("setChatMenuButton", {"menu_button": {"type": "web_app", "text": "打开面板", "web_app": {"url": self.miniapp_panel_url()}}}),
        ]
        for method, payload in calls:
            try:
                data = await self.api.call(method, payload)
                if not isinstance(data, dict) or not data.get("ok"):
                    logger.warning("ensureMenu %s failed: %s", method, data)
            except Exception as e:
                logger.warning("ensureMenu %s error: %s", method, e)

    def is_owner(self, from_id):
        return str(from_id) == str(self.owner_id)

    def panel_admin_scope(self, tgid):
        """授权 scope ("own"/"all") for a TGID, else None.

        Reads sessions/panel_admins.json fresh on every call (managed
        by the dashboard 授权管理 section) so scope changes apply at
        once. Legacy plain-TGID entries mean "all". The owner is
        always "all". Missing/corrupt file -> None."""
        try:
            want = int(tgid)
        except (TypeError, ValueError):
            return None
        if not want:
            return None
        if self.is_owner(want):
            return "all"
        try:
            with open(self.panel_admins_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception:
            return None
        if not isinstance(data, list):
            return None
        for x in data:
            scope = "all"
            if isinstance(x, dict):
                scope = str(x.get("scope", "own") or "own").strip().lower()
                if scope not in ("own", "all"):
                    scope = "own"
                x = x.get("tgid")
            try:
                if int(x) == want:
                    return scope
            except (TypeError, ValueError):
                continue
        return None

    def is_panel_admin(self, tgid):
        """True if tgid is authorized in 授权管理 (any scope)."""
        return self.panel_admin_scope(tgid) is not None

    def is_admin(self, from_id):
        """Owner or an authorized TGID. Authorized users use the bot
        within their scope ("own" = only accounts they added);
        managing authorization stays owner/password-only in the
        web panel."""
        return self.is_owner(from_id) or self.is_panel_admin(from_id)

    def _added_by_by_phone(self):
        """{phone digits: added_by TGID} from the panel account metas
        (same sessions dir as panel_admins.json). Accounts without a
        meta or without added_by count as owner-added (0)."""
        out = {}
        sessions_dir = os.path.dirname(os.path.abspath(self.panel_admins_path))
        try:
            names = os.listdir(sessions_dir)
        except OSError:
            return out
        for name in names:
            if not name.endswith(".meta.json"):
                continue
            try:
                with open(os.path.join(sessions_dir, name), "r",
                          encoding="utf-8") as fh:
                    meta = json.load(fh)
            except Exception:
                continue
            if not isinstance(meta, dict):
                continue
            digits = re.sub(r"\D", "", str(meta.get("phone", "") or ""))
            if not digits:
                continue
            try:
                out[digits] = int(meta.get("added_by") or 0)
            except (TypeError, ValueError):
                out[digits] = 0
        return out

    def _account_order(self):
        """Saved dashboard drag-sort order (phone digits) from the
        panel's sessions/account_order.json, [] when
        absent/unreadable. The file holds independent dashboard /
        guard orders; the bot follows the dashboard one. A legacy
        plain-list file still reads as that order."""
        sessions_dir = os.path.dirname(os.path.abspath(self.panel_admins_path))
        try:
            with open(os.path.join(sessions_dir, "account_order.json"),
                      "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception:
            return []
        if isinstance(data, dict):
            data = data.get("dashboard")
        if not isinstance(data, list):
            return []
        out = []
        for item in data:
            digits = re.sub(r"\D", "", str(item or ""))
            if digits and digits not in out:
                out.append(digits)
        return out

    def visible_accounts(self, from_id, accounts):
        """Filter guardian accounts to the caller's 授权 scope, in the
        panel's saved dashboard drag-sort order (unlisted accounts
        keep registry order after the listed ones)."""
        scope = self.panel_admin_scope(from_id)
        if scope == "all":
            visible = list(accounts)
        elif scope != "own":
            return []
        else:
            added_by = self._added_by_by_phone()
            try:
                want = int(from_id)
            except (TypeError, ValueError):
                return []
            visible = [a for a in accounts
                       if added_by.get(re.sub(r"\D", "", str(a.get("phone", "") or "")), 0) == want]
        order = self._account_order()
        if not order:
            return visible
        rank = {ph: i for i, ph in enumerate(order)}

        def key(a):
            ph = re.sub(r"\D", "", str(a.get("phone", "") or ""))
            return (0, rank[ph]) if ph in rank else (1, 0)

        return sorted(visible, key=key)

    def phone_visible_to(self, from_id, phone):
        scope = self.panel_admin_scope(from_id)
        if scope == "all":
            return True
        if scope != "own":
            return False
        digits = re.sub(r"\D", "", str(phone or ""))
        try:
            return self._added_by_by_phone().get(digits, 0) == int(from_id)
        except (TypeError, ValueError):
            return False

    async def _visible_guard_accounts(self, from_id):
        return self.visible_accounts(from_id, await self.store.get_accounts())

    # -- shared state reads ---------------------------------------------------
    async def account_summary(self, acct):
        phone = acct.get("phone")
        settings = await self.store.get_settings(phone)
        pending = await self.store.get_pending_list(phone)
        open_dev = [p for p in pending if p.get("status") == "pending"]
        code_events = await self.store.get_code_events(phone)
        open_code = [c for c in code_events if c.get("status") == "pending"]
        frozen = await self.store.get_frozen(phone)
        sustain_rec = await self.store.get_sustain(phone)
        hb = await self.store.get_heartbeat(phone)
        hb_ms = _ms_from_iso(hb) if hb else None
        hb_age_min = int(round((_now_ms() - hb_ms) / 60000)) if hb_ms is not None else None
        sessions_raw = await self.store.get_sessions_raw(phone)
        session_count = None
        if sessions_raw:
            try:
                arr = json.loads(sessions_raw)
                if isinstance(arr, list):
                    session_count = len(arr)
            except Exception:
                session_count = None
        return {
            "acct": acct, "settings": settings,
            "guardSec": settings["auto_code_after"],
            "revokeSec": settings["auto_revoke_after"],
            "open": open_dev, "openCode": open_code, "frozen": frozen,
            "sustainLoop": bool(sustain_rec and sustain_rec.get("mode") == "loop"),
            "hb": hb, "hbAgeMin": hb_age_min,
            "sessionCount": session_count, "sessionsRaw": sessions_raw,
        }

    async def account_label_for(self, phone):
        accounts = await self.store.get_accounts()
        acct = next((a for a in accounts if a.get("phone") == phone), None)
        return account_label(acct or {"phone": phone, "name": ""})

    async def clear_flood_if_active(self, phone, notify=True, guard_recent=True):
        raw = await self.store.raw_get(_acct_key(phone, "code_frozen"))
        if not raw:
            return False
        if guard_recent:
            try:
                rec = json.loads(raw)
                frozen_ms = _ms_from_iso(rec.get("frozen_at")) if rec else None
                if frozen_ms is not None and _now_ms() - frozen_ms < FLOOD_RECENT_MS:
                    return False
            except Exception:
                pass
        await self.store.delete_frozen(phone)
        label = await self.account_label_for(phone)
        await self.store.append_alert(phone, f"[{_iso_now()}] Flood保护已恢复")
        if notify:
            await self.send_message(self.owner_id, f"✅ TG Guardian【{label}】：Flood保护已恢复。")
        return True

    async def delete_account_data(self, phone):
        gs_fn = self.store._gs("delete_account_data")
        if gs_fn is not None:
            # Step-2 fix vs the Worker: removes every acct:<phone>: key,
            # including sustain / flood_triggers / flood_probe(_result).
            return await _maybe_await(gs_fn(self.state, phone))
        pending = await self.store.get_pending_list(phone)
        for p in pending:
            await self.store.raw_delete(_acct_key(phone, "pending:" + str(p.get("hash"))))
        codes = await self.store.get_code_events(phone)
        for c in codes:
            await self.store.raw_delete(_acct_key(phone, "code:" + str(c.get("id"))))
        for key in ("pending_index", "code_index", "code_frozen", "alerts",
                    "sessions", "mtproto_heartbeat", "settings", "session_string"):
            await self.store.raw_delete(_acct_key(phone, key))

    async def migrate_account_data(self, old_phone, new_phone):
        gs_fn = self.store._gs("migrate_account_data")
        if gs_fn is not None:
            # Moves every key under the old prefix (broader than the
            # Worker's fixed list); the count it returns counts all of them.
            return await _maybe_await(gs_fn(self.state, old_phone, new_phone))
        fixed = ["pending_index", "code_index", "code_frozen", "alerts", "sessions",
                 "mtproto_heartbeat", "settings", "flood_probe", "flood_triggers",
                 "sustain", "session_string"]
        moved = 0
        pending = await self.store.get_pending_list(old_phone)
        for p in pending:
            raw = await self.store.raw_get(_acct_key(old_phone, "pending:" + str(p.get("hash"))))
            if raw is not None:
                await self.store.raw_put(_acct_key(new_phone, "pending:" + str(p.get("hash"))), raw)
                moved += 1
        codes = await self.store.get_code_events(old_phone)
        for c in codes:
            raw = await self.store.raw_get(_acct_key(old_phone, "code:" + str(c.get("id"))))
            if raw is not None:
                await self.store.raw_put(_acct_key(new_phone, "code:" + str(c.get("id"))), raw)
                moved += 1
        for key in fixed:
            raw = await self.store.raw_get(_acct_key(old_phone, key))
            if raw is not None:
                await self.store.raw_put(_acct_key(new_phone, key), raw)
                moved += 1
        for p in pending:
            await self.store.raw_delete(_acct_key(old_phone, "pending:" + str(p.get("hash"))))
        for c in codes:
            await self.store.raw_delete(_acct_key(old_phone, "code:" + str(c.get("id"))))
        for key in fixed:
            await self.store.raw_delete(_acct_key(old_phone, key))
        return moved

    async def send_choice_prompt(self, chat_id, accounts, usage, build_cmd):
        kb = account_choice_keyboard(accounts, build_cmd)
        text = choice_text(accounts) + "\n用法：" + usage
        if kb:
            return await self.send_message(chat_id, text, False, kb)
        return await self.send_message(chat_id, text, True)

    # -- decision callbacks ----------------------------------------------------
    async def handle_code_decision(self, cb, kind, phone, ident):
        events = await self.store.get_code_events(phone)
        item = next((c for c in events if str(c.get("id")) == str(ident)), None)
        answer_text = ("已同意这次登录" if kind == "allow" else
                       "已拒绝，正在冻结二级密码")
        await self.answer_callback(cb.get("id"), answer_text)
        chat_id = cb.get("message", {}).get("chat", {}).get("id")
        if not item:
            return await self.send_message(chat_id, "⚠️ 没找到这条验证码记录，可能已处理或已过期。")
        if item.get("status") != "pending":
            done = ("已同意" if item.get("status") == "allow" else
                    "已拒绝·冻结二级密码" if item.get("status") in ("deny_2fa", "deny") else "已处理")
            return await self.send_message(chat_id, f"这条验证码请求已经是「{done}」状态，不用重复操作。")
        decided_at = _iso_now()
        await self.store.mutate_code_events(phone, lambda lst: (
            {"next": [dict(c, status=kind, decided_at=decided_at)
                      if str(c.get("id")) == str(ident) and c.get("status") == "pending" else c
                      for c in lst], "result": {}}
            if any(str(c.get("id")) == str(ident) and c.get("status") == "pending" for c in lst)
            else {"result": {}}))
        verdict = ("✅ 已同意这次登录请求" if kind == "allow" else
                   "🔒 已拒绝，监控端正在处理，过程中会再收到验证码消息忽略即可。")
        label = await self.account_label_for(phone)
        await self.edit_message(chat_id, cb.get("message", {}).get("message_id"),
                                f"⚠️ TG Guardian【{label}】：有人正在请求登录验证码！\n\n{verdict}")
        if kind != "allow":
            await self.send_message(chat_id, "正在冻结二级密码，完成后会通知你预计恢复时间。")

    async def handle_decision(self, cb, kind, phone, hash_str):
        pending = await self.store.get_pending_list(phone)
        item = next((p for p in pending if str(p.get("hash")) == str(hash_str)), None)
        await self.answer_callback(cb.get("id"), "已放行该设备" if kind == "allow" else "已安排注销该设备")
        chat_id = cb.get("message", {}).get("chat", {}).get("id")
        if not item:
            return await self.send_message(chat_id, "⚠️ 没找到这条待确认记录，可能已处理或已过期。")
        if item.get("status") != "pending":
            return await self.send_message(
                chat_id, f"这条记录已经是「{'已放行' if item.get('status') == 'allow' else '已注销'}」状态，不用重复操作。")
        decided_at = _iso_now()
        await self.store.mutate_pending_list(phone, lambda lst: (
            {"next": [dict(p, status=kind, decided_at=decided_at)
                      if str(p.get("hash")) == str(hash_str) and p.get("status") == "pending" else p
                      for p in lst], "result": {}}
            if any(str(p.get("hash")) == str(hash_str) and p.get("status") == "pending" for p in lst)
            else {"result": {}}))
        verdict = "✅ 已放行" if kind == "allow" else "⛔ 已注销"
        label = await self.account_label_for(phone)
        await self.edit_message(chat_id, cb.get("message", {}).get("message_id"),
                                f"🚨 TG Guardian【{label}】：新设备登录\n\n{describe_pending(item)}\n\n{verdict}")
        if kind == "revoke":
            await self.send_message(chat_id, "正在注销该设备，监控端确认后会再通知。")

    # -- commands ---------------------------------------------------------------
    async def run_command(self, chat_id, from_id, raw_text, origin=""):
        text = (raw_text or "").strip()
        parts = text.split()
        # The Worker's parse: first whitespace-token, lowercased, @botname suffix stripped.
        cmd = ""
        if parts:
            cmd = parts[0].lower()
            if "@" in cmd:
                cmd = cmd[:cmd.index("@")]
        args = parts[1:]

        if not self.is_admin(from_id):
            return await self.send_message(chat_id, "⛔ 这个机器人只接受管理员指令。")

        if cmd == "/start":
            accounts = await self._visible_guard_accounts(from_id)
            if not accounts:
                return await self.send_message(chat_id, START_NO_ACCOUNTS, True)
            paused = 0
            dev = 0
            code = 0
            for acct in accounts:
                summary = await self.account_summary(acct)
                if is_paused(summary["settings"]):
                    paused += 1
                dev += len(summary["open"])
                code += len(summary["openCode"])
            paused_note = f"（{paused} 个已暂停）" if paused else ""
            pending = f"新设备 {dev} · 验证码 {code}" if (dev + code) else "无"
            return await self.send_message(
                chat_id,
                f"✅ TG Guardian 已启动，监控正在运行。\n\n🛡️ 受保护账号：{len(accounts)} 个{paused_note}\n🚨 待处理：{pending}\n\n发 /help 看全部指令。",
                True)
        if cmd == "/help":
            return await self.send_message(chat_id, HELP_TEXT, True)
        if cmd == "/usage":
            return await self.send_message(chat_id, USAGE_TEXT, True)
        if cmd == "/ping":
            return await self.send_message(chat_id, "🏓 在线。面板、长轮询、本地存储都正常。")

        if cmd == "/accounts":
            accounts = await self._visible_guard_accounts(from_id)
            onboard = await self.store.get_onboard()
            if self.panel_admin_scope(from_id) == "own":
                onboard = [o for o in onboard
                           if int(o.get("added_by") or 0) == int(from_id)]
            if not accounts and not onboard:
                return await self.send_message(chat_id, "👥 还没有账号。\n点下面的「➕ 添加账号」按钮添加第一个账号。", True)
            out = "👥 账号列表\n\n"
            for acct in accounts:
                s = await self.account_summary(acct)
                if s["hb"]:
                    hb_line = (f"心跳正常（{s['hbAgeMin']} 分钟前）" if s["hbAgeMin"] is not None and s["hbAgeMin"] <= 120
                               else f"⚠️ 心跳超时（上次 {fmt_time(s['hb'])}）")
                else:
                    hb_line = "❌ 没有心跳"
                out += (f"{account_label(acct)} — {display_phone(acct.get('phone'))}\n"
                        f"  设备：{str(s['sessionCount']) + ' 个' if s['sessionCount'] is not None else '未知'} · {hb_line}\n"
                        f"  待确认：新设备 {len(s['open'])} 个，验证码请求 {len(s['openCode'])} 个\n"
                        f"  Flood：{frozen_line(s['frozen'], s['sustainLoop'])}\n"
                        + (f"  保护：{pause_line(s['settings'])}\n" if pause_line(s['settings']) else "") + "\n")
            if onboard:
                out += "⏳ 正在添加：\n"
                state_text = {
                    "pending_send": "正在发验证码…",
                    "choose_method": "等你选登录方式（短信/扫码）",
                    "qr_pending": "扫码登录中，等你扫码",
                    "code_sent": "验证码已发出，等你在添加页面填写",
                    "code_received": "验证码已收到，正在登录…",
                    "code_invalid": "验证码不对，等你在添加页面重填",
                    "awaiting_2fa": "需要二级密码，等你在添加页面填写",
                    "password_received": "二级密码已收到，正在验证…",
                    "password_invalid": "二级密码不对，等你在添加页面重填",
                    "send_failed": "验证码发送失败",
                    "flood": "请求验证码太频繁，被限流",
                    "cancelled": "正在取消…",
                }
                for o in onboard:
                    out += (f"· {display_phone(o.get('phone'))}"
                            f"{'（' + o['name'] + '）' if o.get('name') else ''}：{state_text.get(o.get('state'), o.get('state'))}\n")
            return await self.send_message(chat_id, out, True)
        if cmd == "/remove_account":
            phone = normalize_phone(args[0]) if args else None
            if not phone:
                return await self.send_message(
                    chat_id,
                    "用法：/remove_account <手机号>\n删除会清掉这个账号的全部记录（待确认、冻结记录、告警、设置），监控端也会删掉它的会话文件。",
                    True)
            accounts = await self._visible_guard_accounts(from_id)
            acct = next((a for a in accounts if a.get("phone") == phone), None)
            if not acct:
                return await self.send_message(chat_id, f"没找到账号 {display_phone(phone)}，发 /accounts 看看已有的账号。\n{COMMAND_USAGE['/remove_account']}", True)
            if len(args) < 2 or args[1] != "确认":
                await self.store.put_pending_removal({"phone": phone, "at": _now_ms()})
                return await self.send_message(
                    chat_id,
                    f"确定要删除账号 {account_label(acct)}（{display_phone(phone)}）吗？\n"
                    "⚠️ 删除后，这个账号已记录的状态（设置、冻结记录、告警、快照、会话备份）全部清掉，监控端也会删掉会话文件；重新添加后，新会话 24 小时内不能注销其他设备。\n\n"
                    f"确认删除请再发一次：/remove_account {display_phone(phone)} 确认", True)
            pend = await self.store.get_pending_removal()
            if not pend or pend.get("phone") != phone or _now_ms() - pend.get("at", 0) > 5 * 60 * 1000:
                return await self.send_message(chat_id, "确认已过期，请重新发 /remove_account <手机号> 再确认一次。", True)
            await self.store.delete_pending_removal()
            await self.delete_account_data(phone)
            accounts = await self.store.get_accounts()
            await self.store.save_accounts([a for a in accounts if a.get("phone") != phone])
            await self.store.add_removed(phone)
            self._wake("")
            return await self.send_message(
                chat_id, f"✅ 已删除账号 {account_label(acct)}（{display_phone(phone)}）的全部记录，监控端会随后删掉它的会话文件。", True)

        if cmd in ("/status", "/check"):
            res = await self.store.resolve_view_targets(args, cmd, accounts=await self._visible_guard_accounts(from_id))
            if res.get("none"):
                return await self.send_message(chat_id, "👥 还没有账号。点下面的「➕ 添加账号」按钮添加第一个账号。", True)
            if res.get("error"):
                return await self.send_message(chat_id, res["error"], True)
            targets = res["targets"]
            out = ("🛡️ TG Guardian " + "整体状态" + "\n\n"
                   "管理机器人：在线 ✅\n"
                   "长轮询：运行中 ✅\n"
                   "本地存储：正常 ✅\n")
            for acct in targets:
                s = await self.account_summary(acct)
                if s["hb"]:
                    hb_line = (fmt_time(s["hb"]) if s["hbAgeMin"] is not None and s["hbAgeMin"] <= 120
                               else f"⚠️ 超时（上次 {fmt_time(s['hb'])}）")
                else:
                    hb_line = "未知（监控未上报心跳）"
                out += (f"\n【{account_label(acct)}】\n"
                        f"MTProto 监控心跳：{hb_line}\n"
                        f"设备快照：{str(s['sessionCount']) + ' 个已确认设备' if s['sessionCount'] is not None else '（快照在服务器本地）'}\n"
                        f"待确认的新设备：{str(len(s['open'])) + f' 个，{s['revokeSec']} 秒内没回复会自动注销' if s['open'] else '无'}\n"
                        f"待确认的验证码请求：{str(len(s['openCode'])) + f' 个，{s['guardSec']} 秒内没回复会自动冻结二级密码' if s['openCode'] else '无'}\n"
                        f"登录功能：{frozen_line(s['frozen'], s['sustainLoop'])}\n"
                        f"异常告警：{'开 ✅' if s['settings']['alerts_enabled'] else '关（只自动处理，不弹窗）'}\n"
                        + (f"保护状态：{pause_line(s['settings'])}\n" if pause_line(s['settings']) else ""))
            if len(targets) == 1:
                s = await self.account_summary(targets[0])
                out += f"\n新设备登录时先发告警，{s['revokeSec']} 秒内没回复自动注销，不用手动盯着。"
            return await self.send_message(chat_id, out, True)
        if cmd in ("/devices", "/sessions", "/list"):
            res = await self.store.resolve_view_targets(args, cmd, accounts=await self._visible_guard_accounts(from_id))
            if res.get("none"):
                return await self.send_message(chat_id, "👥 还没有账号。点下面的「➕ 添加账号」按钮添加第一个账号。", True)
            if res.get("error"):
                return await self.send_message(chat_id, res["error"], True)
            targets = res["targets"]
            out = ""
            for acct in targets:
                s = await self.account_summary(acct)
                out += f"📱 【{account_label(acct)}】已登录设备\n\n"
                if s["open"]:
                    out += f"⚠️ 待确认的新设备（{s['revokeSec']} 秒内没回复会自动注销）：\n\n"
                    for p in s["open"]:
                        out += describe_pending(p) + "\n\n"
                if s["sessionsRaw"]:
                    rendered = None
                    try:
                        arr = json.loads(s["sessionsRaw"])
                        if isinstance(arr, list) and arr:
                            rendered = "\n\n".join(f"{i + 1}. {fmt_session(x)}" for i, x in enumerate(arr))
                    except Exception:
                        pass
                    out += f"已确认设备快照：\n{rendered or s['sessionsRaw']}\n\n"
                elif not s["open"]:
                    out += ("MTProto 监控端还没有把设备快照同步到 KV。\n"
                            "监控本身每 5 分钟检查一次，基线已保存在服务器上；有新设备登录时会立即通过本机器人告警。\n"
                            "也可以在 Telegram 设置 → 设备里直接查看当前登录设备。\n\n")
            return await self.send_message(chat_id, out.strip(), True)
        if cmd in ("/logs", "/alerts"):
            res = await self.store.resolve_view_targets(args, cmd, accounts=await self._visible_guard_accounts(from_id))
            if res.get("none"):
                return await self.send_message(chat_id, "👥 还没有账号。点下面的「➕ 添加账号」按钮添加第一个账号。", True)
            if res.get("error"):
                return await self.send_message(chat_id, res["error"], True)
            targets = res["targets"]
            out = ""
            for acct in targets:
                logs = await self.store.get_alerts(acct.get("phone"))
                out += f"📋 【{account_label(acct)}】最近告警（保留 30 天）\n\n"
                if not logs:
                    out += "最近没有告警记录。\n\n"
                    continue
                lines = [reformat_old_line(l) for l in prune_alert_lines(logs).split("\n") if l.strip()][-15:]
                out += "\n".join(lines) + "\n\n"
            return await self.send_message(chat_id, out.strip(), True)
        if cmd == "/sustain_flood_on":
            minutes = None
            minutes_arg = None
            rest = []
            for a in args:
                if minutes is None:
                    parsed = parse_duration_to_minutes(a)
                    if parsed is not None:
                        minutes = parsed
                        minutes_arg = a
                        continue
                    if _looks_like_duration(a):
                        # 像时长但解析失败（比如 5x、1h30m）：回用法，不当成账号。
                        return await self.send_message(chat_id, COMMAND_USAGE[cmd], True)
                rest.append(a)
            res = await self.store.resolve_account_arg(rest, cmd, accounts=await self._visible_guard_accounts(from_id))
            if res.get("none"):
                return await self.send_message(chat_id, "👥 还没有账号。点下面的「➕ 添加账号」按钮添加第一个账号。", True)
            if res.get("error"):
                return await self.send_message(chat_id, res["error"], True)
            if res.get("needChoice"):
                return await self.send_choice_prompt(
                    chat_id, res["accounts"], f"{cmd} [分钟] <手机号或名字>",
                    lambda a: f"{cmd} {minutes_arg} {a.get('phone')}" if minutes_arg else f"{cmd} {a.get('phone')}")
            acct = res.get("account") or res["accounts"][0]
            if not minutes_arg:
                s = await self.store.get_sustain(acct.get("phone"))
                state = f"持续Flood保护：{sustain_line(s)}" if s else "持续Flood保护：已关闭"
                hint = ("选一个模式：循环是每隔设定时间触发一次不停，选择次数是触发指定次数后停止。"
                        if s else "选一个时间，到时间自动触发一次 Flood 保护（默认 30 分钟）。")
                return await self.send_message(
                    chat_id, f"🌊 持续Flood保护\n\n【{account_label(acct)}】\n{state}\n\n{hint}",
                    True, sustain_picker_keyboard(acct.get("phone"), s))
            if minutes < 1 or minutes > SUSTAIN_MAX_MIN:
                return await self.send_message(chat_id, f"⏰ 时间要在 1–{SUSTAIN_MAX_MIN} 分钟之间（默认 30 分钟）。\n{COMMAND_USAGE[cmd]}", True)
            s = await self.store.set_sustain(acct.get("phone"), minutes)
            self._wake("")
            return await self.send_message(
                chat_id,
                f"✅ 持续Flood保护已开启【{account_label(acct)}】\n{minutes} 分钟后（{fmt_time(s['trigger_at'])}）自动触发一次 Flood 保护。\n\n下面可以改成循环（每隔 {minutes} 分钟触发一次不停）或指定次数；不选就是只触发一次，到时间自动关闭；随时用 /sustain_flood_off [账号] 取消。",
                True, sustain_picker_keyboard(acct.get("phone"), s))
        if cmd == "/sustain_flood_off":
            res = await self.store.resolve_account_arg(args, cmd, accounts=await self._visible_guard_accounts(from_id))
            if res.get("none"):
                return await self.send_message(chat_id, "👥 还没有账号。点下面的「➕ 添加账号」按钮添加第一个账号。", True)
            if res.get("error"):
                return await self.send_message(chat_id, res["error"], True)
            if res.get("needChoice"):
                return await self.send_choice_prompt(
                    chat_id, res["accounts"], f"{cmd} <手机号或名字>",
                    lambda a: f"{cmd} {a.get('phone')}")
            acct = res.get("account") or res["accounts"][0]
            await self.store.clear_sustain(acct.get("phone"))
            self._wake("")
            return await self.send_message(chat_id, f"✅ 持续Flood保护已关闭【{account_label(acct)}】", True)
        if cmd == "/rename_account":
            if not args:
                return await self.send_message(chat_id, "用法：/rename_account [手机号或名字] <新名字>\n例如：/rename_account 0968 小号", True)
            new_name = args[-1].strip()
            if not new_name or len(new_name) > 20 or re.fullmatch(r"\d+", new_name):
                return await self.send_message(chat_id, "新名字不能为空、不要超过 20 个字、不能是纯数字。\n用法：/rename_account [手机号或名字] <新名字>", True)
            res = await self.store.resolve_account_arg(args[:-1], cmd, accounts=await self._visible_guard_accounts(from_id))
            if res.get("none"):
                return await self.send_message(chat_id, "👥 还没有账号。点下面的「➕ 添加账号」按钮添加第一个账号。", True)
            if res.get("error"):
                return await self.send_message(chat_id, res["error"], True)
            if res.get("needChoice"):
                return await self.send_choice_prompt(
                    chat_id, res["accounts"], f"{cmd} <手机号或名字> <新名字>",
                    lambda a: f"{cmd} {a.get('phone')} {new_name}")
            acct = res.get("account") or res["accounts"][0]
            accounts = await self.store.get_accounts()
            clash = next((a for a in accounts if a.get("phone") != acct.get("phone") and a.get("name") and a.get("name") == new_name), None)
            if clash:
                if self.phone_visible_to(from_id, clash.get("phone")):
                    return await self.send_message(chat_id, f"「{new_name}」已经被【{account_label(clash)}】用了，换一个名字吧。", True)
                return await self.send_message(chat_id, f"「{new_name}」已经被占用了，换一个名字吧。", True)
            target = next((a for a in accounts if a.get("phone") == acct.get("phone")), None)
            if not target:
                return await self.send_message(chat_id, "账号找不到了，发 /accounts 看看。", True)
            old_label = account_label(target)
            target["name"] = new_name
            await self.store.save_accounts(accounts)
            self._wake("")
            return await self.send_message(chat_id, f"✅ 已改名：【{old_label}】→【{new_name}（尾号 {target['phone'][-4:]}）】", True)
        if cmd == "/change_phone":
            old_phone = normalize_phone(args[0]) if len(args) > 0 else None
            new_phone = normalize_phone(args[1]) if len(args) > 1 else None
            if not old_phone or not new_phone:
                return await self.send_message(
                    chat_id,
                    "用法：/change_phone <旧手机号> <新手机号>\n你在 Telegram 里换了号码之后，把 TG Guardian 里这个账号的记录从旧号码迁到新号码。",
                    True)
            if old_phone == new_phone:
                return await self.send_message(chat_id, "旧号码和新号码一样，不用改。", True)
            accounts = await self._visible_guard_accounts(from_id)
            acct = next((a for a in accounts if a.get("phone") == old_phone), None)
            if not acct:
                return await self.send_message(chat_id, f"没找到账号 {display_phone(old_phone)}，发 /accounts 看看已有的账号。\n{COMMAND_USAGE['/change_phone']}", True)
            if next((a for a in await self.store.get_accounts() if a.get("phone") == new_phone), None):
                return await self.send_message(chat_id, "新号码已经是一个已注册账号了，不能迁过去。", True)
            moved = await self.migrate_account_data(old_phone, new_phone)
            accounts = await self.store.get_accounts()
            rec = next((a for a in accounts if a.get("phone") == old_phone), None)
            if rec and not next((a for a in accounts if a.get("phone") == new_phone), None):
                rec["phone"] = new_phone
                await self.store.save_accounts(accounts)
            acct = dict(acct, phone=new_phone)
            self._wake("")
            return await self.send_message(
                chat_id,
                f"✅ 已把账号【{account_label(acct)}】的记录从 {display_phone(old_phone)} 迁到 {display_phone(new_phone)}（共 {moved} 条）。",
                True)

        if cmd == "/login_guard":
            res = await self.store.resolve_account_arg(args, cmd, accounts=await self._visible_guard_accounts(from_id))
            if res.get("none"):
                return await self.send_message(chat_id, "👥 还没有账号。点下面的「➕ 添加账号」按钮添加第一个账号。", True)
            if res.get("error"):
                return await self.send_message(chat_id, res["error"], True)
            if res.get("needChoice"):
                return await self.send_choice_prompt(
                    chat_id, res["accounts"], f"{cmd} <手机号或名字>",
                    lambda a: f"{cmd} {a.get('phone')}")
            targets = [res["account"]] if res.get("account") else res["accounts"]
            out = "🛡️ 反登录防护状态\n"
            for acct in targets:
                s = await self.account_summary(acct)
                sustain = await self.store.get_sustain(acct.get("phone"))
                out += (f"\n【{account_label(acct)}】\n"
                        f"验证码自动保护：{s['guardSec']} 秒无回复 → 自动冻结二级密码\n"
                        f"新设备自动注销：{s['revokeSec']} 秒无回复 → 自动注销\n"
                        f"异常告警：{'开 ✅' if s['settings']['alerts_enabled'] else '关（只自动处理，不弹窗）'}\n"
                        + (f"保护状态：{pause_line(s['settings'])}\n" if pause_line(s['settings']) else "")
                        + f"待确认的新设备：{str(len(s['open'])) + ' 个' if s['open'] else '无'}\n"
                        f"待确认的验证码请求：{str(len(s['openCode'])) + ' 个' if s['openCode'] else '无'}\n"
                        f"Flood 状态：{frozen_line(s['frozen'], s['sustainLoop'])}\n"
                        f"持续Flood保护：{sustain_line(sustain)}\n")
            out += "\n改时间：/set_guard <秒> [账号] 改自动冻结时间，/set_revoke <秒> [账号] 改自动注销时间（60–3600 秒，改完马上生效）。"
            return await self.send_message(chat_id, out, True)
        if cmd == "/flood_status":
            res = await self.store.resolve_account_arg(args, cmd, accounts=await self._visible_guard_accounts(from_id))
            if res.get("none"):
                return await self.send_message(chat_id, "👥 还没有账号。点下面的「➕ 添加账号」按钮添加第一个账号。", True)
            if res.get("error"):
                return await self.send_message(chat_id, res["error"], True)
            if res.get("needChoice"):
                return await self.send_choice_prompt(
                    chat_id, res["accounts"], f"{cmd} <手机号或名字>",
                    lambda a: f"{cmd} {a.get('phone')}")
            targets = [res["account"]] if res.get("account") else res["accounts"]
            out = "🌊 Flood 状态\n"
            any_flood = False
            for acct in targets:
                f = await self.store.get_frozen(acct.get("phone"))
                s = await self.account_summary(acct)
                if not f and not s["openCode"]:
                    continue
                any_flood = True
                out += f"\n【{account_label(acct)}】\n"
                if f and not f.get("broken"):
                    rec = f.get("expected_recovery_at") or ""
                    rec_ms = _ms_from_iso(rec) if rec else None
                    in_window = rec_ms is not None and _now_ms() < rec_ms
                    ct = code_triggered(f)
                    tt = twofa_triggered(f)
                    mode = f.get("mode")
                    what = ("Flood保护" if mode == "2fa" else "验证码冻结" if mode == "code"
                            else "验证码冻结 + Flood保护" if mode == "both" else "冻结")
                    out += (f"最近一次保护：{what}\n"
                            f"触发时间：{fmt_time(f.get('frozen_at'))}\n"
                            + (f"触发次数（24 小时内）：第 {f['flood_count']} 次\n" if f.get("flood_count") else "")
                            + ((f"预计恢复：{fmt_time(rec) if rec else '未知'}\n"
                                f"当前状态：{'限制中（恢复时间未知）' if not rec else '限制中' if in_window else '已过预计恢复时间'}\n")
                               if (ct or tt) else "当前状态：未触发限制\n")
                            + f"验证码输错：{f.get('attempts') or 0} 次\n"
                            + (f"Flood保护：{short_twofa_outcome(f)}。\n" if f.get("twofa_outcome") else "")
                            + (f"结果：{f['outcome']}\n" if f.get("outcome") else ""))
                elif f:
                    out += "冻结记录损坏，读不出来。\n"
                if s["openCode"]:
                    out += f"待确认的验证码请求：{len(s['openCode'])} 个（超时会自动冻结二级密码）。\n"
            if not any_flood:
                out += "\n没有已记录的 Flood，也没有待确认的验证码请求。"
            else:
                out += "\n恢复时间按 24 小时内触发次数估算（前 3 次 1 小时，第 4 次 6 小时，第 5 次起 24 小时）；已登录的设备不受影响。"
            return await self.send_message(chat_id, out, True)
        if cmd == "/security_check":
            res = await self.store.resolve_view_targets(args, cmd, accounts=await self._visible_guard_accounts(from_id))
            if res.get("none"):
                return await self.send_message(chat_id, "👥 还没有账号。点下面的「➕ 添加账号」按钮添加第一个账号。", True)
            if res.get("error"):
                return await self.send_message(chat_id, res["error"], True)
            targets = res["targets"]
            # Polling mode: no webhook is expected. A non-empty
            # webhook URL here would conflict with polling, so it is
            # a real anomaly; an empty one is the healthy state.
            wh = await self.get_webhook_info()
            if wh:
                url = wh.get("url") or ""
                wh_line = "轮询模式 ✅（本机直连）" if not url else f"⚠️ Webhook 未清除：{url}（与轮询冲突）"
            else:
                wh_line = "轮询模式 ✅（本机直连）"
            wh_pending = f"（积压 {wh['pending_update_count']} 条未处理更新）" if wh and wh.get("pending_update_count") else ""
            out = ("🔍 防护系统检查\n\n"
                   "管理机器人：在线 ✅\n"
                   f"Webhook：{wh_line}{wh_pending}\n"
                   "本地存储：正常 ✅\n")
            for acct in targets:
                s = await self.account_summary(acct)
                if s["hb"]:
                    hb_line = (f"✅ 正常（{fmt_time(s['hb'])}，{s['hbAgeMin']} 分钟前）" if s["hbAgeMin"] is not None and s["hbAgeMin"] <= 120
                               else f"⚠️ 超过 2 小时没上报（上次 {fmt_time(s['hb'])}）")
                else:
                    hb_line = "❌ 未知（监控未上报心跳）"
                out += (f"\n【{account_label(acct)}】\n"
                        f"MTProto 监控心跳：{hb_line}\n"
                        f"设备快照：{str(s['sessionCount']) + ' 个已确认设备' if s['sessionCount'] is not None else '未知（快照在服务器本地）'}\n"
                        f"待确认：新设备 {len(s['open'])} 个，验证码请求 {len(s['openCode'])} 个\n"
                        f"Flood 记录：{'有（/flood_status 看详情）' if s['frozen'] else '无'}\n"
                        f"异常告警：{'开 ✅' if s['settings']['alerts_enabled'] else '关'}\n"
                        + (f"保护状态：{pause_line(s['settings'])}\n" if pause_line(s['settings']) else ""))
            out += "\n这是防护系统自己的检查。账号本身的二级密码、恢复邮箱机器人看不到，请在 Telegram 设置 → 隐私 → 两步验证里自己确认。"
            return await self.send_message(chat_id, out, True)
        if cmd in ("/alert_on", "/alert_off"):
            res = await self.store.resolve_account_arg(args, cmd, accounts=await self._visible_guard_accounts(from_id))
            if res.get("none"):
                return await self.send_message(chat_id, "👥 还没有账号。点下面的「➕ 添加账号」按钮添加第一个账号。", True)
            if res.get("error"):
                return await self.send_message(chat_id, res["error"], True)
            if res.get("needChoice"):
                return await self.send_choice_prompt(
                    chat_id, res["accounts"], f"{cmd} <手机号或名字>",
                    lambda a: f"{cmd} {a.get('phone')}")
            settings = await self.store.get_settings(res["account"].get("phone"))
            settings["alerts_enabled"] = cmd == "/alert_on"
            await self.store.save_settings(res["account"].get("phone"), settings)
            if settings["alerts_enabled"]:
                return await self.send_message(chat_id, f"✅ 账号【{account_label(res['account'])}】告警已开启。", True)
            return await self.send_message(
                chat_id,
                f"🔕 账号【{account_label(res['account'])}】告警已关闭：不再弹窗，超时仍会自动处理，结果仍会通知你。\n\n想重新开启：/alert_on {display_phone(res['account'].get('phone'))}",
                True)
        if cmd == "/pause_guard":
            accounts = await self._visible_guard_accounts(from_id)
            if not accounts:
                return await self.send_message(chat_id, "👥 还没有账号。点下面的「➕ 添加账号」按钮添加第一个账号。", True)
            usage = COMMAND_USAGE["/pause_guard"]
            targets = accounts
            minutes = None
            if len(args) == 1:
                found = self.store.find_account(accounts, args[0])
                if found:
                    targets = [found]
                else:
                    parsed = parse_duration_to_minutes(args[0])
                    if parsed is not None:
                        minutes = parsed
                    elif _looks_like_duration(args[0]):
                        return await self.send_message(chat_id, usage, True)
                    else:
                        return await self.send_message(chat_id, f"没找到账号「{args[0]}」，发 /accounts 看看已有的账号。\n{usage}", True)
            elif len(args) == 2:
                found = self.store.find_account(accounts, args[0])
                if not found:
                    return await self.send_message(chat_id, f"没找到账号「{args[0]}」，发 /accounts 看看已有的账号。\n{usage}", True)
                targets = [found]
                parsed = parse_duration_to_minutes(args[1])
                if parsed is None:
                    return await self.send_message(chat_id, usage, True)
                minutes = parsed
            elif len(args) > 2:
                return await self.send_message(chat_id, usage, True)
            if minutes is not None and (minutes < 1 or minutes > 10080):
                return await self.send_message(chat_id, "分钟数要在 1–10080 之间（最长 7 天）。不填分钟就是一直暂停，手动 /resume_guard 恢复。\n" + usage, True)
            pause_until = -1 if minutes is None else _now_ms() + minutes * 60000
            for acct in targets:
                settings = await self.store.get_settings(acct.get("phone"))
                settings["pause_until"] = pause_until
                await self.store.save_settings(acct.get("phone"), settings)
            self._wake("")
            who = f"账号【{account_label(targets[0])}】" if len(targets) == 1 else "所有账号"
            when = ("手动恢复前不自动处理" if minutes is None
                    else f"{minutes} 分钟（{fmt_time(_iso_from_ms(pause_until))} 自动恢复）")
            return await self.send_message(
                chat_id,
                f"⏸ 已暂停{who}的保护：{when}。\n暂停期间不再自动注销/冻结，告警照常发，按钮手动点照常生效。\n恢复：/resume_guard{' ' + display_phone(targets[0].get('phone')) if len(targets) == 1 else ''}",
                True)
        if cmd == "/resume_guard":
            accounts = await self._visible_guard_accounts(from_id)
            if not accounts:
                return await self.send_message(chat_id, "👥 还没有账号。点下面的「➕ 添加账号」按钮添加第一个账号。", True)
            targets = accounts
            if args:
                found = self.store.find_account(accounts, args[0]) or self.store.find_account(accounts, " ".join(args))
                if not found:
                    return await self.send_message(chat_id, f"没找到账号「{' '.join(args)}」，发 /accounts 看看已有的账号。\n{COMMAND_USAGE['/resume_guard']}", True)
                targets = [found]
            for acct in targets:
                settings = await self.store.get_settings(acct.get("phone"))
                settings["pause_until"] = 0
                await self.store.save_settings(acct.get("phone"), settings)
            self._wake("")
            who = f"账号【{account_label(targets[0])}】" if len(targets) == 1 else "所有账号"
            return await self.send_message(chat_id, f"▶️ 已恢复{who}的保护。", True)
        if cmd in ("/clear_alerts", "/clear_logs"):
            res = await self.store.resolve_account_arg(args, cmd, accounts=await self._visible_guard_accounts(from_id))
            if res.get("none"):
                return await self.send_message(chat_id, "👥 还没有账号。点下面的「➕ 添加账号」按钮添加第一个账号。", True)
            if res.get("error"):
                return await self.send_message(chat_id, res["error"], True)
            if res.get("needChoice"):
                return await self.send_choice_prompt(
                    chat_id, res["accounts"], f"{cmd} <手机号或名字>",
                    lambda a: f"{cmd} {a.get('phone')}")
            logs = await self.store.get_alerts(res["account"].get("phone")) or ""
            n = len([l for l in logs.split("\n") if l.strip()])
            await self.store.clear_alerts(res["account"].get("phone"))
            if n:
                return await self.send_message(chat_id, f"✅ 已手动清空账号【{account_label(res['account'])}】的最近告警，共清掉 {n} 条。", True)
            return await self.send_message(chat_id, f"📋 账号【{account_label(res['account'])}】最近没有告警记录，不用清空。", True)
        if cmd == "/clear_flood":
            res = await self.store.resolve_account_arg(args, cmd, accounts=await self._visible_guard_accounts(from_id))
            if res.get("none"):
                return await self.send_message(chat_id, "👥 还没有账号。点下面的「➕ 添加账号」按钮添加第一个账号。", True)
            if res.get("error"):
                return await self.send_message(chat_id, res["error"], True)
            if res.get("needChoice"):
                return await self.send_choice_prompt(
                    chat_id, res["accounts"], f"{cmd} <手机号或名字>",
                    lambda a: f"{cmd} {a.get('phone')}")
            cleared = await self.clear_flood_if_active(res["account"].get("phone"), notify=False, guard_recent=False)
            self._wake("")
            if cleared:
                return await self.send_message(chat_id, f"✅ 已手动清除账号【{account_label(res['account'])}】的 Flood 记录，面板将显示未触发。", True)
            return await self.send_message(chat_id, f"📋 账号【{account_label(res['account'])}】没有已记录的 Flood，不用清除。", True)
        if cmd == "/check_flood":
            res = await self.store.resolve_account_arg(args, cmd, accounts=await self._visible_guard_accounts(from_id))
            if res.get("none"):
                return await self.send_message(chat_id, "👥 还没有账号。点下面的「➕ 添加账号」按钮添加第一个账号。", True)
            if res.get("error"):
                return await self.send_message(chat_id, res["error"], True)
            if res.get("needChoice"):
                return await self.send_choice_prompt(
                    chat_id, res["accounts"], f"{cmd} <手机号或名字>",
                    lambda a: f"{cmd} {a.get('phone')}")
            existing = await self.store.get_flood_probe(res["account"].get("phone"))
            if existing:
                return await self.send_message(chat_id, f"🔍 账号【{account_label(res['account'])}】已经在检查了，稍等，结果会通知你。", True)
            await self.store.put_flood_probe(res["account"].get("phone"), {"requested_at": _iso_now()})
            self._wake("")
            return await self.send_message(
                chat_id,
                f"🔍 已安排检查账号【{account_label(res['account'])}】的 Flood 状态，监控端马上开始探测，结果会通知你。\n\n可能会收到一次验证码，忽略即可。",
                True)
        if cmd in ("/set_guard", "/set_revoke"):
            seconds = None
            rest = []
            for a in args:
                if seconds is None:
                    parsed = parse_duration_to_seconds(a)
                    if parsed is not None:
                        seconds = parsed
                        continue
                    if _looks_like_duration(a):
                        # 像时长但解析失败（比如 5x、1h30m）：回用法，不当成账号。
                        return await self.send_message(chat_id, COMMAND_USAGE[cmd], True)
                rest.append(a)
            if seconds is None or seconds < 60 or seconds > 3600:
                return await self.send_message(chat_id, COMMAND_USAGE[cmd], True)
            accounts = await self._visible_guard_accounts(from_id)
            if not accounts:
                return await self.send_message(chat_id, "👥 还没有账号。点下面的「➕ 添加账号」按钮添加第一个账号。", True)
            if not rest:
                # 不填账号：默认改全部账号，不弹选账号的提示。
                targets = accounts
            else:
                res = await self.store.resolve_account_arg(rest, cmd, accounts=await self._visible_guard_accounts(from_id))
                if res.get("error"):
                    return await self.send_message(chat_id, res["error"], True)
                targets = [res["account"]]
            which = "验证码无人确认后自动冻结二级密码" if cmd == "/set_guard" else "新设备无人确认后自动注销"
            key = "auto_code_after" if cmd == "/set_guard" else "auto_revoke_after"
            lines = []
            first_settings = None
            for acct in targets:
                settings = await self.store.get_settings(acct.get("phone"))
                settings[key] = seconds
                await self.store.save_settings(acct.get("phone"), settings)
                if first_settings is None:
                    first_settings = settings
                lines.append(f"【{account_label(acct)}】冻结 {settings['auto_code_after']} 秒，注销 {settings['auto_revoke_after']} 秒")
            self._wake("")
            if not rest:
                return await self.send_message(
                    chat_id,
                    f"✅ 已设置：全部 {len(targets)} 个账号{which}的时间改成 {seconds} 秒，已生效。\n当前设置：\n" + "\n".join(lines),
                    True)
            return await self.send_message(
                chat_id,
                f"✅ 已设置：账号【{account_label(targets[0])}】{which}的时间改成 {seconds} 秒，已生效。\n当前设置：冻结 {first_settings['auto_code_after']} 秒，注销 {first_settings['auto_revoke_after']} 秒。",
                True)
        # Unknown text / command from the owner: one short hint only, never the full help text.
        return await self.send_message(chat_id, "没这个指令，点左下角菜单或发 /help 查看全部指令。", True)

    # -- update dispatch ---------------------------------------------------------
    async def handle_update(self, update: dict):
        """Dispatch one Telegram update: callback_query, message, edited_message."""
        if not isinstance(update, dict):
            return
        cb = update.get("callback_query")
        if cb:
            await self._handle_callback(cb)
            return
        msg = update.get("message") or update.get("edited_message")
        if msg and msg.get("chat"):
            from_id = (msg.get("from") or {}).get("id")
            await self.run_command(msg["chat"].get("id"), from_id, msg.get("text") or "")

    async def _handle_callback(self, cb):
        data = cb.get("data") or ""
        from_id = (cb.get("from") or {}).get("id")
        if not self.is_admin(from_id):
            await self.answer_callback(cb.get("id"), "只有管理员才可以操作")
            return
        chat_id = (cb.get("message") or {}).get("chat", {}).get("id")
        accounts = await self._visible_guard_accounts(from_id)
        first_phone = accounts[0].get("phone") if accounts else None

        def parse_cb(prefix):
            rest = data[len(prefix):]
            parts = rest.split(":")
            if len(parts) >= 2:
                return {"phone": parts[0], "id": ":".join(parts[1:])}
            return {"phone": first_phone, "id": parts[0]}

        now_s = _now_s()

        async def _phone_gate(phone):
            """True when the caller may act on this phone (授权 scope).
            Refusals are generic: no hint the account exists."""
            if phone and self.phone_visible_to(from_id, phone):
                return True
            await self.answer_callback(cb.get("id"), "这个账号不在你的授权范围内")
            return False

        if data.startswith("code_allow:"):
            p = parse_cb("code_allow:")
            if not await _phone_gate(p["phone"]):
                return
            await self.handle_code_decision(cb, "allow", p["phone"], p["id"])
            self._wake(f"code_allow:{p['phone']}:{p['id']}:{now_s}")
            return
        if data.startswith("code_deny_code:"):
            # Removed button (old alerts only): treat as a 2FA protection.
            p = parse_cb("code_deny_code:")
            if not await _phone_gate(p["phone"]):
                return
            await self.handle_code_decision(cb, "deny_2fa", p["phone"], p["id"])
            self._wake(f"code_deny_2fa:{p['phone']}:{p['id']}:{now_s}")
            return
        if data.startswith("code_deny_2fa:"):
            p = parse_cb("code_deny_2fa:")
            if not await _phone_gate(p["phone"]):
                return
            await self.handle_code_decision(cb, "deny_2fa", p["phone"], p["id"])
            self._wake(f"code_deny_2fa:{p['phone']}:{p['id']}:{now_s}")
            return
        if data.startswith("code_deny:"):
            p = parse_cb("code_deny:")
            if not await _phone_gate(p["phone"]):
                return
            await self.handle_code_decision(cb, "deny", p["phone"], p["id"])
            self._wake(f"code_deny:{p['phone']}:{p['id']}:{now_s}")
            return
        if data.startswith("allow:"):
            p = parse_cb("allow:")
            if not await _phone_gate(p["phone"]):
                return
            await self.handle_decision(cb, "allow", p["phone"], p["id"])
            self._wake(f"allow:{p['phone']}:{p['id']}:{now_s}")
            return
        if data.startswith("revoke:"):
            p = parse_cb("revoke:")
            if not await _phone_gate(p["phone"]):
                return
            await self.handle_decision(cb, "revoke", p["phone"], p["id"])
            self._wake(f"revoke:{p['phone']}:{p['id']}:{now_s}")
            return
        if data.startswith("sustain_flood_on:"):
            parts = data.split(":")
            try:
                minutes = int(parts[1]) if len(parts) > 1 and parts[1] else None
            except ValueError:
                minutes = None
            phone = normalize_phone(parts[2]) if len(parts) > 2 else None
            if phone and not await _phone_gate(phone):
                return
            if phone and minutes is not None and 1 <= minutes <= SUSTAIN_MAX_MIN:
                s = await self.store.set_sustain(phone, minutes)
                self._wake("")
                await self.answer_callback(cb.get("id"), f"已开启，{minutes} 分钟后触发")
                await self.send_message(
                    chat_id,
                    f"✅ 持续Flood保护已开启【{display_phone(phone)}】\n{minutes} 分钟后（{fmt_time(s['trigger_at'])}）自动触发一次 Flood 保护。\n\n下面可以改成循环或指定次数；不选就是只触发一次，到时间自动关闭；随时用 /sustain_flood_off 取消。",
                    True, sustain_picker_keyboard(phone, s))
            else:
                await self.answer_callback(cb.get("id"), "时间无效")
            return
        if data.startswith("sustain_flood_off:"):
            parts = data.split(":")
            phone = normalize_phone(parts[1]) if len(parts) > 1 else None
            if phone and not await _phone_gate(phone):
                return
            if phone:
                await self.store.clear_sustain(phone)
                self._wake("")
                await self.answer_callback(cb.get("id"), "已关闭")
                await self.send_message(chat_id, f"✅ 持续Flood保护已关闭【{display_phone(phone)}】", True)
            else:
                await self.answer_callback(cb.get("id"), "账号无效")
            return
        if data.startswith("sustain_mode:loop:"):
            parts = data.split(":")
            phone = normalize_phone(parts[2]) if len(parts) > 2 else None
            if phone and not await _phone_gate(phone):
                return
            s = await self.store.set_sustain_mode(phone, "loop") if phone else None
            if s:
                await self.answer_callback(cb.get("id"), "已改成循环")
                self._wake("")
                await self.send_message(
                    chat_id,
                    f"🔁 持续Flood保护已改成循环【{display_phone(phone)}】\n每 {s['minutes']} 分钟触发一次 Flood 保护，一直循环，直到用 /sustain_flood_off 取消。\n下次触发：{fmt_time(s['trigger_at'])}。",
                    True)
            else:
                await self.answer_callback(cb.get("id"), "先设置一个时间")
            return
        if data.startswith("sustain_mode:count:"):
            parts = data.split(":")
            phone = normalize_phone(parts[2]) if len(parts) > 2 else None
            if phone and not await _phone_gate(phone):
                return
            s = await self.store.get_sustain(phone) if phone else None
            if s:
                await self.answer_callback(cb.get("id"), "选次数")
                await self.send_message(
                    chat_id,
                    f"🔢 持续Flood保护【{display_phone(phone)}】\n每 {s['minutes']} 分钟触发一次，选一共触发几次，到次数就自动停止。",
                    True, sustain_count_keyboard(phone))
            else:
                await self.answer_callback(cb.get("id"), "先设置一个时间")
            return
        if data.startswith("sustain_count:"):
            parts = data.split(":")
            try:
                n = int(parts[1]) if len(parts) > 1 and parts[1] else None
            except ValueError:
                n = None
            phone = normalize_phone(parts[2]) if len(parts) > 2 else None
            if phone and not await _phone_gate(phone):
                return
            s = (await self.store.set_sustain_mode(phone, "count", n)
                 if phone and n is not None and 1 <= n <= 100 else None)
            if s:
                await self.answer_callback(cb.get("id"), f"共 {n} 次")
                self._wake("")
                await self.send_message(
                    chat_id,
                    f"🔢 持续Flood保护已设置【{display_phone(phone)}】\n每 {s['minutes']} 分钟触发一次 Flood 保护，共 {n} 次，到次数自动停止。\n下次触发：{fmt_time(s['trigger_at'])}。",
                    True)
            else:
                await self.answer_callback(cb.get("id"), "次数无效")
            return
        # Generic fallback: strip an optional "cmd:" prefix and re-run as a typed command.
        cmd_text = data[4:] if data.startswith("cmd:") else data
        await self.answer_callback(cb.get("id"))
        await self.run_command(chat_id, from_id, cmd_text)

    # -- polling / takeover -------------------------------------------------------
    async def poll_once(self, offset):
        """One getUpdates round. Returns the next offset (or the input
        offset when nothing arrived / on error). Updates last_poll_ok /
        last_poll_error on every outcome; on error backs off
        (1 s doubling to a 60 s cap) before returning."""
        params = {"timeout": 50, "allowed_updates": ["message", "edited_message", "callback_query"]}
        if offset is not None:
            params["offset"] = offset
        try:
            body = await self.api.call("getUpdates", params)
        except Exception as e:
            self.last_poll_error = time.time()
            logger.warning("poll error: %s", e)
            await asyncio.sleep(self._poll_backoff)
            self._poll_backoff = min(60.0, self._poll_backoff * 2)
            return offset
        result = _result(body)
        if not isinstance(result, list):
            self.last_poll_error = time.time()
            logger.warning("poll error: bad getUpdates body: %s", body)
            await asyncio.sleep(self._poll_backoff)
            self._poll_backoff = min(60.0, self._poll_backoff * 2)
            return offset
        self.last_poll_ok = time.time()
        self._poll_backoff = 1.0
        next_offset = offset
        async def _one(update):
            try:
                await self.handle_update(update)
            except Exception as e:
                logger.warning("update %s failed: %s", update.get("update_id"), e)
        tasks = []
        for update in result:
            if not isinstance(update, dict):
                continue
            uid = update.get("update_id")
            if isinstance(uid, int):
                next_offset = max(next_offset, uid + 1) if next_offset is not None else uid + 1
            tasks.append(asyncio.ensure_future(_one(update)))
        if tasks:
            await asyncio.gather(*tasks)  # 按钮并发处理，不互相排队
        return next_offset

    async def run_loop(self, stop_event):
        """Long-poll forever until stop_event is set. Never calls
        deleteWebhook itself — takeover is a separate, explicit step."""
        offset = self.offset
        while not stop_event.is_set():
            offset = await self.poll_once(offset)
            self.offset = offset
            if stop_event.is_set():
                break
            await asyncio.sleep(0)

    async def delete_webhook(self, drop_pending_updates=True):
        return await self.api.call("deleteWebhook", {"drop_pending_updates": drop_pending_updates})

    async def set_webhook(self, url):
        """Rollback use only. Never called automatically by this module."""
        return await self.api.call("setWebhook", {"url": url})

    async def takeover(self):
        """Cut over from webhook to polling: ONLY deletes the webhook.
        It never starts the loop (the wiring agent starts run_loop)."""
        return await self.delete_webhook(drop_pending_updates=True)

    # -- Mini App ------------------------------------------------------------------
    def _miniapp_secret(self):
        """HMAC key for initData + session tokens: HMAC_SHA256(key=
        'WebAppData', msg=BOT_TOKEN), exactly like the Worker."""
        return hmac.new(b"WebAppData", self.token.encode("utf-8"), hashlib.sha256).digest()

    def validate_init_data(self, init_data):
        """Telegram WebApp initData validation. Returns {'user_id': int,
        'user': dict, 'auth_date': int} or None."""
        if not init_data or not self.token:
            return None
        try:
            from urllib.parse import parse_qsl
            fields = dict(parse_qsl(str(init_data), keep_blank_values=True))
        except Exception:
            return None
        digest = fields.pop("hash", None)
        if not digest:
            return None
        dcs = "\n".join(f"{k}={fields[k]}" for k in sorted(fields))
        sig = hmac.new(self._miniapp_secret(), dcs.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, str(digest).strip().lower()):
            return None
        try:
            auth_date = int(fields.get("auth_date", ""))
        except (TypeError, ValueError):
            return None
        now_s = _now_s()
        if now_s - auth_date > 86400 or auth_date - now_s > 300:
            return None
        try:
            user = json.loads(fields.get("user") or "")
        except Exception:
            return None
        if not isinstance(user, dict) or not isinstance(user.get("id"), int) or isinstance(user.get("id"), bool):
            return None
        return {"user_id": user["id"], "user": user, "auth_date": auth_date}

    def issue_miniapp_session(self, payload):
        body = _b64url_encode(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
        sig = hmac.new(self._miniapp_secret(), body.encode("ascii"), hashlib.sha256).digest()
        return body + "." + _b64url_encode(sig)

    def verify_miniapp_session(self, token):
        if not token or not isinstance(token, str):
            return None
        dot = token.find(".")
        if dot <= 0:
            return None
        body = token[:dot]
        try:
            expected = hmac.new(self._miniapp_secret(), body.encode("ascii"), hashlib.sha256).digest()
            if not hmac.compare_digest(expected, _b64url_decode(token[dot + 1:])):
                return None
            payload = json.loads(_b64url_decode(body).decode("utf-8"))
        except Exception:
            return None
        if not isinstance(payload, dict):
            return None
        if not self.is_admin(payload.get("uid")):
            return None
        exp = payload.get("exp")
        if not exp or exp < _now_s():
            return None
        return payload

    async def miniapp_flow_state(self, phone):
        onboard = await self.store.get_onboard()
        item = next((o for o in onboard if o.get("phone") == phone), None)
        if item:
            return {"ok": True, "flow": True, "kind": "qr" if item.get("mode") == "qr" else "sms",
                    "state": item.get("state"), "phone": phone,
                    "name": item.get("name") or "", "detail": item.get("detail") or ""}
        result = await self.store.get_onboard_result(phone)
        if result:
            at = result.get("at") or 0
            if _now_ms() - at < MINIAPP_RESULT_TTL_MS:
                state = "cancelled" if result.get("state") == "cancelled_done" else result.get("state")
                return {"ok": True, "flow": False, "kind": None, "state": state,
                        "phone": phone, "name": "", "detail": result.get("detail") or "", "result": True}
        accounts = await self.store.get_accounts()
        if any(a.get("phone") == phone for a in accounts):
            return {"ok": True, "flow": False, "kind": None, "state": "done",
                    "phone": phone, "name": "", "detail": ""}
        return {"ok": True, "flow": False, "kind": None, "state": "idle",
                "phone": phone, "name": "", "detail": ""}

    def _miniapp_flow_owned(self, sess, item):
        """True when this Mini App session may drive the onboard flow:
        owner/"all" scope always; "own" scope only flows they started
        (legacy flows without added_by count as the owner's)."""
        uid = (sess or {}).get("uid")
        scope = self.panel_admin_scope(uid)
        if scope == "all":
            return True
        if scope != "own":
            return False
        try:
            return int((item or {}).get("added_by") or 0) == int(uid)
        except (TypeError, ValueError):
            return False

    async def _miniapp_send_gate(self, phone, record=True):
        """60 s cooldown between sends, at most 5 sends per phone per
        hour. Passing the gate records the send. If the state exposes
        check_rate_limit() and it answers with a dict carrying 'ok',
        that answer wins; otherwise the Worker's KV key
        miniapp_rl:<phone> (JSON list of send timestamps) is used."""
        gs_fn = self.store._gs("check_rate_limit")
        if gs_fn is not None:
            verdict = await _maybe_await(gs_fn(self.state, phone))
            if isinstance(verdict, dict) and "ok" in verdict:
                return verdict
        fn = getattr(self.state, "check_rate_limit", None)
        if fn is not None:
            try:
                verdict = await _maybe_await(fn(phone))
                if isinstance(verdict, dict) and "ok" in verdict:
                    return verdict
            except Exception:
                pass
        key = f"miniapp_rl:{phone}"
        log = _parse_json_list(await self.store.raw_get(key))
        log = [t for t in log if isinstance(t, (int, float)) and not isinstance(t, bool)]
        now = _now_ms()
        log = [t for t in log if now - t < MINIAPP_SEND_WINDOW_MS]
        if len(log) >= MINIAPP_SEND_HOURLY_CAP:
            retry = math.ceil((log[0] + MINIAPP_SEND_WINDOW_MS - now) / 1000)
            return {"ok": False, "error": "rate_limited",
                    "detail": "这个号码一小时内发送次数已达上限", "retry_after_s": retry}
        last = log[-1] if log else None
        if last is not None and now - last < MINIAPP_SEND_COOLDOWN_MS:
            retry = math.ceil((MINIAPP_SEND_COOLDOWN_MS - (now - last)) / 1000)
            return {"ok": False, "error": "rate_limited",
                    "detail": f"发送太频繁，请 {retry} 秒后再试", "retry_after_s": retry}
        if record:
            log.append(now)
            await self.store.raw_put(key, json.dumps(log))
        return {"ok": True}

    async def _miniapp_start(self, sess, body, kind):
        phone = normalize_phone((body or {}).get("phone"))
        if not phone:
            return 200, {"ok": False, "error": "invalid_phone", "detail": "手机号格式不对（5-15 位数字）"}
        if sess.get("phone") and sess["phone"] != phone:
            bound = await self.store.get_onboard()
            if any(o.get("phone") == sess["phone"] for o in bound):
                return 200, {"ok": False, "error": "flow_in_progress", "detail": "已有进行中的添加流程，请先取消"}
        name = str((body or {}).get("name") or "").strip()
        accounts = await self.store.get_accounts()
        if any(a.get("phone") == phone for a in accounts):
            if not self.phone_visible_to(sess.get("uid"), phone):
                return 200, {"ok": False, "error": "already_registered", "detail": "无法添加这个账号"}
            # 已添加也放行重新登录（会话失效/被删时靠这个恢复），不再左右互搏
        token = self.issue_miniapp_session({
            "uid": int(sess.get("uid") or self.owner_id), "exp": _now_s() + MINIAPP_SESSION_TTL_S, "phone": phone})
        onboard = await self.store.get_onboard()
        existing = next((o for o in onboard if o.get("phone") == phone), None)
        if existing and not self._miniapp_flow_owned(sess, existing):
            return 200, {"ok": False, "error": "flow_in_progress", "detail": "已有进行中的添加流程，请先取消"}
        if existing:
            if existing.get("state") == "choose_method" and kind == "sms":
                fresh = await self.store.get_onboard()
                rec = next((o for o in fresh if o.get("phone") == phone), None)
                if rec and rec.get("state") == "choose_method":
                    rec["mode"] = "code"
                    rec["state"] = "pending_send"
                    rec["via"] = "miniapp"
                    await self.store.save_onboard(fresh)
                    digits = re.sub(r"\D", "", str(rec.get("created_at") or ""))
                    self._wake(f"onboard_code:{phone}:{digits}:{_now_s()}")
                    return 200, {"ok": True, "state": "pending_send", "phone": phone,
                                 "session": token, "resumed": True}
            existing_kind = "qr" if existing.get("mode") == "qr" else "sms"
            if existing_kind != kind:
                detail = ("已有进行中的短信登录流程，请先取消" if kind == "qr"
                          else "已有进行中的扫码登录流程，请先取消")
                return 200, {"ok": False, "error": "flow_in_progress", "detail": detail}
            snap = await self.miniapp_flow_state(phone)
            snap["session"] = token
            snap["resumed"] = True
            return 200, snap
        if kind == "sms":
            gate = await self._miniapp_send_gate(phone, record=False)
            if not gate.get("ok"):
                return 200, gate
        record = {"phone": phone, "name": name,
                  "state": "qr_pending" if kind == "qr" else "pending_send",
                  "mode": "qr" if kind == "qr" else "code",
                  "created_at": _iso_now(), "via": "miniapp",
                  "added_by": int(sess.get("uid") or 0)}
        fresh = await self.store.get_onboard()
        if any(o.get("phone") == phone for o in fresh):
            snap = await self.miniapp_flow_state(phone)
            snap["session"] = token
            snap["resumed"] = True
            return 200, snap
        fresh.append(record)
        await self.store.save_onboard(fresh)
        await self.store.delete_onboard_result(phone)
        if kind == "qr":
            await self.store.delete_onboard_qr(phone)
        digits = re.sub(r"\D", "", str(record["created_at"]))
        order = f"onboard_qr:{phone}:{digits}" if kind == "qr" else f"onboard_code:{phone}:{digits}"
        self._wake(f"{order}:{_now_s()}")
        if kind == "sms":
            await self._miniapp_send_gate(phone)  # 流程建好后才记冷却
        return 200, {"ok": True, "state": record["state"], "phone": phone, "session": token}

    async def _miniapp_send_code(self, sess):
        phone = sess.get("phone")
        onboard = await self.store.get_onboard()
        item = next((o for o in onboard if o.get("phone") == phone), None)
        if not item:
            return 200, {"ok": False, "error": "no_flow", "detail": "还没有开始添加流程"}
        if not self._miniapp_flow_owned(sess, item):
            return 200, {"ok": False, "error": "no_flow", "detail": "还没有开始添加流程"}
        if item.get("mode") == "qr":
            return 200, {"ok": False, "error": "wrong_state", "detail": "当前是扫码流程"}
        if item.get("state") == "pending_send":
            return 200, {"ok": True, "state": "pending_send"}
        if item.get("state") not in ("code_sent", "code_invalid"):
            return 200, {"ok": False, "error": "wrong_state", "detail": "当前状态不能重新发送验证码"}
        gate = await self._miniapp_send_gate(phone, record=False)
        if not gate.get("ok"):
            return 200, gate
        fresh = await self.store.get_onboard()
        rec = next((o for o in fresh if o.get("phone") == phone), None)
        if not rec or rec.get("mode") == "qr" or rec.get("state") not in ("code_sent", "code_invalid"):
            now_item = next((o for o in await self.store.get_onboard() if o.get("phone") == phone), None)
            if now_item and now_item.get("state") == "pending_send":
                return 200, {"ok": True, "state": "pending_send"}
            return 200, {"ok": False, "error": "wrong_state", "detail": "当前状态不能重新发送验证码"}
        rec["created_at"] = _iso_now()
        rec["state"] = "pending_send"
        rec.pop("code", None)
        rec.pop("password", None)
        await self.store.save_onboard(fresh)
        digits = re.sub(r"\D", "", str(rec["created_at"]))
        self._wake(f"onboard_code:{phone}:{digits}:{_now_s()}")
        await self._miniapp_send_gate(phone)  # 状态转好后才记冷却
        return 200, {"ok": True, "state": "pending_send"}

    async def _miniapp_submit_code(self, sess, body):
        phone = sess.get("phone")
        code = re.sub(r"[^0-9]", "", str((body or {}).get("code") or ""))
        if not code:
            return 200, {"ok": False, "error": "invalid_code", "detail": "请输入验证码"}
        if not re.fullmatch(r"\d{4,8}", code):
            return 200, {"ok": False, "error": "invalid_code", "detail": "验证码只能是 4-8 位数字"}
        onboard = await self.store.get_onboard()
        item = next((o for o in onboard if o.get("phone") == phone), None)
        if not item:
            return 200, {"ok": False, "error": "no_flow", "detail": "还没有开始添加流程"}
        if not self._miniapp_flow_owned(sess, item):
            return 200, {"ok": False, "error": "no_flow", "detail": "还没有开始添加流程"}
        if item.get("mode") == "qr":
            return 200, {"ok": False, "error": "wrong_state", "detail": "当前是扫码流程"}
        if item.get("state") not in ("code_sent", "code_invalid", "pending_send"):
            return 200, {"ok": False, "error": "wrong_state", "detail": "现在不需要验证码"}
        password = str((body or {}).get("password") or "")
        fresh = await self.store.get_onboard()
        rec = next((o for o in fresh if o.get("phone") == phone), None)
        if not rec or rec.get("mode") == "qr" or rec.get("state") not in ("code_sent", "code_invalid", "pending_send"):
            return 200, {"ok": False, "error": "wrong_state", "detail": "现在不需要验证码"}
        rec["code"] = code
        if password:
            rec["password"] = password
        rec["state"] = "code_received"
        rec["submit_seq"] = (int(rec.get("submit_seq") or 0) + 1)
        await self.store.save_onboard(fresh)
        digits = re.sub(r"\D", "", str(rec.get("created_at") or ""))
        self._wake(f"onboard_submit:{phone}:{digits}:{_now_s()}")
        return 200, {"ok": True, "state": "code_received"}

    async def _miniapp_submit_password(self, sess, body):
        phone = sess.get("phone")
        password = str((body or {}).get("password") or "")
        if not password:
            return 200, {"ok": False, "error": "invalid_password", "detail": "请输入二级密码"}
        onboard = await self.store.get_onboard()
        item = next((o for o in onboard if o.get("phone") == phone), None)
        if not item:
            return 200, {"ok": False, "error": "no_flow", "detail": "还没有开始添加流程"}
        if not self._miniapp_flow_owned(sess, item):
            return 200, {"ok": False, "error": "no_flow", "detail": "还没有开始添加流程"}
        if item.get("state") not in ("awaiting_2fa", "password_invalid"):
            return 200, {"ok": False, "error": "wrong_state", "detail": "现在不需要二级密码"}
        fresh = await self.store.get_onboard()
        rec = next((o for o in fresh if o.get("phone") == phone), None)
        if not rec or rec.get("state") not in ("awaiting_2fa", "password_invalid"):
            return 200, {"ok": False, "error": "wrong_state", "detail": "现在不需要二级密码"}
        rec["password"] = password
        rec["state"] = "password_received"
        rec["submit_seq"] = (int(rec.get("submit_seq") or 0) + 1)
        await self.store.save_onboard(fresh)
        digits = re.sub(r"\D", "", str(rec.get("created_at") or ""))
        self._wake(f"onboard_submit:{phone}:{digits}:{_now_s()}")
        return 200, {"ok": True, "state": "password_received"}

    async def _miniapp_qr_status(self, sess):
        phone = sess.get("phone")
        onboard = await self.store.get_onboard()
        item = next((o for o in onboard if o.get("phone") == phone), None)
        if item and not self._miniapp_flow_owned(sess, item):
            return 200, {"ok": False, "error": "no_flow", "detail": "还没有开始添加流程"}
        if item:
            if item.get("mode") != "qr":
                return 200, {"ok": False, "error": "wrong_state", "detail": "当前不是扫码流程"}
            if item.get("state") == "awaiting_2fa":
                return 200, {"ok": True, "state": "awaiting_2fa", "detail": item.get("detail") or ""}
            if item.get("state") == "cancelled":
                return 200, {"ok": False, "state": "cancelled", "error": "已取消", "detail": ""}
            image = None
            q = await self.store.get_onboard_qr(phone)
            if q and q.get("image") and _now_ms() - (q.get("at") or 0) < MINIAPP_QR_FRESH_MS:
                image = q["image"]
            return 200, {"ok": True, "state": "waiting", "image_b64": image, "detail": item.get("detail") or ""}
        snap = await self.miniapp_flow_state(phone)
        if snap.get("state") == "done":
            return 200, {"ok": True, "state": "done"}
        if snap.get("state") == "idle":
            return 200, {"ok": False, "error": "no_flow", "detail": "还没有开始添加流程"}
        return 200, {"ok": False, "state": snap.get("state"),
                     "error": snap.get("detail") or snap.get("state"),
                     "detail": snap.get("detail") or ""}

    async def _miniapp_cancel(self, sess):
        phone = sess.get("phone")
        if not phone:
            return 200, {"ok": True, "state": "idle"}
        onboard = await self.store.get_onboard()
        item = next((o for o in onboard if o.get("phone") == phone), None)
        if not item or not self._miniapp_flow_owned(sess, item):
            return 200, {"ok": True, "state": "idle"}
        if item.get("state") == "cancelled":
            return 200, {"ok": True, "state": "cancelled"}
        fresh = await self.store.get_onboard()
        rec = next((o for o in fresh if o.get("phone") == phone), None)
        if not rec:
            return 200, {"ok": True, "state": "idle"}
        if rec.get("state") == "cancelled":
            return 200, {"ok": True, "state": "cancelled"}
        rec["state"] = "cancelled"
        rec.pop("code", None)
        rec.pop("password", None)
        await self.store.save_onboard(fresh)
        await self.store.delete_onboard_qr(phone)
        self._wake(f"onboard_qr_stop:{phone}:stop:{_now_s()}")
        return 200, {"ok": True, "state": "cancelled"}

    async def handle_miniapp_api(self, path: str, body: dict, headers: dict) -> tuple[int, dict]:
        """POST /api/* . Returns (http_status, json_dict). /api/auth
        validates Telegram initData; every other call needs the
        X-Session token. Paths: auth, start, qr_start, state,
        send_code, submit_code, submit_password, qr_status, cancel."""
        if not isinstance(body, dict):
            body = {}
        if path == "/api/auth":
            v = self.validate_init_data(body.get("init_data"))
            if not v or not self.is_admin(v["user_id"]):
                return 403, {"ok": False, "error": "forbidden"}
            session = self.issue_miniapp_session(
                {"uid": v["user_id"], "exp": _now_s() + MINIAPP_SESSION_TTL_S})
            return 200, {"ok": True, "session": session}
        session_token = ""
        if isinstance(headers, dict):
            for k, v in headers.items():
                if k.lower() == "x-session":
                    session_token = v
                    break
        sess = self.verify_miniapp_session(session_token)
        if not sess:
            return 403, {"ok": False, "error": "forbidden"}
        try:
            return await self._miniapp_dispatch(path, sess, body)
        except Exception:
            logger.exception("miniapp api failed: %s", path)
            return 500, {"ok": False, "error": "internal",
                         "detail": "服务端出错，验证码未发送。请稍后重试，或改用扫码登录；日志里有具体原因。"}

    async def _miniapp_dispatch(self, path, sess, body):
        if path == "/api/start":
            return await self._miniapp_start(sess, body, "sms")
        if path == "/api/qr_start":
            return await self._miniapp_start(sess, body, "qr")
        if path == "/api/state":
            if not sess.get("phone"):
                return 200, {"ok": True, "flow": False, "state": "idle"}
            return 200, await self.miniapp_flow_state(sess["phone"])
        if not sess.get("phone"):
            return 200, {"ok": False, "error": "no_flow", "detail": "还没有开始添加流程"}
        if path == "/api/send_code":
            return await self._miniapp_send_code(sess)
        if path == "/api/submit_code":
            return await self._miniapp_submit_code(sess, body)
        if path == "/api/submit_password":
            return await self._miniapp_submit_password(sess, body)
        if path == "/api/qr_status":
            return await self._miniapp_qr_status(sess)
        if path == "/api/cancel":
            return await self._miniapp_cancel(sess)
        return 404, {"ok": False, "error": "not_found"}


def miniapp_page(origin: str = "") -> str:
    """GET /miniapp page HTML, ported verbatim from worker.js v1.4.44
    (only the API base changes to same-origin: the page already uses
    relative /api/* paths). ``origin`` is accepted for symmetry with
    the Worker's handler and is unused."""
    return MINIAPP_PAGE_HTML
