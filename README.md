# TG Guardian 面板版 — 接码面板 + Telegram 账号安全守护

作者：TG https://t.me/ziixiix

一个进程同时做两件事：Telegram 接码面板（收验证码、管理会话）和 TG Guardian 反登录守护（看住你的账号，有人异地登录或盗用验证码时立刻提醒你，一键放行或踢掉冻结）。不用 Cloudflare，所有东西都在你自己的服务器上跑。

这是面板版（v0.7.1）

只有守护功能、不带面板的轻量化旧版（Cloudflare Worker + 独立监控）在  https://github.com/ziixiix/tg-guardian

## 它能做什么

### 接码面板（浏览器打开，支持装到手机主屏幕当 App 用）
- **收验证码**：账号收到 Telegram 登录验证码（777000 的消息）时，面板上直接显示，不用翻手机。
- **账号管理**：账号列表、状态、标签、备注名；换手机号、改二级密码都在面板里做。仪表盘账号列表和反登录页「受保护账号」列表默认最多显示 5 个（多了有展开/收起，展开状态会记住上一次），标题旁有放大镜按手机号/标签搜索、眼睛切换手机号脱敏显示（两处脱敏状态同步）。每张账号卡片最右边有六点手柄，按住拖动就能排序，顺序存在服务端，浏览器面板和机器人 Mini App 面板看到的是同一份；仪表盘和反登录两边的顺序默认独立、各排各的，双击任意手柄开启两边同步（以双击那边的顺序为准对齐另一边，之后拖哪边另一边都跟，手柄变蓝表示同步中），再双击取消同步。
- **会话下载**：把账号的登录会话（.session 文件）下载下来备份。
- **会话保活**：超过 25 天没动的会话自动连一次、保持有效。
- **推送通知**：支持 Web Push（VAPID），手机装成 PWA 后能收到提醒。推送内容只有标题和一句话，绝不含验证码、密码。

### 反登录守护（机器人 + 面板「反登录」页）
- **新设备登录提醒**：你的账号在新设备上登录时，机器人马上发提醒，显示设备、应用、地点、IP 和时间，你点「是我本人」放行，点「踢掉」就把那个会话注销掉。10 分钟没反应，它自动帮你踢掉。
- **验证码提醒（防半登录）**：有人请求了你的登录验证码（777000 的消息），机器人马上提醒你。验证码本身就是一次「半登录」，点「同意」放行，点「拒绝」就冻结二级密码。
- **Flood 保护**：拒绝后，监控端触发 Telegram 的登录次数限制（Flood），在一段时间内谁也登不进这个账号——包括你自己。已经登录的设备不受影响。
- **持续 Flood 保护**：定时触发一次 Flood 保护，可以只触发一次、每隔一段时间循环触发、或者触发指定次数后停止。
- **多账号**：一个机器人可以同时看住你名下的多个 Telegram 账号。
- **暂停保护**：`/pause_guard` 可以暂停全部或单个账号的自动注销 / 自动冻结（暂停期间告警照常发、按钮手动点照常生效），`/resume_guard` 恢复。
- **改账号显示名**：机器人里显示的账号名字可以自定义（`/rename_account`），名字不能重复。
- **自检与状态**：`/status` 看账号和会话，`/devices` 看设备列表，`/security_check` 做安全检查，`/flood_status` 看 Flood 状态。

### Mini App（在 Telegram 机器人里打开完整面板）
- 机器人主菜单的「📱 打开面板」按钮，在 Telegram 里直接打开完整面板（仪表盘、账号、添加账号、会话下载、反登录，全部都有）。全屏打开时状态栏颜色跟随面板底色（浅色面板深色字、深色面板白字），时间信号看得清。
- **授权管理**：在仪表盘「授权管理」区按 Telegram 用户 ID（TGID）给别人开面板权限，并选可见范围——「仅查看本人添加的账号」（新增默认）或「查看全部账号」；每张授权卡片旁有「权限管理」可随时改范围，保存立即生效。「授权管理」标题旁同样有放大镜（按 TGID 搜索）、眼睛（TGID 脱敏显示，和账号脱敏同步开关）、展开/收起 v 形按钮（默认最多显示 5 个，展开状态记住上一次）。主人和密码登录始终能看全部账号。被授权的人也能用机器人，但机器人里同样只看得到自己范围内的账号；推送通知也按范围过滤。
- **添加账号（Mini App 网页表单）**：点「➕ 添加账号」，填手机号发验证码，再把验证码和二级密码（没有可不填）一次填好、一次提交，当场完成登录；也可以在页面里用扫码登录，二维码直接显示在页面里，30 秒有效、自动刷新。验证码和二级密码只走这个网页表单、绝不经过聊天消息——账号本人把登录验证码发成消息会让验证码失效，所以没有 /code、/2fa 这类命令。
- 机器人登录的账号默认同时加入接码和反登录保护；面板里登录的账号默认只接码，要保护就去「反登录」页点「添加保护」（没有待添加的账号时，这个框会自动隐藏）。
- 面板顶部 TGAPI 旁边的 v 形按钮可以收起/展开菜单，状态会记住上一次；机器人 Mini App 面板里不显示「退出登录」。

