# -*- coding: utf-8 -*-
"""拾帧 · 多平台视频下载工作台 — 本地后端。

一条命令的替代品：Flask 提供本地 HTTP API + 静态界面，yt-dlp 负责解析与下载。
默认免登录优先，cookies 可按站点独立配置；仅监听 127.0.0.1，不对外暴露。
"""
import os
import re
import sys
import json
import time
import uuid
import queue
import shutil
import socket
import hashlib
import logging
import tempfile
import threading
import subprocess
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")
logging.getLogger("werkzeug").setLevel(logging.ERROR)

import yt_dlp
try:
    import imageio_ffmpeg
except Exception:  # 打包版不内置 105MB 的 ffmpeg，改为读取 exe 同目录的 ffmpeg.exe
    imageio_ffmpeg = None
from flask import Flask, request, jsonify, send_file, Response

import library as lib
import mcp_server

# 拾帧自己按站点管理代理（显式传给 yt-dlp / urllib），不让系统环境变量里的代理误伤直连站点和 ffmpeg 子进程
for _proxy_key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
    os.environ.pop(_proxy_key, None)

APP_ID = "shizhen"
APP_TITLE = "拾帧"
VERSION = "2.0.0"
DEFAULT_PORT = 17321

FROZEN = getattr(sys, "frozen", False)
IS_WIN = os.name == "nt"
IS_MAC = sys.platform == "darwin"
FFMPEG_NAME = "ffmpeg.exe" if IS_WIN else "ffmpeg"


def app_data_dir():
    """跨平台数据目录：Windows %APPDATA%\\Shizhen，macOS ~/Library/Application Support/Shizhen，Linux ~/.config/Shizhen。"""
    if IS_WIN:
        base = Path(os.environ.get("APPDATA") or Path.home())
    elif IS_MAC:
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    return base / "Shizhen"


def app_cache_dir():
    if IS_WIN:
        base = Path(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir())
    elif IS_MAC:
        base = Path.home() / "Library" / "Caches"
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache"))
    return base / "Shizhen"


def resource_path(*parts):
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, *parts)


def exe_dir():
    return os.path.dirname(sys.executable) if FROZEN else os.path.dirname(os.path.abspath(__file__))


CONFIG_DIR = app_data_dir()
CONFIG_DIR.mkdir(parents=True, exist_ok=True)
SETTINGS_FILE = CONFIG_DIR / "settings.json"
BIN_DIR = CONFIG_DIR / "bin"
THUMB_DIR = app_cache_dir() / "thumbs"
THUMB_DIR.mkdir(parents=True, exist_ok=True)

DEFAULT_SETTINGS = {
    "download_dir": str(Path.home() / "Downloads" / "Videos"),
    "proxy": "http://127.0.0.1:7897",
    "cookies": "",
    "cookies_map": {},
    "cookieless_first": True,
    "domestic_direct": True,
    "concurrency": 2,
    "skip_existing": True,
    "clipboard_prompt": True,
}

# 设置面板按站点分组管理 cookies，平时全部免登录，只有个别站点需要时单独补一份
COOKIE_SCOPES = [
    ("youtube", "YouTube", ("youtube.com", "youtu.be", "youtube-nocookie.com")),
    ("tiktok", "TikTok", ("tiktok.com",)),
    ("bilibili", "B站", ("bilibili.com", "b23.tv")),
    ("douyin", "抖音", ("douyin.com", "iesdouyin.com")),
    ("xiaohongshu", "小红书", ("xiaohongshu.com", "xhslink.com")),
    ("instagram", "Instagram", ("instagram.com",)),
    ("other", "其他站点", ()),
]
SCOPE_LABELS = {k: label for k, label, _ in COOKIE_SCOPES}
YOUTUBE_COOKIELESS_CLIENTS = ["android_vr", "tv", "web_embedded"]

# 国内常见站点默认直连，避免走海外出口触发 429 / 登录风控
DOMESTIC_DOMAINS = (
    "bilibili.com", "b23.tv", "douyin.com", "iesdouyin.com", "xiaohongshu.com", "xhslink.com",
    "weibo.com", "ixigua.com", "youku.com", "iqiyi.com", "acfun.cn", "kuaishou.com",
    "qq.com", "163.com", "mgtv.com", "sohu.com", "zhihu.com", "toutiao.com",
    "douyinvod.com", "douyinpic.com", "snssdk.com", "amemv.com", "byteimg.com",
)
# 域名 -> 友好站点名（用于「其他站点」的精准错误提示）
SITE_NAME_HINTS = (
    ("ixigua.com", "西瓜视频"), ("youku.com", "优酷"), ("iqiyi.com", "爱奇艺"),
    ("acfun.cn", "AcFun"), ("kuaishou.com", "快手"), ("vimeo.com", "Vimeo"),
    ("facebook.com", "Facebook"), ("reddit.com", "Reddit"), ("twitter.com", "X/Twitter"),
    ("x.com", "X/Twitter"), ("twitch.tv", "Twitch"), ("dailymotion.com", "Dailymotion"),
    ("soundcloud.com", "SoundCloud"), ("pinterest.", "Pinterest"), ("qq.com", "QQ音乐"),
    ("weibo.com", "微博"), ("douyin.com", "抖音"), ("xiaohongshu.com", "小红书"),
)

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/152.0.0.0 Safari/537.36 Edg/152.0.0.0")

QUALITIES = {
    "best": "最高画质（自动合并原声）",
    "1080": "1080P 高清",
    "720": "720P 均衡",
    "540": "540P 省流",
}

# TikTok 的竖屏格式 height 是长边（1080p 的 height=1920），按 height 过滤会选不到；
# 它的 format_id 带清晰度标签（bytevc1_1080p_...），所以用 format_id 正则匹配更准。
# 其他站点统一用 height 过滤的通用选择器。
FORMAT_SELECTORS = {
    "best": "bestvideo*+bestaudio/best",
    "1080": "bestvideo[format_id~='1080p']+bestaudio/bestvideo[height<=1080]+bestaudio/best",
    "720": "bestvideo[format_id~='720p']+bestaudio/bestvideo[height<=720]+bestaudio/best",
    "540": "bestvideo[format_id~='540p']+bestaudio/bestvideo[height<=540]+bestaudio/best",
}
GENERIC_FORMAT_SELECTORS = {
    "best": "bestvideo*+bestaudio/best",
    "1080": "bestvideo[height<=1080]+bestaudio/best[height<=1080]/best",
    "720": "bestvideo[height<=720]+bestaudio/best[height<=720]/best",
    "540": "bestvideo[height<=540]+bestaudio/best[height<=540]/best",
}


def select_format(url, quality):
    host = (urllib.parse.urlparse(url or "").hostname or "").lower()
    if host == "tiktok.com" or host.endswith(".tiktok.com"):
        return FORMAT_SELECTORS.get(quality, FORMAT_SELECTORS["best"])
    return GENERIC_FORMAT_SELECTORS.get(quality, GENERIC_FORMAT_SELECTORS["best"])
FALLBACK_SELECTOR = "best[acodec!=none][vcodec!=none]/best"


# --------------------------------------------------------------------------
# 配置
# --------------------------------------------------------------------------
_settings_lock = threading.Lock()


def load_settings():
    data = dict(DEFAULT_SETTINGS)
    try:
        if SETTINGS_FILE.exists():
            saved = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                for k in DEFAULT_SETTINGS:
                    if k in saved:
                        data[k] = saved[k]
    except Exception:
        pass
    data["concurrency"] = max(1, min(4, int(data.get("concurrency") or 2)))
    data["skip_existing"] = bool(data.get("skip_existing", True))
    data["cookieless_first"] = bool(data.get("cookieless_first", True))
    data["domestic_direct"] = bool(data.get("domestic_direct", True))
    data["clipboard_prompt"] = bool(data.get("clipboard_prompt", True))
    cmap = data.get("cookies_map")
    data["cookies_map"] = {k: str(v) for k, v in cmap.items() if k in SCOPE_LABELS and v} if isinstance(cmap, dict) else {}
    return data


SETTINGS = load_settings()


