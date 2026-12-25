# TG Guardian 面板版 — 接码面板 + Telegram 账号安全守护

简体中文 | [English](README.en.md)

作者：TG [@ziixiix](https://t.me/ziixiix)

跳过介绍直接开始：[ 部署教程（Fork / 自有服务器 / AI 部署）](#部署教程)

一个进程同时做两件事：Telegram 接码面板（收验证码、管理会话）和 TG Guardian 反登录守护（看住你的账号，有人异地登录或盗用验证码时立刻提醒你，一键放行、踢掉，或让验证码直接失效）。不用 Cloudflare，所有东西都在你自己的服务器上跑。

这是面板版（v0.7.4）

## 它能做什么

### 接码面板（浏览器打开，支持装到手机主屏幕当 App 用）
- **收验证码**：账号收到 Telegram 登录验证码（777000 的消息）时，面板上直接显示，不用翻手机。
- **账号管理**：账号列表、状态、标签、备注名；换手机号、改二级密码都在面板里做。仪表盘账号列表和反登录页「受保护账号」列表默认最多显示 5 个（多了有展开/收起，展开状态会记住上一次），标题旁有放大镜按手机号/标签搜索、眼睛切换手机号脱敏显示（两处脱敏状态同步）。每张账号卡片最右边有六点手柄，按住拖动就能排序，顺序存在服务端，浏览器面板和机器人 Mini App 面板看到的是同一份；仪表盘和反登录两边的顺序默认独立、各排各的，双击任意手柄开启两边同步（以双击那边的顺序为准对齐另一边，之后拖哪边另一边都跟，手柄变蓝表示同步中），再双击取消同步。
- **会话下载**：把账号的登录会话（.session 文件）下载下来备份。
- **会话保活**：超过 25 天没动的会话自动连一次、保持有效。
- **推送通知**：支持 Web Push（VAPID），手机装成 PWA 后能收到提醒。推送内容只有标题和一句话，绝不含验证码、密码。

### 反登录守护（机器人 + 面板「反登录」页）
- **新设备登录提醒**：你的账号在新设备上登录时，机器人马上发提醒，显示设备、应用、地点、IP 和时间，你点「是我本人」放行，点「踢掉」就把那个会话注销掉。10 分钟没反应，它自动帮你踢掉。
- **验证码提醒（防半登录）**：有人请求了你的登录验证码（777000 的消息），机器人马上提醒你。验证码本身就是一次「半登录」：点「同意」放行；点「拒绝·让验证码失效」用 Telegram 官方接口（`account.invalidateSignInCodes`）让这个验证码立刻作废，对方拿到也没用，也不影响你自己之后重新要码；点「拒绝·Flood保护」触发 Flood 限制。每个账号可在面板「反登录」详情里设**验证码默认处理方案**：倒计时（0–3600 秒，填 0 是紧急状态、验证码一出现立刻执行，紧急告警不带按钮）结束自动走失效还是 Flood保护；失效还有**熔断**（X 分钟内连续失效 Y 次立刻触发 Flood保护，次数填 0 关闭）；方案可勾选「同步到其他账号」一次同步全部，取消勾选立刻整组取消、不用点保存。倒计时填 30 秒以下保存时会提醒风险。验证码数字只在内存里短暂用一次，不存储、不记日志、不进推送。
- **Flood 保护**：拒绝后，监控端触发 Telegram 的登录次数限制（Flood），在一段时间内谁也登不进这个账号——包括你自己。已经登录的设备不受影响。
- **持续 Flood 保护**：在面板账号详情里设置间隔和次数（每 X 秒触发一次、共 Y 次后停止，次数填 0 是循环不停），开启/关闭按钮在标题行右端。
- **多账号**：一个机器人可以同时看住你名下的多个 Telegram 账号。
- **暂停保护**：`/pause_guard` 可以暂停全部或单个账号的自动注销 / 自动处理（暂停期间告警照常发、按钮手动点照常生效），`/resume_guard` 恢复。
- **改账号显示名**：机器人里显示的账号名字可以自定义（`/rename_account`），名字不能重复。
- **自检与状态**：`/status` 看账号和会话，`/devices` 看设备列表，`/security_check` 做安全检查，`/flood_status` 看 Flood 状态。

### Mini App（在 Telegram 机器人里打开完整面板）
- 机器人主菜单的「📱 打开面板」按钮，在 Telegram 里直接打开完整面板（仪表盘、账号、添加账号、会话下载、反登录，全部都有）。全屏打开时状态栏颜色跟随面板底色（浅色面板深色字、深色面板白字），时间信号看得清。
- **授权管理**：在仪表盘「授权管理」区按 Telegram 用户 ID（TGID）给别人开面板权限，并选可见范围——「仅查看本人添加的账号」（新增默认）或「查看全部账号」；每张授权卡片旁有「权限管理」可随时改范围，保存立即生效。「授权管理」标题旁同样有放大镜（按 TGID 搜索）、眼睛（TGID 脱敏显示，和账号脱敏同步开关）、展开/收起 v 形按钮（默认最多显示 5 个，展开状态记住上一次）。主人和密码登录始终能看全部账号。被授权的人也能用机器人，但机器人里同样只看得到自己范围内的账号；机器人告警和推送通知也按范围发——「查看全部账号」的收全部账号告警和启动通知，「仅查看本人添加的账号」的只收自己添加账号的告警。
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
- **验证码**：777000 的消息一到就实时提醒你；你点「拒绝·让验证码失效」，监控端用你自己的已登录会话调用官方 `account.invalidateSignInCodes`，只作废这一个验证码，不锁账号、不改二级密码；点「拒绝·Flood保护」则触发下面的 Flood 限制。没人回复时按面板里设的默认处理方案自动执行。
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
| `README.md` | 项目说明（本文件，中文） |
| `README.en.md` | 项目说明（英文版） |
| `LICENSE` | 开源协议（MIT） |

**测试与工具**

| 文件 | 职责 |
|---|---|
| `tests/test_merged.py` | 面板与守护合并版测试 |
| `tests/test_bot.py` | 机器人前端测试 |
| `tests/test_guardian_state.py` | 本地状态存储测试 |


## 部署教程

TG Guardian 反登录支持 Fork 部署。没有自己的服务器，推荐先 Fork 本仓库，再接到 Northflank 这类容器云平台部署；有服务器则用 Docker Compose。两种方式跑的是同一份代码，区别只是谁来托管这个常驻进程。

### 先选部署方式

| 方式 | 适合谁 | 域名 | Mini App |
|---|---|---|---|
| **方式一：Fork + 容器云平台（推荐）** | 没有服务器 | 不用买，平台给 HTTPS 子域名 | 能用 |
| 方式二：自有服务器 + 域名 | 有服务器、有域名 | 需要，Caddy 自动签 HTTPS | 能用 |
| 方式三：自有服务器、无域名 | 有服务器、没域名 | 不需要，8000 端口直连 | 不能用 |
| 方式四：直接跑 Python | 会自己管进程和反代 | 看你自己的反代 | 有 HTTPS 才能用 |
| 方式五：AI 部署 | 不想自己动手，有能操作服务器/平台的 AI 助手 | 看 AI 选的上面哪种方式 | 同上 |

> ### 先说清域名这件事
>
> **面板 + 机器人本身不需要域名。** 只有 **Mini App**（在 Telegram
> 机器人里打开面板）需要一个 **HTTPS 网址**。Fork + 容器云平台时，
> 平台自带 HTTPS 子域名，直接就能用；自有服务器时用本仓库的
> `docker-compose.yml`，在 `.env` 里填 `DOMAIN=你的域名`
> （填成 `https://你的域名` 也行，会自动剥掉），Caddy 会自动申请
> 证书、自动反代，**不用手写反向代理配置**；`MINIAPP_ORIGIN`
> 填 `https://你的域名` 即可。**不用 Mini App 的话
> `MINIAPP_ORIGIN` 留空**，浏览器开面板 + 机器人指令照常用，
> 完全不需要域名。

### 准备（所有方式都要）

1. **创建机器人**：Telegram 里找 @BotFather → `/newbot`，按提示起名字和用户名，拿到 `BOT_TOKEN`（一长串 `数字:字母`）。
2. **你的数字 ID**：找 @userinfobot 发任意消息，拿到 `OWNER_ID`（一串数字）。只有这个 ID 能用机器人。
3. 想好一个**面板管理员密码**（`TGAPI_ADMIN_PASSWORD`），自己设一个强的。没设进程会拒绝启动，不会用默认密码跑。
4. **Telegram API ID / Hash（可选但强烈推荐）**：打开 [ my.telegram.org ](https://my.telegram.org) 登录 → **API development tools** → 应用名随便填（比如 `tgapi-guardian`），平台选 Desktop，其他留空，创建后拿到 `API_ID`（数字）和 `API_HASH`（字符串）。⚠️ 不填也能跑（用内置的官方桌面端凭证），但所有部署共用同一份凭证，设备画像相同，容易撞限流、被风控关联，凭证一旦被限制所有共用者一起受影响。**添加账号前就填好自己的**（免费申请，中途换可能需重新登录）。

`BOT_TOKEN`、面板密码、`API_HASH` 都是密钥：只填在平台环境变量或服务器的 `.env` 里，**绝不要写进 Fork 的仓库、不要提交到 Git、不要发到群里**。Fork 是公开仓库，写进去等于公开。

### 方式一：Fork + 容器云平台（推荐，没服务器也能部署）

平台自带 HTTPS 子域名，不用买域名、不用配反向代理，Mini App 直接能用。下面以 Northflank 为例，其他能从 GitHub 仓库构建 Dockerfile、能挂持久卷、能公开端口的容器平台同理。

#### 第 1 步：Fork 仓库

打开 [ ziixiix/tgapi-guardian ](https://github.com/ziixiix/tgapi-guardian) ，点右上角 **Fork**，Fork 到你自己的 GitHub 账号下。不要改 Fork 里的代码，以后更新靠同步上游，改了容易冲突。

#### 第 2 步：在平台新建服务

1. 平台里新建服务（Service / App），选**从 GitHub 仓库部署**，连接 GitHub 后选你刚 Fork 的 `tgapi-guardian` 仓库，分支选 `main`。
2. 构建方式选仓库根目录的 **`Dockerfile`**（不要选平台自动识别的语言运行时）。
3. 如果平台问启动命令，留空用镜像默认的就行。

#### 第 3 步：填环境变量

在平台的**环境变量**设置里逐个添加（平台只认这里填的，不会读仓库里的 `.env.example`）：

| 变量 | 值 |
|---|---|
| `TGAPI_ADMIN_PASSWORD` | 你想好的面板管理员密码 |
| `BOT_TOKEN` | @BotFather 给的机器人 token |
| `OWNER_ID` | 你的 Telegram 数字 ID |
| `GUARD_BOT_POLLING` | `1`（**必须填**，不填机器人不会启动） |
| `API_ID` / `API_HASH` | 你自己的 API 凭证，强烈推荐填（见上文准备第 4 步） |

`DOMAIN` 不用填，那是自有服务器 Caddy 用的。`MINIAPP_ORIGIN` 先留空，第 5 步拿到平台地址再回来填。

#### 第 4 步：挂持久卷 + 公开端口（最重要）

1. **挂持久化卷**：新建一个 Volume，挂载路径填 **`/app/sessions`**。账号的登录会话和守护状态都存在这里。**不挂的话容器一重启账号全没**，这步最重要，别跳过。
2. **端口**：添加端口 `8000` 并设为**公开（Public / HTTP）**，平台会给你一个 `https://xxx` 地址。

然后点部署，等构建和启动完成。打开 `https://平台地址/admin`，用 `TGAPI_ADMIN_PASSWORD` 登录面板。

#### 第 5 步：开 Mini App（可选）

1. 回平台环境变量，加 `MINIAPP_ORIGIN` = `https://平台地址`（就是第 4 步平台给的地址，不带末尾斜杠），保存后重新部署一次。
2. @BotFather → 你的机器人 → Bot Settings → Menu Button / Mini App，网址填 `https://平台地址/app`。
3. 给你的机器人发 `/start`，主菜单里点「📱 打开面板」，能在 Telegram 里打开完整面板就是成了。

#### 以后怎么更新

上游发新版后：打开你 Fork 的仓库页 → **Sync fork** → **Update branch**。平台连着仓库会自动重新构建部署；如果平台没开自动部署，手动点一次重新部署。持久卷里的会话和设置不受影响，不用重新添加账号。

#### Fork 部署注意事项

- **会话文件等于账号登录凭证**，平台要选可信的。`sessions/` 里有了它不用验证码就能以你的身份登录，绝不要把卷里的文件下载发给别人。
- **免费档注意休眠和卷容量**：守护要长期在线，别选会长时间休眠的档位——睡着了就看不住账号，告警也发不出来。
- 平台重启、缩容迁移时会有几分钟没实例在跑，属正常现象；如果频繁重启，换个档位或平台。
- Fork 里不要放任何密钥。环境变量只填平台后台，`.env` 文件不要提交（仓库 `.gitignore` 已排除，别强行加）。

### 方式二：自有服务器 + 域名（Docker Compose + Caddy 自动 HTTPS）

前提：服务器装了 Docker，域名 DNS 已解析到这台服务器，80/443 端口放行且没被别的程序占用。

```bash
git clone https://github.com/ziixiix/tgapi-guardian.git
cd tgapi-guardian
cp .env.example .env
# 编辑 .env：填 TGAPI_ADMIN_PASSWORD / BOT_TOKEN / OWNER_ID，
# API_ID / API_HASH（推荐），DOMAIN=你的域名，
# MINIAPP_ORIGIN=https://你的域名，GUARD_BOT_POLLING 保持 1
docker compose up -d
```

打开 `https://你的域名/admin`，用管理员密码登录、添加账号。机器人里给你的机器人发 `/start`。证书申请、续期、反向代理全由 Caddy 自动完成，你不用写任何反代配置。会话存在 `./sessions`（compose 已挂卷），重启不丢，别删这个目录。

Mini App（可选）：@BotFather → 你的机器人 → Bot Settings → Menu Button / Mini App，网址填 `https://你的域名/app`。

更新：`git pull && docker compose up -d --build`，`sessions/` 和 `.env` 不受影响。

### 方式三：自有服务器、无域名（8000 端口直连）

不用改任何文件，直接用无域名版 compose：

```bash
git clone https://github.com/ziixiix/tgapi-guardian.git
cd tgapi-guardian
cp .env.example .env
# 编辑 .env：填 TGAPI_ADMIN_PASSWORD / BOT_TOKEN / OWNER_ID，
# API_ID / API_HASH（推荐），GUARD_BOT_POLLING 保持 1；
# DOMAIN / MINIAPP_ORIGIN 都不用填
docker compose -f docker-compose.nodomain.yml up -d --build
```

（宝塔 Docker 管理器里选 `docker-compose.nodomain.yml` 这个文件也行，注意 `.env` 要放在 compose 文件同目录，宝塔的环境变量输入框和目录里的 `.env` 不是一回事，填错地方程序读不到。）

用 `http://服务器IP:8000/admin` 打开面板。面板和机器人功能都正常，只是 Mini App 用不了（需要 HTTPS 网址，见文首说明）。注意这是明文 HTTP，面板密码在网络上不加密，只建议在可信网络或临时用；长期用还是建议方式一或方式二。

### 方式四：直接跑 Python（不用 Docker）

需要 **Python 3.12 以上**（代码用了 3.12 新语法，旧版会报 `SyntaxError: f-string: unmatched '['`；宝塔等面板自带的 Python 常是旧版，别用它直接跑）。

```bash
git clone https://github.com/ziixiix/tgapi-guardian.git
cd tgapi-guardian
pip install -r requirements.txt
cp .env.example .env
# 编辑 .env 填好变量，然后把 .env 载入环境再启动
#（程序只读环境变量，不会自动读 .env 文件）：
set -a; . ./.env; set +a
python3 main.py
```

面板监听 `8000` 端口（`PORT` 可改）。要 HTTPS 和 Mini App，自己在前面套一层反向代理（Caddy / Nginx），`MINIAPP_ORIGIN` 填反代的 HTTPS 地址。进程守护（开机自启、崩溃重启）自己用 systemd 或 supervisor 管，`sessions/` 目录别删。

### 方式五：AI 部署（把这份教程交给 AI）

不想自己动手，可以让能操作浏览器、服务器或云平台的 AI 助手（Muse、Claude、Codex 等）照这份教程部署。AI 部署不是第五种托管方式，而是让 AI 替你执行上面四种方式之一：没服务器就让它走方式一（Fork + 容器云），有服务器就走方式二或方式三。

把下面这段复制发给 AI，再按它的提问补信息：

```text
帮我部署这个项目：https://github.com/ziixiix/tgapi-guardian
先完整读仓库 README 里的「部署教程」一节，再动手。要求：
1. 我没有服务器就走「方式一：Fork + 容器云平台」；我给了服务器就走方式二/三。
2. 环境变量必须填全：TGAPI_ADMIN_PASSWORD、BOT_TOKEN、OWNER_ID、
   GUARD_BOT_POLLING=1，API_ID/API_HASH 我提供就填。
3. 持久卷必须挂到 /app/sessions，端口 8000 公开；这两项没确认好不算部署完成。
4. 密钥只填平台环境变量或服务器 .env，绝不写进仓库、绝不提交到 Git，
   也不要在回复里复述我的 token 和密码。
5. 部署完验证：面板 /admin 能打开并登录、显示服务器在线、
   机器人发 /start 和 /status 有回复。把面板地址和验证结果报给我，
   没验证通过的项如实说，不要报假完成。
6. 添加账号的验证码和二级密码由我自己在面板/Mini App 里填，
   不要让我把验证码发到聊天里。
```

注意三件事：

- **密钥怎么给 AI**：`BOT_TOKEN`、面板密码、`API_HASH` 能自己填平台后台就自己填，只让 AI 做其余步骤；必须经 AI 手的，部署完考虑在 @BotFather 重置一次 token、改一次面板密码。验证码和二级密码任何情况下都不要发聊天里，自己在添加账号页面填。
- **盯住两个必查项**：持久卷 `/app/sessions` 和 `GUARD_BOT_POLLING=1`。AI 最容易漏这两项——漏卷是重启账号全没，漏轮询是机器人装死。让它截图或贴配置确认。
- **平台账号权限**：AI 操作你的 GitHub / 云平台账号时，部署完检查一遍它建了什么服务、开了什么端口、环境变量填了哪些，不认识的删掉。会话文件等于登录凭证，平台和 AI 工具都选可信的。

### 服务器连不上 Telegram（国内机器等）：填代理

在 `.env` 或平台环境变量里加一行，所有出站连接（账号 MTProto + 机器人 Bot API）都会走这个代理：

```ini
TG_PROXY=socks5://用户名:密码@代理主机:端口
# 或
TG_PROXY=http://用户名:密码@代理主机:端口
```

- `https://` 开头按 HTTP CONNECT 处理；不填 = 直连。
- 格式写错启动时会直接报错并告诉你正确格式，不会静默直连。
- 启动日志会打印 `Telegram 出站连接：socks5://主机:端口`（不打印用户名密码），确认代理生效看这一行；compose 部署用 `docker compose logs app` 查看。
- Web Push 推送不走这个代理，纯代理网络下推送可能发不出去，但守护和机器人告警不受影响。

### 第一次使用：添加账号 + 验证部署成功

1. 打开面板 `/admin` 登录，确认左上角或反登录页显示「服务器在线」。
2. 添加账号：面板「添加账号」页，或机器人主菜单「➕ 添加账号」（Mini App）。填手机号（带国家区号）发验证码，把验证码和二级密码（没开留空）一次填好提交；也可以扫码登录。验证码和二级密码只走这个网页表单，**不要发成聊天消息**——账号本人把登录验证码发成消息会让验证码失效。
3. 机器人添加的账号默认同时加入接码和反登录保护；面板添加的账号默认只接码，要保护去「反登录」页点「添加保护」。
4. 给机器人发 `/start` 和 `/status`，能回复、能看到刚添加的账号，部署就算通了。
5. 在面板账号详情里按需设置：验证码默认处理方案（失效 / Flood保护、熔断、同步）、两个倒计时、持续 Flood 保护，都在面板里改，改完马上生效，机器人里没有对应指令。

### 备份与迁移

要备份或换服务器，只带走一样东西：**`sessions/` 整个目录**（含会话文件、守护状态、授权名单、推送密钥）。新机器上把 `sessions/` 放回原位、环境变量填同样的值，启动后账号和设置都在，不用重新登录。`sessions/` 是登录凭证，备份文件别上传公开网盘、别发给别人。

### 环境变量表

| 变量 | 必填 | 说明 |
|---|---|---|
| `TGAPI_ADMIN_PASSWORD` | ★ | 面板管理员密码；不设拒绝启动 |
| `BOT_TOKEN` | ★ | @BotFather 给的机器人 token |
| `OWNER_ID` | ★ | 你的 Telegram 数字 ID，只有这个 ID 能用机器人 |
| `GUARD_BOT_POLLING` | ★ | 填 `1` 机器人长轮询才启动；`.env.example` 已预填 1，平台部署要手动加 |
| `API_ID` / `API_HASH` | | ⚠️ 可选，但强烈推荐填自己的：[ my.telegram.org ](https://my.telegram.org) 免费申请，添加账号前填好（中途换可能需重新登录）。不填会用内置的官方桌面端凭证——所有部署共用同一份，设备画像相同，容易撞限流、被风控关联，凭证一旦被限制所有共用者一起受影响，有账号风险 |
| `MINIAPP_ORIGIN` | | Mini App 的 HTTPS 地址，如 `https://你的域名` 或 `https://平台地址`（不带末尾斜杠）；不用 Mini App 留空 |
| `DOMAIN` | | 仅方式二 compose 里 Caddy 的域名（自动 HTTPS）；其他方式不用填 |
| `TG_PROXY` | | `socks5://[用户:密码@]主机:端口` 或 `http://...`；连不上 Telegram 时填，留空直连 |
| `GUARD_BOT_TAKEOVER` | | 填 `1` 启动时删掉机器人旧的 webhook（只删一次）；机器人以前设过 webhook、收不到消息时用，平时保持 `0` |
| `PORT` | | 面板监听端口，默认 `8000`；容器平台一般不用改，公开这个端口即可 |
| `DISPLAY_TZ` | | 面板显示时间的时区，默认 `Asia/Taipei` |
| `AUTO_CODE_AFTER` | | 验证码提醒后多久无操作自动执行默认处理方案（秒），默认 `300`，范围 0–3600（0 = 紧急状态立刻执行）；面板里可逐账号改 |
| `AUTO_REVOKE_AFTER` | | 新设备提醒后多久无操作自动注销（秒），默认 `600`，范围 0–3600（0 = 一出现立刻注销）；面板里可逐账号改 |
| `PHONE` | | 旧部署兼容的种子账号手机号（带国家码）；不填没影响，账号在面板/机器人里添加 |
| `CHECK_INTERVAL` / `POLL_INTERVAL` / `HEARTBEAT_INTERVAL` / `ONBOARD_POLL_INTERVAL` / `DISCONNECT_EXIT_AFTER` | | 守护轮询等调优项，默认值见 `.env.example`，一般不用改 |
| `GUARDIAN_STATE_PATH` | | 守护状态文件路径，默认 `sessions/guardian_state.json` |
| `VAPID_PRIVATE_KEY` | | Web Push 的 VAPID 私钥（base64url）；不填首次启动自动生成存在 `sessions/vapid.json` |

### 常见问题

- **机器人没反应**：先查 `GUARD_BOT_POLLING` 是不是 `1`（平台部署最容易漏这个）；再查 `BOT_TOKEN`、`OWNER_ID` 有没有填错（发消息的账号必须是 `OWNER_ID` 本人）；机器人以前设过 webhook 的，把 `GUARD_BOT_TAKEOVER` 设 `1` 重启一次。还不行就是服务器到 Telegram 的网络不通，换能直连的服务器或填 `TG_PROXY`。
- **面板能打开但显示不在线 / 守护没启动**：多半是 `BOT_TOKEN` 或 `OWNER_ID` 没填，守护会禁用；补上重启。
- **启动直接退出、报密码相关错误**：`TGAPI_ADMIN_PASSWORD` 没设或为空。平台部署查环境变量有没有保存并重新部署；compose 部署查 `.env` 是否和 compose 文件同目录、占位符 `change-me-to-a-strong-password` 有没有改成自己的密码。
- **重启后账号全没了**：会话没持久化。Fork + 平台部署是没挂卷或挂错路径，必须挂到 `/app/sessions`；compose 部署别删 `./sessions` 目录。迁移时把 `sessions/` 整个带走。
- **Mini App 打不开**：Mini App 必须是 HTTPS。检查 `MINIAPP_ORIGIN` 是否为你的 HTTPS 地址（不带末尾斜杠）、@BotFather 里注册的网址是否为 `https://你的地址/app`、改完有没有重新部署。面板和机器人本身不需要域名，见文首说明。
- **Fork 更新后平台没自动部署**：Sync fork 只更新了 GitHub 上的代码，平台没开自动部署就手动点一次重新部署；构建失败先看平台构建日志，确认构建方式还是根目录 `Dockerfile`。
- **Sync fork 提示冲突**：你在 Fork 里改过代码。没改过重要东西的话，在 Fork 仓库页选丢弃自己的提交、同步上游；以后别直接改 Fork，设置都走环境变量和面板。
- **启动报 TG_PROXY 格式错误**：按报错里的格式改，`socks5://[用户名:密码@]主机:端口`，注意带端口号。
- **报 `SyntaxError: f-string: unmatched '['`**：Python 版本太旧，代码需要 3.12 以上。用 Docker 部署（镜像已是 3.12），或把 Python 升到 3.12 以上。
- **80/443 端口被占用（方式二）**：服务器上已有别的网站或反代。改用方式三端口直连，或让现有反代把域名转发到面板的 8000 端口（此时 `MINIAPP_ORIGIN` 填那个 HTTPS 域名）。
- **刚部署完踢不掉新设备**：监控端会话不满 24 小时不能注销别的会话，这是 Telegram 的限制（FRESH_RESET_AUTHORISATION_FORBIDDEN），不是 bug。第一天内新的半登录先靠验证码失效 / Flood保护 和手动在 Telegram 里结束会话。

## 机器人常用命令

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
| `/ping` | 机器人是否在线 |

> 时间设置（验证码倒计时、新设备注销倒计时，都是 0–3600 秒）、验证码默认处理方案（失效/Flood保护/熔断/同步）、持续 Flood 保护都在面板账号详情里设置，机器人里没有对应指令。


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
python3 tests/test_merged.py            # 面板 + 守护回归（700 项）
python3 -m unittest discover -s tests -p "test_bot.py"            # 机器人前端（56 项）
python3 -m unittest discover -s tests -p "test_guardian_state.py" # 本地状态存储（28 项）
```

测试不联网、不碰真实账号：telethon / segno / pywebpush 都被桩模块代替。

## 开源协议

MIT License，详见 LICENSE。

作者：TG [@ziixiix](https://t.me/ziixiix)