## 架构

```
你的 Telegram 账号 ──(MTProto)──► 面板进程 main.py（一台服务器）
                                        │
                                        ├─ 接码面板（HTTP 服务，/admin）
                                        ├─ 守护监控 guardian.py（每 60 秒检查一次会话）
                                        ├─ 守护逻辑 guardian_backend.py（本机状态 + 判定）
                                        ├─ 状态 guardian_state.py（sessions/guardian_state.json）
                                        ├─ 机器人 bot.py（长轮询 getUpdates，无 webhook）
                                        └─ 推送 push.py（Web Push / VAPID）
```

- **一个进程**：面板、监控、机器人都在同一个 Python 进程里，机器人用长轮询收消息，不用 webhook、不用 Cloudflare。
- **状态存本地**：守护状态存在 `sessions/guardian_state.json`（一个 JSON 文件，原子写、有 .bak 备份）；会话文件也在 `sessions/` 里。
- **面板的会话就是守护的会话**：守护直接用面板登录好的 Telegram 会话检查，不另外建连接。

## 原理：反登录是怎么实现的

Telegram 登录分两步：先请求验证码（发到你的 Telegram 应用内，就是 777000 发来的那条消息），再输验证码和二级密码。只要有人请求了验证码，哪怕他还没输对，就已经是一次「半登录」。

- **监控端**：它用你自己的 Telegram 账号保持一个已授权会话（Telethon / MTProto），所以能看到这个账号的全部授权会话，也能实时收到 777000 的验证码消息。
- **新设备**：监控端会检查授权会话，发现多出来的会话就提醒你；你点「踢掉」，它就用自己的已授权会话把那个会话注销掉。收到验证码后的 5 分钟内，检查会加快到每 3 秒一次，5 分钟后恢复每 60 秒。
- **验证码**：777000 的消息一到就实时提醒你；你点「拒绝」，监控端冻结这个账号的二级密码，对方拿着验证码也登不进来。
- **Flood 保护**：监控端触发 Telegram 的 Flood 保护。触发后一段时间内，这个手机号收不到验证码、谁也登不进新设备——包括你自己；已经登录的设备不受影响。这就是「反登录」：不是去改密码，而是让 Telegram 暂时拒绝所有新登录。

## 文件说明

仓库里每个文件是干什么的：

**入口与面板**

| 文件 | 职责 |
|---|---|
| `main.py` | 面板主程序：接码面板、账号管理、Mini App 与守护进程入口 |
| `bot.py` | 机器人前端：指令、键盘、告警发送与 Mini App 入口 |
| `push.py` | Web Push 推送：面板 PWA 的手机通知（VAPID） |
| `sw.js` | Service Worker：接收推送通知并在点击时打开面板 |
| `icon.png` | 面板图标（PWA / 主屏幕图标） |
| `tg_proxy.py` | 代理支持：`TG_PROXY` 让 Telegram 出站连接走 SOCKS5/HTTP 代理 |

**守护**

| 文件 | 职责 |
|---|---|
| `guardian.py` | 反登录守护核心：新设备登录监测、Flood/2FA 保护与处置 |
| `guardian_backend.py` | 守护后端接口：连接守护逻辑、面板与本地状态 |
| `guardian_state.py` | 本地状态存储：守护设置、授权与记录的 JSON 持久化 |

**部署**

