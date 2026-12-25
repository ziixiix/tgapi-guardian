# TG Guardian Panel — Code Panel + Telegram Account Security Guardian

[简体中文](README.md) | English

Author: TG [@ziixiix](https://t.me/ziixiix)

Skip the intro, start here: [ Deployment guide (Fork / own server / AI deployment)](#deployment-guide)

One process does two things: a Telegram login-code panel (receive codes, manage sessions) and TG Guardian anti-login protection (watch your accounts, alert you instantly when someone logs in from elsewhere or abuses your login code, and let you approve, kick, or invalidate the code in one tap). No Cloudflare — everything runs on your own server.

This is the panel edition (v0.7.4).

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
- **Authorization management**: in the dashboard's authorization section, grant panel access by Telegram user ID (TGID) and pick the visible scope — "only accounts they added" (default for new grants) or "all accounts"; each grant card has a scope control you can change anytime, effective immediately. The section title likewise has a magnifier (search by TGID), an eye (TGID masking, synced with account masking), and a v-shaped expand/collapse button (5 shown by default, state remembered). The owner and password login always see all accounts. Authorized people can also use the bot, but only see accounts within their scope there too; bot alerts and push notifications follow the same scope — "all accounts" grants receive every account's alerts plus startup notices, "only accounts they added" grants receive only their own accounts' alerts.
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
| `LICENSE` | Open-source license (MIT) |

**Tests**

| File | Role |
|---|---|
| `tests/test_merged.py` | Panel + guardian merged tests |
| `tests/test_bot.py` | Bot frontend tests |
| `tests/test_guardian_state.py` | Local state storage tests |


## Deployment guide
TG Guardian supports Fork deployment. Without your own server, fork this repo and deploy it on a container cloud platform such as Northflank; with a server, use Docker Compose. Both run the same code — the only difference is who hosts the long-running process.

### Pick a deployment option

| Option | For whom | Domain | Mini App |
|---|---|---|---|
| **Option 1: Fork + container cloud (recommended)** | No server | None to buy; platform HTTPS subdomain | Works |
| Option 2: Own server + domain | Has server and domain | Required; Caddy auto HTTPS | Works |
| Option 3: Own server, no domain | Has server, no domain | Not needed; port 8000 direct | Doesn't work |
| Option 4: Run Python directly | Manages processes/reverse proxy themselves | Depends on your proxy | Needs HTTPS |
| Option 5: AI deployment | Doesn't want to do it manually; has an AI assistant that can operate a server/platform | Depends on the option the AI picks | Same as above |

> ### About domains
>
> **The panel + bot themselves need no domain.** Only the **Mini App** (opening the panel inside the Telegram bot) needs an **HTTPS URL**. With Fork + container cloud, the platform's HTTPS subdomain works as-is; on your own server, use this repo's `docker-compose.yml` and set `DOMAIN=yourdomain` in `.env` (writing `https://yourdomain` also works, it's stripped automatically); Caddy requests certificates and reverse-proxies automatically — **no hand-written reverse-proxy config**. Set `MINIAPP_ORIGIN` to `https://yourdomain`. **If you don't use the Mini App, leave `MINIAPP_ORIGIN` empty** — browser panel + bot commands work fine with no domain at all.

### Prerequisites (all options)

1. **Create a bot**: message @BotFather → `/newbot`, pick a name and username, save the `BOT_TOKEN` (a long `digits:letters` string).
2. **Your numeric ID**: message @userinfobot anything to get your `OWNER_ID`. Only this ID can use the bot.
3. Pick a strong **panel admin password** (`TGAPI_ADMIN_PASSWORD`). Without it the process refuses to start; it never runs with a default password.
4. **Telegram API ID / Hash (optional but strongly recommended)**: open [ my.telegram.org ](https://my.telegram.org) → **API development tools** → any app name (e.g. `tgapi-guardian`), platform Desktop, rest blank; save `API_ID` and `API_HASH`. ⚠️ It runs without them (built-in official desktop credentials), but every deployment then shares one credential: identical device profiles, easy rate-limit collisions and risk-flag association, and if the credential gets restricted everyone sharing it is affected. **Fill in your own before adding accounts** (free to apply; switching midway may require re-login).

`BOT_TOKEN`, the panel password and `API_HASH` are secrets: put them only in platform environment variables or the server's `.env`, **never in your fork, never committed to Git, never posted in a group**. A fork is a public repo — writing secrets into it publishes them.

### Option 1: Fork + container cloud (recommended, no server needed)

The platform provides an HTTPS subdomain, so no domain purchase and no reverse-proxy setup, and the Mini App works right away. Northflank is used as the example; any container platform that builds a Dockerfile from a GitHub repo, mounts a persistent volume and exposes a public port works the same way.

#### Step 1: Fork the repo

Open [ ziixiix/tgapi-guardian ](https://github.com/ziixiix/tgapi-guardian) and click **Fork** (top right) into your own GitHub account. Don't edit code in your fork — updates come from syncing upstream, and edits cause conflicts.

#### Step 2: Create the service on the platform

1. Create a service/app, choose **deploy from a GitHub repository**, connect GitHub and pick your forked `tgapi-guardian` repo, branch `main`.
2. Build from the repo-root **`Dockerfile`** (not the platform's auto-detected language runtime).
3. If asked for a start command, leave it empty to use the image default.

#### Step 3: Set environment variables

Add each of these in the platform's **environment variables** settings (the platform reads only what's set there, not the repo's `.env.example`):

| Variable | Value |
|---|---|
| `TGAPI_ADMIN_PASSWORD` | Your panel admin password |
| `BOT_TOKEN` | Bot token from @BotFather |
| `OWNER_ID` | Your Telegram numeric ID |
| `GUARD_BOT_POLLING` | `1` (**required** — without it the bot never starts) |
| `API_ID` / `API_HASH` | Your own API credentials, strongly recommended (prerequisite step 4) |

Don't set `DOMAIN` (that's for Caddy on your own server). Leave `MINIAPP_ORIGIN` empty for now; you'll fill it in step 5 once you have the platform address.

#### Step 4: Persistent volume + public port (most important)

1. **Mount a persistent volume** at **`/app/sessions`**. Account login sessions and guardian state live there. **Without it, a container restart wipes all accounts** — don't skip this.
2. **Port**: add port `8000` as **public (HTTP)**; the platform gives you an `https://xxx` address.

Deploy, wait for build and startup, then open `https://platform-address/admin` and log in with `TGAPI_ADMIN_PASSWORD`.

#### Step 5: Enable the Mini App (optional)

1. Back in platform environment variables, add `MINIAPP_ORIGIN` = `https://platform-address` (the address from step 4, no trailing slash), save and redeploy once.
2. @BotFather → your bot → Bot Settings → Menu Button / Mini App, URL `https://platform-address/app`.
3. Send `/start` to your bot and tap "📱 Open panel" in the main menu; the full panel opening inside Telegram means it works.

#### Updating later

When upstream releases a new version: open your fork → **Sync fork** → **Update branch**. Platforms connected to the repo rebuild automatically; if auto-deploy is off, redeploy manually once. Sessions and settings in the volume are untouched — no need to re-add accounts.

#### Fork deployment notes

- **Session files are account login credentials**; pick a trustworthy platform. With `sessions/` anyone can log in as you without a code — never download and send those files to anyone.
- **Free tiers: watch sleep and volume size.** The guardian must stay online long-term; avoid tiers that sleep for long stretches — asleep means unguarded and no alerts.
- A few minutes without a running instance during platform restarts/migrations is normal; frequent restarts mean switching tier or platform.
- No secrets in the fork. Environment variables go in the platform backend only; never commit `.env` (`.gitignore` already excludes it — don't force-add).

### Option 2: Own server + domain (Docker Compose + Caddy auto HTTPS)

Requires Docker on the server, DNS pointing at it, and ports 80/443 open and free.

```bash
git clone https://github.com/ziixiix/tgapi-guardian.git
cd tgapi-guardian
cp .env.example .env
# Edit .env: TGAPI_ADMIN_PASSWORD / BOT_TOKEN / OWNER_ID,
# API_ID / API_HASH (recommended), DOMAIN=yourdomain,
# MINIAPP_ORIGIN=https://yourdomain, keep GUARD_BOT_POLLING=1
docker compose up -d
```

Open `https://yourdomain/admin`, log in and add accounts; send `/start` to your bot. Certificate issuance, renewal and reverse proxying are all handled by Caddy. Sessions live in `./sessions` (compose mounts the volume) and survive restarts — don't delete that directory.

Mini App (optional): @BotFather → your bot → Bot Settings → Menu Button / Mini App, URL `https://yourdomain/app`.

Update with `git pull && docker compose up -d --build`; `sessions/` and `.env` are untouched.

### Option 3: Own server, no domain (port 8000 direct)

No file edits; use the no-domain compose file:

```bash
git clone https://github.com/ziixiix/tgapi-guardian.git
cd tgapi-guardian
cp .env.example .env
# Edit .env: TGAPI_ADMIN_PASSWORD / BOT_TOKEN / OWNER_ID,
# API_ID / API_HASH (recommended), keep GUARD_BOT_POLLING=1;
# leave DOMAIN / MINIAPP_ORIGIN unset
docker compose -f docker-compose.nodomain.yml up -d --build
```

(Picking `docker-compose.nodomain.yml` in Baota's Docker manager also works; note `.env` must sit next to the compose file — Baota's environment-variable form and the directory `.env` are different things, and values in the wrong place never reach the program.)

Open the panel at `http://serverIP:8000/admin`. Panel and bot work fully; only the Mini App is unavailable (it needs an HTTPS URL, see above). This is plain HTTP — the panel password crosses the network unencrypted — so treat it as trusted-network or temporary use; long-term, prefer option 1 or 2.

### Option 4: Run Python directly (no Docker)

Requires **Python 3.12+** (the code uses 3.12 syntax; older versions raise `SyntaxError: f-string: unmatched '['`. Panel-bundled Pythons such as Baota's are often old — don't run it with those).

```bash
git clone https://github.com/ziixiix/tgapi-guardian.git
cd tgapi-guardian
pip install -r requirements.txt
cp .env.example .env
# Edit .env, then load it into the environment before starting
# (the program reads environment variables only, not the .env file):
set -a; . ./.env; set +a
python3 main.py
```

The panel listens on port `8000` (`PORT` to change). For HTTPS and the Mini App, put your own reverse proxy (Caddy/Nginx) in front and set `MINIAPP_ORIGIN` to its HTTPS address. Manage process supervision (autostart, crash restart) yourself with systemd or supervisor, and don't delete `sessions/`.

### Option 5: AI deployment (hand this guide to an AI)

Let an AI assistant that can operate a browser, server or cloud platform (Muse, Claude, Codex, etc.) deploy it following this guide. AI deployment isn't a fifth hosting type — the AI executes one of the four options above for you: option 1 (Fork + container cloud) without a server, option 2/3 with one.

Copy this prompt to the AI and answer its questions:

```text
Deploy this project for me: https://github.com/ziixiix/tgapi-guardian
Read the "Deployment guide" section of the repo README in full before starting. Requirements:
1. No server from me = option 1 (Fork + container cloud); server provided = option 2/3.
2. Environment variables must be complete: TGAPI_ADMIN_PASSWORD, BOT_TOKEN, OWNER_ID,
   GUARD_BOT_POLLING=1, plus API_ID/API_HASH if I provide them.
3. The persistent volume must mount at /app/sessions and port 8000 must be public;
   deployment is not done until both are confirmed.
4. Secrets go only into platform environment variables or the server .env — never into
   the repo, never committed to Git, and never repeat my token or password back to me.
5. Verify afterwards: panel /admin opens and logs in, shows server online,
   bot replies to /start and /status. Report the panel address and verification
   results; state plainly anything unverified instead of claiming success.
6. I enter add-account codes and 2FA passwords myself in the panel/Mini App;
   don't ask me to send codes in chat.
```

Three things to watch:

- **How secrets reach the AI**: fill `BOT_TOKEN`, panel password and `API_HASH` into the platform backend yourself when you can, and let the AI do the rest; if they must pass through the AI, consider resetting the token in @BotFather and changing the panel password after deployment. Login codes and 2FA passwords never go in chat — enter them on the add-account page yourself.
- **Two must-check items**: the `/app/sessions` volume and `GUARD_BOT_POLLING=1`. These are what AIs most often miss — no volume means accounts wiped on restart, no polling means a dead bot. Have it show a screenshot or the config as proof.
- **Platform account access**: after the AI operates your GitHub/cloud accounts, review what services it created, which ports it opened and which environment variables it set; delete anything you don't recognize. Session files are login credentials — use trustworthy platforms and AI tools.

### Server can't reach Telegram (e.g. mainland China hosts): set a proxy

Add one line to `.env` or the platform environment variables and all outbound connections (account MTProto + bot Bot API) go through it:

```ini
TG_PROXY=socks5://username:password@proxyhost:port
# or
TG_PROXY=http://username:password@proxyhost:port
```

- An `https://` prefix is treated as HTTP CONNECT; unset = direct.
- A malformed format fails startup with a clear error — never a silent direct fallback.
- The startup log prints `Telegram 出站连接：socks5://host:port` (no credentials); check that line to confirm the proxy is active (`docker compose logs app` for compose).
- Web Push doesn't use this proxy; on proxy-only networks push may fail while guardian and bot alerts keep working.

### First use: add accounts + verify the deployment

1. Open `/admin`, log in, and confirm "server online" shows on the panel/anti-login page.
2. Add an account: panel "Add account" page, or the bot main menu's "➕ Add account" (Mini App). Enter the phone number (with country code) to get a code, then enter code + 2FA password (blank if none) in one submit; QR login also works. Codes and 2FA passwords go only through this web form — **never send them as chat messages**, since the owner sending a login code as a message invalidates it.
3. Bot-added accounts join code panel + anti-login protection by default; panel-added accounts are code-only — tap "Add protection" on the anti-login page to protect them.
4. Send the bot `/start` and `/status`; replies showing your new account mean the deployment works.
5. Tune per account in the panel detail: default code-handling scheme (invalidate/Flood protection, circuit breaker, sync), both countdowns, sustained Flood protection — all panel settings, effective immediately, no bot commands for them.

### Backup and migration

To back up or move servers, take exactly one thing: **the whole `sessions/` directory** (session files, guardian state, authorization list, push keys). Put it back in place on the new machine with the same environment variables and accounts/settings are all there, no re-login. `sessions/` is a login credential — don't upload backups to public drives or send them to anyone.

### Environment variables

| Variable | Required | Description |
|---|---|---|
| `TGAPI_ADMIN_PASSWORD` | ★ | Panel admin password; refuses to start if unset |
| `BOT_TOKEN` | ★ | Bot token from @BotFather |
| `OWNER_ID` | ★ | Your Telegram numeric ID; only this ID can use the bot |
| `GUARD_BOT_POLLING` | ★ | Must be `1` for bot long polling; prefilled in `.env.example`, add manually on platforms |
| `API_ID` / `API_HASH` | | ⚠️ Optional but strongly recommended to use your own: apply free at [ my.telegram.org ](https://my.telegram.org), fill in before adding accounts (switching midway may require re-login). Unset uses the built-in official desktop credentials — shared by every deployment, identical device profiles, easy rate-limit collisions and risk-flag association; if restricted, everyone sharing it is affected |
| `MINIAPP_ORIGIN` | | Mini App HTTPS address, e.g. `https://yourdomain` or `https://platform-address` (no trailing slash); empty without the Mini App |
| `DOMAIN` | | Option 2 only: Caddy domain in compose (auto HTTPS); unused otherwise |
| `TG_PROXY` | | `socks5://[user:pass@]host:port` or `http://...`; fill in when Telegram is unreachable, empty = direct |
| `GUARD_BOT_TAKEOVER` | | `1` deletes the bot's old webhook once at startup; use if the bot had a webhook and receives nothing, otherwise keep `0` |
| `PORT` | | Panel listen port, default `8000`; on container platforms usually unchanged, just expose it |
| `DISPLAY_TZ` | | Panel display timezone, default `Asia/Taipei` |
| `AUTO_CODE_AFTER` | | Seconds before a code alert auto-runs the default scheme, default `300`, range 0–3600 (0 = emergency, immediate); per-account adjustable in the panel |
| `AUTO_REVOKE_AFTER` | | Seconds before a new-device alert auto-revokes, default `600`, range 0–3600 (0 = immediate); per-account adjustable in the panel |
| `PHONE` | | Legacy seed account phone (with country code); unset is fine, accounts are added in panel/bot |
| `CHECK_INTERVAL` / `POLL_INTERVAL` / `HEARTBEAT_INTERVAL` / `ONBOARD_POLL_INTERVAL` / `DISCONNECT_EXIT_AFTER` | | Guardian polling/tuning values; defaults in `.env.example`, normally untouched |
| `GUARDIAN_STATE_PATH` | | Guardian state file path, default `sessions/guardian_state.json` |
| `VAPID_PRIVATE_KEY` | | Web Push VAPID private key (base64url); unset auto-generates into `sessions/vapid.json` |

### FAQ

- **Bot doesn't respond**: first check `GUARD_BOT_POLLING` is `1` (the easiest thing to miss on platforms); then `BOT_TOKEN`/`OWNER_ID` typos (the sender must be `OWNER_ID` themselves); if the bot previously had a webhook, set `GUARD_BOT_TAKEOVER=1` and restart once. Still dead means the server can't reach Telegram — switch servers or set `TG_PROXY`.
- **Panel opens but shows offline / guardian not started**: usually `BOT_TOKEN` or `OWNER_ID` missing, which disables the guardian; fill them in and restart.
- **Exits immediately with a password error**: `TGAPI_ADMIN_PASSWORD` unset or empty. On platforms check the variable saved and redeploy; with compose check `.env` sits next to the compose file and the `change-me-to-a-strong-password` placeholder was replaced.
- **Accounts gone after restart**: sessions weren't persisted. Fork + platform means the volume is missing or mounted at the wrong path — it must be `/app/sessions`; with compose, don't delete `./sessions`. Carry the whole `sessions/` when migrating.
- **Mini App won't open**: it must be HTTPS. Check `MINIAPP_ORIGIN` is your HTTPS address (no trailing slash), @BotFather has `https://your-address/app`, and you redeployed after changing it. Panel and bot need no domain (see top).
- **Platform didn't auto-deploy after Sync fork**: syncing only updated GitHub; redeploy manually if auto-deploy is off. Build failures: check platform build logs and confirm the build still uses the root `Dockerfile`.
- **Sync fork reports conflicts**: you edited code in your fork. If nothing important, discard your commits on the fork page and sync upstream; from now on don't edit the fork — settings live in environment variables and the panel.
- **TG_PROXY format error at startup**: follow the format in the error, `socks5://[username:password@]host:port`, including the port.
- **`SyntaxError: f-string: unmatched '['`**: Python too old; the code needs 3.12+. Deploy with Docker (image is 3.12) or upgrade Python.
- **Ports 80/443 taken (option 2)**: another site/reverse proxy is on the server. Use option 3 direct port, or have the existing proxy forward your domain to panel port 8000 (then `MINIAPP_ORIGIN` is that HTTPS domain).
- **Can't kick a new device right after deploying**: a monitor session younger than 24 hours can't terminate other sessions — a Telegram restriction (FRESH_RESET_AUTHORISATION_FORBIDDEN), not a bug. On day one, rely on code invalidation / Flood protection and ending sessions manually in Telegram.

## Common bot commands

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
