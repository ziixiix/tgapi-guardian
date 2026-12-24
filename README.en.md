# TG Guardian Panel — Code Panel + Telegram Account Security Guardian

[简体中文](README.md) | English

Author: TG [@ziixiix](https://t.me/ziixiix)

One process does two things: a Telegram login-code panel (receive codes, manage sessions) and TG Guardian anti-login protection (watch your accounts, alert you instantly when someone logs in from elsewhere or abuses your login code, and let you approve, kick, or invalidate the code in one tap). No Cloudflare — everything runs on your own server.

This is the panel edition (v0.7.2).

## What it does

### Code panel (open in a browser; installable to your home screen as an app)
- **Receive login codes**: when an account gets a Telegram login code (the 777000 message), the panel shows it directly — no digging through your phone.
- **Account management**: account list, status, tags, display names; change phone number and 2FA password from the panel. The dashboard account list and the anti-login page's "protected accounts" list show at most 5 cards by default (expand/collapse when there are more, and the expanded state is remembered), with a magnifier next to the title to search by phone/tag and an eye toggle to mask phone numbers (masking state is shared between both lists). Each account card has a six-dot grip on the far right — hold and drag to reorder. The order is stored server-side, so the browser panel and the bot Mini App panel see the same one; dashboard and anti-login orders are independent by default, double-tap any grip to sync both sides (the other side aligns to the side you double-tapped, then dragging either side moves both; the grip turns blue while sync is on), double-tap again to unsync.
- **Session download**: download an account's login session (.session file) as a backup.
- **Session keepalive**: sessions idle for over 25 days are reconnected automatically to stay valid.
- **Push notifications**: Web Push (VAPID) support — install the panel as a PWA and get alerts on your phone. Push payloads contain only a title and one line, never codes or passwords.

### Anti-login guardian (bot + the panel's anti-login page)
- **New-device login alerts**: when your account logs in on a new device, the bot alerts you immediately with device, app, location, IP and time. Tap "It's me" to allow, or "Kick" to terminate that session. No response in 10 minutes and it kicks automatically.
- **Login-code alerts (anti half-login)**: when someone requests your login code (the 777000 message), the bot alerts you at once. A requested code is already a "half-login": tap "Allow" to let it through; tap "Reject · Invalidate code" to kill that exact code via Telegram's official `account.invalidateSignInCodes` — useless to whoever holds it, and it doesn't affect you requesting a new code later; or tap "Reject · Flood protection" to trigger the Flood limit. Each account can have a **default code-handling scheme** in its anti-login detail page: when the countdown ends (0–3600 seconds; 0 = emergency state, executes the moment a code appears, and emergency alerts carry no buttons), automatically invalidate or Flood-protect; invalidation has a **circuit breaker** (Y invalidations within X minutes immediately trigger Flood protection; set the count to 0 to disable); the scheme can be synced to all other accounts with one checkbox, and unchecking instantly unsyncs the whole group — no save needed. Saving a countdown under 30 seconds shows a risk warning. Code digits are used once in memory only — never stored, logged, or pushed.
- **Flood protection**: after a rejection, the monitor triggers Telegram's login rate limit (Flood), so for a while nobody can log into the account — including you. Already logged-in devices are unaffected.
- **Sustained Flood protection**: set interval and count in the panel account detail (trigger every X seconds, stop after Y times; count 0 = loop forever), with the enable/disable button at the right end of the section title row.
- **Multiple accounts**: one bot can watch several of your Telegram accounts at once.
- **Pause protection**: `/pause_guard` pauses auto-revoke / auto-handling for all or one account (alerts still arrive and manual buttons still work while paused); `/resume_guard` resumes.
- **Rename accounts**: the display name shown in the bot is customizable (`/rename_account`) and must be unique.
- **Self-checks and status**: `/status` for accounts and sessions, `/devices` for the device list, `/security_check` for a security check, `/flood_status` for Flood state.

### Mini App (the full panel inside the Telegram bot)
- The bot main menu's "📱 Open panel" button opens the full panel inside Telegram (dashboard, accounts, add account, session download, anti-login — everything). In fullscreen, the status-bar color follows the panel background (dark text on light panels, white text on dark), so the time and signal stay readable.
- **Authorization management**: in the dashboard's authorization section, grant panel access by Telegram user ID (TGID) and pick the visible scope — "only accounts they added" (default for new grants) or "all accounts"; each grant card has a scope control you can change anytime, effective immediately. The section title likewise has a magnifier (search by TGID), an eye (TGID masking, synced with account masking), and a v-shaped expand/collapse button (5 shown by default, state remembered). The owner and password login always see all accounts. Authorized people can also use the bot, but only see accounts within their scope there too; push notifications are filtered by scope as well.
- **Add account (Mini App web form)**: tap "➕ Add account", enter the phone number to get a code, then enter the code and 2FA password (leave blank if none) in one submit to finish logging in on the spot; QR login is also available on the page, with the QR code shown inline, valid 30 seconds and auto-refreshing. Codes and 2FA passwords only go through this web form, never through chat messages — sending your own login code as a message invalidates it, so there are no /code or /2fa commands.
- Accounts added via the bot join both the code panel and anti-login protection by default; accounts added in the panel are code-only by default — go to the anti-login page and tap "Add protection" to protect them (the box hides itself when there is nothing to add).
- The v-shaped button next to TGAPI at the top of the panel collapses/expands the menu and remembers its state; the bot Mini App panel doesn't show "Log out".

## Architecture

```
Your Telegram account ──(MTProto)──► Panel process main.py (one server)
                                        │
                                        ├─ Code panel (HTTP service, /admin)
                                        ├─ Guardian monitor guardian.py (checks sessions every 60s)
                                        ├─ Guardian logic guardian_backend.py (local state + decisions)
                                        ├─ State guardian_state.py (sessions/guardian_state.json)
                                        ├─ Bot bot.py (long-polling getUpdates, no webhook)
                                        └─ Push push.py (Web Push / VAPID)
```

- **One process**: panel, monitor and bot all live in a single Python process; the bot receives messages by long polling — no webhook, no Cloudflare.
- **Local state**: guardian state lives in `sessions/guardian_state.json` (one JSON file, atomic writes with a .bak backup); session files are in `sessions/` too.
- **The panel's sessions are the guardian's sessions**: the guardian checks using the panel's already logged-in Telegram sessions; it doesn't open separate connections.

## How anti-login works

Telegram login has two steps: request a code first (sent into your Telegram app — that's the 777000 message), then enter the code and 2FA password. The moment someone requests a code, even before entering it correctly, it's already a "half-login".

- **The monitor**: it holds an authorized session of your own Telegram account (Telethon / MTProto), so it can see all of the account's authorized sessions and receive 777000 code messages in real time.
- **New devices**: the monitor checks authorized sessions and alerts you about new ones; tap "Kick" and it terminates that session using its own authorized session. For 5 minutes after a code arrives, checks speed up to every 3 seconds, then return to every 60 seconds.
- **Login codes**: the 777000 message triggers an instant alert; tap "Reject · Invalidate code" and the monitor calls the official `account.invalidateSignInCodes` with your own logged-in session, voiding only that one code — no account lock, no 2FA change; tap "Reject · Flood protection" for the Flood limit below. With no reply, the default scheme set in the panel runs automatically.
- **Flood protection**: the monitor triggers Telegram's Flood limit. For a while afterwards the number can't receive codes and nobody can log in on a new device — including you; already logged-in devices are unaffected. That's the "anti-login": not changing your password, but making Telegram temporarily refuse all new logins.

## File guide

What each file in the repo does:

**Entry & panel**

| File | Role |
|---|---|
| `main.py` | Panel main program: code panel, account management, Mini App and guardian entry point |
| `bot.py` | Bot frontend: commands, keyboards, alert delivery and Mini App entry |
| `push.py` | Web Push: phone notifications for the panel PWA (VAPID) |
| `sw.js` | Service Worker: receives push notifications and opens the panel on tap |
| `icon.png` | Panel icon (PWA / home-screen icon) |
| `tg_proxy.py` | Proxy support: `TG_PROXY` routes Telegram outbound connections via SOCKS5/HTTP proxy |

**Guardian**

| File | Role |
|---|---|
| `guardian.py` | Anti-login guardian core: new-device login monitoring, Flood/2FA protection and handling |
| `guardian_backend.py` | Guardian backend interface: connects guardian logic, panel and local state |
| `guardian_state.py` | Local state storage: JSON persistence for guardian settings, grants and records |

**Deployment**

| File | Role |
|---|---|
| `docker-compose.yml` | One-command deploy (with domain): panel + Caddy automatic HTTPS reverse proxy |
| `docker-compose.nodomain.yml` | One-command deploy (no domain): panel on port 8000 directly, no HTTPS, Mini App unavailable |
| `Dockerfile` | Container image build: panel runtime |
| `requirements.txt` | Python dependency list |
| `.env.example` | Environment variable example: copy to `.env` and fill in your values |
| `.gitignore` | Git ignore list (sessions, `.env`, etc. stay out of the repo) |

**Docs**

| File | Role |
|---|---|
| `README.md` | Project readme (Chinese) |
| `README.en.md` | Project readme (this file, English) |
| `DEPLOY.md` | Deployment guide: step-by-step self-hosting and FAQ (Chinese) |
| `LICENSE` | Open-source license (MIT) |

**Tests**

| File | Role |
|---|---|
| `tests/test_merged.py` | Panel + guardian merged tests |
| `tests/test_bot.py` | Bot frontend tests |
| `tests/test_guardian_state.py` | Local state storage tests |

## Quick start

### 1. Prerequisites

You need:

- A Telegram account (the one to be guarded).
- A server that can run Python long-term (VPS, home computer, Raspberry Pi all work; Python 3.12+ — the code uses 3.12 syntax and older versions raise SyntaxError; with docker compose you don't need to care, the image is already 3.12).
- A Telegram bot (created in step 2).

### 2. Create a Telegram bot

1. Open @BotFather in Telegram, send `/newbot`, and follow the prompts to pick a name and username.
2. Save the **BOT_TOKEN** it gives you (a long `digits:letters` string).
3. Message @userinfobot anything; it replies with your Telegram user ID. Save that **OWNER_ID** (a number).

### 3. Get a Telegram API ID / Hash (optional but recommended)

1. Open https://my.telegram.org and log in with your Telegram account.
2. Click **API development tools**, enter any app name (e.g. `tgapi-guardian`), platform Desktop, leave the rest blank, and create it.
3. Save the **API_ID** (number) and **API_HASH** (string). These identify "your app", not your account, and one pair is shared by all your accounts. ⚠️ It runs without them too (falls back to the built-in official desktop credentials), but that's risky: every deployment shares the same credentials, device profiles look identical, rate limits collide easily, accounts can get risk-flagged together, and if the credential gets restricted everyone sharing it is affected at once. Strongly recommended to fill in your own before adding accounts (free to apply; switching midway may require logging in again).

### 4. Deploy

> **About domains**: **the panel + bot themselves need no domain.** Only the **Mini App** (opening the panel inside the Telegram bot) needs an **HTTPS URL**. On your own server, use this repo's `docker-compose.yml` and set `DOMAIN=yourdomain` in `.env` (writing `https://yourdomain` also works, it's stripped automatically); Caddy requests certificates and reverse-proxies automatically — **no hand-written reverse-proxy config**. Set `MINIAPP_ORIGIN` to `https://yourdomain`. **If you don't use the Mini App, leave `MINIAPP_ORIGIN` empty** — browser panel + bot commands work fine with no domain at all. See [DEPLOY.md](DEPLOY.md) for the detailed fill-in-the-blanks guide (Chinese).

#### Option 1: docker compose + Caddy automatic HTTPS (recommended)

```bash
git clone https://github.com/ziixiix/tgapi-guardian.git
cd tgapi-guardian
cp .env.example .env
# Edit .env: fill TGAPI_ADMIN_PASSWORD / BOT_TOKEN / OWNER_ID,
# DOMAIN=yourdomain, MINIAPP_ORIGIN=https://yourdomain (point DNS at the server first, open 80/443)
docker compose up -d
```

Open `https://yourdomain/admin` and log in with `TGAPI_ADMIN_PASSWORD`. Certificate issuance, renewal and reverse proxying are all handled by Caddy. Sessions live in `./sessions` (compose mounts the volume), survive restarts — don't delete that directory.

#### Option 2: no domain, direct port

No file edits needed; use the no-domain compose file: `docker compose -f docker-compose.nodomain.yml up -d --build` (picking this file in Baota's Docker manager also works). Leave `DOMAIN` / `MINIAPP_ORIGIN` unset and open the panel at `http://serverIP:8000/admin`. Panel and bot work fully; only the Mini App is unavailable (it needs an HTTPS URL, see above).

Or skip Docker and run it directly:

```bash
pip install -r requirements.txt
cp .env.example .env
# Edit .env and fill in the variables
python3 main.py
```

#### Option 3: container cloud platforms (Northflank etc., no server needed)

Without your own server, deploy to a container cloud platform like Northflank: the platform provides an HTTPS subdomain, so no domain purchase and no reverse-proxy setup, and the Mini App works right away.

1. Fork this repo to your own GitHub.
2. Create a service on the platform, deploy from the GitHub repo, build from the repo-root `Dockerfile`.
3. Set `TGAPI_ADMIN_PASSWORD` / `BOT_TOKEN` / `OWNER_ID` in the platform's environment variables (your own API credentials recommended, see previous step). Don't set `DOMAIN` (that's for Caddy on your own server).
4. **Mount a persistent volume** at `/app/sessions`. Without it, a container restart wipes all accounts — this is the most important step.
5. Open port `8000` as public; the platform gives you an `https://xxx` address. Open `https://platform-address/admin` to log in.
6. For the Mini App: set `MINIAPP_ORIGIN` to `https://platform-address`, and in BotFather set the Menu Button / Mini App URL to `https://platform-address/app`.

Note: session files are account login credentials, so pick a trustworthy platform; on free tiers watch sleep behavior and volume size — the guardian needs to stay online long-term, so avoid tiers that sleep for long stretches.

#### Server can't reach Telegram (e.g. mainland China hosts): set a proxy

Add one line to `.env` and all outbound connections (account MTProto + bot Bot API) go through it:

```ini
TG_PROXY=socks5://username:password@proxyhost:port
# or
TG_PROXY=http://username:password@proxyhost:port
```

An `https://` prefix is treated as HTTP CONNECT; unset = direct connection. A malformed format fails startup with a clear error showing the correct format — it never silently falls back to direct; the startup log prints `Telegram 出站连接：socks5://host:port` (no username/password) so you can confirm the proxy is active.

On first start there are no accounts yet; log into the panel and add accounts as in the next step.

### 5. Add accounts

Accounts are added in the panel or the bot; no phone numbers to pre-fill in environment variables. Two ways:

- **In the bot (recommended)**: tap "➕ Add account" in the bot's main menu to open the add page (Mini App) inside the bot: enter the phone number (with country code, `+` and spaces allowed) and a display name, tap "Send code"; enter the code Telegram sends you, plus the 2FA password if the account has one (leave blank if not), tap "Submit login" — done in one go. QR login is also available on the page.
- **In the panel**: open the panel's "Add account" page; same flow.

Afterwards `/accounts` in the bot lists all accounts. Bot-added accounts join both code panel and anti-login protection by default; panel-added accounts are code-only by default — go to the panel anti-login page and tap "Add protection" to protect them.

### 6. Common bot commands

| Command | Description |
| --- | --- |
| `/start` | Start the bot |
| `/help` | Show help |
| `/usage` | Command usage |
| `/accounts` | Account list and status |
| `/rename_account [phone or name] <new name>` | Rename an account |
| `/change_phone <old phone> <new phone>` | Migrate records |
| `/remove_account <phone>` | Delete an account |
| `/status` | Overall status |
| `/devices` | Logged-in devices |
| `/logs` | Recent alerts |
| `/login_guard` | Protection status and current settings |
| `/flood_status` | Recorded Flood state |
| `/security_check` | Protection system config |
| `/alert_on [account]` | Enable security anomaly alerts |
| `/alert_off [account]` | Disable security anomaly alerts |
| `/pause_guard [account] [minutes]` | Pause protection |
| `/resume_guard [account]` | Resume protection |
| `/clear_alerts [account]` | Clear recent alerts manually |
| `/clear_flood [account]` | Clear protection state manually |
| `/check_flood [account]` | Check protection state manually |
| `/ping` | Is the bot online |

> Time settings (code countdown, new-device auto-revoke countdown, both 0–3600 seconds), the default code-handling scheme (invalidate/Flood protection/circuit breaker/sync), and sustained Flood protection are all set in the panel account detail — there are no bot commands for them.

### 7. Mini App setup (optional)

To open the full panel as a Mini App in the bot:

1. Send `/newapp` to @BotFather for your bot and follow the prompts (Web App URL: `https://yourdomain/app`).
2. Set `MINIAPP_ORIGIN` to `https://yourdomain` (your compose/Caddy domain) and `GUARD_BOT_POLLING=1`.
3. A "📱 Open panel" button appears in the bot's main menu; tap it for the full panel.

The Mini App requires an HTTPS URL; the panel and bot themselves need no domain, and without the Mini App you leave `MINIAPP_ORIGIN` empty. Granting panel access to others is done by TGID in the dashboard authorization section, with a visible-scope choice (only accounts they added / all accounts).

## Environment variables

| Variable | Description | Importance |
| --- | --- | --- |
| `TGAPI_ADMIN_PASSWORD` | Panel login password; set a strong one | Required (refuses to start if unset) |
| `BOT_TOKEN` | Bot token from step 2 | Required (for the guardian) |
| `OWNER_ID` | Your user ID from step 2 | Required (for the guardian) |
| `API_ID` / `API_HASH` | ⚠️ Optional but strongly recommended to use your own: apply free at my.telegram.org and fill in before adding accounts (switching midway may require re-login). Unset uses the built-in official desktop credentials — shared by every deployment, identical device profiles, easy rate-limit collisions and risk-flag association; if the credential gets restricted, everyone sharing it is affected. Account risk | Optional (recommended) |
| `PHONE` | Legacy seed account phone number with country code for old deployments; unset is fine, accounts are added in panel/bot | Optional |
| `MINIAPP_ORIGIN` | Mini App HTTPS address, i.e. `https://yourdomain` (compose/Caddy domain); leave empty without the Mini App | Optional |
| `DOMAIN` | Caddy domain in compose (automatic HTTPS); not needed for direct-port no-domain setups | Optional |
| `TG_PROXY` | `socks5://[user:pass@]host:port` or `http://...`; fill in when the server can't reach Telegram, empty = direct | Optional |
| `GUARD_BOT_POLLING` | `1` = bot long polling (default off; set 1 to enable the guardian) | Optional |
| `GUARD_BOT_TAKEOVER` | `1` = delete the old webhook at startup (once) | Optional |
| `PORT` | Panel listen port, default `8000` | Optional |
| `DISPLAY_TZ` | Panel display timezone, default `Asia/Taipei` | Optional |
| `CHECK_INTERVAL` | How often the guardian checks sessions (seconds), default `60` | Optional |
| `POLL_INTERVAL` | How often the guardian polls pending decisions (seconds), default `30` | Optional |
| `AUTO_REVOKE_AFTER` | Seconds before a new-device alert auto-revokes with no action, default `600`, range 0–3600 (0 = revoke the moment it appears; per-account adjustable in the panel, under-30 saves show a risk warning) | Optional |
| `AUTO_CODE_AFTER` | Seconds before a code alert auto-runs the default scheme (invalidate/Flood protection) with no action, default `300`, range 0–3600 (0 = emergency state, executes immediately; per-account adjustable in the panel, under-30 saves show a risk warning) | Optional |
| `HEARTBEAT_INTERVAL` | Guardian heartbeat interval (seconds), default `300` | Optional |
| `ONBOARD_POLL_INTERVAL` | Add-account flow poll interval (seconds), default `5` | Optional |
| `DISCONNECT_EXIT_AFTER` | Exit-and-reconnect after a session disconnects this long (seconds), default `1800` | Optional |
| `GUARDIAN_STATE_PATH` | Guardian state file path, default `sessions/guardian_state.json` | Optional |
| `VAPID_PRIVATE_KEY` | Web Push VAPID private key (base64url); unset auto-generates on first start into `sessions/vapid.json` | Optional |

## Desensitization notes

This is the open-source edition; it contains no real secrets or personal information:

| Item | How it looks here | What you do |
| --- | --- | --- |
| Panel password, bot token, your user ID, API ID/Hash, phone numbers | Not in the code at all; everything comes from environment variables (table above) | Fill in your own values per the table; never hardcode them, never commit them to Git |
| VAPID push keys | Auto-generated on first start into `sessions/vapid.json`, or supplied via `VAPID_PRIVATE_KEY` | Keep them safe, don't commit |
| Session files (`sessions/*.session`, `sessions/guardian_state.json`, etc.) | Not in the repo. A session file is a login credential generated after logging into Telegram — like a browser's "remember me"; with it, anyone can log in as you without a code | `.gitignore` already excludes them; never commit or send them to anyone |
| Built-in default API platforms | Telegram's official public API ID/Hash values (Android, iOS, Desktop — published in Telegram's open-source clients) | Apply for your own at my.telegram.org and fill them into the custom platform if you prefer |

Beyond that the code is complete — no features removed, no backdoors; audit away.

## Security notes

- **Session files are your Telegram login state.** Guard `.session` files in `sessions/` carefully: never send them to anyone, commit them to Git, or upload them anywhere public. Losing one means losing the account.
- **Don't tap "Terminate all other sessions" in Telegram.** The panel's own session is among them; terminating it cuts off monitoring and you'd have to re-authorize. Terminate only sessions you don't recognize, one by one.
- **A monitor session younger than 24 hours can't terminate other sessions.** That's a Telegram restriction (FRESH_RESET_AUTHORISATION_FORBIDDEN), not a bug. During the first day after deployment, new half-logins can only be ended manually in Telegram.
- **Flood protection locks you out too.** For a while after it triggers (usually about an hour), the number can't receive login codes and can't log in on new devices; already logged-in devices are unaffected. Think before using it, and don't set sustained Flood protection too frequently.
- **Codes and 2FA passwords pass through only briefly.** When adding an account, the code / 2FA password you enter in the bot's add page (Mini App) goes to the server over HTTPS, is consumed by the monitor and cleared immediately, used once in memory, and never logged. Don't send codes as chat messages — the account owner sending one invalidates it.
- **The bot only recognizes OWNER_ID and the authorization list.** Messages and button taps from user IDs not in the authorization list are ignored entirely; authorized people see only accounts within their scope in both bot and panel, and can't edit the authorization list (only the owner/password login can).
- **No panel password, no start.** Without `TGAPI_ADMIN_PASSWORD` the process exits immediately; it never runs with a default password.

## Tests

```bash
python3 tests/test_merged.py            # panel + guardian regression (700 checks)
python3 -m unittest discover -s tests -p "test_bot.py"            # bot frontend (56 tests)
python3 -m unittest discover -s tests -p "test_guardian_state.py" # local state storage (28 tests)
```

Tests don't touch the network or real accounts: telethon / segno / pywebpush are replaced by stub modules.

## License

MIT License, see LICENSE.

Author: TG [@ziixiix](https://t.me/ziixiix)