| 文件 | 职责 |
|---|---|
| `docker-compose.yml` | 一键部署（有域名）：面板 + Caddy 自动 HTTPS 反向代理 |
| `docker-compose.nodomain.yml` | 一键部署（无域名）：面板 8000 端口直连，无 HTTPS、Mini App 不可用 |
| `Dockerfile` | 容器镜像构建：面板运行环境 |
| `requirements.txt` | Python 依赖清单 |
| `.env.example` | 环境变量示例：复制为 `.env` 后填自己的值 |
| `.gitignore` | Git 忽略清单（会话、`.env` 等不进仓库） |

**文档**

| 文件 | 职责 |
|---|---|
| `README.md` | 项目说明（本文件） |
| `DEPLOY.md` | 部署教程：自有服务器一步步部署与常见问题 |
| `LICENSE` | 开源协议（MIT） |

**测试与工具**

| 文件 | 职责 |
|---|---|
| `tests/test_merged.py` | 面板与守护合并版测试 |
| `tests/test_bot.py` | 机器人前端测试 |
| `tests/test_guardian_state.py` | 本地状态存储测试 |
| `tools/migrate_d1_to_local.mjs` | 迁移工具：把旧版 Worker 的 D1 数据迁到本地状态 |

## 快速开始

### 1. 准备工作

你需要：

- 一个 Telegram 账号（要被守护的账号）。
- 一台能长期运行 Python 的服务器（VPS、家里的电脑、树莓派都行，Python 3.12 以上（代码用了 3.12 新语法，旧版会报 SyntaxError；用 docker compose 部署则不用管，镜像里已是 3.12））。
- 一个 Telegram 机器人（下面第 2 步创建）。

### 2. 创建 Telegram 机器人

1. 在 Telegram 里打开 @BotFather，发 `/newbot`，按提示起个名字和用户名。
2. 记下它给你的 **BOT_TOKEN**（一长串 `数字:字母`）。
3. 再去 @userinfobot 发任意消息，它会告诉你自己的 Telegram 用户 ID，记下这个 **OWNER_ID**（一串数字）。

### 3. 申请 Telegram API ID / Hash（可选但推荐）

1. 打开 https://my.telegram.org ，用你的 Telegram 账号登录。
2. 点 **API development tools**，填一个应用名（随便填，比如 `tgapi-guardian`），平台选 Desktop，其他留空，点创建。
3. 记下 **API_ID**（数字）和 **API_HASH**（字符串）。这两个只标识「你的应用」，不标识账号，多个账号共用同一份。⚠️ 不申请也能跑（不填就用内置的官方桌面端凭证），但有风险：所有部署共用同一份凭证，设备画像相同，容易撞限流、被风控关联，凭证一旦被限制所有共用者一起受影响。强烈推荐添加账号前就填好自己的（免费申请，中途换可能需重新登录）。

### 4. 部署

> **先说清域名这件事**：**面板 + 机器人本身不需要域名。** 只有 **Mini App**（在 Telegram 机器人里打开面板）需要一个 **HTTPS 网址**。自有服务器部署时，用本仓库的 `docker-compose.yml`，在 `.env` 里填 `DOMAIN=你的域名`（填成 `https://你的域名` 也行，会自动剥掉），Caddy 会自动申请证书、自动反代，**不用手写反向代理配置**；`MINIAPP_ORIGIN` 填 `https://你的域名` 即可。**不用 Mini App 的话 `MINIAPP_ORIGIN` 留空**，浏览器开面板 + 机器人指令照常用，完全不需要域名。更详细的照填版教程见 [DEPLOY.md](DEPLOY.md)。

#### 方式一：docker compose + Caddy 自动 HTTPS（推荐）

```bash
git clone https://github.com/ziixiix/tgapi-guardian.git
cd tgapi-guardian
cp .env.example .env
# 编辑 .env：填 TGAPI_ADMIN_PASSWORD / BOT_TOKEN / OWNER_ID，
# DOMAIN=你的域名，MINIAPP_ORIGIN=https://你的域名（域名 DNS 先解析到服务器，80/443 放行）
docker compose up -d
```

打开 `https://你的域名/admin`，用 `TGAPI_ADMIN_PASSWORD` 登录面板。证书申请、续期、反向代理全由 Caddy 自动完成。会话存在 `./sessions`（compose 已挂卷），重启不丢，别删这个目录。

#### 方式二：没有域名，端口直连

不用改任何文件，直接用无域名版 compose：`docker compose -f docker-compose.nodomain.yml up -d --build`（宝塔 Docker管理器里选这个文件也行）。`DOMAIN` / `MINIAPP_ORIGIN` 都不用填，用 `http://服务器IP:8000/admin` 打开面板。面板和机器人功能都正常，只是 Mini App 用不了（需要 HTTPS 网址，见上面说明）。