def persist_settings():
    try:
        SETTINGS_FILE.write_text(json.dumps(SETTINGS, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def domain_scope(url):
    url = clean_url(url) or str(url or "")
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    if not host and "/" in url:
        host = url.split("/", 1)[0].lower()
    for key, _, domains in COOKIE_SCOPES:
        for d in domains:
            if host == d or host.endswith("." + d):
                return key
    return "other"


def is_domestic(url):
    url = clean_url(url) or str(url or "")
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    if not host and "/" in url:
        host = url.split("/", 1)[0].lower()
    return any(host == d or host.endswith("." + d) for d in DOMESTIC_DOMAINS)


def site_label(url):
    url = clean_url(url) or str(url or "")
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    if not host and "/" in url:
        host = url.split("/", 1)[0].lower()
    for needle, label in SITE_NAME_HINTS:
        if needle in host:
            return label
    scope = domain_scope(url)
    return SCOPE_LABELS.get(scope, "对应站点")


def valid_cookie_path(path):
    c = str(path or "").strip().strip('"')
    return c if c and os.path.isfile(c) else ""


def auto_cookie_path():
    for cand in (Path(exe_dir()) / "cookies.txt", Path.home() / "Downloads" / "cookies.txt"):
        try:
            if cand.is_file():
                return str(cand)
        except OSError:
            pass
    return ""


def effective_cookies(url=None):
    """按站点挑选生效的 cookies.txt；默认免登录（找不到即返回空）。"""
    cmap = SETTINGS.get("cookies_map") or {}
    if url:
        scope = domain_scope(url)
        for key in (scope, "other"):
            p = valid_cookie_path(cmap.get(key))
            if p:
                return p
        return valid_cookie_path(SETTINGS.get("cookies")) or auto_cookie_path()
    for key in SCOPE_LABELS:
        p = valid_cookie_path(cmap.get(key))
        if p:
            return p
    return valid_cookie_path(SETTINGS.get("cookies")) or auto_cookie_path()


def effective_cookies_map():
    """各站点最终生效的 cookies 路径（含「其他站点」与自动识别的公共 cookies）。"""
    cmap = SETTINGS.get("cookies_map") or {}
    base = valid_cookie_path(cmap.get("other")) or valid_cookie_path(SETTINGS.get("cookies")) or auto_cookie_path()
    return {
        key: valid_cookie_path(cmap.get(key)) or base
        for key in SCOPE_LABELS
    }


_JS_RUNTIME_CACHE = None


def find_js_runtime():
    """探测 yt-dlp 可用的 JS 引擎（YouTube 免登录解析需要它处理挑战脚本）。"""
    global _JS_RUNTIME_CACHE
    if _JS_RUNTIME_CACHE is not None:
        return _JS_RUNTIME_CACHE
    cands = []
    deno = shutil.which("deno")
    if deno:
        cands.append(("deno", deno))
    node = shutil.which("node")
    if node:
        cands.append(("node", node))
    if IS_MAC:
        # 从访达/启动台启动 .app 时 PATH 很短，Homebrew 装的 node / deno 需要手动找
        for p in ("/opt/homebrew/bin/node", "/usr/local/bin/node",
                  "/opt/homebrew/bin/deno", "/usr/local/bin/deno"):
            if os.path.isfile(p):
                cands.append((os.path.basename(p), p))
    try:
        for p in sorted((Path.home() / ".workbuddy" / "binaries" / "node" / "versions").glob("*/node*"), reverse=True):
            if p.is_file() and p.name in ("node", "node.exe"):
                cands.append(("node", str(p)))
    except OSError:
        pass
    for name, path in cands:
        if os.path.isfile(path):
            _JS_RUNTIME_CACHE = (name, path)
            return _JS_RUNTIME_CACHE
    _JS_RUNTIME_CACHE = (None, "")
    return _JS_RUNTIME_CACHE


def normalize_proxy(value):
    value = str(value or "").strip()
    if not value:
        return ""
    if "://" not in value:
        value = "http://" + value
    return value


PROXY_SCHEMES = ("http", "https", "socks4", "socks4a", "socks5", "socks5h")


def proxy_address(proxy):
    """Return (host, port) for a proxy URL, or None if it is malformed."""
    proxy = normalize_proxy(proxy)
    if not proxy:
        return None
    if any(ch.isspace() for ch in proxy):
        return None
    p = urllib.parse.urlparse(proxy)
    if p.scheme.lower() not in PROXY_SCHEMES:
        return None
    host = (p.hostname or "").strip()
    if not host or not re.fullmatch(r"[A-Za-z0-9.\-:]+", host):
        return None
    try:
        port = p.port or (443 if p.scheme == "https" else 80)
    except ValueError:
        return None
    if not (0 < port < 65536):
        return None
    return host, port


# --------------------------------------------------------------------------
# FFmpeg（放在可写配置目录，命名为 ffmpeg.exe 供 yt-dlp 合并音视频）
# --------------------------------------------------------------------------
_ffmpeg_lock = threading.Lock()
_ffmpeg_ready = False
_ffmpeg_dir = ""


def ensure_ffmpeg():
    global _ffmpeg_ready, _ffmpeg_dir
    with _ffmpeg_lock:
        try:
            # 1) 程序同目录自带的 ffmpeg（Windows: ffmpeg.exe；macOS: Shizhen.app/Contents/MacOS/ffmpeg）
            local = Path(exe_dir()) / FFMPEG_NAME
            if local.is_file() and local.stat().st_size > 1_000_000:
                _ffmpeg_dir = exe_dir()
                _ffmpeg_ready = True
                return True
            # 2) 源码运行：用 imageio-ffmpeg 自带的 ffmpeg，拷到配置目录
            if not FROZEN and imageio_ffmpeg is not None:
                src = imageio_ffmpeg.get_ffmpeg_exe()
                target = BIN_DIR / FFMPEG_NAME
                if not target.exists() or target.stat().st_size != os.path.getsize(src):
                    BIN_DIR.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(src, target)
                    if not IS_WIN:
                        os.chmod(target, 0o755)
                _ffmpeg_dir = str(BIN_DIR)
                _ffmpeg_ready = True
                return True
            # 3) 兜底：系统 PATH 里的 ffmpeg（macOS: brew install ffmpeg）
            which = shutil.which("ffmpeg")
            if which:
                _ffmpeg_dir = os.path.dirname(which)
                _ffmpeg_ready = True
                return True
            _ffmpeg_ready = False
        except Exception:
            _ffmpeg_ready = False
        return _ffmpeg_ready


def ffmpeg_ready():
    return _ffmpeg_ready


# --------------------------------------------------------------------------
# yt-dlp 公共参数与错误整理
# --------------------------------------------------------------------------
class QuietLogger:
    def debug(self, msg):
        pass

    def info(self, msg):
        pass

    def warning(self, msg):
        pass

    def error(self, msg):
        pass


def base_opts(url=None):
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "nocolor": True,
        "logger": QuietLogger(),
        "socket_timeout": 25,
        "retries": 3,
        "extractor_retries": 2,
        "noplaylist": True,
        "windowsfilenames": True,
    }
    proxy = normalize_proxy(SETTINGS.get("proxy"))
    direct_domestic = bool(SETTINGS.get("domestic_direct", True)) and url and is_domestic(url)
    if proxy and not direct_domestic:
        opts["proxy"] = proxy
    cookie = effective_cookies(url)
    if cookie:
        opts["cookiefile"] = cookie
    rt_name, rt_path = find_js_runtime()
    if rt_path:
        opts["js_runtimes"] = {rt_name: {"path": rt_path}}
    return opts


def is_auth_error(exc):
    low = str(exc or "").lower()
    return any(k in low for k in (
        "sign in", "login", "captcha", "bot", "cookies", "verify",
        "members-only", "age-restricted", "age restricted", "private video",
    ))


def extract_attempts(url):
    """免登录优先的参数序列：YouTube 无 cookie 时自动尝试多个公开客户端。"""
    first = base_opts(url)
    if (SETTINGS.get("cookieless_first", True)
            and domain_scope(url) == "youtube"
            and not effective_cookies(url)):
        attempts = [first]
        for client in YOUTUBE_COOKIELESS_CLIENTS:
            opts = base_opts(url)
            opts["retries"] = 1
            opts["extractor_retries"] = 0
            opts.setdefault("extractor_args", {})["youtube"] = {"player_client": [client]}
            attempts.append(opts)
        return attempts
    return [first]


def extract_info_any(url, *, extra=None, include_cookiejar=False):
    """依次用免登录客户端尝试解析；返回 (info, cookie_parts)。"""
    last = None
    bot_hits = 0
    for attempt in extract_attempts(url):
        opts = dict(attempt)
        if extra:
            opts.update(extra)
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
                parts = [f"{c.name}={c.value}" for c in ydl.cookiejar] if include_cookiejar else []
            return info, parts
        except Exception as exc:
            last = exc
            if "not a bot" in str(exc).lower():
                bot_hits += 1
                if bot_hits >= 2:  # IP 级风控，换更多客户端也无解，尽早反馈
                    break
            elif not is_auth_error(exc):
                break
    raise last or RuntimeError("解析失败")


def error_detail(exc, url=None):
    """把异常翻译成 {message, code, action}（参考 Captae 的结构化错误码）。

    code: need_login / need_verify / drm / geo / blocked / unavailable / unsupported /
          no_media / live / rate_limited / network / disk / tool / bad_url / bad_section / unknown
    action: settings_cookies / retry / open_page / none
    """
    msg = str(exc or "")
    msg = re.sub(r"\x1b\[[0-9;]*m", "", msg)
    msg = re.sub(r"^ERROR:\s*", "", msg).strip()
    low = msg.lower()
    scope = domain_scope(url)
    label = site_label(url) if url else "对应站点"
    has_cookie = bool(effective_cookies(url))
    where = "「其他站点」/「通用兜底」" if scope == "other" else label
    if has_cookie:
        tip = "检查设置里为该站点配置的 cookies.txt 是否仍有效"
    elif scope == "other":
        tip = "在设置里为「其他站点」/「通用兜底」配一份 cookies.txt"
    else:
        tip = f"在设置里为 {label} 单独配一份 cookies.txt"

    def out(message, code, action="none"):
        return {"message": message, "code": code, "action": action}

    if "开始时间超出" in msg:
        return out("开始时间超出了视频时长，请改小开始时间，或清空时间下整条。", "bad_section", "none")
    if "drm" in low or "widevine" in low or "fairplay" in low or "digitally protected" in low:
        return out("这个视频受 DRM 版权保护，无法下载。", "drm", "none")
    if "这是正在直播" in msg or "is live" in low or "live event will begin" in low or "this live event" in low:
        return out("这是正在进行的直播，暂不支持录制保存；等生成回放后再下载。", "live", "none")
    if "试看片段" in msg:
        return out(f"只下载到试看片段（可能不是完整版）；完整内容需要登录会员账号：{tip}。", "need_login", "settings_cookies")
    if "不是有效的视频或音频" in msg:
        return out("下载到的文件不是有效的视频或音频（可能是网页或防盗链占位），已删除、没有入库。", "no_media", "none")
    if re.search(r"(?<!\d)429(?!\d)", low) or "too many requests" in low or "rate limit" in low:
        if url and is_domestic(url) and not SETTINGS.get("domestic_direct", True):
            extra = "；也可在设置里开启「国内站点直连」"
        else:
            extra = "，或在 Clash 换一个出口节点（需要的话先跟我说）"
        return out(f"{label} 请求过于频繁（HTTP 429），站点暂时限流。请稍后再试{extra}。", "rate_limited", "retry")
    if ("412" in low or "352" in low) and ("blocked" in low or "rejected" in low or "precondition" in low):
        return out(f"{label} 拒绝了请求（HTTP {412 if '412' in low else 352} 反爬校验，空间/主页列表常见）。请稍后重试，或在设置里为 {where} 选一份 cookies.txt（登录后导出更稳）。", "blocked", "retry")
    if "http error 500" in low or "internal server error" in low:
        return out(f"{label} 服务端暂时出错（HTTP 500），不是你的问题，稍等几秒重试即可。", "blocked", "retry")
    if "not currently live" in low:
        return out(f"{label} 当前没有开播；可粘贴频道主页重新解析往期视频，或打开直播间再看。", "unavailable", "none")
    if "not necessarily logged in" in low or "fresh cookies" in low:
        return out(f"{label} 需要一份访客 cookies（不用登录账号）：在浏览器打开该网站后导出 cookies.txt，到设置里为 {where} 选上即可，其他平台仍免登录。", "need_login", "settings_cookies")
    if "no video formats found" in low or "can't find any video" in low or "no video could be found" in low:
        return out(f"没有解析到可下载的视频流：这条链接可能是图文内容或已失效；若是 {label} 的访客校验导致，可在浏览器打开该站后导出 cookies.txt（无需登录），再到设置里为 {where} 选上。", "no_media", "none")
    if "unable to extract" in low:
        return out(f"{label} 页面解析失败，通常需要登录 cookies：在浏览器打开该站后导出 cookies.txt，再到设置里为 {where} 选上。", "need_login", "settings_cookies")
    if ("proxy" in low or "connection refused" in low or "failed to establish" in low or "timed out" in low
            or "winerror 10061" in low or "getaddrinfo" in low or "connection aborted" in low or "connection reset" in low):
        return out("网络请求失败，请确认代理/Clash 已开启，或检查设置里的代理地址。", "network", "retry")
    if "sign in to confirm" in low or "not a bot" in low or "bot" in low:
        return out(f"{label} 触发了人机验证（当前代理出口 IP 被风控，换免登录客户端也无效）。需要的话先跟我说，我再帮你在 Clash 换出口节点；仍不行再{tip}。", "need_verify", "retry")
    if "video is unavailable" in low or "private video" in low or "video unavailable" in low or "removed" in low:
        return out(f"该视频不可用（可能已删除、设为私密或受地区限制）。可换一个代理节点再试；若是会员/年龄限制内容，可{tip}。", "unavailable", "none")
    if ("age" in low and ("restricted" in low or "confirm" in low)) or "members-only" in low:
        return out(f"该内容有年龄或会员限制，需要{tip}（其他平台仍保持免登录）。", "need_login", "settings_cookies")
    if "login" in low or "sign in" in low or "cookies" in low or "captcha" in low or "verify your" in low:
        return out(f"{label} 要求登录验证，可{tip}；其他平台默认仍免登录。", "need_login", "settings_cookies")
    if "unsupported url" in low:
        return out("这个链接暂不被支持（yt-dlp 无法识别），请换一个视频、播放列表或主页链接。", "unsupported", "open_page")
    if "youku server reported error" in low:
        return out("该视频在优酷端已被限制播放（可能是版权、违规或地区限制），换一个视频链接再试。", "unavailable", "none")
    if "does not exist" in low or ("not found" in low and "404" in low):
        return out("该链接指向的内容不存在（可能已删除、改名或链接拼错）。", "unavailable", "none")
    if "no space left" in low or "disk full" in low or "拒绝访问" in msg or "permission denied" in low:
        return out("磁盘空间不足或没有写入权限，请在设置里换一个保存目录。", "disk", "settings_cookies")
    if "is not a valid url" in low or "没有识别到链接" in msg or "链接格式不对" in msg:
        return out(msg, "bad_url", "none")
    msg = re.sub(r"[;；]?\s*please report this issue.*$", "", msg, flags=re.I).strip()
    if ("ffmpeg" in low and ("not found" in low or "not installed" in low or "no such file" in low)) \
            or "is not installed" in low or "module named" in low:
        return out("缺少运行组件（ffmpeg / yt-dlp），请确认程序目录完整后重试。", "tool", "retry")
    if len(msg) > 260:
        msg = msg[:260] + "…"
    return out(msg or "未知错误", "unknown", "retry")


def clean_error(exc, url=None):
    return error_detail(exc, url)["message"]


def extract_urls(text):
    """从一段文字里取出所有 http(s) 链接（去重、去尾部标点，括号配对时还回去）。"""
    text = str(text or "")
    urls = []
    for m in re.finditer(r"https?://[^\s<>\"'，。；！？、】）]+", text):
        u = m.group(0).rstrip(".,;:!?)]}>\"'")
        while u.endswith(")") and u.count("(") < u.count(")"):
            u = u[:-1]
        if len(u) > 10 and u not in urls:
            urls.append(u)
    return urls


def clean_url(text):
    text = str(text or "").strip()
    found = extract_urls(text)
    if found:
        return found[0]
    # 兼容省略协议的链接：youtube.com/watch?v=…、www.bilibili.com/video/…、v.douyin.com/…
    m = re.search(
        r"(?<![\w@.\-/])((?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,}(?::\d+)?(?:/[^\s<>\"'，。]*)?)",
        text, re.I)
    if not m:
        return None
    found = m.group(1).rstrip(".,;)]}>")
    # 必须带路径或 www.，避免把正文里的文件名 / 版本号 / 普通词误判成链接
    if "/" not in found and not found.lower().startswith("www."):
        return None
    return "https://" + found


def parse_timestamp(value):
    """把 '1:23' / '01:02:03' / 83 / '83' 解析成秒；空返回 None。"""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        s = float(value)
        return s if s >= 0 else None
    raw = str(value).strip()
    if not raw:
        return None
    if re.fullmatch(r"\d+(\.\d+)?", raw):
        return float(raw)
    parts = raw.split(":")
    if not (1 < len(parts) <= 3) or any(not re.fullmatch(r"\d+(\.\d+)?", p.strip()) for p in parts):
        raise ValueError("时间格式不对，请写成 1:23 或秒数，例如 83")
    total = 0.0
    for p in parts:
        total = total * 60 + float(p)
    return total


def parse_section(raw):
    """校验并规范化「只下一段」参数：{start, end?, precise?}。"""
    if not raw:
        return None
    if not isinstance(raw, dict):
        raise ValueError("只下一段参数格式不对")
    start = parse_timestamp(raw.get("start"))
    end = parse_timestamp(raw.get("end"))
    if start is None:
        raise ValueError("只下一段需要填开始时间")
    if end is not None and end <= start:
        raise ValueError("结束时间要晚于开始时间")
    return {"start": float(start), "end": (float(end) if end is not None else None),
            "precise": bool(raw.get("precise"))}


def section_label(section):
    def fmt(sec):
        sec = float(sec)
        m = int(sec // 60)
        s = sec - m * 60
        return f"{m}:{int(s):02d}" if abs(s - round(s)) < 0.05 else f"{m}:{s:04.1f}"
    if not section:
        return ""
    end = section.get("end")
    return f"{fmt(section['start'])}-{fmt(end) if end is not None else '结束'}"


def section_file_label(section):
    """文件名里用的时间段标记（Windows 不允许冒号）：1.23-4.56。"""
    def fmt(sec):
        sec = float(sec)
        m = int(sec // 60)
        s = sec - m * 60
        return f"{m}.{int(s):02d}" if abs(s - round(s)) < 0.05 else f"{m}.{s:04.1f}"
    if not section:
        return ""
    end = section.get("end")
    return f"{fmt(section['start'])}-{fmt(end) if end is not None else 'end'}"


def fmt_media_size(n):
    try:
        n = float(n or 0)
    except Exception:
        return ""
    if n <= 0:
        return ""
    if n < 1024 * 1024:
        return f"{n / 1024:.0f} KB"
    if n < 1024 * 1024 * 1024:
        return f"{n / 1048576:.1f} MB"
    return f"{n / 1073741824:.2f} GB"


def build_format_options(info, url):
    """参考 Captae：下载前列出各档清晰度、容器、编码、体积和对应的 yt-dlp 选择器。"""
    formats = info.get("formats") or []
    best_audio_size, audio_sel = 0, ""
    for f in formats:
        if str(f.get("acodec") or "none") == "none":
            continue
        if f.get("vcodec") not in (None, "none"):
            continue
        u = str(f.get("url") or "")
        if not u.startswith("http"):
            continue
        if "m3u8" in (str(f.get("protocol") or "") + " " + u).lower():
            continue
        sz = f.get("filesize") or f.get("filesize_approx") or 0
        if sz >= best_audio_size:
            best_audio_size, audio_sel = sz, str(f.get("format_id") or "")
    buckets = {}
    for f in formats:
        u = str(f.get("url") or "")
        if not u.startswith("http"):
            continue
        proto = (str(f.get("protocol") or "") + " " + u).lower()
        if "m3u8" in proto:
            continue
        vcodec = str(f.get("vcodec") or "none")
        acodec = str(f.get("acodec") or "none")
        if vcodec == "none":
            continue
        fid = str(f.get("format_id") or "")
        if not fid:
            continue
        ext = str(f.get("ext") or "").lower()
        w = int(f.get("width") or 0)
        h = int(f.get("height") or 0)
        short = min(w, h) if (w and h) else (h or w or 0)
        has_audio = acodec != "none"
        size = f.get("filesize") or f.get("filesize_approx") or 0
        vl = vcodec.lower()
        if vl.startswith(("avc1", "h264")):
            vrank = 0
        elif vl.startswith(("hev1", "hvc1", "hevc")):
            vrank = 1
        elif vl.startswith(("av01", "vp9", "vp09")):
            vrank = 2
        else:
            vrank = 3
        erank = 0 if ext == "mp4" else (1 if ext in ("mkv", "webm") else 2)
        cand = {"h": short or h, "ext": ext, "vcodec": vcodec, "acodec": acodec, "has_audio": has_audio,
                "size": size, "fid": fid, "fps": f.get("fps") or 0, "tbr": f.get("tbr") or 0,
                "vrank": vrank, "erank": erank}

        def score(c):
            return (c["vrank"], c["erank"], -(c["fps"] or 0), -(c["tbr"] or 0), -(c["size"] or 0))

        key = (cand["h"], "audio" if has_audio else "video")
        prev = buckets.get(key)
        if prev is None or score(cand) < score(prev):
            buckets[key] = cand
    by_h = {}
    for (h, cls), c in buckets.items():
        by_h.setdefault(h, {})[cls] = c
    opts, hs = [], set()
    auto = {"id": "auto", "height": 0, "label": "最高画质（自动）", "selector": select_format(url, "best"),
            "size": None, "merged": True, "ext": "", "vcodec": ""}
    for h in sorted(by_h, key=lambda x: (x == 0, -(x or 0))):
        group = by_h[h]
        v, a = group.get("video"), group.get("audio")
        if v:
            sel = f"{v['fid']}+bestaudio/{v['fid']}"
            size = ((v["size"] or 0) + best_audio_size) if v["size"] else 0
            codec = v["vcodec"].split(".")[0]
            prefix = f"{h}P" if h else "原画质"
            label = f"{prefix} · {codec} · 视频+音频合并" + (f" · 约 {fmt_media_size(size)}" if size else "")
            o = {"id": f"h{h}-merge", "height": h, "label": label, "selector": sel,
                 "size": (size or None), "merged": True, "ext": "mp4/mkv", "vcodec": codec}
        elif a:
            size = a.get("size") or 0
            codec = a["vcodec"].split(".")[0]
            prefix = f"{h}P" if h else "原画质"
            label = f"{prefix} · {codec} · {a['ext']}" + (f" · {fmt_media_size(size)}" if size else "")
            o = {"id": f"h{h}-{a['ext']}", "height": h, "label": label, "selector": a["fid"],
                 "size": (size or None), "merged": False, "ext": a["ext"], "vcodec": codec}
        else:
            continue
        if o["height"] in hs:
            continue
        hs.add(o["height"])
        opts.append(o)
    return [auto] + opts[:6]


def is_tiktok(host):
    host = (host or "").lower()
    return host == "tiktok.com" or host.endswith(".tiktok.com")


def fmt_date(ts):
    try:
        if ts:
            return datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d")
    except Exception:
        pass
    return ""


# --------------------------------------------------------------------------
# 解析
# --------------------------------------------------------------------------
def entry_date(e):
    d = fmt_date(e.get("timestamp"))
    if d:
        return d
    ud = str(e.get("upload_date") or "")
    if re.fullmatch(r"\d{8}", ud):
        return f"{ud[:4]}-{ud[4:6]}-{ud[6:]}"
    return ""


def youtube_channel_tabs(url):
    """识别 YouTube 频道主页根链接（/@handle、/channel/UC…、/c/…、/user/…），返回「视频 / Shorts」标签地址。"""
    try:
        p = urllib.parse.urlparse(url)
    except Exception:
        return None
    host = (p.hostname or "").lower()
    if host not in ("youtube.com", "www.youtube.com", "m.youtube.com"):
        return None
    m = re.fullmatch(r"/(@[^/]+|channel/[^/]+|c/[^/]+|user/[^/]+)/?", p.path or "")
    if not m:
        return None
    base = f"https://www.youtube.com/{m.group(1)}"
    return [base + "/videos", base + "/shorts"]


def expand_youtube_tabs(tabs):
    """并行拉取频道各标签的平铺作品列表，返回 [info, ...]（与 tabs 顺序对应，失败为 None）。"""
    results = [None] * len(tabs)

    def work(i, u):
        try:
            info, _ = extract_info_any(u, extra={"skip_download": True, "extract_flat": "in_playlist"})
            results[i] = info
        except Exception:
            results[i] = None

    threads = [threading.Thread(target=work, args=(i, u), daemon=True) for i, u in enumerate(tabs)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results


def expand_nested_playlists(entries):
    """YouTube 频道页有时把「Videos / Shorts」作为子播放列表返回；展开成实际作品条目。"""
    if not entries or not all(isinstance(e, dict) and str(e.get("_type") or "") == "playlist" for e in entries):
        return entries
    sub_urls = []
    for e in entries:
        u = str(e.get("webpage_url") or e.get("url") or "")
        if not u.startswith("http"):
            continue
        tail = u.split("?")[0].rstrip("/").lower()
        if tail.endswith(("/videos", "/shorts")):
            sub_urls.append(u)
        if len(sub_urls) >= 4:
            break
    if not sub_urls:
        return entries
    out = []
    for sub in expand_youtube_tabs(sub_urls):
        for se in ((sub or {}).get("entries") or []):
            if se and str(se.get("_type") or "") != "playlist":
                out.append(se)
    return out or entries


TWITCH_RESERVED = ("directory", "videos", "settings", "downloads", "jobs", "turbo", "prime", "inventory",
                   "wallet", "subscriptions", "following", "search", "store", "products", "p")


def twitch_channel_videos_url(url):
    """Twitch 频道主页 → 往期视频列表（离线频道直接解析会报「未开播」）。"""
    try:
        p = urllib.parse.urlparse(url)
    except Exception:
        return None
    host = (p.hostname or "").lower()
    if host not in ("twitch.tv", "www.twitch.tv", "m.twitch.tv"):
        return None
    m = re.fullmatch(r"/([A-Za-z0-9_]{2,25})/?", p.path or "")
    if not m:
        return None
    name = m.group(1)
    if name.lower() in TWITCH_RESERVED:
        return None
    return f"https://www.twitch.tv/{name}/videos"


def entry_page_url(entry, source_url, extractor):
    """取条目的「作品页」链接；修复部分站点把 webpage_url 全填成主页的问题（如微博）。"""
    page = str(entry.get("webpage_url") or "").strip()
    media = str(entry.get("url") or entry.get("original_url") or "").strip()
    ext = str(extractor or entry.get("extractor_key") or "").lower()
    if "weibo" in ext:
        vid = str(entry.get("id") or "").strip()
        uid = str(entry.get("uploader_id") or entry.get("playlist_id") or "").strip()
        if not uid:
            m = re.search(r"weibo\.com/(?:u/)?(\d+)", str(source_url))
            uid = m.group(1) if m else ""
        if uid and vid.isdigit():
            return f"https://weibo.com/{uid}/{vid}"
    if page:
        # webpage_url 指向主页/播放列表（与来源相同）时，若 entry.url 是普通网页则优先用它
        if media.startswith("http") and page.rstrip("/") == str(source_url).rstrip("/"):
            path = urllib.parse.urlparse(media).path.lower()
            if not path.endswith((".mp4", ".m4a", ".webm", ".m3u8", ".mp3")):
                return media
        return page
    return media


def do_analyze(text):
    all_urls = extract_urls(text)
    if len(all_urls) > 1:
        return {"mode": "links", "urls": all_urls}
    url = clean_url(text)
    if not url:
        raise ValueError("没有识别到链接，请粘贴视频、播放列表或博主主页链接。")
    if not url.lower().startswith(("http://", "https://")):
        raise ValueError("链接格式不对，应以 http:// 或 https:// 开头。")

    xp = re.match(r"^https?://(?:www\.|mobile\.)?(?:x|twitter)\.com/([A-Za-z0-9_]{1,15})/?$", url, re.I)
    if xp and xp.group(1).lower() not in ("i", "home", "explore", "search", "settings", "notifications"):
        raise ValueError("X/Twitter 主页暂不支持批量解析，请粘贴单条推文或视频链接。")

    dy_user = DOUYIN_USER_RE.match(url)
    if dy_user:
        return analyze_douyin_user(dy_user.group(1), url)

    host0 = (urllib.parse.urlparse(url).hostname or "").lower()
    if host0.endswith("douyin.com") or host0.endswith("iesdouyin.com"):
        dvid = _douyin_target(url)
        if dvid:
            return analyze_douyin_video(dvid, url)

    tw_url = twitch_channel_videos_url(url)
    if tw_url:
        url = tw_url

    entries = None
    tabs = youtube_channel_tabs(url)
    if tabs:
        # 频道主页：并行展开「视频」与「Shorts」标签，拿到真正的作品列表
        sub_infos = expand_youtube_tabs(tabs)
        info = next((x for x in sub_infos if x), None)
        if not info:
            raise RuntimeError("解析失败：没有返回内容。")
        entries = []
        for sub in sub_infos:
            if sub:
                entries.extend(e for e in (sub.get("entries") or []) if e)
    else:
        info, _ = extract_info_any(url, extra={"skip_download": True, "extract_flat": "in_playlist"})
        if not info:
            raise RuntimeError("解析失败：没有返回内容。")
        if info.get("_type") in ("playlist", "multi_video") or info.get("entries") is not None:
            entries = []
            try:
                for e in (info.get("entries") or []):
                    if e:
                        entries.append(e)
            except Exception:
                pass
            entries = expand_nested_playlists(entries)

    extractor = info.get("extractor_key") or info.get("extractor") or ""
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    tiktok_host = host == "tiktok.com" or host.endswith(".tiktok.com")

    if entries is not None:
        items, seen = [], set()
        for e in entries:
            vid = str(e.get("id") or "")
            page = entry_page_url(e, url, extractor)
            if page and not page.startswith("http") and page.startswith("/"):
                page = urllib.parse.urljoin(url, page)
            if not page.startswith("http"):
                continue
            key = vid or page
            if key in seen:
                continue
            seen.add(key)
            cover = pick_entry_thumbnail(e)
            register_thumb_url(cover)
            items.append({
                "id": vid or page,
                "url": page,
                "title": str(e.get("title") or e.get("description") or f"作品 {len(items) + 1}").strip(),
                "duration": e.get("duration"),
                "views": e.get("view_count"),
                "likes": e.get("like_count"),
                "date": entry_date(e),
                "timestamp": e.get("timestamp") or e.get("release_timestamp") or 0,
                "thumbnail": cover,
            })
        mh = re.search(r"/@([^/?#]+)", url)
        handle = urllib.parse.unquote(mh.group(1)) if mh else ""
        if not handle:
            hp = (urllib.parse.urlparse(url).hostname or "").lower()
            if hp.endswith("twitch.tv"):
                mt = re.match(r"^/([A-Za-z0-9_]+)", urllib.parse.urlparse(url).path or "")
                handle = mt.group(1) if mt else ""
        name = info.get("channel") or handle or info.get("uploader") or info.get("title") or extractor or "播放列表"
        return {
            "mode": "author",
            "platform": extractor,
            "author": {
                "name": name,
                "handle": handle,
                "followers": info.get("channel_follower_count"),
                "url": info.get("uploader_url") or info.get("webpage_url") or url,
            },
            "items": items,
        }

    page = info.get("webpage_url") or url
    mh = re.search(r"/@([^/?#]+)", page) or re.search(r"/@([^/?#]+)", url)
    handle = urllib.parse.unquote(mh.group(1)) if mh else ""
    if tiktok_host and not handle:
        handle = info.get("uploader") or ""
    thumb = info.get("thumbnail") or ""
    if not thumb:
        thumb = pick_entry_thumbnail(info)
    register_thumb_url(thumb)
    live = bool(info.get("is_live") or str(info.get("live_status") or "").startswith("is_live"))
    formats = [] if live else build_format_options(info, url)
    hit = lib.find_by_url(page)
    return {
        "mode": "video",
        "platform": extractor,
        "handle": handle or (info.get("uploader") or ""),
        "formats": formats,
        "library_hit": ({"id": hit["id"], "title": hit.get("title") or ""} if hit else None),
        "video": {
            "id": str(info.get("id") or ""),
            "url": page,
            "title": str(info.get("title") or info.get("description") or "视频").strip(),
            "uploader": info.get("uploader") or info.get("channel") or "",
            "uploader_id": info.get("uploader_id") or "",
            "duration": info.get("duration"),
            "views": info.get("view_count"),
            "likes": info.get("like_count"),
            "date": fmt_date(info.get("timestamp")) or entry_date(info),
            "thumbnail": thumb,
            "is_live": live,
        },
    }


# --------------------------------------------------------------------------
# 封面（oEmbed -> thumbnail，后端缓存，失败返回占位图）
# --------------------------------------------------------------------------
THUMB_EVENT_LOCKS = {}
THUMB_LOCKS_GUARD = threading.Lock()
THUMB_HOSTS = set()
THUMB_HOSTS_LOCK = threading.Lock()


def register_thumb_url(url):
    if not isinstance(url, str) or not url.startswith("http"):
        return
    h = (urllib.parse.urlparse(url).hostname or "").lower()
    if h:
        with THUMB_HOSTS_LOCK:
            THUMB_HOSTS.add(h)


def thumb_host_allowed(host):
    host = (host or "").lower()
    if not host:
        return False
    if host.endswith("tiktokcdn.com") or host.endswith("tiktokcdn-us.com"):
        return True
    with THUMB_HOSTS_LOCK:
        return host in THUMB_HOSTS


def pick_entry_thumbnail(e):
    """从 yt-dlp 条目中挑选封面（兼容各站点字段形态）。"""
    thumbs = e.get("thumbnails") or []
    # TikTok 优先原封面
    for want in ("originCover", "cover", "thumbnail", "dynamicCover"):
        for th in thumbs:
            if th.get("id") == want and str(th.get("url") or "").startswith("http"):
                return th["url"]
    for cand in ("thumbnail", "cover"):
        u = e.get(cand)
        if isinstance(u, str) and u.startswith("http"):
            return u
    best = None
    for th in thumbs:
        u = th.get("url")
        if not isinstance(u, str) or not u.startswith("http"):
            continue
        pref = th.get("preference")
        try:
            pref = float(pref) if pref is not None else 0.0
        except Exception:
            pref = 0.0
        w = th.get("width") or 0
        score = (pref, w)
        if best is None or score > best[0]:
            best = (score, u)
    return best[1] if best else ""

PLACEHOLDER_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="360" height="480" viewBox="0 0 360 480">'
    '<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">'
    '<stop offset="0" stop-color="#221b3a"/><stop offset=".55" stop-color="#141a2e"/>'
    '<stop offset="1" stop-color="#0f2430"/></linearGradient></defs>'
    '<rect width="360" height="480" fill="url(#g)"/>'
    '<circle cx="180" cy="220" r="34" fill="rgba(255,255,255,.08)"/>'
    '<path d="M171 204l28 16-28 16z" fill="rgba(255,255,255,.42)"/>'
    '<rect x="120" y="290" width="120" height="8" rx="4" fill="rgba(255,255,255,.1)"/>'
    '</svg>'
).encode("utf-8")


def open_url(url, proxy="", timeout=15, headers=None):
    handlers = []
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    else:
        handlers.append(urllib.request.ProxyHandler({}))
    opener = urllib.request.build_opener(*handlers)
    hdrs = {"User-Agent": UA, "Accept": "*/*"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, headers=hdrs)
    return opener.open(req, timeout=timeout)


def _image_mime(data):
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:4] == b"GIF8":
        return "image/gif"
    return "image/jpeg"


def fetch_thumbnail(image_url):
    """Return (bytes, mime) for an image URL, cached on disk."""
    key = hashlib.md5(image_url.encode("utf-8")).hexdigest()[:24]
    cache = THUMB_DIR / f"{key}.jpg"
    if cache.is_file() and cache.stat().st_size > 1000:
        data = cache.read_bytes()
        return data, _image_mime(data)

    with THUMB_LOCKS_GUARD:
        lock = THUMB_EVENT_LOCKS.setdefault(key, threading.Lock())
    with lock:
        if cache.is_file() and cache.stat().st_size > 1000:
            data = cache.read_bytes()
            return data, _image_mime(data)
        try:
            host = (urllib.parse.urlparse(image_url).hostname or "").lower()
            domestic = host.endswith(("douyinpic.com", "douyinvod.com", "douyin.com", "ixigua.com"))
            proxy = "" if domestic else normalize_proxy(SETTINGS.get("proxy"))
            hdrs = {"Referer": "https://www.tiktok.com/"} if "tiktokcdn" in host else {}
            if domestic:
                hdrs["Referer"] = "https://www.douyin.com/"
            with open_url(image_url, proxy, timeout=15, headers=hdrs) as r:
                data = r.read(8 * 1024 * 1024 + 1)
            if len(data) > 8 * 1024 * 1024 or len(data) < 500:
                return PLACEHOLDER_SVG, "image/svg+xml"
            tmp = cache.with_suffix(".tmp")
            tmp.write_bytes(data)
            tmp.replace(cache)
            return data, _image_mime(data)
        except Exception:
            return PLACEHOLDER_SVG, "image/svg+xml"


# --------------------------------------------------------------------------
# 作品预览：yt-dlp 取可播放的合轨直链 + 携带提取到的 Cookie，经本地代理流式转发
# --------------------------------------------------------------------------
PREVIEW_LOCK = threading.Lock()
PREVIEW_BY_KEY = {}   # url hash -> (result, ts)
PREVIEW_TOKENS = {}   # token -> {url, headers, ts}
PREVIEW_TTL = 20 * 60


def _pick_preview_format(info):
    """挑选可直接被浏览器 <video> 播放的合轨格式（有音频+视频、非 HLS）。"""
    cands = []
    for f in info.get("formats") or []:
        u = str(f.get("url") or "")
        if not u.startswith("http"):
            continue
        if f.get("vcodec") in (None, "none") or f.get("acodec") in (None, "none"):
            continue
        proto = (str(f.get("protocol") or "") + " " + u).lower()
        if "m3u8" in proto:
            continue
        fid = str(f.get("format_id") or "")
        note = str(f.get("format_note") or "").lower()
        watermarked = fid == "download" or "watermark" in note
        ext = str(f.get("ext") or "").lower()
        w = f.get("width") or 0
        h = f.get("height") or 0
        short = min(w, h) if w and h else (h or w or 0)
        size = f.get("filesize") or f.get("filesize_approx") or 0
        cands.append((watermarked, ext != "mp4", short > 720 if short else True, -short, size or 10**12, f))
    if not cands:
        return None
    cands.sort(key=lambda x: x[:5])
    return cands[0][5]


def _pick_preview_video_only(info):
    """没有合轨格式时（YouTube / B站 等 DASH 分离流），挑一条 H.264 纯视频流做无声预览。"""
    cands = []
    for f in info.get("formats") or []:
        u = str(f.get("url") or "")
        if not u.startswith("http"):
            continue
        vcodec = str(f.get("vcodec") or "").lower()
        if vcodec in ("", "none"):
            continue
        if f.get("acodec") not in (None, "none"):
            continue  # 合轨格式交给 _pick_preview_format
        if str(f.get("ext") or "").lower() != "mp4":
            continue
        proto = (str(f.get("protocol") or "") + " " + u).lower()
        if "m3u8" in proto:
            continue
        h = f.get("height") or 0
        if h and h > 720:
            continue
        # 优先浏览器兼容性最好的 H.264，其次 HEVC，最后 AV1/VP9
        if vcodec.startswith(("avc1", "h264")):
            rank = 0
        elif vcodec.startswith(("hev1", "hvc1")):
            rank = 1
        else:
            rank = 2
        size = f.get("filesize") or f.get("filesize_approx") or 0
        cands.append((rank, -(h or 0), size or 10**12, f))
    if not cands:
        return None
    cands.sort(key=lambda x: x[:3])
    return cands[0][3]


def do_preview(text):
    url = clean_url(text)
    if not url:
        raise ValueError("缺少视频链接")
    key = hashlib.md5(url.encode("utf-8")).hexdigest()
    now = time.time()
    with PREVIEW_LOCK:
        hit = PREVIEW_BY_KEY.get(key)
        if hit and now - hit[1] < PREVIEW_TTL and hit[0].get("token") in PREVIEW_TOKENS:
            return hit[0]

    pv_host = (urllib.parse.urlparse(url).hostname or "").lower()
    if pv_host.endswith("douyin.com") or pv_host.endswith("iesdouyin.com"):
        pv_vid = _douyin_target(url)
        if pv_vid:
            result = _douyin_preview(pv_vid)
            with PREVIEW_LOCK:
                PREVIEW_BY_KEY[key] = (result, now)
            return result

    info, cookie_parts = extract_info_any(
        url, extra={"skip_download": True, "noplaylist": True}, include_cookiejar=True,
    )
    if not info:
        raise RuntimeError("解析失败：没有返回视频信息")
    fmt = _pick_preview_format(info)
    if not fmt:
        # DASH 分离流（YouTube / B站 等）：退回纯视频流，前端会标注「无声预览」；下载不受影响
        fmt = _pick_preview_video_only(info)
    if not fmt:
        raise RuntimeError("该平台没有可直接播放的视频流，请点「打开原页面」预览；下载不受影响。")

    headers = {}
    for hk, hv in (info.get("http_headers") or {}).items():
        if isinstance(hk, str) and isinstance(hv, str) and hk.lower() not in ("range", "content-length", "cookie"):
            headers[hk] = hv
    if "user-agent" not in {k.lower() for k in headers}:
        headers["User-Agent"] = UA
    if "referer" not in {k.lower() for k in headers}:
        headers["Referer"] = info.get("webpage_url") or url
    if cookie_parts:
        headers["Cookie"] = "; ".join(cookie_parts)

    token = uuid.uuid4().hex[:20]
    result = {
        "token": token,
        "stream_url": f"/api/preview/stream/{token}",
        "title": (info.get("title") or "").strip(),
        "duration": info.get("duration"),
        "width": fmt.get("width"),
        "height": fmt.get("height"),
        "filesize": fmt.get("filesize") or fmt.get("filesize_approx"),
        "format_id": fmt.get("format_id"),
        "audio": fmt.get("acodec") not in (None, "none"),
    }
    with PREVIEW_LOCK:
        for k in [k for k, v in PREVIEW_TOKENS.items() if now - v["ts"] > PREVIEW_TTL]:
            PREVIEW_TOKENS.pop(k, None)
        for k in [k for k, v in PREVIEW_BY_KEY.items() if now - v[1] > PREVIEW_TTL]:
            PREVIEW_BY_KEY.pop(k, None)
        PREVIEW_TOKENS[token] = {"url": fmt["url"], "headers": headers, "ts": now}
        PREVIEW_BY_KEY[key] = (result, now)
    return result


# --------------------------------------------------------------------------
# 下载任务与调度
# --------------------------------------------------------------------------
# --------------------------------------------------------------------------
# 媒体校验 / 素材库入库 / 任务持久化（参考 Captae：入库前核对、队列恢复）
# --------------------------------------------------------------------------
TASKS_STATE_FILE = CONFIG_DIR / "tasks_state.json"
_TASKS_DIRTY = threading.Event()
_tasks_saver_started = False
_tasks_saver_lock = threading.Lock()


def ffmpeg_bin():
    if ensure_ffmpeg() and _ffmpeg_dir:
        p = Path(_ffmpeg_dir) / FFMPEG_NAME
        if p.is_file():
            return str(p)
    return shutil.which("ffmpeg") or ""


def probe_media_file(path):
    """用 ffmpeg -i 核对下载到的文件是不是真正的媒体，并读出时长/分辨率。"""
    res = {"ok": False, "duration": 0.0, "width": 0, "height": 0,
           "has_video": False, "has_audio": False}
    if not path or not os.path.isfile(path):
        return res
    exe = ffmpeg_bin()
    if not exe:
        res["ok"] = True  # 没有 ffmpeg 时不拦，按旧行为入库
        return res
    try:
        r = subprocess.run([exe, "-hide_banner", "-i", path], capture_output=True, text=True,
                           encoding="utf-8", errors="ignore", timeout=30)
        txt = (r.stderr or "") + (r.stdout or "")
        m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", txt)
        if m:
            res["duration"] = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
        vm = re.search(r"Video:[^\n]*?(\d{2,5})x(\d{2,5})", txt)
        if vm:
            res["width"], res["height"] = int(vm.group(1)), int(vm.group(2))
        res["has_video"] = bool(re.search(r"Stream #\d+:\d+[^\n]*?: Video:", txt))
        res["has_audio"] = bool(re.search(r"Stream #\d+:\d+[^\n]*?: Audio:", txt))
        res["ok"] = bool(res["has_video"] or res["has_audio"])
    except Exception:
        pass
    return res


def library_thumb_key(filepath):
    return hashlib.md5(str(filepath).encode("utf-8")).hexdigest()[:24]


def make_library_thumb(filepath, duration=0):
    exe = ffmpeg_bin()
    key = library_thumb_key(filepath)
    out = lib.THUMB_DIR / f"{key}.jpg"
    if out.exists() and out.stat().st_size > 500:
        return key
    if not exe:
        return ""
    ts = min(1.0, max(0.0, float(duration or 0) * 0.1))
    for at in (ts, 0):
        try:
            subprocess.run([exe, "-y", "-hide_banner", "-loglevel", "error", "-ss", f"{at:.2f}",
                            "-i", filepath, "-frames:v", "1", "-vf", "scale=480:-2", str(out)],
                           capture_output=True, timeout=30)
            if out.exists() and out.stat().st_size > 500:
                return key
        except Exception:
            pass
    return ""


def ingest_asset(filepath, task=None, info=None, *, live=False, clip=False, section="", parent_id=0, title_suffix=""):
    """下载完成后自动入库（probe → 封面 → assets 表），返回 asset id。"""
    try:
        if not filepath or not os.path.isfile(filepath):
            return 0
        meta = probe_media_file(filepath)
        if not meta.get("ok"):
            return 0
        task = task or {}
        info = info or {}
        title = str(task.get("title") or info.get("title") or Path(filepath).stem).strip()[:400] + title_suffix
        uploader = str(task.get("uploader") or info.get("uploader") or info.get("channel") or info.get("uploader_id") or "")
        platform = str(task.get("platform") or info.get("extractor_key") or "")
        duration = meta.get("duration") or float(info.get("duration") or 0)
        key = make_library_thumb(filepath, duration)
        return lib.add_asset({
            "path": filepath,
            "url": str(task.get("url") or info.get("webpage_url") or "")[:2048],
            "title": title,
            "uploader": uploader[:200],
            "platform": platform[:100],
            "duration": duration,
            "width": meta.get("width") or 0,
            "height": meta.get("height") or 0,
            "size": os.path.getsize(filepath),
            "thumb": key,
            "file_format": Path(filepath).suffix.lstrip(".").lower()[:10],
            "live": 1 if live else 0,
            "clip": 1 if clip else 0,
            "parent_id": int(parent_id or 0),
            "section": section[:60],
            "task_id": str(task.get("id") or "")[:40],
        })
    except Exception:
        return 0


def _tasks_snapshot():
    with TASKS_LOCK:
        items = []
        for t in TASKS.values():
            d = dict(t)
            d.pop("cancel", None)
            items.append(d)
        return items


def save_tasks_state():
    try:
        data = _tasks_snapshot()
        tmp = TASKS_STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(TASKS_STATE_FILE)
    except Exception:
        pass


def _tasks_saver_loop():
    while True:
        if _TASKS_DIRTY.wait(timeout=2.0):
            _TASKS_DIRTY.clear()
            time.sleep(0.35)
            save_tasks_state()


def mark_tasks_dirty():
    global _tasks_saver_started
    _TASKS_DIRTY.set()
    with _tasks_saver_lock:
        if not _tasks_saver_started:
            threading.Thread(target=_tasks_saver_loop, name="shizhen-tasks-saver", daemon=True).start()
            _tasks_saver_started = True


def restore_tasks():
    """启动时把上次没下完的任务恢复成排队，并把最近记录载入列表（参考 Captae 的 queue.json）。"""
    if not TASKS_STATE_FILE.is_file():
        return 0
    try:
        raw = json.loads(TASKS_STATE_FILE.read_text(encoding="utf-8"))
        if not isinstance(raw, list):
            return 0
    except Exception:
        return 0
    restored = 0
    with TASKS_LOCK:
        for d in raw[:200]:
            if not isinstance(d, dict) or not d.get("id") or not d.get("url"):
                continue
            t = dict(d)
            t["cancel"] = False
            if t.get("status") in ("running", "queued"):
                t.update(status="queued", stage="排队中", progress=0.0, speed=None, eta=None,
                         started_at=0, error="", error_code="", error_action="")
            TASKS[t["id"]] = t
            restored += 1
    setup_workers()
    for d in raw[:200]:
        if isinstance(d, dict) and d.get("status") in ("running", "queued") and d.get("id") in TASKS:
            QUEUE.put(d["id"])
    try:
        lib.reset_stale_queued()
    except Exception:
        pass
    return restored


class Cancelled(Exception):
    pass


TASKS = {}
TASKS_LOCK = threading.RLock()
QUEUE = queue.Queue()


class Scheduler:
    def __init__(self, limit):
        self.limit = limit
        self.active = 0
        self.cond = threading.Condition()

    def set_limit(self, n):
        with self.cond:
            self.limit = max(1, min(4, int(n)))
            self.cond.notify_all()

    def acquire(self):
        with self.cond:
            while self.active >= self.limit:
                self.cond.wait()
            self.active += 1

    def release(self):
        with self.cond:
            self.active = max(0, self.active - 1)
            self.cond.notify_all()


SCHEDULER = Scheduler(int(SETTINGS.get("concurrency") or 2))
_workers_started = False
_workers_lock = threading.Lock()


_PERSIST_TRIGGER_KEYS = {"status", "error", "filepath", "finished_at", "skipped", "error_code", "error_action", "asset_id"}


def update_task(task_id, **changes):
    with TASKS_LOCK:
        task = TASKS.get(task_id)
        if task is not None:
            task.update(changes)
    if _PERSIST_TRIGGER_KEYS & set(changes):
        mark_tasks_dirty()


def public_task(t):
    sec = t.get("section")
    return {
        "id": t["id"],
        "url": t["url"],
        "title": t["title"],
        "cover": t.get("cover") or "",
        "quality": t["quality"],
        "format_label": t.get("format_label") or "",
        "section_label": section_label(sec) if sec else "",
        "source": t.get("source") or "",
        "status": t["status"],
        "progress": round(float(t.get("progress") or 0), 1),
        "speed": t.get("speed"),
        "eta": t.get("eta"),
        "downloaded": t.get("downloaded") or 0,
        "total": t.get("total") or 0,
        "filepath": t.get("filepath") or "",
        "error": t.get("error") or "",
        "error_code": t.get("error_code") or "",
        "error_action": t.get("error_action") or "",
        "stage": t.get("stage") or "",
        "skipped": bool(t.get("skipped")),
        "asset_id": t.get("asset_id") or 0,
        "created_at": t.get("created_at") or 0,
        "finished_at": t.get("finished_at") or 0,
    }


def create_task(item, quality="best", **extra):
    url = clean_url(item.get("url"))
    if not url:
        raise ValueError("任务缺少有效链接")
    quality = quality if quality in QUALITIES else "best"
    section = item.get("section") if isinstance(item.get("section"), dict) else extra.get("section")
    if section:
        section = parse_section(section)
        # 0 秒到结尾等价于整条下载
        if section and section.get("start", 0) <= 0 and section.get("end") is None:
            section = None
    task = {
        "id": uuid.uuid4().hex[:12],
        "url": url,
        "title": str(item.get("title") or "视频")[:300],
        "cover": str(item.get("cover") or "")[:2048],
        "quality": quality,
        "format_selector": str(item.get("format_selector") or extra.get("format_selector") or "")[:400],
        "format_label": str(item.get("format_label") or extra.get("format_label") or "")[:120],
        "section": section,
        "platform": str(item.get("platform") or extra.get("platform") or "")[:80],
        "uploader": str(item.get("uploader") or extra.get("uploader") or "")[:120],
        "source": str(item.get("source") or extra.get("source") or "ui")[:20],
        "sub_item": int(item.get("sub_item") or extra.get("sub_item") or 0),
        "status": "queued",
        "progress": 0.0,
        "speed": None,
        "eta": None,
        "downloaded": 0,
        "total": 0,
        "filepath": "",
        "error": "",
        "error_code": "",
        "error_action": "",
        "stage": "排队中",
        "skipped": False,
        "cancel": False,
        "asset_id": 0,
        "created_at": time.time(),
        "finished_at": 0,
    }
    with TASKS_LOCK:
        TASKS[task["id"]] = task
        if len(TASKS) > 400:
            finished = sorted(
                (t for t in TASKS.values() if t["status"] in ("done", "error", "canceled")),
                key=lambda x: x.get("finished_at") or x["created_at"],
            )
            for old in finished[: len(TASKS) - 300]:
                TASKS.pop(old["id"], None)
    mark_tasks_dirty()
    setup_workers()
    QUEUE.put(task["id"])
    return task["id"]


def setup_workers():
    global _workers_started
    with _workers_lock:
        if _workers_started:
            return
        for i in range(4):
            threading.Thread(target=worker_loop, name=f"shizhen-worker-{i}", daemon=True).start()
        _workers_started = True


def worker_loop():
    while True:
        task_id = QUEUE.get()
        try:
            SCHEDULER.acquire()
            try:
                run_task(task_id)
            finally:
                SCHEDULER.release()
        except Exception:
            update_task(task_id, status="error", error="内部错误", stage="失败", finished_at=time.time())
        finally:
            QUEUE.task_done()


def find_downloaded_file(download_dir, vid):
    if not vid:
        return ""
    root = Path(download_dir)
    try:
        if not root.exists():
            return ""
        best = None
        for p in root.rglob(f"*{vid}*"):
            if not p.is_file():
                continue
            if p.suffix.lower() not in (".mp4", ".webm", ".mkv", ".mov", ".m4a", ".mp3"):
                continue
            if best is None or p.stat().st_size > best.stat().st_size:
                best = p
        return str(best) if best else ""
    except Exception:
        return ""


def guess_video_id(url):
    """从链接里猜出作品 ID（归档命中时 yt-dlp 可能直接返回 None）。"""
    url = str(url or "")
    try:
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        if q.get("v"):
            return q["v"][0]
    except Exception:
        pass
    m = re.search(r"(?:/video/|/videos/|/shorts/|/watch/|/status/|/reel/|/p/)([A-Za-z0-9_\-]+)", url)
    if m:
        return m.group(1)
    m = re.search(r"youtu\.be/([A-Za-z0-9_\-]+)", url)
    return m.group(1) if m else ""


def cleanup_partial_files(download_dir, vid):
    """取消/失败后清掉未完成的 .part / .ytdl 临时文件（不动已完成的视频）。"""
    if not vid:
        return
    try:
        for p in Path(download_dir).rglob(f"*{vid}*"):
            if p.is_file() and p.suffix.lower() in (".part", ".ytdl"):
                try:
                    p.unlink()
                except OSError:
                    pass
    except Exception:
        pass


def _sync_sub_item(snap, status, *, task_id="", asset_id=0, error=""):
    item_id = int(snap.get("sub_item") or 0)
    if not item_id:
        return
    try:
        fields = {"status": status}
        if task_id:
            fields["task_id"] = str(task_id)
        if asset_id:
            fields["asset_id"] = int(asset_id)
        if error is not None:
            fields["error"] = str(error or "")[:300]
        lib.set_sub_item(item_id, **fields)
    except Exception:
        pass


def _safe_win_name(s):
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(s or "")).strip().rstrip(". ")
    s = re.sub(r"\s+", " ", s)
    return s[:80] or "douyin"


def run_douyin_task(task_id, snap, dl_dir):
    """抖音单视频下载：分享页拿无水印直链 → 流式写入 → ffmpeg 核对 → 素材库入库。"""
    vid = _douyin_target(snap["url"]) or guess_video_id(snap["url"])
    try:
        if not vid:
            raise ValueError("不是有效的抖音视频链接。")
        with TASKS_LOCK:
            if (TASKS.get(task_id) or {}).get("cancel"):
                raise Cancelled()
        di = _douyin_info(vid)
        dmeta = di["meta"]
        entry = _pick_douyin_entry(di["entries"], snap.get("format_selector") or "", snap.get("quality") or "best")
        if not entry:
            raise RuntimeError("抖音没有返回可下载的视频地址（可能是图文作品或仅好友可见）。")
        author = _safe_win_name(dmeta.get("uploader") or "抖音")
        title = _safe_win_name(dmeta.get("title") or f"抖音视频_{vid}")
        date = dmeta.get("date") or ""
        sec = snap.get("section") if isinstance(snap.get("section"), dict) else None
        dname = f"{date}_{vid}_{title[:60]}" if date else f"{vid}_{title[:60]}"
        if sec:
            dname += f" [{section_file_label(sec)}]"
        dest_dir = Path(dl_dir) / author
        dest_dir.mkdir(parents=True, exist_ok=True)
        filepath = str(dest_dir / (dname + ".mp4"))
        archive = Path(dl_dir) / ".shizhen-archive.txt"
        arc_key = f"Douyin {vid}"
        in_archive = False
        if archive.is_file():
            try:
                in_archive = arc_key in archive.read_text(encoding="utf-8", errors="ignore").splitlines()
            except OSError:
                in_archive = False
        if not sec and SETTINGS.get("skip_existing", True) and (os.path.isfile(filepath) or in_archive):
            existing = filepath if os.path.isfile(filepath) else find_downloaded_file(str(dl_dir), vid)
            _sync_sub_item(snap, "done", task_id=task_id, asset_id=0, error="")
            update_task(task_id, status="done", stage="已下载过 · 跳过", progress=100.0, speed=None, eta=0,
                        filepath=existing or "", skipped=True, finished_at=time.time())
            return
        part_path = filepath + ".part"
        have = os.path.getsize(part_path) if os.path.isfile(part_path) else 0
        total = int(entry.get("size") or 0)
        hdrs = dict(DOUYIN_HEADERS)
        if have:
            hdrs["Range"] = f"bytes={have}-"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        update_task(task_id, stage="下载中", status="running", progress=0.0, downloaded=have, total=total)
        resp, last_exc = None, None
        for cand_url in (entry.get("urls") or [entry["url"]])[:4]:
            try:
                resp = opener.open(urllib.request.Request(cand_url, headers=hdrs), timeout=30)
                break
            except Exception as exc:
                last_exc = exc
        if resp is None:
            raise last_exc or RuntimeError("视频直链无法访问，请稍后重试。")
        with resp as r:
            if have and getattr(r, "status", 200) != 206:
                have = 0
            cr = r.headers.get("Content-Range") or ""
            m = re.search(r"/(\d+)$", cr)
            if m:
                total = int(m.group(1))
            elif r.headers.get("Content-Length"):
                total = have + int(r.headers.get("Content-Length"))
            mode = "ab" if have else "wb"
            base_t, base_bytes = time.time(), have
            with open(part_path, mode) as f:
                while True:
                    with TASKS_LOCK:
                        if (TASKS.get(task_id) or {}).get("cancel"):
                            raise Cancelled()
                    chunk = r.read(256 * 1024)
                    if not chunk:
                        break
                    f.write(chunk)
                    have += len(chunk)
                    now2 = time.time()
                    if now2 - base_t >= 0.5:
                        speed = (have - base_bytes) / max(0.001, now2 - base_t)
                        pct = (have / total * 100.0) if total else 0.0
                        eta = int((total - have) / speed) if (total and speed > 0) else None
                        update_task(task_id, status="running", stage="下载中", progress=min(99.5, pct),
                                    speed=speed, eta=eta, downloaded=have, total=total)
                        base_t, base_bytes = now2, have
        if total and have < total:
            raise RuntimeError("下载中断（文件不完整），请重试。")
        os.replace(part_path, filepath)
        meta = probe_media_file(filepath)
        if not meta.get("ok"):
            try:
                os.remove(filepath)
            except OSError:
                pass
            raise RuntimeError("下载到的文件不是有效的视频（可能是网页），已删除，没有入库。")
        if sec:
            exe = ffmpeg_bin()
            if not exe:
                try:
                    os.remove(filepath)
                except OSError:
                    pass
                raise RuntimeError("只下一段需要 ffmpeg，请确认程序目录里带有 ffmpeg（Windows 为 ffmpeg.exe）。")
            start = float(sec.get("start") or 0.0)
            end = sec.get("end")
            dur_meta = float(meta.get("duration") or 0)
            if dur_meta and start >= dur_meta:
                try:
                    os.remove(filepath)
                except OSError:
                    pass
                raise RuntimeError(f"开始时间超出视频时长（视频只有 {int(dur_meta)} 秒）")
            end_v = float(end) if end is not None else (dur_meta if dur_meta and dur_meta > start else start + 3600)
            if dur_meta:
                end_v = min(end_v, dur_meta)
            out_path = filepath[:-4] + ".clip.mp4"
            clip_dur = f"{max(0.1, end_v - start):.3f}"
            if sec.get("precise"):
                cmd = [exe, "-y", "-hide_banner", "-loglevel", "error", "-ss", f"{start:.3f}",
                       "-i", filepath, "-t", clip_dur, "-c:v", "libx264", "-preset", "veryfast",
                       "-crf", "20", "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", out_path]
            else:
                cmd = [exe, "-y", "-hide_banner", "-loglevel", "error", "-ss", f"{start:.3f}",
                       "-i", filepath, "-t", clip_dur, "-c", "copy", "-avoid_negative_ts", "make_zero",
                       out_path]
            try:
                subprocess.run(cmd, capture_output=True, timeout=600)
            except Exception:
                pass
            if not os.path.isfile(out_path) or os.path.getsize(out_path) < 1024:
                try:
                    os.remove(filepath)
                except OSError:
                    pass
                raise RuntimeError("片段剪辑失败（可取消勾选「只下一段」下载整条）。")
            try:
                os.remove(filepath)
            except OSError:
                pass
            os.replace(out_path, filepath)
        info_d = {"id": vid, "title": dmeta.get("title") or "", "uploader": author,
                  "duration": dmeta.get("duration"),
                  "webpage_url": f"https://www.douyin.com/video/{vid}", "extractor_key": "Douyin"}
        asset_id = ingest_asset(filepath, snap, info_d, clip=bool(sec),
                                section=(section_label(sec) if sec else ""))
        if SETTINGS.get("skip_existing", True) and not sec:
            try:
                with open(archive, "a", encoding="utf-8") as f:
                    f.write(arc_key + "\n")
            except OSError:
                pass
        _sync_sub_item(snap, "done", task_id=task_id, asset_id=asset_id, error="")
        update_task(task_id, status="done", stage="已完成", progress=100.0, speed=None, eta=0,
                    filepath=filepath, skipped=False, asset_id=asset_id, finished_at=time.time())
    except Cancelled:
        cleanup_partial_files(dl_dir, vid or "")
        _sync_sub_item(snap, "new", task_id="", asset_id=0, error="")
        update_task(task_id, status="canceled", stage="已取消", speed=None, eta=None, finished_at=time.time())
    except Exception as exc:
        with TASKS_LOCK:
            was_cancel = bool((TASKS.get(task_id) or {}).get("cancel"))
        cleanup_partial_files(dl_dir, vid or "")
        if was_cancel:
            _sync_sub_item(snap, "new", task_id="", asset_id=0, error="")
            update_task(task_id, status="canceled", stage="已取消", speed=None, eta=None, finished_at=time.time())
        else:
            ed = error_detail(exc, snap["url"])
            _sync_sub_item(snap, "failed", task_id=task_id, asset_id=0, error=ed["message"])
            update_task(task_id, status="error", stage="失败", speed=None, eta=None,
                        error=ed["message"], error_code=ed["code"], error_action=ed["action"],
                        finished_at=time.time())


def run_task(task_id):
    with TASKS_LOCK:
        task = TASKS.get(task_id)
        if not task:
            return
        if task.get("cancel"):
            task.update(status="canceled", stage="已取消", finished_at=time.time())
            return
        task["status"] = "running"
        task["stage"] = "准备下载"
        task["error"] = ""
        task["error_code"] = ""
        task["error_action"] = ""
        task["started_at"] = time.time()
        snap = dict(task)
    mark_tasks_dirty()

    dl_dir = Path(SETTINGS["download_dir"])
    try:
        dl_dir.mkdir(parents=True, exist_ok=True)
    except Exception as exc:
        update_task(task_id, status="error", stage="失败", error=f"无法创建下载目录：{exc}",
                    error_code="disk", error_action="settings_cookies", finished_at=time.time())
        return

    rt_host = (urllib.parse.urlparse(snap["url"]).hostname or "").lower()
    if rt_host.endswith("douyin.com") or rt_host.endswith("iesdouyin.com"):
        run_douyin_task(task_id, snap, dl_dir)
        return

    use_ffmpeg = ensure_ffmpeg()
    sec = snap.get("section") if isinstance(snap.get("section"), dict) else None
    fmt_selector = str(snap.get("format_selector") or "").strip()
    if fmt_selector and not sec:
        selector = fmt_selector
    else:
        selector = select_format(snap["url"], snap["quality"])
    if not use_ffmpeg:
        selector = FALLBACK_SELECTOR
    if sec and not use_ffmpeg:
        update_task(task_id, status="error", stage="失败", error="只下一段需要 ffmpeg，请确认程序目录里带有 ffmpeg（Windows 为 ffmpeg.exe）。",
                    error_code="tool", error_action="retry", finished_at=time.time())
        return

    def hook(d):
        with TASKS_LOCK:
            t = TASKS.get(task_id)
            if not t:
                return
            if t.get("cancel"):
                raise Cancelled()
        st = d.get("status")
        if st == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            done = d.get("downloaded_bytes") or 0
            pct = (done / total * 100.0) if total else 0.0
            if not total:
                try:
                    pct = float(str(d.get("_percent_str") or "0").replace("%", "").strip())
                except Exception:
                    pct = 0.0
            info_d = d.get("info_dict") or {}
            is_audio = info_d.get("format_id") == "audio" or info_d.get("vcodec") == "none"
            with TASKS_LOCK:
                cur = float((TASKS.get(task_id) or {}).get("progress") or 0)
            changes = {
                "status": "running",
                "stage": "下载原声" if is_audio else "下载中",
                "progress": min(99.5, max(cur if is_audio else 0.0, pct)),
                "speed": d.get("speed"),
                "eta": d.get("eta"),
                "downloaded": done,
                "total": total,
            }
            update_task(task_id, **changes)
        elif st == "finished":
            update_task(task_id, progress=99.5, stage="处理文件", speed=None, eta=0)

    def pp_hook(d):
        st = d.get("status")
        if st == "started":
            update_task(task_id, stage="合并音视频", progress=max(99.5, 0.0))
        elif st == "finished":
            update_task(task_id, stage="写入完成")

    def _section_ranges(info_dict, _ydl=None, _s=float(sec["start"]) if sec else 0.0,
                        _e=(float(sec["end"]) if sec and sec.get("end") is not None else None)):
        dur = float(info_dict.get("duration") or 0)
        if dur and _s >= dur:
            raise ValueError(f"开始时间超出视频时长（视频只有 {int(dur)} 秒）")
        end = _e
        if end is None:
            end = dur if (dur and dur > _s) else (_s + 3600)
        if dur:
            end = min(end, dur)
        return [{"start_time": _s, "end_time": end}]

    sec_tag = section_file_label(sec) if sec else ""
    tmpl = "%(upload_date>%Y-%m-%d)s_%(id)s_%(title).60s"
    if sec:
        tmpl += f" [{sec_tag}]"

    def make_opts(attempt):
        opts = dict(attempt)
        opts.update({
            "format": selector,
            "outtmpl": {"default": os.path.join(str(dl_dir), "%(uploader,channel|Unknown)s", tmpl + ".%(ext)s")},
            "merge_output_format": "mp4/mkv",
            "windowsfilenames": True,
            "continuedl": True,
            "overwrites": False,
            "nopart": False,
            "progress_hooks": [hook],
            "postprocessor_hooks": [pp_hook],
        })
        if use_ffmpeg and _ffmpeg_dir:
            opts["ffmpeg_location"] = _ffmpeg_dir
        if sec:
            opts["download_ranges"] = _section_ranges
            if sec.get("precise"):
                opts["force_keyframes_at_cuts"] = True
        elif SETTINGS.get("skip_existing", True):
            opts["download_archive"] = os.path.join(str(dl_dir), ".shizhen-archive.txt")
        return opts

    vid = ""
    try:
        last_exc = None
        info = None
        bot_hits = 0
        for attempt in extract_attempts(snap["url"]):
            try:
                with yt_dlp.YoutubeDL(make_opts(attempt)) as ydl:
                    info = ydl.extract_info(snap["url"], download=True)
                last_exc = None
                break
            except Cancelled:
                raise
            except Exception as exc:
                last_exc = exc
                if "not a bot" in str(exc).lower():
                    bot_hits += 1
                    if bot_hits >= 2:
                        break
                elif not is_auth_error(exc):
                    break
        if last_exc is not None:
            raise last_exc
        vid = (info or {}).get("id") or guess_video_id(snap["url"])
        filepath = ""
        reqs = (info or {}).get("requested_downloads") or []
        if reqs:
            filepath = reqs[0].get("filepath") or reqs[0].get("filename") or ""
        if not filepath or not os.path.exists(filepath):
            filepath = find_downloaded_file(str(dl_dir), vid)
        if not filepath:
            raise RuntimeError("下载结束但未找到输出文件。")
        skipped = not bool(reqs)

        # —— 入库前核对（参考 Captae 4.5）：读不了的文件删掉，只给试看片段的判失败 ——
        meta = probe_media_file(filepath)
        if not meta.get("ok"):
            try:
                os.remove(filepath)
            except OSError:
                pass
            raise RuntimeError("下载到的文件不是有效的视频或音频（可能是网页），已删除，没有入库。")
        expected_dur = float((info or {}).get("duration") or 0)
        actual_dur = float(meta.get("duration") or 0)
        if not skipped and not sec and expected_dur >= 60 and actual_dur > 0 \
                and actual_dur < expected_dur * 0.6 and expected_dur - actual_dur > 30:
            try:
                os.remove(filepath)
            except OSError:
                pass
            raise RuntimeError("只下载到试看片段，完整版需要登录会员账号，已删除片段、未入库。")

        asset_id = ingest_asset(filepath, snap, info, clip=bool(sec), section=(section_label(sec) if sec else ""))
        _sync_sub_item(snap, "done", task_id=task_id, asset_id=asset_id, error="")
        update_task(
            task_id, status="done", stage=("已下载过 · 跳过" if skipped else ("片段已完成" if sec else "已完成")),
            progress=100.0, speed=None, eta=0, filepath=filepath, skipped=skipped,
            asset_id=asset_id, finished_at=time.time(),
        )
    except Cancelled:
        cleanup_partial_files(dl_dir, (locals().get("vid") or "") or guess_video_id(snap["url"]))
        _sync_sub_item(snap, "new", task_id="", asset_id=0, error="")
        update_task(task_id, status="canceled", stage="已取消", speed=None, eta=None, finished_at=time.time())
    except Exception as exc:
        with TASKS_LOCK:
            was_cancel = bool((TASKS.get(task_id) or {}).get("cancel"))
        if was_cancel:
            cleanup_partial_files(dl_dir, (locals().get("vid") or "") or guess_video_id(snap["url"]))
            _sync_sub_item(snap, "new", task_id="", asset_id=0, error="")
            update_task(task_id, status="canceled", stage="已取消", speed=None, eta=None, finished_at=time.time())
        else:
            ed = error_detail(exc, snap["url"])
            cleanup_partial_files(dl_dir, (locals().get("vid") or "") or guess_video_id(snap["url"]))
            _sync_sub_item(snap, "failed", task_id=task_id, asset_id=0, error=ed["message"])
            update_task(task_id, status="error", stage="失败", speed=None, eta=None,
                        error=ed["message"], error_code=ed["code"], error_action=ed["action"],
                        finished_at=time.time())


# --------------------------------------------------------------------------
# Flask 应用
# --------------------------------------------------------------------------
app = Flask(__name__, static_folder=None)


@app.get("/")
def index():
    return send_file(resource_path("static", "index.html"), mimetype="text/html; charset=utf-8")


@app.get("/api/ping")
def api_ping():
    return jsonify({"app": APP_ID, "version": VERSION})


@app.get("/api/platforms")
def api_platforms():
    try:
        import yt_dlp.extractor as ex
        classes = ex.gen_extractor_classes()
        names = set()
        for ie in classes:
            n = str(getattr(ie, "IE_NAME", "") or getattr(ie, "__name__", "") or "").strip()
            base = n.split(":")[0].strip()
            if base:
                names.add(base)
        return jsonify({"ok": True, "total": len(classes), "names": sorted(names, key=str.lower)})
    except Exception as exc:
        return jsonify({"ok": False, "total": 0, "names": [], "error": str(exc)})


@app.get("/api/health")
def api_health():
    st = proxy_state()
    rt_name, _ = find_js_runtime()
    cmap = effective_cookies_map()
    return jsonify({
        "app": APP_ID,
        "version": VERSION,
        "yt_dlp": getattr(yt_dlp.version, "__version__", "?"),
        "ffmpeg": ffmpeg_ready(),
        "proxy": st,
        "cookie": bool(effective_cookies()),
        "cookie_path": effective_cookies(),
        "cookie_scopes": cmap,
        "cookieless_first": bool(SETTINGS.get("cookieless_first", True)),
        "domestic_direct": bool(SETTINGS.get("domestic_direct", True)),
        "js_runtime": rt_name or "none",
        "download_dir": SETTINGS["download_dir"],
        "subs_new": lib.count_new_sub_items(),
        "library_total": lib.list_assets(limit=1)[1],
    })


def proxy_state():
    proxy = normalize_proxy(SETTINGS.get("proxy"))
    if not proxy:
        return {"ok": True, "mode": "direct", "text": "直连", "address": ""}
    addr = proxy_address(proxy)
    if not addr:
        return {"ok": False, "mode": "proxy", "text": "地址无效", "address": proxy}
    host, port = addr
    try:
        s = socket.create_connection((host, port), timeout=1.2)
        s.close()
        return {"ok": True, "mode": "proxy", "text": f"{host}:{port}", "address": f"{host}:{port}"}
    except OSError:
        return {"ok": False, "mode": "proxy", "text": f"{host}:{port} 未连通", "address": f"{host}:{port}"}


@app.get("/api/settings")
def api_settings_get():
    data = dict(SETTINGS)
    data["proxy"] = normalize_proxy(data.get("proxy"))
    data["effective_cookies"] = effective_cookies()
    data["effective_cookies_map"] = effective_cookies_map()
    data["cookie_scopes"] = [{"key": k, "label": label} for k, label, _ in COOKIE_SCOPES]
    rt_name, _ = find_js_runtime()
    data["js_runtime"] = rt_name or "none"
    data["app_dir"] = exe_dir()
    data["qualities"] = QUALITIES
    return jsonify(data)


@app.post("/api/settings")
def api_settings_post():
    body = request.get_json(silent=True) or {}
    new = dict(SETTINGS)

    if "download_dir" in body:
        d = str(body.get("download_dir") or "").strip().strip('"')
        if not d:
            return jsonify({"ok": False, "error": "下载目录不能为空"}), 400
        try:
            Path(d).expanduser().mkdir(parents=True, exist_ok=True)
            probe = Path(d).expanduser() / ".shizhen_write_test"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
        except Exception as exc:
            return jsonify({"ok": False, "error": f"下载目录不可写：{exc}"}), 400
        new["download_dir"] = str(Path(d).expanduser())

    if "proxy" in body:
        p = normalize_proxy(body.get("proxy"))
        if p and not proxy_address(p):
            return jsonify({"ok": False, "error": "代理地址格式不对，应类似 http://127.0.0.1:7897"}), 400
        new["proxy"] = p

    if "cookies" in body:
        c = str(body.get("cookies") or "").strip().strip('"')
        if c and not os.path.isfile(c):
            return jsonify({"ok": False, "error": "找不到 cookies.txt 文件，请检查路径"}), 400
        new["cookies"] = c

    if "cookies_map" in body:
        raw = body.get("cookies_map") or {}
        if not isinstance(raw, dict):
            return jsonify({"ok": False, "error": "cookies 配置格式不对"}), 400
        cmap = {}
        for k, v in raw.items():
            if k not in SCOPE_LABELS:
                continue
            p = str(v or "").strip().strip('"')
            if p and not os.path.isfile(p):
                return jsonify({"ok": False, "error": f"找不到 {SCOPE_LABELS[k]} 的 cookies.txt：{p}"}), 400
            if p:
                cmap[k] = p
        new["cookies_map"] = cmap

    if "cookieless_first" in body:
        new["cookieless_first"] = bool(body.get("cookieless_first", True))

    if "domestic_direct" in body:
        new["domestic_direct"] = bool(body.get("domestic_direct", True))

    if "concurrency" in body:
        try:
            n = int(body.get("concurrency"))
        except Exception:
            n = 2
        new["concurrency"] = max(1, min(4, n))

    if "skip_existing" in body:
        new["skip_existing"] = bool(body.get("skip_existing"))

    if "clipboard_prompt" in body:
        new["clipboard_prompt"] = bool(body.get("clipboard_prompt", True))

    with _settings_lock:
        SETTINGS.clear()
        SETTINGS.update(new)
        persist_settings()
    SCHEDULER.set_limit(SETTINGS["concurrency"])
    out = dict(SETTINGS)
    out["effective_cookies_map"] = effective_cookies_map()
    out["cookie_scopes"] = [{"key": k, "label": label} for k, label, _ in COOKIE_SCOPES]
    return jsonify({"ok": True, "settings": out})


@app.post("/api/analyze")
def api_analyze():
    body = request.get_json(silent=True) or {}
    raw = body.get("url") or body.get("text") or ""
    try:
        result = do_analyze(raw)
        return jsonify({"ok": True, **result})
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc), "error_code": "bad_url", "error_action": "none"}), 400
    except Exception as exc:
        ed = error_detail(exc, raw)
        return jsonify({"ok": False, "error": ed["message"], "error_code": ed["code"], "error_action": ed["action"]}), 502


