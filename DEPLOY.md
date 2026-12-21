# 部署教程（照着填就能跑）

> ## 先说清域名这件事（群里问得最多）
>
> **面板 + 机器人本身不需要域名。** 只有 **Mini App**（在 Telegram
> 机器人里打开面板）需要一个 **HTTPS 网址**。自有服务器部署时，
> 用本仓库的 `docker-compose.yml`，在 `.env` 里填
> `DOMAIN=你的域名`（填成 `https://你的域名` 也行，会自动剥掉），Caddy 会自动申请证书、自动反代，
> **不用手写反向代理配置**；`MINIAPP_ORIGIN` 填
> `https://你的域名` 即可。**不用 Mini App 的话
> `MINIAPP_ORIGIN` 留空**，浏览器开面板 + 机器人指令照常用，
> 完全不需要域名。

## 准备

1. **创建机器人**：Telegram 里找 @BotFather → `/newbot`，拿到
   `BOT_TOKEN`。
2. **你的数字 ID**：找 @userinfobot 发任意消息，拿到 `OWNER_ID`。
3. 想好一个**面板管理员密码**（`TGAPI_ADMIN_PASSWORD`）。
4. 一台装了 Docker 的服务器；要用 Mini App 的话再准备一个域名，
   DNS 解析到这台服务器，80/443 端口放行。

## 部署：docker compose + Caddy 自动 HTTPS

```bash
git clone <本仓库地址> && cd tgapi-guardian
cp .env.example .env
# 编辑 .env：填 TGAPI_ADMIN_PASSWORD / BOT_TOKEN / OWNER_ID，
# DOMAIN=你的域名，MINIAPP_ORIGIN=https://你的域名
docker compose up -d
```

打开 `https://你的域名/admin`，用管理员密码登录、添加账号。
机器人里给你的机器人发 `/start`。证书申请、续期、反向代理全由
Caddy 自动完成，你不用写任何反代配置。

Mini App（可选）：BotFather → 你的机器人 → Bot Settings →
Menu Button / Mini App，网址填 `https://你的域名/app`。

### 没有域名：端口直连

不用改任何文件，直接用无域名版 compose：
`docker compose -f docker-compose.nodomain.yml up -d --build`
（宝塔 Docker管理器里选这个文件也行）。`DOMAIN` /
`MINIAPP_ORIGIN` 都不用填，用 `http://服务器IP:8000/admin`
打开面板。面板和机器人功能都正常，只是 Mini App 用不了
（Mini App 需要 HTTPS 网址，见文首说明）。

### 服务器连不上 Telegram（国内机器等）：填代理

在 `.env` 里加一行，所有出站连接（账号 MTProto + 机器人
Bot API）都会走这个代理：

```ini
TG_PROXY=socks5://用户名:密码@代理主机:端口
# 或
TG_PROXY=http://用户名:密码@代理主机:端口
```

- `https://` 开头按 HTTP CONNECT 处理；不填 = 直连。
- 格式写错启动时会直接报错并告诉你正确格式，不会静默直连。
- 启动日志会打印 `Telegram 出站连接：socks5://主机:端口`
  （不打印用户名密码），确认代理生效看这一行；
  `docker compose logs app` 查看。

## 部署：容器云平台（Northflank 等，没服务器也能部署）

没有自己的服务器，可以部署到 Northflank 这类容器云平台：
平台自带 HTTPS 子域名，不用买域名、不用配反向代理，
Mini App 直接能用。

1. 把本仓库 Fork 到你自己的 GitHub。
2. 平台里新建服务，选从 GitHub 仓库部署，构建方式选仓库
   根目录的 `Dockerfile`。
3. 在平台的环境变量里填 `TGAPI_ADMIN_PASSWORD` /
   `BOT_TOKEN` / `OWNER_ID`（API 凭证推荐填自己的）。
   `DOMAIN` 不用填（那是自有服务器 Caddy 用的）。
4. **挂持久化卷**：新建一个 Volume 挂到 `/app/sessions`。
   不挂的话容器一重启账号全没，这步最重要。
5. 端口开 `8000` 并设为公开，平台会给你一个
   `https://xxx` 地址。打开 `https://平台地址/admin`
   登录面板。
6. 要用 Mini App：`MINIAPP_ORIGIN` 填 `https://平台地址`，
   BotFather 里 Menu Button / Mini App 网址填
   `https://平台地址/app`。

注意：会话文件等于账号登录凭证，平台要选可信的；免费档
注意休眠和卷容量，守护要长期在线，别选会长时间休眠的档位。

## 环境变量表

| 变量 | 必填 | 说明 |
|---|---|---|
| `TGAPI_ADMIN_PASSWORD` | ★ | 面板管理员密码；不设拒绝启动 |
| `BOT_TOKEN` | ★ | BotFather 给的机器人 token |
| `OWNER_ID` | ★ | 你的 Telegram 数字 ID |
| `DOMAIN` | | compose 里 Caddy 的域名（自动 HTTPS）；无域名端口直连时不用 |
| `MINIAPP_ORIGIN` | | Mini App 的 HTTPS 地址，即 `https://你的域名`（compose/Caddy 的域名）；不用 Mini App 留空 |
| `TG_PROXY` | | `socks5://[用户:密码@]主机:端口` 或 `http://...`；连不上 Telegram 时填，留空直连 |
| `API_ID` / `API_HASH` | | ⚠️ 可选，但强烈推荐填自己的：my.telegram.org 免费申请，添加账号前填好（中途换可能需重新登录）。不填会用内置的官方桌面端凭证——所有部署共用同一份，设备画像相同，容易撞限流、被风控关联，凭证一旦被限制所有共用者一起受影响，有账号风险 |
| `PHONE` | | 旧部署兼容的种子账号手机号；不填没影响，账号在面板/机器人里添加 |
| `PORT` | | 容器内监听端口，默认 8000，一般不用改 |

## 常见问题

- **连不上 Telegram / 机器人没反应**：服务器到 Telegram 的网络
  不通。换能直连的服务器，或按上文填 `TG_PROXY`。
- **Mini App 打不开**：Mini App 必须是 HTTPS。检查
  `MINIAPP_ORIGIN` 是否为 `https://你的域名`、BotFather 里
  注册的网址是否与它一致、域名 DNS 是否已解析到服务器。
  面板和机器人本身不需要域名，见文首说明。
- **重启后账号全没了**：会话没持久化。compose 已默认挂
  `./sessions` 到容器 `/app/sessions`，别删这个卷/目录，
  迁移服务器时把 `sessions/` 整个带走。
- **启动直接退出、报密码相关错误**：`TGAPI_ADMIN_PASSWORD`
  没设或为空，填上再启动。
- **启动报 TG_PROXY 格式错误**：按报错里的格式改，
  `socks5://[用户名:密码@]主机:端口`，注意带端口号。
- **报 `SyntaxError: f-string: unmatched '['`**：Python 版本
  太旧，代码需要 3.12 以上。宝塔等面板自带的 Python 常是
  旧版，别用它直接跑；用 docker compose 部署（镜像已是
  3.12），或把 Python 升到 3.12 以上。
- **日志刷屏 `TGAPI_ADMIN_PASSWORD is not set`**：密码没传进
  程序。把 `.env.example` 复制成 `.env`（同目录），把
  `TGAPI_ADMIN_PASSWORD` 改成自己的密码再启动；占位符
  `change-me-to-a-strong-password` 不是真密码。