也可以不用 Docker，直接跑：

```bash
pip install -r requirements.txt
cp .env.example .env
# 编辑 .env，填好变量
python3 main.py
```

#### 方式三：容器云平台（Northflank 等，没服务器也能部署）

没有自己的服务器，可以部署到 Northflank 这类容器云平台：平台自带 HTTPS 子域名，不用买域名、不用配反向代理，Mini App 直接能用。

1. 把本仓库 Fork 到你自己的 GitHub。
2. 平台里新建服务，选从 GitHub 仓库部署，构建方式选仓库根目录的 `Dockerfile`。
3. 在平台的环境变量里填 `TGAPI_ADMIN_PASSWORD` / `BOT_TOKEN` / `OWNER_ID`（API 凭证推荐填自己的，见上一步）。`DOMAIN` 不用填（那是自有服务器 Caddy 用的）。
4. **挂持久化卷**：新建一个 Volume 挂到 `/app/sessions`。不挂的话容器一重启账号全没，这步最重要。
5. 端口开 `8000` 并设为公开，平台会给你一个 `https://xxx` 地址。打开 `https://平台地址/admin` 登录面板。
6. 要用 Mini App：`MINIAPP_ORIGIN` 填 `https://平台地址`，BotFather 里 Menu Button / Mini App 网址填 `https://平台地址/app`。

注意：会话文件等于账号登录凭证，平台要选可信的；免费档注意休眠和卷容量，守护要长期在线，别选会长时间休眠的档位。

#### 服务器连不上 Telegram（国内机器等）：填代理

在 `.env` 里加一行，所有出站连接（账号 MTProto + 机器人 Bot API）都会走这个代理：

```ini
TG_PROXY=socks5://用户名:密码@代理主机:端口
# 或
TG_PROXY=http://用户名:密码@代理主机:端口
```

`https://` 开头按 HTTP CONNECT 处理；不填 = 直连。格式写错启动时会直接报错并告诉你正确格式，不会静默直连；启动日志会打印 `Telegram 出站连接：socks5://主机:端口`（不打印用户名密码），看这一行确认代理生效。

第一次启动还没有账号，打开面板登录后按下一步添加账号即可。

### 5. 添加账号

账号都在面板或机器人里添加，不用在环境变量里预填手机号。添加账号有两种办法：

- **机器人里加（推荐）**：点机器人主菜单里的「➕ 添加账号」按钮，会在机器人里打开一个添加页面（Mini App）：填手机号（带国家区号，可以带 `+` 和空格）和一个显示名字，点「发送验证码」；把 Telegram 发来的验证码填进去；账号开了二级密码的，把二级密码也一起填上（没开就留空），点「提交登录」，一次完成。也可以在页面里选扫码登录。
- **面板里加**：打开面板「添加账号」页，流程一样。

加完后机器人发 `/accounts` 能看到所有账号。机器人登录的账号默认同时加入接码和反登录保护；面板里登录的账号默认只接码，要保护就去面板「反登录」页点「添加保护」。

### 6. 机器人常用命令

| 命令 | 说明 |
| --- | --- |
| `/start` | 启动机器人 |
| `/help` | 显示本帮助 |
| `/usage` | 指令用法 |
| `/accounts` | 账号列表和状态 |
| `/rename_account [手机号或名字] <新名字>` | 改账号名字 |
| `/change_phone <旧手机号> <新手机号>` | 迁移记录 |
| `/remove_account <手机号>` | 删除一个账号 |
| `/status` | 整体状态 |
| `/devices` | 已登录设备 |
| `/logs` | 最近告警 |
| `/login_guard` | 防护状态和当前设置 |
| `/flood_status` | 已记录的状态 |
| `/security_check` | 防护系统配置 |
| `/alert_on [账号]` | 开启安全异常告警 |
| `/alert_off [账号]` | 关闭安全异常告警 |
| `/pause_guard [账号] [分钟]` | 暂停保护 |
| `/resume_guard [账号]` | 恢复保护 |
| `/clear_alerts [账号]` | 手动清空最近告警 |
| `/clear_flood [账号]` | 手动清除保护状态 |
| `/check_flood [账号]` | 手动检查保护状态 |
| `/set_guard <秒> [账号]` | 验证码无人确认后自动冻结二级密码的时间 |
| `/set_revoke <秒> [账号]` | 新设备无人确认后自动注销的时间 |
| `/sustain_flood_on [分钟] [账号]` | 开启，到时间自动触发一次 Flood 保护（不填默认 30 分钟，最长 1440 分钟） |
| `/sustain_flood_off [账号]` | 关闭 |
| `/ping` | 机器人是否在线 |