@app.get("/api/thumb")
def api_thumb():
    target = (request.args.get("u") or "").strip()
    if not target:
        return send_placeholder()
    try:
        host = (urllib.parse.urlparse(target).hostname or "").lower()
        if not thumb_host_allowed(host):
            return send_placeholder()
        data, mime = fetch_thumbnail(target)
        resp = app.response_class(data, mimetype=mime)
        resp.headers["Cache-Control"] = "public, max-age=86400"
        return resp
    except Exception:
        return send_placeholder()


def send_placeholder():
    resp = app.response_class(PLACEHOLDER_SVG, mimetype="image/svg+xml")
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.post("/api/preview")
def api_preview():
    body = request.get_json(silent=True) or {}
    try:
        return jsonify({"ok": True, **do_preview(body.get("url") or "")})
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"ok": False, "error": clean_error(exc, body.get("url") or "")}), 502


@app.get("/api/preview/stream/<token>")
def api_preview_stream(token):
    with PREVIEW_LOCK:
        ent = PREVIEW_TOKENS.get(token)
        if ent:
            ent = dict(ent)
    if not ent:
        return Response("预览链接已过期，请重新打开预览。", status=404, mimetype="text/plain; charset=utf-8")
    headers = dict(ent["headers"])
    rng = request.headers.get("Range")
    if rng:
        headers["Range"] = rng
    proxy = normalize_proxy(SETTINGS.get("proxy"))
    if SETTINGS.get("domestic_direct", True) and is_domestic(ent["url"]):
        proxy = ""
    try:
        upstream = open_url(ent["url"], proxy, timeout=20, headers=headers)
    except Exception as exc:
        code = getattr(exc, "code", 502) or 502
        return Response(f"预览源暂时不可用（{code}），可以点「打开原页面」查看。", status=502, mimetype="text/plain; charset=utf-8")

    def generate():
        try:
            while True:
                chunk = upstream.read(64 * 1024)
                if not chunk:
                    break
                yield chunk
        except Exception:
            pass
        finally:
            try:
                upstream.close()
            except Exception:
                pass

    status = getattr(upstream, "status", 200) or 200
    resp = Response(generate(), status=status, content_type=upstream.headers.get("Content-Type", "video/mp4"), direct_passthrough=True)
    for h in ("Content-Range", "Content-Length", "Accept-Ranges"):
        val = upstream.headers.get(h)
        if val:
            resp.headers[h] = val
    resp.headers["Cache-Control"] = "no-store"
    return resp


