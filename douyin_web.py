# -*- coding: utf-8 -*-
"""抖音创作者主页读取（免登录，仅取首屏约 20 条）。

yt-dlp 只有抖音单视频解析器；主页作品列表需要抖音网页自己算的签名参数，
这里用本机 Edge 离屏打开主页，截住页面自己发出的 `aweme/post` 接口响应。
不登录时抖音只放出最近约 20 条（页面提示「登录后查看更多作品」），更多需要登录。
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from datetime import datetime
from pathlib import Path

SESSION_LOCK = threading.Lock()


def find_edge():
    """查找可用作离屏读取 / 应用窗口的 Chromium 浏览器：Edge 优先，其次 Chrome / Chromium / Brave。"""
    home = Path.home()
    cands = []
    if sys.platform == "darwin":
        for app in ("Microsoft Edge", "Microsoft Edge Beta", "Google Chrome", "Chromium", "Brave Browser"):
            cands.append(Path("/Applications") / f"{app}.app" / "Contents/MacOS" / app)
            cands.append(home / "Applications" / f"{app}.app" / "Contents/MacOS" / app)
    elif os.name == "nt":
        pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
        pf = os.environ.get("ProgramFiles", r"C:\Program Files")
        la = os.environ.get("LOCALAPPDATA", "")
        cands += [
            Path(pf86) / "Microsoft/Edge/Application/msedge.exe",
            Path(pf) / "Microsoft/Edge/Application/msedge.exe",
            Path(la) / "Microsoft/Edge/Application/msedge.exe",
            Path(pf) / "Google/Chrome/Application/chrome.exe",
            Path(pf86) / "Google/Chrome/Application/chrome.exe",
            Path(la) / "Google/Chrome/Application/chrome.exe",
            Path(pf) / "BraveSoftware/Brave-Browser/Application/brave.exe",
        ]
    else:
        for name in ("microsoft-edge", "microsoft-edge-stable", "google-chrome", "google-chrome-stable",
                     "chromium", "chromium-browser", "brave-browser"):
            w = shutil.which(name)
            if w:
                return w
    for c in cands:
        try:
            if c.is_file():
                return str(c)
        except OSError:
            pass
    return ""


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def _profile_dir(persistent=True):
    if persistent:
        if os.name == "nt":
            base = Path(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir())
        elif sys.platform == "darwin":
            base = Path.home() / "Library" / "Application Support"
        else:
            base = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
        p = base / "Shizhen" / "edge_douyin"
        try:
            p.mkdir(parents=True, exist_ok=True)
            return str(p)
        except OSError:
            pass
    return tempfile.mkdtemp(prefix="shizhen_dy_")


def _http_json(port, path, timeout=2.0):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _launch(edge, port, profile):
    args = [
        edge, "--headless=new", "--disable-gpu", "--hide-scrollbars",
        f"--remote-debugging-port={port}", f"--user-data-dir={profile}",
        "--remote-allow-origins=*",
        "--disable-blink-features=AutomationControlled",
        "--no-first-run", "--no-default-browser-check", "--lang=zh-CN",
        "--window-size=1280,900", "about:blank",
    ]
    flags = 0
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            stdin=subprocess.DEVNULL, creationflags=flags)


def _kill(proc):
    if not proc:
        return
    try:
        proc.terminate()
        proc.wait(timeout=4)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _parse_aweme_msg(msg, kind, state, on_body):
    """处理 CDP 消息：抓 profile/other 与 aweme/post 的响应体。"""
    m = msg.get("method")
    if m == "Network.responseReceived":
        p = msg.get("params") or {}
        url = ((p.get("response") or {}).get("url")) or ""
        if "/aweme/v1/web/aweme/post/" in url:
            state["types"][p.get("requestId")] = "post"
        elif "/aweme/v1/web/user/profile/other/" in url:
            state["types"][p.get("requestId")] = "profile"
    elif m == "Network.loadingFinished":
        rid = (msg.get("params") or {}).get("requestId")
        kind = state["types"].pop(rid, None)
        if kind:
            state["mid"] += 1
            mid = state["mid"]
            state["pending"][mid] = lambda mm, k=kind: on_body(mm, k)
            state["ws"].send(json.dumps({"id": mid, "method": "Network.getResponseBody",
                                         "params": {"requestId": rid}}))
    if msg.get("id") and msg["id"] in state["pending"]:
        state["pending"].pop(msg["id"])(msg)


def _fetch_with_edge(edge, sec_uid, timeout=35, profile=None, persistent=True):
    import websocket
    port = _free_port()
    own_profile = profile is None
    profile = profile or _profile_dir(persistent)
    proc = _launch(edge, port, profile)
    ws = None
    try:
        ready = False
        for _ in range(60):
            if proc.poll() is not None:
                break
            try:
                _http_json(port, "/json/version", timeout=1.5)
                ready = True
                break
            except Exception:
                time.sleep(0.2)
        if not ready:
            raise RuntimeError("Edge 离屏启动失败")
        tabs = [t for t in _http_json(port, "/json") if t.get("type") == "page"]
        if not tabs:
            raise RuntimeError("Edge 没有可用页面")
        ws = websocket.create_connection(tabs[0]["webSocketDebuggerUrl"], timeout=8, suppress_origin=True)
        state = {"mid": 0, "pending": {}, "types": {}, "ws": ws,
                 "user": None, "awemes": [], "seen": set(), "has_more": False, "err": ""}

        def on_body(msg, kind):
            if "error" in msg:
                return
            res = msg.get("result") or {}
            raw = res.get("body") or ""
            if res.get("base64Encoded"):
                import base64
                try:
                    raw = base64.b64decode(raw).decode("utf-8", "ignore")
                except Exception:
                    return
            try:
                data = json.loads(raw)
            except Exception:
                return
            if kind == "profile":
                if isinstance(data, dict) and isinstance(data.get("user"), dict):
                    state["user"] = data["user"]
            elif kind == "post":
                if not isinstance(data, dict):
                    state["err"] = "接口返回异常"
                    return
                al = data.get("aweme_list") or []
                for a in al:
                    if not isinstance(a, dict):
                        continue
                    aid = str(a.get("aweme_id") or "")
                    if aid and aid not in state["seen"]:
                        state["seen"].add(aid)
                        state["awemes"].append(a)
                if al:
                    state["has_more"] = bool(data.get("has_more"))
                    state["first_post_at"] = time.time()

        def send(method, params=None):
            state["mid"] += 1
            mid = state["mid"]
            ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))

        send("Network.enable")
        send("Page.enable")
        send("Runtime.enable")
        send("Page.navigate", {"url": f"https://www.douyin.com/user/{sec_uid}"})

        deadline = time.time() + timeout
        while time.time() < deadline:
            ws.settimeout(0.4)
            try:
                msg = json.loads(ws.recv())
            except Exception:
                msg = None
            if msg is not None:
                try:
                    _parse_aweme_msg(msg, None, state, on_body)
                except Exception:
                    pass
            if state["awemes"] and state["user"]:
                break
        if not state["awemes"]:
            # 再等一小会儿，主页 first post 有时比 profile 晚
            extra_end = time.time() + 3
            while time.time() < extra_end and not state["awemes"]:
                ws.settimeout(0.3)
                try:
                    msg = json.loads(ws.recv())
                except Exception:
                    continue
                try:
                    _parse_aweme_msg(msg, None, state, on_body)
                except Exception:
                    pass
        return {"user": state["user"] or {}, "awemes": state["awemes"],
                "has_more": state["has_more"], "err": state["err"]}
    finally:
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass
        _kill(proc)
        if own_profile and not persistent:
            shutil.rmtree(profile, ignore_errors=True)


def fetch_user_posts(sec_uid, timeout=35):
    """读取抖音创作者主页：返回 {user, awemes, has_more, need_login}。"""
    sec_uid = str(sec_uid or "").strip()
    if not sec_uid:
        raise RuntimeError("缺少抖音主页 ID")
    edge = find_edge()
    if not edge:
        raise RuntimeError("本机没有找到 Edge 或 Chrome，无法读取抖音主页；请安装 Microsoft Edge / Google Chrome，或改用单条视频链接")
    with SESSION_LOCK:
        last_err = None
        # 先试持久化配置（复用访客 cookie），不行再用干净临时目录
        for persistent in (True, False):
            try:
                res = _fetch_with_edge(edge, sec_uid, timeout=timeout, persistent=persistent)
                if res.get("awemes"):
                    res["need_login"] = bool(res.get("has_more"))
                    return res
                last_err = res.get("err") or "抖音没有返回作品列表（可能触发验证或账号无公开作品）"
            except Exception as exc:
                last_err = str(exc) or "未知错误"
        raise RuntimeError(last_err or "读取抖音主页失败")


def _fetch_detail_with_edge(edge, video_id, timeout=30, persistent=True):
    """离屏打开视频页，截住页面自己请求的 aweme/detail 响应（含各清晰度直链）。"""
    import websocket
    port = _free_port()
    profile = _profile_dir(persistent)
    proc = _launch(edge, port, profile)
    ws = None
    try:
        ready = False
        for _ in range(60):
            if proc.poll() is not None:
                break
            try:
                _http_json(port, "/json/version", timeout=1.5)
                ready = True
                break
            except Exception:
                time.sleep(0.2)
        if not ready:
            raise RuntimeError("Edge 离屏启动失败")
        tabs = [t for t in _http_json(port, "/json") if t.get("type") == "page"]
        if not tabs:
            raise RuntimeError("Edge 没有可用页面")
        ws = websocket.create_connection(tabs[0]["webSocketDebuggerUrl"], timeout=8, suppress_origin=True)
        state = {"mid": 0, "pending": {}, "types": {}, "ws": ws, "detail": None}

        def on_body(msg, kind):
            if "error" in msg:
                return
            res = msg.get("result") or {}
            raw = res.get("body") or ""
            if res.get("base64Encoded"):
                import base64
                try:
                    raw = base64.b64decode(raw).decode("utf-8", "ignore")
                except Exception:
                    return
            try:
                data = json.loads(raw)
            except Exception:
                return
            if isinstance(data, dict) and isinstance(data.get("aweme_detail"), dict):
                state["detail"] = data["aweme_detail"]

        def send(method, params=None):
            state["mid"] += 1
            mid = state["mid"]
            ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))

        send("Network.enable")
        send("Page.enable")
        send("Runtime.enable")
        send("Page.navigate", {"url": f"https://www.douyin.com/video/{video_id}"})
        deadline = time.time() + timeout
        while time.time() < deadline and not state["detail"]:
            ws.settimeout(0.4)
            try:
                msg = json.loads(ws.recv())
            except Exception:
                continue
            method = msg.get("method")
            if method == "Network.responseReceived":
                p = msg.get("params") or {}
                url = ((p.get("response") or {}).get("url")) or ""
                if "/aweme/v1/web/aweme/detail/" in url:
                    state["types"][p.get("requestId")] = "detail"
            elif method == "Network.loadingFinished":
                rid = (msg.get("params") or {}).get("requestId")
                kind = state["types"].pop(rid, None)
                if kind:
                    state["mid"] += 1
                    mid = state["mid"]
                    state["pending"][mid] = lambda mm, k=kind: on_body(mm, k)
                    ws.send(json.dumps({"id": mid, "method": "Network.getResponseBody",
                                        "params": {"requestId": rid}}))
            if msg.get("id") and msg["id"] in state["pending"]:
                state["pending"].pop(msg["id"])(msg)
        return state["detail"]
    finally:
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass
        _kill(proc)


def fetch_video_detail(video_id, timeout=30):
    """读取抖音视频详情（含各清晰度直链）。"""
    video_id = str(video_id or "").strip()
    if not video_id:
        raise RuntimeError("缺少抖音视频 ID")
    edge = find_edge()
    if not edge:
        raise RuntimeError("本机没有找到 Edge 或 Chrome，无法读取抖音视频详情；请安装 Microsoft Edge / Google Chrome")
    with SESSION_LOCK:
        last_err = None
        for persistent in (True, False):
            try:
                d = _fetch_detail_with_edge(edge, video_id, timeout=timeout, persistent=persistent)
                if d:
                    return d
                last_err = "抖音页面没有返回视频详情（可能触发了验证或视频不可见）"
            except Exception as exc:
                last_err = str(exc) or "未知错误"
        raise RuntimeError(last_err or "读取抖音视频详情失败")


def map_aweme(a):
    """把抖音 aweme 对象转成拾帧的条目结构。"""
    vid = str(a.get("aweme_id") or "")
    if not vid:
        return None
    v = a.get("video") or {}
    stats = a.get("statistics") or {}
    cover = ""
    for key in ("cover", "origin_cover", "dynamic_cover"):
        us = ((v.get(key) or {}).get("url_list")) or []
        cover = next((u for u in us if isinstance(u, str) and u.startswith("http")), "")
        if cover:
            break
    dur = v.get("duration")
    if isinstance(dur, (int, float)) and dur > 1000:
        dur = round(dur / 1000.0, 1)
    ts = a.get("create_time") or 0
    date = ""
    if ts:
        try:
            date = datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d")
        except Exception:
            date = ""
    views = stats.get("play_count") or None
    likes = stats.get("digg_count")
    return {
        "id": vid,
        "url": f"https://www.douyin.com/video/{vid}",
        "title": (str(a.get("desc") or "").strip() or "抖音作品")[:300],
        "uploader": ((a.get("author") or {}).get("nickname") or ""),
        "duration": dur,
        "views": views,
        "likes": likes,
        "date": date,
        "timestamp": ts,
        "thumbnail": cover,
    }