### 7. Mini App 设置（可选）

想在机器人里用 Mini App 打开完整面板：

1. 在 @BotFather 里对你的机器人发 `/newapp`，按提示填好（Web App URL 填 `https://你的域名/app`）。
2. 把 `MINIAPP_ORIGIN` 设成 `https://你的域名`（compose 里 Caddy 的域名），`GUARD_BOT_POLLING=1`。
3. 机器人主菜单会出现「📱 打开面板」按钮，点开就是完整面板。

Mini App 要求 HTTPS 网址；面板和机器人本身不需要域名，不用 Mini App 时 `MINIAPP_ORIGIN` 留空。给别人开面板权限在「仪表盘」的授权管理区按 TGID 添加，并选可见范围（仅本人添加的账号 / 全部账号）。

## 环境变量表

| 变量名 | 说明 | 重要程度 |
| --- | --- | --- |
| `TGAPI_ADMIN_PASSWORD` | 面板登录密码，自己设一个强的 | 必填（没设拒绝启动） |
| `BOT_TOKEN` | 第 2 步得到的机器人 token | 必填（要开守护） |
| `OWNER_ID` | 第 2 步得到的你的用户 ID | 必填（要开守护） |
| `API_ID` / `API_HASH` | ⚠️ 可选，但强烈推荐填自己的：my.telegram.org 免费申请，添加账号前填好（中途换可能需重新登录）。不填会用内置的官方桌面端凭证——所有部署共用同一份，设备画像相同，容易撞限流、被风控关联，凭证一旦被限制所有共用者一起受影响，有账号风险 | 可选（推荐填） |
| `PHONE` | 旧部署兼容的种子账号手机号，带国家码；不填没影响，账号在面板/机器人里添加 | 可选 |
| `MINIAPP_ORIGIN` | Mini App 的 HTTPS 地址，即 `https://你的域名`（compose/Caddy 的域名）；不用 Mini App 留空 | 可选 |
| `DOMAIN` | compose 里 Caddy 的域名（自动 HTTPS）；无域名端口直连时不用 | 可选 |
| `TG_PROXY` | `socks5://[用户:密码@]主机:端口` 或 `http://...`；服务器连不上 Telegram 时填，留空直连 | 可选 |
| `GUARD_BOT_POLLING` | `1` = 机器人用长轮询（默认关；开守护要设 1） | 可选 |
| `GUARD_BOT_TAKEOVER` | `1` = 启动时删掉旧的 webhook（只删一次） | 可选 |
| `PORT` | 面板监听端口，默认 `8000` | 可选 |
| `DISPLAY_TZ` | 面板显示时间的时区，默认 `Asia/Taipei` | 可选 |
| `CHECK_INTERVAL` | 守护每隔多久检查一次会话（秒），默认 `60` | 可选 |
| `POLL_INTERVAL` | 守护每隔多久轮询一次待处理决定（秒），默认 `30` | 可选 |
| `AUTO_REVOKE_AFTER` | 新设备提醒后多久无操作自动注销（秒），默认 `600`，范围 60–3600 | 可选 |
| `AUTO_CODE_AFTER` | 验证码提醒后多久无操作自动冻结二级密码（秒），默认 `300`，范围 60–3600 | 可选 |
| `HEARTBEAT_INTERVAL` | 守护心跳间隔（秒），默认 `300` | 可选 |
| `ONBOARD_POLL_INTERVAL` | 添加账号流程的轮询间隔（秒），默认 `5` | 可选 |
| `DISCONNECT_EXIT_AFTER` | 会话断开多久后退出重连（秒），默认 `1800` | 可选 |
| `GUARDIAN_STATE_PATH` | 守护状态文件路径，默认 `sessions/guardian_state.json` | 可选 |
| `VAPID_PRIVATE_KEY` | Web Push 的 VAPID 私钥（base64url）；不填则首次启动自动生成并存在 `sessions/vapid.json` | 可选 |