# --------------------------------------------------------------------------
# 微信小程序端接口：去水印解析（视频流代理复用 /api/preview/stream/<token>）
# --------------------------------------------------------------------------
MP_TTL = 30 * 60
MP_LOCK = threading.Lock()
MP_CACHE = {}


def mp_auth_ok():
    """可选接口密钥：设置环境变量 SHIZHEN_MP_KEY 后，请求需带 X-Api-Key 或 ?key=。"""
    key = (os.environ.get("SHIZHEN_MP_KEY") or "").strip()
    if not key:
        return True
    got = (request.headers.get("X-Api-Key") or request.args.get("key") or "").strip()
    return got == key


def _pick_mp_format(info):
    """挑「无水印、带声音、可直接下载」的合轨格式：非水印优先 → mp4 优先 → 分辨率高 → 体积大。"""
    cands = []
    for f in info.get("formats") or []:
        u = str(f.get("url") or "")
        if not u.startswith("http"):
            continue
        if f.get("vcodec") in (None, "none") or f.get("acodec") in (None, "none"):
            continue
        proto = (str(f.get("protocol") or "") + " " + u).lower()
        if "m3u8" in proto:
            continue
        fid = str(f.get("format_id") or "")
        note = (str(f.get("format_note") or "") + " " + str(f.get("format") or "")).lower()
        watermarked = fid == "download" or "watermark" in note
        ext = str(f.get("ext") or "").lower()
        w = f.get("width") or 0
        h = f.get("height") or 0
        short = min(w, h) if w and h else (h or w or 0)
        size = f.get("filesize") or f.get("filesize_approx") or 0
        cands.append((watermarked, ext != "mp4", -short, -size, f))
    if not cands:
        return None
    cands.sort(key=lambda x: x[:4])
    return cands[0][4]


