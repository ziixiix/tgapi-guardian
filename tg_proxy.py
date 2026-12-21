"""tg_proxy.py — 代理支持：TG_PROXY 让 Telegram 出站连接走 SOCKS5/HTTP 代理

TG_PROXY support: one env var routes every outbound Telegram
connection (Telethon MTProto clients + Bot API HTTPS) through a
SOCKS5 or HTTP proxy, for servers that cannot reach Telegram
directly (e.g. mainland-China hosts).

Format:
    TG_PROXY=socks5://[user:pass@]host:port
    TG_PROXY=http://[user:pass@]host:port
    TG_PROXY=https://[user:pass@]host:port   (treated as HTTP CONNECT)

Unset / empty = direct connection, behaviour unchanged.
A malformed value raises ValueError with a Chinese message naming
the correct format; the raw value (which may contain a password)
is never echoed.
"""
import http.client
import os
import ssl
import urllib.parse
import urllib.request

_FORMAT_HINT = ("TG_PROXY 格式错误。正确格式："
                "socks5://[用户名:密码@]主机:端口 或 "
                "http://[用户名:密码@]主机:端口"
                "（https:// 按 HTTP CONNECT 处理）；"
                "不填则直连。")


def parse_proxy(raw):
    """Parse a TG_PROXY value -> dict or None (unset/empty).

    Returns {scheme, host, port, username, password} with scheme
    normalised to 'socks5' or 'http'. Raises ValueError (Chinese,
    no raw value echoed) on anything malformed.
    """
    if raw is None:
        return None
    raw = str(raw).strip()
    if not raw:
        return None
    try:
        parts = urllib.parse.urlsplit(raw)
        port = parts.port
    except ValueError:
        raise ValueError(_FORMAT_HINT) from None
    scheme = (parts.scheme or "").lower()
    if scheme in ("https",):
        scheme = "http"  # HTTP CONNECT to the proxy, TLS stays end-to-end
    if scheme not in ("socks5", "socks5h", "http"):
        raise ValueError(_FORMAT_HINT)
    if scheme == "socks5h":
        scheme = "socks5"
    host = parts.hostname
    if not host or not port or not (1 <= port <= 65535):
        raise ValueError(_FORMAT_HINT)
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        raise ValueError(_FORMAT_HINT)
    return {
        "scheme": scheme,
        "host": host,
        "port": port,
        "username": urllib.parse.unquote(parts.username) if parts.username else None,
        "password": urllib.parse.unquote(parts.password) if parts.password else None,
    }


def env_proxy():
    """Parsed TG_PROXY from the environment, or None for direct."""
    return parse_proxy(os.environ.get("TG_PROXY", ""))


def describe(proxy):
    """Log-safe description: scheme://host:port, never credentials."""
    if not proxy:
        return "直连"
    return "%s://%s:%s" % (proxy["scheme"], proxy["host"], proxy["port"])


def validate_env():
    """Startup check: raise ValueError on a malformed TG_PROXY.

    Returns the log-safe description of the configured route.
    """
    return describe(env_proxy())


def telethon_proxy():
    """Proxy dict for TelegramClient(proxy=...), or None for direct.

    Dict form is what Telethon passes to python-socks[asyncio]
    (in requirements.txt); rdns=True keeps DNS resolution on the
    proxy side, which is the point when Telegram is unreachable
    locally.
    """
    proxy = env_proxy()
    if not proxy:
        return None
    out = {
        "proxy_type": proxy["scheme"],
        "addr": proxy["host"],
        "port": proxy["port"],
        "rdns": True,
    }
    if proxy["username"]:
        out["username"] = proxy["username"]
    if proxy["password"]:
        out["password"] = proxy["password"]
    return out


class _SocksHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection whose TCP socket comes from a SOCKS5 proxy
    (python-socks sync client); TLS is then wrapped end-to-end."""

    def __init__(self, *args, _proxy_url=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._proxy_url = _proxy_url

    def connect(self):
        try:
            from python_socks.sync import Proxy
        except ImportError:
            raise RuntimeError(
                "TG_PROXY 是 socks5，但未安装 python-socks；"
                "请 pip install \"python-socks[asyncio]\"") from None
        sock = Proxy.from_url(self._proxy_url).connect(
            self.host, self.port, timeout=self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


class _SocksHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, proxy_url):
        super().__init__(context=ssl.create_default_context())
        self._proxy_url = proxy_url

    def https_open(self, req):
        return self.do_open(
            lambda host, timeout=None, **kw: _SocksHTTPSConnection(
                host, timeout=timeout, context=self._context,
                _proxy_url=self._proxy_url, **kw),
            req)


def _proxy_url(proxy):
    auth = ""
    if proxy["username"]:
        auth = urllib.parse.quote(proxy["username"], safe="")
        if proxy["password"]:
            auth += ":" + urllib.parse.quote(proxy["password"], safe="")
        auth += "@"
    host = proxy["host"]
    if ":" in host and not host.startswith("["):
        host = "[%s]" % host  # IPv6 literal
    return "%s://%s%s:%s" % (proxy["scheme"], auth, host, proxy["port"])


def urlopen(req, timeout=None):
    """urllib.request.urlopen honouring TG_PROXY (Bot API calls).

    Direct when unset; HTTP proxies go through urllib's
    ProxyHandler (CONNECT + auth); SOCKS5 goes through a custom
    HTTPS handler backed by python-socks.
    """
    proxy = env_proxy()
    if not proxy:
        return urllib.request.urlopen(req, timeout=timeout)
    url = _proxy_url(proxy)
    if proxy["scheme"] == "http":
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": url, "https": url}))
    else:
        opener = urllib.request.build_opener(_SocksHTTPSHandler(url))
    return opener.open(req, timeout=timeout)