## 从旧版 Worker 迁移

如果你之前用的是旧版（Cloudflare Worker + 独立监控，仓库  https://github.com/ziixiix/tg-guardian ），可以用自带的迁移工具把 D1 里的守护状态搬到本地：

```bash
node tools/migrate_d1_to_local.mjs copy --account <你的 Cloudflare 账号 ID> --database <你的 D1 数据库 UUID> --out sessions/guardian_state.json
node tools/migrate_d1_to_local.mjs verify --account <你的 Cloudflare 账号 ID> --database <你的 D1 数据库 UUID> --out sessions/guardian_state.json
```

工具只输出每条记录的哈希，不输出值和键名；以 `:session_string` 结尾的键默认跳过（面板守护用自己的会话文件，不需要旧的会话字符串）。自检：`node tools/migrate_d1_to_local.mjs --selftest`。

## 脱敏说明

这个仓库是开源版，里面没有任何真实密钥和个人信息：

| 脱敏项 | 开源版的样子 | 你需要做的事 |
| --- | --- | --- |
| 面板密码、机器人 token、你的用户 ID、API ID/Hash、手机号 | 本来就不在代码里，全部走环境变量（见上表） | 按上面的变量表填你自己的值，不要写进代码、不要提交到 Git |
| VAPID 推送密钥 | 首次启动自动生成，存在 `sessions/vapid.json`；也可以用 `VAPID_PRIVATE_KEY` 环境变量传入 | 保管好，不要提交 |
| 会话文件（`sessions/*.session`、`sessions/guardian_state.json` 等） | 不在仓库里。会话文件是登录 Telegram 后自动生成的登录凭证，相当于浏览器的「记住登录状态」，有了它不用验证码就能以你的身份登录 | `.gitignore` 已排除，绝不要提交或发给别人 |
| 面板默认 API 平台 | Telegram 官方公开的 API ID/Hash（Android、iOS、桌面版，Telegram 开源客户端里公开的） | 想用自己的就去 my.telegram.org 申请，填到自定义平台里 |

除此之外代码完整，没有删功能、没有留后门，可接受审查。

## 安全提醒

- **会话文件就是你的 Telegram 登录态**。`sessions/` 里的 `.session` 文件一定要保管好，绝不要发给别人、不要提交到 Git、不要上传到公开的地方。丢了它就等于丢了账号。
- **不要在 Telegram 里点「注销所有其它设备上的会话」**。面板自己的会话也在里面，注销了它监控就断了，得重新授权。只单独注销你不认识的会话。
- **监控端会话不满 24 小时不能注销别的会话**。这是 Telegram 的限制（FRESH_RESET_AUTHORISATION_FORBIDDEN），不是 bug。刚部署好的一天内，新的半登录只能靠你手动在 Telegram 里结束。
- **Flood 保护会把你自己也锁在外面**。它触发后的一段时间内（通常约 1 小时），这个手机号收不到登录验证码、登不进新设备，已经登录的设备不受影响。用之前想清楚，持续 Flood 保护不要设得太频繁。
- **验证码和二级密码只在添加页面和守护状态里短暂经过**。添加账号时，你在机器人里的添加页面（Mini App）填验证码 / 二级密码，经 HTTPS 交给服务器，监控端取走处理后立刻清掉，只在内存里用一次，绝不写日志；不要把验证码发成聊天消息——账号本人发送会让验证码失效。
- **机器人只认 OWNER_ID 和授权名单**。不在授权管理名单里的用户 ID 发来的消息和按钮，机器人一律不理；被授权的人在机器人和面板里都只看得到自己范围内的账号，也不能改授权名单（只有主人/密码登录能改）。
- **面板密码没设拒绝启动**。`TGAPI_ADMIN_PASSWORD` 不设，进程直接退出，不会用默认密码跑起来。

## 测试

```bash
python3 tests/test_merged.py            # 面板 + 守护回归（696 项）
python3 -m unittest discover -s tests -p "test_bot.py"            # 机器人前端（73 项）
python3 -m unittest discover -s tests -p "test_guardian_state.py" # 本地状态存储（28 项）
node tools/migrate_d1_to_local.mjs --selftest   # 迁移工具自检
```

测试不联网、不碰真实账号：telethon / segno / pywebpush 都被桩模块代替。

## 开源协议

MIT License，详见 LICENSE。

作者：TG https://t.me/ziixiix