# --------------------------------------------------------------------------
# 抖音专用解析：iesdouyin 分享页 _ROUTER_DATA（免登录、无水印）
# --------------------------------------------------------------------------
MOBILE_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 "
             "(KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1")
DOUYIN_VIDEO_RE = re.compile(
    r"(?:douyin\.com/(?:video|note)/|iesdouyin\.com/share/(?:video|note)/|modal_id=)(\d{8,})")
DOUYIN_SHORT_RE = re.compile(r"https?://v\.douyin\.com/[A-Za-z0-9_\-]+/?", re.I)


def _douyin_target(text):
    """从分享文本/链接里取抖音 video id；支持 v.douyin.com 短链（跟随跳转）。"""
    raw = str(text or "")
    m = DOUYIN_VIDEO_RE.search(raw)
    if m:
        return m.group(1)
    sm = DOUYIN_SHORT_RE.search(raw)
    if not sm:
        return None
    try:
        with open_url(sm.group(0), "", timeout=12, headers={"User-Agent": MOBILE_UA}) as r:
            final = r.geturl() or ""
    except Exception:
        return None
    m2 = DOUYIN_VIDEO_RE.search(final)
    return m2.group(1) if m2 else None


def _douyin_share_info(vid):
    """读 iesdouyin 分享页，拿标题/作者/封面/无水印播放地址。"""
    share = f"https://www.iesdouyin.com/share/video/{vid}/"
    with open_url(share, "", timeout=15,
                  headers={"User-Agent": MOBILE_UA, "Referer": "https://www.douyin.com/"}) as r:
        html = r.read().decode("utf-8", "ignore")
    m = re.search(r"_ROUTER_DATA\s*=\s*(\{.*?\})\s*</script>", html, re.S)
    if not m:
        raise RuntimeError("抖音分享页没有返回数据（可能触发了验证）")
    data = json.loads(m.group(1))
    page = None
    for v in (data.get("loaderData") or {}).values():
        if isinstance(v, dict) and isinstance(v.get("videoInfoRes"), dict):
            page = v["videoInfoRes"]
            break
    items = (page or {}).get("item_list") or []
    if not items:
        raise RuntimeError("抖音没有返回这条视频（可能已删除或仅好友可见）")
    it = items[0]
    v = it.get("video") or {}
    urls = (v.get("play_addr") or {}).get("url_list") or []
    play = next((u for u in urls if isinstance(u, str) and u.startswith("http")), "")
    if not play:
        raise RuntimeError("抖音没有返回可下载的视频地址（可能是图文作品）")
    play = play.replace("/playwm/", "/play/")
    hdrs = {"User-Agent": MOBILE_UA, "Referer": "https://www.douyin.com/"}
    base_play = play
    high_play = (re.sub(r"([?&])ratio=[^&]*", r"\1ratio=1080p", play) if "ratio=" in play
                 else play + ("&" if "?" in play else "?") + "ratio=1080p")
    chosen, ok, size = base_play, *_probe_media(base_play, hdrs)
    if high_play != base_play:
        ok2, size2 = _probe_media(high_play, hdrs)
        if ok2 and (not ok or size2 >= size):
            chosen, ok, size = high_play, ok2, size2
    play = chosen
    w, h = v.get("width"), v.get("height")
    if not (w and h):
        for br in v.get("bit_rate") or []:
            pa = br.get("play_addr") or {}
            if pa.get("width") and pa.get("height"):
                w, h = pa["width"], pa["height"]
                break
    dur = v.get("duration")
    if isinstance(dur, (int, float)) and dur > 1000:
        dur = round(dur / 1000.0, 1)
    covers = (v.get("cover") or {}).get("url_list") or []
    cover = next((u for u in covers if isinstance(u, str) and u.startswith("http")), "")
    author = (it.get("author") or {}).get("nickname") or ""
    stats = it.get("statistics") or {}
    views = stats.get("play_count") or None
    likes = stats.get("digg_count")
    date = fmt_date(it.get("create_time"))
    return {
        "play": play, "cover": cover,
        "title": (it.get("desc") or "抖音视频").strip(),
        "author": author.strip(),
        "width": w, "height": h, "duration": dur,
        "size": size if ok else 0,
        "views": views, "likes": likes, "date": date,
        "author_id": ((it.get("author") or {}).get("unique_id") or ""),
    }


DOUYIN_DETAIL_TTL = 15 * 60
_DOUYIN_DETAIL_CACHE = {}
_DOUYIN_LOCK = threading.Lock()
DOUYIN_HEADERS = {"User-Agent": UA, "Referer": "https://www.douyin.com/"}


def _douyin_detail(vid):
    """抖音视频详情（aweme/detail）：用本机 Edge 离屏读页面自己的请求，缓存 15 分钟。"""
    now = time.time()
    with _DOUYIN_LOCK:
        hit = _DOUYIN_DETAIL_CACHE.get(vid)
        if hit and now - hit[1] < DOUYIN_DETAIL_TTL:
            return hit[0]
    import douyin_web
    d = douyin_web.fetch_video_detail(vid)
    with _DOUYIN_LOCK:
        _DOUYIN_DETAIL_CACHE[vid] = (d, now)
        if len(_DOUYIN_DETAIL_CACHE) > 80:
            for k in sorted(_DOUYIN_DETAIL_CACHE, key=lambda x: _DOUYIN_DETAIL_CACHE[x][1])[:20]:
                _DOUYIN_DETAIL_CACHE.pop(k, None)
    return d


def _douyin_entries_from_detail(detail):
    """只取含音频的合轨 mp4（format=mp4），去掉 dash 分离流与带水印的 download 地址。"""
    v = detail.get("video") or {}
    out = []
    for b in v.get("bit_rate") or []:
        if str(b.get("format") or "").lower() not in ("mp4", "m4v"):
            continue
        pa = b.get("play_addr") or {}
        urls = [u for u in (pa.get("url_list") or []) if isinstance(u, str) and u.startswith("http")]
        if not urls:
            continue
        w, h = int(pa.get("width") or 0), int(pa.get("height") or 0)
        if not (w and h):
            continue
        out.append({
            "url": urls[0], "urls": urls, "w": w, "h": h, "short": min(w, h),
            "size": int(pa.get("data_size") or 0), "bitrate": int(b.get("bit_rate") or 0),
            "h265": bool(int(b.get("is_h265") or 0)), "gear": str(b.get("gear_name") or ""),
        })
    return out


def _douyin_meta(detail, vid):
    v = detail.get("video") or {}
    stats = detail.get("statistics") or {}
    cover = ""
    for key in ("cover", "origin_cover", "dynamic_cover"):
        cover = next((u for u in ((v.get(key) or {}).get("url_list") or [])
                      if isinstance(u, str) and u.startswith("http")), "")
        if cover:
            break
    dur = v.get("duration")
    if isinstance(dur, (int, float)) and dur > 1000:
        dur = round(dur / 1000.0, 1)
    author = detail.get("author") or {}
    return {
        "id": vid,
        "title": (str(detail.get("desc") or "").strip() or "抖音视频")[:300],
        "uploader": author.get("nickname") or "",
        "uploader_id": author.get("unique_id") or "",
        "duration": dur,
        "views": stats.get("play_count") or None,
        "likes": stats.get("digg_count"),
        "date": fmt_date(detail.get("create_time")),
        "thumbnail": cover,
        "width": v.get("width") or 0,
        "height": v.get("height") or 0,
    }


def _douyin_info(vid):
    """优先详情页（真实分辨率 + 各档无水印直链）；失败降级到分享页（能播能下，画质偏低）。"""
    try:
        detail = _douyin_detail(vid)
        entries = _douyin_entries_from_detail(detail)
        if entries:
            return {"meta": _douyin_meta(detail, vid), "entries": entries, "source": "detail"}
    except Exception:
        pass
    info = _douyin_share_info(vid)
    w, h = info.get("width") or 0, info.get("height") or 0
    meta = {
        "id": vid, "title": info.get("title") or "抖音视频", "uploader": info.get("author") or "",
        "uploader_id": info.get("author_id") or "", "duration": info.get("duration"),
        "views": info.get("views"), "likes": info.get("likes"), "date": info.get("date") or "",
        "thumbnail": info.get("cover") or "", "width": w, "height": h,
    }
    entries = [{
        "url": info["play"], "urls": [info["play"]], "w": w, "h": h,
        "short": min(w, h) if (w and h) else h, "size": int(info.get("size") or 0),
        "bitrate": 0, "h265": False, "gear": "share",
    }]
    return {"meta": meta, "entries": entries, "source": "share"}


def _pick_douyin_entry(entries, selector="", quality="best"):
    """按格式选择器（douyin:720:h264）/ 预设画质挑一条合轨直链。"""
    if not entries:
        return None
    sel = str(selector or "").lower()
    m = re.search(r"douyin:(\d+)(?::(h264|h265))?", sel)
    if m:
        want = int(m.group(1))
        want_codec = m.group(2)
        pool = [e for e in entries if e["short"] == want and
                (not want_codec or ("h265" if e["h265"] else "h264") == want_codec)]
        if pool:
            return max(pool, key=lambda e: (e["bitrate"], e["size"], -int(e["h265"])))
        nearest = sorted(entries, key=lambda e: (abs(e["short"] - want), int(e["h265"]), -e["bitrate"]))
        return nearest[0]
    q = str(quality or "best")
    if q in ("1080", "720", "540"):
        target = int(q)
        pool = [e for e in entries if e["short"] <= target]
        if pool:
            best_short = max(e["short"] for e in pool)
            cands = [e for e in pool if e["short"] == best_short]
        else:
            cands = [min(entries, key=lambda e: e["short"])]
    else:
        cands = entries
    h264 = [e for e in cands if not e["h265"]]
    pool = h264 or cands
    return max(pool, key=lambda e: (e["bitrate"], e["size"]))


def _douyin_formats(entries):
    """清晰度选项：最高画质自动优先 H.264；每档分辨率取码率最高的一条。"""
    auto_pick = _pick_douyin_entry(entries, "", "best")
    auto_label = "最高画质（自动）"
    if auto_pick:
        auto_label += f" · {auto_pick['short']}P {'H.265' if auto_pick['h265'] else 'H.264'}"
    auto = {"id": "auto", "height": 0, "label": auto_label, "selector": "douyin",
            "size": None, "merged": True, "ext": "", "vcodec": ""}
    buckets = {}
    for e in entries:
        key = (e["short"], e["h265"])
        if key not in buckets or e["bitrate"] > buckets[key]["bitrate"]:
            buckets[key] = e
    opts, seen = [], set()
    for (short, h265), e in sorted(buckets.items(), key=lambda kv: (-kv[0][0], kv[0][1])):
        if short in seen:
            continue  # 同分辨率优先 H.264，没有 H.264 时才列 H.265
        seen.add(short)
        codec = "H.265" if e["h265"] else "H.264"
        label = (f"{short}P · {codec} · {e['w']}×{e['h']}"
                 + (f" · 约 {fmt_media_size(e['size'])}" if e["size"] else "") + " · 无水印含原声")
        opts.append({"id": f"h{short}-merge", "height": short, "label": label,
                     "selector": f"douyin:{short}:{'h265' if e['h265'] else 'h264'}",
                     "size": (e["size"] or None), "merged": True, "ext": "mp4", "vcodec": codec})
    return [auto] + opts[:6]


def analyze_douyin_video(vid, url):
    """抖音单条视频：本机 Edge 离屏读详情（免登录、无水印、合轨含原声），不依赖 yt-dlp / cookies。"""
    info = _douyin_info(vid)
    meta = info["meta"]
    page = f"https://www.douyin.com/video/{vid}"
    cover = meta.get("thumbnail") or ""
    register_thumb_url(cover)
    hit = lib.find_by_url(page)
    return {
        "mode": "video",
        "platform": "Douyin",
        "handle": meta.get("uploader") or "",
        "formats": _douyin_formats(info["entries"]),
        "library_hit": ({"id": hit["id"], "title": hit.get("title") or ""} if hit else None),
        "video": {
            "id": vid,
            "url": page,
            "title": meta.get("title") or "抖音视频",
            "uploader": meta.get("uploader") or "",
            "uploader_id": meta.get("uploader_id") or "",
            "duration": meta.get("duration"),
            "views": meta.get("views"),
            "likes": meta.get("likes"),
            "date": meta.get("date") or "",
            "thumbnail": cover,
            "is_live": False,
        },
    }


DOUYIN_USER_RE = re.compile(
    r"^https?://(?:www\.|m\.)?(?:douyin|iesdouyin)\.com/(?:share/)?user/([A-Za-z0-9_\-]+)", re.I)


def analyze_douyin_user(sec_uid, url):
    """抖音创作者主页：用本机 Edge 离屏读取页面自己请求的作品列表（免登录约 20 条）。"""
    import douyin_web
    try:
        res = douyin_web.fetch_user_posts(sec_uid)
    except Exception as exc:
        raise RuntimeError(f"抖音主页读取失败：{exc}") from None
    user = res.get("user") or {}
    items, seen = [], set()
    for a in res.get("awemes") or []:
        it = douyin_web.map_aweme(a)
        if not it or it["id"] in seen:
            continue
        seen.add(it["id"])
        register_thumb_url(it.get("thumbnail") or "")
        it["uploader"] = it.get("uploader") or user.get("nickname") or ""
        items.append(it)
    if not items:
        raise RuntimeError("抖音主页没有读到作品（可能该账号没有公开作品，或触发了抖音验证）。")
    total = int(user.get("aweme_count") or 0)
    name = user.get("nickname") or items[0].get("uploader") or "抖音创作者"
    handle = user.get("unique_id") or user.get("short_id") or ""
    return {
        "mode": "author",
        "platform": "Douyin",
        "author": {
            "name": name,
            "handle": handle or sec_uid,
            "followers": user.get("follower_count"),
            "url": f"https://www.douyin.com/user/{sec_uid}",
        },
        "items": items,
        "total_count": total,
        "truncated": bool(total and total > len(items)) or bool(res.get("need_login")),
    }


def _douyin_preview(vid):
    """抖音预览：取 720P 以内码率最高的 H.264 合轨 mp4（带原声），走通用流代理。"""
    info = _douyin_info(vid)
    entries = info["entries"]
    meta = info["meta"]
    pool = ([e for e in entries if 0 < e["short"] <= 720 and not e["h265"]]
            or [e for e in entries if 0 < e["short"] <= 720]
            or entries)
    e = max(pool, key=lambda x: (x["bitrate"], x["size"]))
    token = uuid.uuid4().hex[:20]
    now = time.time()
    result = {
        "token": token,
        "stream_url": f"/api/preview/stream/{token}",
        "title": (meta.get("title") or "").strip(),
        "duration": meta.get("duration"),
        "width": e.get("w"),
        "height": e.get("h"),
        "filesize": e.get("size") or None,
        "format_id": "douyin",
        "audio": True,
    }
    with PREVIEW_LOCK:
        for k in [k for k, v in PREVIEW_TOKENS.items() if now - v["ts"] > PREVIEW_TTL]:
            PREVIEW_TOKENS.pop(k, None)
        PREVIEW_TOKENS[token] = {"url": e["url"], "headers": DOUYIN_HEADERS, "ts": now}
    return result


def _probe_media(url, headers):
    """用 Range bytes=0-0 探测视频可下载性与总大小；返回 (ok, size)。"""
    try:
        req = urllib.request.Request(url, headers={**headers, "Range": "bytes=0-0"}, method="GET")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=15) as r:
            cr = r.headers.get("Content-Range") or ""
            m = re.search(r"/(\d+)$", cr)
            if m:
                return True, int(m.group(1))
            return True, int(r.headers.get("Content-Length") or 0)
    except Exception:
        return False, 0


def _do_mp_parse_douyin(text, url):
    vid = _douyin_target(text)
    if not vid and "v.douyin.com" in url:
        vid = _douyin_target(url)
    if not vid:
        raise ValueError("没有从分享内容里识别到抖音视频 ID，请重新复制完整的分享链接。")
    info = _douyin_share_info(vid)
    headers = {"User-Agent": MOBILE_UA, "Referer": "https://www.douyin.com/"}
    cover = info["cover"]
    register_thumb_url(cover)
    token = uuid.uuid4().hex[:20]
    now = time.time()
    result = {
        "token": token,
        "stream_url": f"/api/preview/stream/{token}",
        "cover": (f"/api/thumb?u={urllib.parse.quote(cover, safe='')}" if cover else ""),
        "title": info["title"][:200],
        "author": info["author"][:80],
        "platform": "抖音",
        "duration": info["duration"],
        "width": info["width"],
        "height": info["height"],
        "size": info["size"],
        "ext": "mp4",
        "watermark": False,
        "source_url": f"https://www.douyin.com/video/{vid}",
    }
    with MP_LOCK:
        for k in [k for k, v in MP_CACHE.items() if now - v[1] > MP_TTL]:
            MP_CACHE.pop(k, None)
        MP_CACHE[hashlib.md5(url.encode("utf-8")).hexdigest()] = (result, now)
        for k in [k for k, v in PREVIEW_TOKENS.items() if now - v["ts"] > PREVIEW_TTL]:
            PREVIEW_TOKENS.pop(k, None)
        PREVIEW_TOKENS[token] = {"url": info["play"], "headers": headers, "ts": now}
    return result


def do_mp_parse(text):
    url = clean_url(text)
    if not url:
        raise ValueError("没有识别到链接，请粘贴短视频分享链接或分享文本。")
    if not url.lower().startswith(("http://", "https://")):
        raise ValueError("链接格式不对，应以 http:// 或 https:// 开头。")

    host = (urllib.parse.urlparse(url).hostname or "").lower()
    if host.endswith("douyin.com") or host.endswith("iesdouyin.com"):
        return _do_mp_parse_douyin(text, url)

    info, cookie_parts = extract_info_any(
        url, extra={"skip_download": True, "noplaylist": True}, include_cookiejar=True,
    )
    if not info:
        raise RuntimeError("解析失败：没有返回内容。")
    if info.get("_type") in ("playlist", "multi_video") or info.get("entries") is not None:
        raise ValueError("这是列表或主页链接，小程序只支持单条视频链接。")
    fmt = _pick_mp_format(info)
    if not fmt:
        raise RuntimeError("该平台没有可直接保存的完整视频流（可能是音视频分离流），暂时不支持。")

    headers = {}
    for hk, hv in (info.get("http_headers") or {}).items():
        if isinstance(hk, str) and isinstance(hv, str) and hk.lower() not in ("range", "content-length", "cookie"):
            headers[hk] = hv
    if "user-agent" not in {k.lower() for k in headers}:
        headers["User-Agent"] = UA
    if "referer" not in {k.lower() for k in headers}:
        headers["Referer"] = info.get("webpage_url") or url
    if cookie_parts:
        headers["Cookie"] = "; ".join(cookie_parts)

    fid = str(fmt.get("format_id") or "")
    note = (str(fmt.get("format_note") or "") + " " + str(fmt.get("format") or "")).lower()
    watermarked = fid == "download" or "watermark" in note
    thumb = info.get("thumbnail") or pick_entry_thumbnail(info)
    register_thumb_url(thumb)

    token = uuid.uuid4().hex[:20]
    now = time.time()
    result = {
        "token": token,
        "stream_url": f"/api/preview/stream/{token}",
        "cover": (f"/api/thumb?u={urllib.parse.quote(thumb, safe='')}" if thumb else ""),
        "title": str(info.get("title") or info.get("description") or "视频").strip()[:200],
        "author": str(info.get("uploader") or info.get("channel") or info.get("uploader_id") or "").strip()[:80],
        "platform": site_label(url),
        "duration": info.get("duration"),
        "width": fmt.get("width") or info.get("width"),
        "height": fmt.get("height") or info.get("height"),
        "size": fmt.get("filesize") or fmt.get("filesize_approx") or 0,
        "ext": fmt.get("ext") or "mp4",
        "watermark": watermarked,
        "source_url": info.get("webpage_url") or url,
    }
    with MP_LOCK:
        for k in [k for k, v in MP_CACHE.items() if now - v[1] > MP_TTL]:
            MP_CACHE.pop(k, None)
        MP_CACHE[hashlib.md5(url.encode("utf-8")).hexdigest()] = (result, now)
        for k in [k for k, v in PREVIEW_TOKENS.items() if now - v["ts"] > PREVIEW_TTL]:
            PREVIEW_TOKENS.pop(k, None)
        PREVIEW_TOKENS[token] = {"url": fmt["url"], "headers": headers, "ts": now}
    return result


@app.post("/api/mp/parse")
def api_mp_parse():
    if not mp_auth_ok():
        return jsonify({"ok": False, "error": "接口密钥不正确"}), 403
    body = request.get_json(silent=True) or {}
    text = body.get("text") or body.get("url") or ""
    try:
        return jsonify({"ok": True, **do_mp_parse(text)})
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"ok": False, "error": clean_error(exc, text)}), 502


@app.post("/api/download")
def api_download():
    body = request.get_json(silent=True) or {}
    items = body.get("items")
    if not isinstance(items, list) or not items:
        single_url = body.get("url")
        if single_url:
            items = [{"url": single_url, "title": body.get("title") or "视频",
                      "cover": body.get("cover") or "",
                      "section": body.get("section"),
                      "format_selector": body.get("format_selector"),
                      "format_label": body.get("format_label"),
                      "platform": body.get("platform"),
                      "uploader": body.get("uploader"),
                      "sub_item": body.get("sub_item")}]
        else:
            return jsonify({"ok": False, "error": "没有要下载的内容"}), 400
    quality = body.get("quality") if body.get("quality") in QUALITIES else "best"
    default_source = str(body.get("source") or "ui")[:20]
    ids = []
    try:
        for it in items[:300]:
            if not isinstance(it, dict):
                continue
            ids.append(create_task(it, quality, source=it.get("source") or default_source))
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True, "task_ids": ids})


@app.get("/api/tasks")
def api_tasks():
    with TASKS_LOCK:
        tasks = [public_task(t) for t in TASKS.values()]
    order = {"running": 0, "queued": 1, "done": 2, "error": 3, "canceled": 4}
    tasks.sort(key=lambda t: (order.get(t["status"], 9), -(t.get("created_at") or 0)))
    return jsonify({"ok": True, "tasks": tasks})


@app.post("/api/tasks/<task_id>/cancel")
def api_task_cancel(task_id):
    with TASKS_LOCK:
        t = TASKS.get(task_id)
        if not t:
            return jsonify({"ok": False, "error": "任务不存在"}), 404
        t["cancel"] = True
        if t["status"] == "queued":
            t["status"] = "canceled"
            t["stage"] = "已取消"
            t["finished_at"] = time.time()
    return jsonify({"ok": True})


@app.post("/api/tasks/<task_id>/retry")
def api_task_retry(task_id):
    with TASKS_LOCK:
        t = TASKS.get(task_id)
        if not t:
            return jsonify({"ok": False, "error": "任务不存在"}), 404
        item = {"url": t["url"], "title": t["title"], "cover": t.get("cover") or "",
                "section": t.get("section"), "format_selector": t.get("format_selector") or "",
                "format_label": t.get("format_label") or "", "platform": t.get("platform") or "",
                "uploader": t.get("uploader") or "", "source": t.get("source") or "",
                "sub_item": t.get("sub_item") or 0}
        quality = t["quality"]
    new_id = create_task(item, quality)
    return jsonify({"ok": True, "task_id": new_id})


@app.post("/api/tasks/clear")
def api_tasks_clear():
    with TASKS_LOCK:
        for k in [k for k, t in TASKS.items() if t["status"] in ("done", "error", "canceled")]:
            TASKS.pop(k, None)
    return jsonify({"ok": True})


def open_path_in_os(path):
    """用系统默认方式打开目录/文件：Windows 资源管理器、macOS Finder、Linux xdg-open。"""
    path = str(path)
    if IS_WIN:
        os.startfile(path)
    elif IS_MAC:
        subprocess.Popen(["open", path])
    else:
        subprocess.Popen(["xdg-open", path])


@app.post("/api/open-folder")
def api_open_folder():
    body = request.get_json(silent=True) or {}
    target = body.get("path") or SETTINGS["download_dir"]
    try:
        p = Path(str(target))
        if p.is_file():
            p = p.parent
        if not p.exists():
            p = Path(SETTINGS["download_dir"])
        p.mkdir(parents=True, exist_ok=True)
        open_path_in_os(p)
        return jsonify({"ok": True, "path": str(p)})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@app.post("/api/pick-folder")
def api_pick_folder():
    path = pick_dialog("folder")
    return jsonify({"ok": True, "path": path})


@app.post("/api/pick-file")
def api_pick_file():
    path = pick_dialog("file")
    return jsonify({"ok": True, "path": path})


def pick_dialog(kind):
    if IS_MAC:
        # macOS 用 osascript 调原生选择框；取消时返回码非 0，输出为空
        script = ('POSIX path of (choose folder with prompt "选择视频保存目录")' if kind == "folder"
                  else 'POSIX path of (choose file with prompt "选择 cookies.txt")')
        try:
            r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=300)
            out = (r.stdout or "").strip()
            if kind == "folder":
                out = out.rstrip("/")
            return out or None
        except Exception:
            return None
    if not IS_WIN:
        return None
    if kind == "folder":
        ps = (
            "Add-Type -AssemblyName System.Windows.Forms | Out-Null; "
            "$owner = New-Object System.Windows.Forms.Form; $owner.TopMost = $true; "
            "$owner.StartPosition = 'CenterScreen'; $owner.WindowState = 'Minimized'; $owner.ShowInTaskbar = $false; "
            "$d = New-Object System.Windows.Forms.FolderBrowserDialog; "
            "$d.Description = '选择视频保存目录'; $d.ShowNewFolderButton = $true; "
            "if ($d.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) { Write-Output $d.SelectedPath }"
        )
    else:
        ps = (
            "Add-Type -AssemblyName System.Windows.Forms | Out-Null; "
            "$owner = New-Object System.Windows.Forms.Form; $owner.TopMost = $true; "
            "$owner.StartPosition = 'CenterScreen'; $owner.WindowState = 'Minimized'; $owner.ShowInTaskbar = $false; "
            "$d = New-Object System.Windows.Forms.OpenFileDialog; "
            "$d.Title = '选择 cookies.txt'; $d.Filter = 'cookies.txt|*.txt|所有文件|*.*'; "
            "if ($d.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) { Write-Output $d.FileName }"
        )
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-STA", "-Command", ps],
            capture_output=True, text=True, timeout=300,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        lines = [ln.strip() for ln in (r.stdout or "").splitlines() if ln.strip()]
        return lines[-1] if lines else None
    except Exception:
        return None


# ==========================================================================
# 素材库 / 转换剪辑 / 订阅 / 剪贴板提醒（参考 Captae 的素材库与订阅逻辑）
# ==========================================================================
LIB_JOBS = {}
LIB_JOBS_LOCK = threading.Lock()


def _public_asset(a):
    if not a:
        return None
    path = a.get("path") or ""
    d = dict(a)
    d["exists"] = bool(path and os.path.isfile(path))
    d["thumb_url"] = (f"/api/library/thumb/{a['thumb']}" if a.get("thumb") else "")
    d["stream_url"] = (f"/api/library/stream/{a['id']}" if d["exists"] else "")
    d["filename"] = os.path.basename(path)
    return d


@app.get("/api/library")
def api_library_list():
    q = request.args.get("q") or ""
    platform = request.args.get("platform") or ""
    sort = request.args.get("sort") or "new"
    try:
        limit = max(1, min(300, int(request.args.get("limit") or 120)))
        offset = max(0, int(request.args.get("offset") or 0))
    except Exception:
        limit, offset = 120, 0
    items, total = lib.list_assets(q=q, platform=platform, limit=limit, offset=offset, sort=sort)
    try:
        platforms = lib.list_asset_platforms()
    except Exception:
        platforms = []
    return jsonify({"ok": True, "items": [_public_asset(x) for x in items], "total": total, "platforms": platforms})


@app.get("/api/library/item/<int:asset_id>")
def api_library_item(asset_id):
    a = lib.get_asset(asset_id)
    if not a:
        return jsonify({"ok": False, "error": "素材不存在"}), 404
    return jsonify({"ok": True, "item": _public_asset(a)})


LIB_MEDIA_EXTS = {".mp4", ".mkv", ".mov", ".webm", ".m4v", ".avi", ".flv", ".ts",
                  ".m4a", ".mp3", ".wav", ".flac", ".aac", ".ogg"}


@app.post("/api/library/scan")
def api_library_scan():
    """把下载目录里已有的媒体文件补登记进素材库（参考 Captae 的本机文件导入）。"""
    body = request.get_json(silent=True) or {}
    root = Path(str(body.get("dir") or SETTINGS["download_dir"]))
    added = skipped = 0
    if root.is_dir():
        try:
            candidates = sorted(root.rglob("*"), key=lambda p: p.stat().st_mtime if p.is_file() else 0, reverse=True)
        except Exception:
            candidates = []
        for p in candidates[:800]:
            try:
                if not p.is_file() or p.suffix.lower() not in LIB_MEDIA_EXTS:
                    continue
                if p.name.startswith(".") or p.stat().st_size < 10_000:
                    continue
                if lib.find_by_path(str(p)):
                    skipped += 1
                    continue
                stem = p.stem
                m = re.match(r"^\d{4}-\d{2}-\d{2}_([A-Za-z0-9_\-]{4,})_(.+)$", stem)
                title = m.group(2) if m else stem
                aid = ingest_asset(str(p), {"title": title, "url": "",
                                            "uploader": (p.parent.name if p.parent != root else ""),
                                            "platform": ""})
                if aid:
                    added += 1
                else:
                    skipped += 1
            except Exception:
                continue
    return jsonify({"ok": True, "added": added, "skipped": skipped})


@app.get("/api/library/thumb/<key>")
def api_library_thumb(key):
    key = re.sub(r"[^a-f0-9]", "", (key or "").lower())
    p = lib.THUMB_DIR / f"{key}.jpg"
    if key and p.is_file():
        return send_file(str(p), mimetype="image/jpeg")
    return send_placeholder()


@app.get("/api/library/stream/<int:asset_id>")
def api_library_stream(asset_id):
    a = lib.get_asset(asset_id)
    if not a or not os.path.isfile(a.get("path") or ""):
        return Response("文件已不在原位置", status=404, mimetype="text/plain; charset=utf-8")
    return send_file(a["path"], conditional=True)


@app.post("/api/library/reveal")
def api_library_reveal():
    body = request.get_json(silent=True) or {}
    a = lib.get_asset(body.get("id"))
    if not a:
        return jsonify({"ok": False, "error": "素材不存在"}), 404
    path = a.get("path") or ""
    try:
        if IS_WIN and os.path.isfile(path):
            subprocess.Popen(["explorer", f"/select,{os.path.normpath(path)}"])
            return jsonify({"ok": True})
        if IS_MAC and os.path.isfile(path):
            subprocess.Popen(["open", "-R", path])
            return jsonify({"ok": True})
        target = path if os.path.isfile(path) else (os.path.dirname(path) if path else SETTINGS["download_dir"])
        target = os.path.dirname(target) if os.path.isfile(target) else target
        open_path_in_os(target)
        return jsonify({"ok": True})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@app.post("/api/library/delete")
def api_library_delete():
    """从素材库移除记录；不动磁盘上的视频文件。"""
    body = request.get_json(silent=True) or {}
    a = lib.delete_asset(body.get("id"))
    if not a:
        return jsonify({"ok": False, "error": "素材不存在"}), 404
    return jsonify({"ok": True, "removed": a.get("id")})


@app.post("/api/library/tag")
def api_library_tag():
    body = request.get_json(silent=True) or {}
    aid = body.get("id")
    if not lib.get_asset(aid):
        return jsonify({"ok": False, "error": "素材不存在"}), 404
    tag = str(body.get("tag") or "").strip()
    if body.get("remove"):
        tags = lib.remove_tag(aid, tag)
    else:
        tags = lib.add_tag(aid, tag)
    return jsonify({"ok": True, "tags": tags})


def unique_output_path(path):
    p = Path(path)
    if not p.exists():
        return p
    for i in range(2, 999):
        c = p.with_name(f"{p.stem} ({i}){p.suffix}")
        if not c.exists():
            return c
    return p.with_name(f"{p.stem} ({int(time.time())}){p.suffix}")


def _new_lib_job(kind, title):
    jid = uuid.uuid4().hex[:10]
    with LIB_JOBS_LOCK:
        LIB_JOBS[jid] = {"id": jid, "kind": kind, "title": title, "status": "running",
                         "error": "", "asset_id": 0, "result": {}, "created_at": time.time(), "finished_at": 0}
        # 只留最近 30 条记录
        if len(LIB_JOBS) > 40:
            old = sorted(LIB_JOBS.values(), key=lambda x: x["created_at"])[:len(LIB_JOBS) - 30]
            for o in old:
                LIB_JOBS.pop(o["id"], None)
    return jid


def _run_lib_job(jid, fn):
    def worker():
        try:
            res = fn() or {}
            with LIB_JOBS_LOCK:
                j = LIB_JOBS.get(jid)
                if j:
                    j.update(status="done", result=res, asset_id=res.get("asset_id") or 0, finished_at=time.time())
        except Exception as exc:
            with LIB_JOBS_LOCK:
                j = LIB_JOBS.get(jid)
                if j:
                    j.update(status="error", error=str(exc)[:300], finished_at=time.time())
    threading.Thread(target=worker, name="shizhen-libjob", daemon=True).start()


@app.post("/api/library/convert")
def api_library_convert():
    body = request.get_json(silent=True) or {}
    a = lib.get_asset(body.get("id"))
    fmt = str(body.get("format") or "").lower()
    if not a or not os.path.isfile(a.get("path") or ""):
        return jsonify({"ok": False, "error": "素材文件不存在"}), 404
    if fmt not in ("mp3", "m4a", "mp4", "mov", "aac"):
        return jsonify({"ok": False, "error": "只支持转换为 MP3 / M4A / MP4 / MOV"}), 400
    exe = ffmpeg_bin()
    if not exe:
        return jsonify({"ok": False, "error": "缺少 ffmpeg，无法转换"}), 500
    src = a["path"]
    ext = ".m4a" if fmt in ("m4a", "aac") else f".{fmt}"
    out = unique_output_path(Path(src).with_name(f"{Path(src).stem} ({fmt.upper()}){ext}"))
    args = [exe, "-y", "-hide_banner", "-loglevel", "error", "-i", src]
    if fmt == "mp3":
        args += ["-vn", "-c:a", "libmp3lame", "-q:a", "2"]
    elif fmt in ("m4a", "aac"):
        args += ["-vn", "-c:a", "aac", "-b:a", "192k"]
    elif fmt == "mov":
        args += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart"]
    else:
        args += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart"]
    args.append(str(out))
    jid = _new_lib_job("convert", f"{a.get('title') or '素材'} → {fmt.upper()}")

    def job():
        r = subprocess.run(args, capture_output=True, timeout=3600)
        if r.returncode != 0 or not out.is_file() or out.stat().st_size < 1000:
            msg = (r.stderr or b"").decode("utf-8", "ignore").strip().splitlines()
            raise RuntimeError((msg[-1] if msg else "转换失败")[:200])
        aid = ingest_asset(str(out), {"title": a.get("title") or out.stem, "url": a.get("url") or "",
                                      "platform": a.get("platform") or "", "uploader": a.get("uploader") or ""},
                           parent_id=a["id"], title_suffix=f" · {fmt.upper()}")
        asset = lib.get_asset(aid) if aid else None
        return {"asset_id": aid, "asset": _public_asset(asset) if asset else None, "path": str(out)}

    _run_lib_job(jid, job)
    return jsonify({"ok": True, "job_id": jid})


@app.post("/api/library/trim")
def api_library_trim():
    body = request.get_json(silent=True) or {}
    a = lib.get_asset(body.get("id"))
    if not a or not os.path.isfile(a.get("path") or ""):
        return jsonify({"ok": False, "error": "素材文件不存在"}), 404
    exe = ffmpeg_bin()
    if not exe:
        return jsonify({"ok": False, "error": "缺少 ffmpeg，无法剪辑"}), 500
    try:
        start = parse_timestamp(body.get("start"))
        end = parse_timestamp(body.get("end"))
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    total = float(a.get("duration") or 0)
    if start is None:
        start = 0.0
    if end is None:
        end = total
    if end <= start:
        return jsonify({"ok": False, "error": "结束时间要晚于开始时间"}), 400
    if total and start >= total:
        return jsonify({"ok": False, "error": "开始时间超出了素材时长"}), 400
    if total:
        end = min(end, total)
    sec = {"start": float(start), "end": float(end), "precise": bool(body.get("precise"))}
    label = section_file_label(sec)
    out = unique_output_path(Path(a["path"]).with_name(f"{Path(a['path']).stem} [剪辑 {label}]{Path(a['path']).suffix}"))
    args = [exe, "-y", "-hide_banner", "-loglevel", "error", "-ss", f"{start:.3f}", "-i", a["path"],
            "-t", f"{end - start:.3f}"]
    if sec["precise"]:
        args += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-c:a", "aac", "-b:a", "160k"]
    else:
        args += ["-c", "copy"]
    if Path(a["path"]).suffix.lower() in (".mp4", ".mov", ".m4v"):
        args += ["-movflags", "+faststart"]
    args.append(str(out))
    jid = _new_lib_job("trim", f"{a.get('title') or '素材'} · 剪辑 {section_label(sec)}")

    def job():
        r = subprocess.run(args, capture_output=True, timeout=3600)
        if r.returncode != 0 or not out.is_file() or out.stat().st_size < 1000:
            msg = (r.stderr or b"").decode("utf-8", "ignore").strip().splitlines()
            raise RuntimeError((msg[-1] if msg else "剪辑失败")[:200])
        aid = ingest_asset(str(out), {"title": a.get("title") or out.stem, "url": a.get("url") or "",
                                      "platform": a.get("platform") or "", "uploader": a.get("uploader") or ""},
                           clip=True, parent_id=a["id"], section=section_label(sec),
                           title_suffix=f" · 剪辑 {section_label(sec)}")
        asset = lib.get_asset(aid) if aid else None
        return {"asset_id": aid, "asset": _public_asset(asset) if asset else None, "path": str(out)}

    _run_lib_job(jid, job)
    return jsonify({"ok": True, "job_id": jid})


@app.get("/api/jobs/<job_id>")
def api_job_get(job_id):
    with LIB_JOBS_LOCK:
        j = LIB_JOBS.get(job_id)
        j = dict(j) if j else None
    if not j:
        return jsonify({"ok": False, "error": "任务不存在或已过期"}), 404
    if j.get("result") and isinstance(j["result"].get("asset"), dict):
        j["result"] = dict(j["result"])
    return jsonify({"ok": True, "job": j})


# ---------------------------- 订阅 ----------------------------------------
SUBS_LOCK = threading.RLock()
_subs_started = False


def fetch_subscription_entries(url):
    """读取频道/播放列表，返回 {list_key,title,kind,platform,entries}。"""
    tabs = youtube_channel_tabs(url)
    entries_raw, info = [], None
    if tabs:
        infos = expand_youtube_tabs(tabs)
        info = next((x for x in infos if x), None)
        for sub in infos:
            if sub:
                entries_raw.extend(e for e in (sub.get("entries") or []) if e)
    else:
        tw = twitch_channel_videos_url(url)
        target = tw or url
        info, _ = extract_info_any(target, extra={"skip_download": True, "extract_flat": "in_playlist"})
        if info:
            entries_raw = [e for e in (info.get("entries") or []) if e]
            if entries_raw and all(isinstance(e, dict) and str(e.get("_type") or "") == "playlist" for e in entries_raw):
                entries_raw = expand_nested_playlists(entries_raw)
    if not info:
        raise RuntimeError("没有从这个链接读到视频列表。")
    extractor = info.get("extractor_key") or info.get("extractor") or ""
    raw_title = str(info.get("channel") or info.get("uploader") or info.get("title") or site_label(url)).strip()
    raw_title = re.sub(r"\s*[-–]\s*(All Videos.*|Videos|Shorts)\s*$", "", raw_title, flags=re.I).strip()
    kind = "playlist" if (info.get("_type") == "playlist" and info.get("playlist_id") and not tabs) else "channel"
    raw_key = info.get("playlist_id") if kind == "playlist" else (info.get("channel_id") or info.get("uploader_id") or info.get("playlist_id") or url)
    list_key = f"{extractor}:{raw_key or url}"[:300]
    entries, seen = [], set()
    for e in entries_raw:
        if not isinstance(e, dict):
            continue
        page = entry_page_url(e, url, extractor)
        if page and not page.startswith("http") and page.startswith("/"):
            page = urllib.parse.urljoin(url, page)
        if not page.startswith("http"):
            continue
        vid = str(e.get("id") or "")
        key = vid or page
        if key in seen:
            continue
        seen.add(key)
        cover = pick_entry_thumbnail(e)
        register_thumb_url(cover)
        entries.append({"key": key, "url": page,
                        "title": str(e.get("title") or e.get("description") or "作品").strip()[:300],
                        "duration": e.get("duration"), "views": e.get("view_count"), "thumb": cover})
    if not entries:
        raise ValueError("没有从这个链接读到视频列表（可能是单条视频或需要登录 cookies）。")
    return {"list_key": list_key, "title": raw_title[:200] or "未命名订阅", "kind": kind,
            "platform": extractor, "entries": entries}


def check_subscription(sub_id, auto=True):
    sub = lib.get_sub(sub_id)
    if not sub:
        raise ValueError("订阅不存在")
    try:
        data = fetch_subscription_entries(sub["url"])
    except Exception as exc:
        ed = error_detail(exc, sub["url"])
        lib.update_sub(sub_id, last_check=time.time(), fail_count=int(sub.get("fail_count") or 0) + 1,
                       last_error=ed["message"][:300])
        return {"ok": False, "error": ed["message"], "new": 0, "queued": []}
    new_items = lib.add_sub_items(sub_id, data["entries"])
    lib.update_sub(sub_id, title=(sub.get("title") or data["title"]), last_check=time.time(), fail_count=0, last_error="")
    queued = []
    if auto and sub.get("auto_download") and new_items:
        if len(new_items) > 10:
            lib.update_sub(sub_id, last_error=f"一次查出 {len(new_items)} 个新视频，太多了，没有自动下载，去「订阅」里挑着下。")
        else:
            for it in new_items:
                try:
                    tid = create_task({"url": it["url"], "title": it["title"], "cover": it.get("thumb") or "",
                                       "uploader": data["title"], "platform": data["platform"],
                                       "source": "subs", "sub_item": it["id"]}, sub.get("quality") or "best")
                    lib.set_sub_item(it["id"], status="queued", task_id=tid)
                    queued.append(tid)
                except Exception as exc:
                    lib.set_sub_item(it["id"], status="failed", error=str(exc)[:200])
    return {"ok": True, "new": len(new_items), "queued": queued}


def start_subs_loop():
    global _subs_started
    with SUBS_LOCK:
        if _subs_started:
            return
        _subs_started = True

    def loop():
        time.sleep(45)
        while True:
            try:
                for s in lib.list_subs():
                    last = float(s.get("last_check") or 0)
                    if not last or time.time() - last >= 6 * 3600:
                        try:
                            check_subscription(s["id"])
                        except Exception:
                            pass
                        time.sleep(3)
            except Exception:
                pass
            time.sleep(300)

    threading.Thread(target=loop, name="shizhen-subs-loop", daemon=True).start()


@app.get("/api/subs")
def api_subs_list():
    return jsonify({"ok": True, "subs": lib.list_subs(), "new_count": lib.count_new_sub_items()})


@app.post("/api/subs")
def api_subs_add():
    body = request.get_json(silent=True) or {}
    url = clean_url(body.get("url") or "")
    if not url:
        return jsonify({"ok": False, "error": "没有识别到链接"}), 400
    auto = bool(body.get("auto_download", False))
    quality = body.get("quality") if body.get("quality") in QUALITIES else "best"
    try:
        data = fetch_subscription_entries(url)
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception as exc:
        ed = error_detail(exc, url)
        return jsonify({"ok": False, "error": ed["message"], "error_code": ed["code"]}), 502
    sid, added = lib.add_sub(url, data["list_key"], data["title"], data["kind"], data["platform"],
                             data["entries"], auto_download=auto, quality=quality)
    if not added:
        return jsonify({"ok": False, "error": "已经订阅过这个频道 / 播放列表了", "sub_id": sid}), 400
    return jsonify({"ok": True, "sub": lib.get_sub(sid), "item_count": len(data["entries"])})


@app.post("/api/subs/<int:sub_id>/check")
def api_subs_check(sub_id):
    if not lib.get_sub(sub_id):
        return jsonify({"ok": False, "error": "订阅不存在"}), 404
    res = check_subscription(sub_id)
    return jsonify(res)


@app.post("/api/subs/<int:sub_id>/auto")
def api_subs_auto(sub_id):
    if not lib.get_sub(sub_id):
        return jsonify({"ok": False, "error": "订阅不存在"}), 404
    body = request.get_json(silent=True) or {}
    lib.update_sub(sub_id, auto_download=bool(body.get("auto_download")))
    return jsonify({"ok": True, "sub": lib.get_sub(sub_id)})


@app.delete("/api/subs/<int:sub_id>")
def api_subs_delete(sub_id):
    lib.delete_sub(sub_id)
    return jsonify({"ok": True})


@app.get("/api/subs/items")
def api_subs_items():
    status = request.args.get("status") or "new"
    try:
        sub_id = int(request.args.get("sub_id") or 0) or None
    except Exception:
        sub_id = None
    if status == "pending":
        items = [x for x in lib.list_sub_items(sub_id=sub_id, limit=400) if x.get("status") in ("new", "failed", "queued")]
    elif status == "all":
        items = lib.list_sub_items(sub_id=sub_id, limit=400)
    else:
        items = lib.list_sub_items(status=status, sub_id=sub_id, limit=400)
    return jsonify({"ok": True, "items": items, "new_count": lib.count_new_sub_items()})


@app.post("/api/sub_items/<int:item_id>/download")
def api_sub_item_download(item_id):
    it = lib.get_sub_item(item_id)
    if not it:
        return jsonify({"ok": False, "error": "条目不存在"}), 404
    sub = lib.get_sub(it["sub_id"]) or {}
    if it.get("status") == "done":
        return jsonify({"ok": False, "error": "这一条已经下载过了"}), 400
    tid = create_task({"url": it["url"], "title": it["title"], "cover": it.get("thumb") or "",
                       "uploader": sub.get("title") or "", "platform": sub.get("platform") or "",
                       "source": "subs", "sub_item": item_id}, sub.get("quality") or "best")
    lib.set_sub_item(item_id, status="queued", task_id=tid, error="")
    return jsonify({"ok": True, "task_id": tid})


@app.post("/api/sub_items/<int:item_id>/skip")
def api_sub_item_skip(item_id):
    if not lib.get_sub_item(item_id):
        return jsonify({"ok": False, "error": "条目不存在"}), 404
    lib.set_sub_item(item_id, status="skipped", error="")
    return jsonify({"ok": True, "new_count": lib.count_new_sub_items()})


@app.post("/api/sub_items/<int:item_id>/restore")
def api_sub_item_restore(item_id):
    if not lib.get_sub_item(item_id):
        return jsonify({"ok": False, "error": "条目不存在"}), 404
    lib.set_sub_item(item_id, status="new", error="")
    return jsonify({"ok": True, "new_count": lib.count_new_sub_items()})


# ---------------------------- 剪贴板提醒 ----------------------------------
CLIP_LOCK = threading.Lock()
CLIP_STATE = {"last_raw": None, "text": "", "changed_at": 0.0, "dismissed": set()}
_clip_started = False


def read_clipboard_text():
    if IS_WIN:
        try:
            import ctypes
            user32 = ctypes.windll.user32
            kernel32 = ctypes.windll.kernel32
            CF_UNICODETEXT = 13
            if not user32.OpenClipboard(None):
                return ""
            try:
                if not user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
                    return ""
                user32.GetClipboardData.restype = ctypes.c_void_p
                user32.GetClipboardData.argtypes = [ctypes.c_uint]
                handle = user32.GetClipboardData(CF_UNICODETEXT)
                if not handle:
                    return ""
                kernel32.GlobalLock.restype = ctypes.c_void_p
                kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
                ptr = kernel32.GlobalLock(handle)
                if not ptr:
                    return ""
                try:
                    text = ctypes.wstring_at(ptr)
                finally:
                    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
                    kernel32.GlobalUnlock(handle)
                return text or ""
            finally:
                user32.CloseClipboard()
        except Exception:
            return ""
    # macOS 用 pbpaste；Linux 用 wl-paste / xclip / xsel
    try:
        if IS_MAC:
            r = subprocess.run(["pbpaste"], capture_output=True, timeout=2)
            return r.stdout.decode("utf-8", "ignore") if r.returncode == 0 else ""
        for cmd in (["wl-paste", "--no-newline"], ["xclip", "-selection", "clipboard", "-o"],
                    ["xsel", "--clipboard", "--output"]):
            if shutil.which(cmd[0]):
                r = subprocess.run(cmd, capture_output=True, timeout=2)
                if r.returncode == 0:
                    return r.stdout.decode("utf-8", "ignore")
    except Exception:
        return ""
    return ""


def _clipboard_poll_once():
    text = read_clipboard_text()
    with CLIP_LOCK:
        if text != CLIP_STATE.get("last_raw"):
            CLIP_STATE["last_raw"] = text
            if text and text.strip():
                CLIP_STATE["text"] = text
                CLIP_STATE["changed_at"] = time.time()


def clipboard_candidate():
    if not SETTINGS.get("clipboard_prompt", True):
        return None
    with CLIP_LOCK:
        text = CLIP_STATE.get("text") or ""
        ts = float(CLIP_STATE.get("changed_at") or 0)
        dismissed = set(CLIP_STATE.get("dismissed") or set())
    if not text or time.time() - ts > 60 or len(text) > 800:
        return None
    h = hashlib.md5(text.encode("utf-8")).hexdigest()
    if h in dismissed:
        return None
    urls = extract_urls(text)
    if not urls:
        u = clean_url(text)
        urls = [u] if u else []
    if len(urls) != 1:
        return None
    return {"url": urls[0], "text": text.strip()[:180], "hash": h}


def start_clipboard_watcher():
    global _clip_started
    with CLIP_LOCK:
        if _clip_started:
            return
        _clip_started = True

    def loop():
        while True:
            _clipboard_poll_once()
            time.sleep(0.6)

    threading.Thread(target=loop, name="shizhen-clipboard", daemon=True).start()


@app.get("/api/clipboard/peek")
def api_clipboard_peek():
    return jsonify({"ok": True, "candidate": clipboard_candidate()})


@app.post("/api/clipboard/dismiss")
def api_clipboard_dismiss():
    body = request.get_json(silent=True) or {}
    h = str(body.get("hash") or "").strip()
    with CLIP_LOCK:
        if h:
            CLIP_STATE["dismissed"].add(h)
            if len(CLIP_STATE["dismissed"]) > 50:
                CLIP_STATE["dismissed"] = set(list(CLIP_STATE["dismissed"])[-30:])
    return jsonify({"ok": True})


def start_background_services():
    start_clipboard_watcher()
    start_subs_loop()


@app.post("/api/shutdown")
def api_shutdown():
    def bye():
        try:
            save_tasks_state()
        except Exception:
            pass
        time.sleep(0.35)
        os._exit(0)
    threading.Thread(target=bye, daemon=True).start()
    return jsonify({"ok": True})


# --------------------------------------------------------------------------
# 启动
# --------------------------------------------------------------------------
def find_edge():
    """查找可用于离屏读取/应用窗口的 Chromium 内核浏览器（Edge 优先，其次 Chrome / Chromium / Brave）。"""
    try:
        import douyin_web
        return douyin_web.find_edge()
    except Exception:
        return None


def open_app_window(url):
    edge = find_edge()
    if edge:
        try:
            subprocess.Popen([edge, f"--app={url}", "--window-size=1360,900"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return
        except Exception:
            pass
    try:
        import webbrowser
        webbrowser.open(url)
    except Exception:
        pass


def existing_instance(port):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/ping", timeout=1.0) as r:
            data = json.loads(r.read().decode("utf-8"))
            return data.get("app") == APP_ID
    except Exception:
        return False


def port_free(port):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def main():
    server_only = "--server-only" in sys.argv
    threading.Thread(target=ensure_ffmpeg, daemon=True).start()

    port = DEFAULT_PORT
    if existing_instance(port):
        if not server_only:
            open_app_window(f"http://127.0.0.1:{port}/")
        return
    if not port_free(port):
        for p in range(DEFAULT_PORT + 1, DEFAULT_PORT + 40):
            if port_free(p):
                port = p
                break
    try:
        restore_tasks()
    except Exception:
        pass
    start_background_services()
    url = f"http://127.0.0.1:{port}/"
    if not server_only:
        threading.Timer(0.7, lambda: open_app_window(url)).start()
    app.run(host="127.0.0.1", port=port, threaded=True, use_reloader=False, debug=False)


if __name__ == "__main__":
    main()
