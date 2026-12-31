# -*- coding: utf-8 -*-
"""拾帧 MCP 服务器（参考 Captae 的 MCP）：让 Claude / Cursor 等 AI 助手通过 stdio 调用拾帧。

运行前请先打开拾帧桌面端（本地服务 127.0.0.1:17321）。
用法：ShizhenMCP.exe   （或 python mcp_server.py）
"""
import sys
import json
import time
import urllib.request
import urllib.error

BASE = "http://127.0.0.1:17321"
VERSION = "2.0.0"


def _api(method, path, body=None, timeout=180):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read().decode("utf-8"))
        except Exception:
            return {"ok": False, "error": f"HTTP {e.code}"}
    except Exception as exc:
        return {"ok": False, "error": f"无法连接拾帧，请先打开拾帧桌面端（127.0.0.1:17321）：{exc}"}


TOOLS = [
    {
        "name": "analyze_video",
        "description": "解析一个视频、播放列表或博主主页链接（YouTube/B站/TikTok/微博等 1700+ 站点），返回标题、作者、时长、可用清晰度（含体积与 selector）或主页作品列表。",
        "inputSchema": {
            "type": "object",
            "properties": {"url": {"type": "string", "description": "视频 / 列表 / 主页链接或整段分享文案"}},
            "required": ["url"],
        },
    },
    {
        "name": "download_video",
        "description": "把链接加入拾帧的下载队列。可指定画质预设（best/1080/720/540）或某个清晰度的 format_selector；可用 start/end 只下载其中一段（秒或 mm:ss）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string"},
                "quality": {"type": "string", "enum": ["best", "1080", "720", "540"], "default": "best"},
                "format_selector": {"type": "string", "description": "analyze_video 返回的某个 formats[].selector"},
                "format_label": {"type": "string"},
                "title": {"type": "string"},
                "start": {"type": ["string", "number"], "description": "只下一段的开始时间，如 83 或 1:23"},
                "end": {"type": ["string", "number"], "description": "只下一段的结束时间，留空到结尾"},
                "precise": {"type": "boolean", "default": False},
            },
            "required": ["url"],
        },
    },
    {
        "name": "get_tasks",
        "description": "查看拾帧下载队列：不传 task_id 返回最近的队列概览，传 task_id 返回单个任务详情（进度、状态、输出路径、错误原因与建议动作）。",
        "inputSchema": {
            "type": "object",
            "properties": {"task_id": {"type": "string"}},
        },
    },
    {
        "name": "search_library",
        "description": "在拾帧素材库里按标题、作者、平台或标签搜索已经下载的媒体文件。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "关键词，留空列出最近入库的素材"},
                "limit": {"type": "integer", "default": 20, "minimum": 1, "maximum": 100},
            },
        },
    },
    {
        "name": "list_subscriptions",
        "description": "列出已订阅的频道 / 播放列表、上次检查时间，以及待处理的新视频数量。",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def _compact_video(res):
    v = res.get("video") or {}
    return {
        "mode": "video",
        "platform": res.get("platform"),
        "title": v.get("title"),
        "uploader": v.get("uploader"),
        "duration": v.get("duration"),
        "views": v.get("views"),
        "likes": v.get("likes"),
        "url": v.get("url"),
        "is_live": bool(v.get("is_live")),
        "thumbnail": v.get("thumbnail"),
        "formats": res.get("formats") or [],
        "in_library": bool(res.get("library_hit")),
        "library_hit": res.get("library_hit"),
    }


def call_tool(name, args):
    args = args or {}
    if name == "analyze_video":
        url = str(args.get("url") or "").strip()
        if not url:
            return True, {"error": "BAD_ARGS", "message": "缺少 url"}
        res = _api("POST", "/api/analyze", {"url": url}, timeout=240)
        if not res.get("ok"):
            out = {"error": "ANALYZE_FAILED", "message": res.get("error") or "解析失败",
                   "code": res.get("error_code"), "action": res.get("error_action")}
            return True, out
        mode = res.get("mode")
        if mode == "video":
            return False, _compact_video(res)
        if mode == "links":
            return False, {"mode": "links", "urls": res.get("urls") or [],
                           "note": "一次给了多条链接，可分别调用 download_video 加入队列"}
        items = res.get("items") or []
        return False, {
            "mode": "author",
            "platform": res.get("platform"),
            "author": res.get("author"),
            "total_items": len(items),
            "items": [{k: it.get(k) for k in ("title", "url", "duration", "views", "date", "id")} for it in items[:80]],
            "note": ("只列了前 80 条" if len(items) > 80 else "全部作品"),
            "download_hint": "挑好条目后把对应 url 逐条传给 download_video 即可",
        }
    if name == "download_video":
        url = str(args.get("url") or "").strip()
        if not url:
            return True, {"error": "BAD_ARGS", "message": "缺少 url"}
        item = {"url": url}
        if args.get("format_selector"):
            item["format_selector"] = str(args["format_selector"])
        if args.get("format_label"):
            item["format_label"] = str(args["format_label"])
        if args.get("title"):
            item["title"] = str(args["title"])
        if args.get("start") is not None:
            item["section"] = {"start": args.get("start"), "end": args.get("end"),
                               "precise": bool(args.get("precise"))}
        quality = args.get("quality") if args.get("quality") in ("best", "1080", "720", "540") else "best"
        res = _api("POST", "/api/download", {"items": [item], "quality": quality, "source": "mcp"}, timeout=60)
        if not res.get("ok"):
            return True, {"error": "DOWNLOAD_FAILED", "message": res.get("error") or "加入队列失败"}
        return False, {"ok": True, "task_ids": res.get("task_ids") or [],
                       "note": "任务已进入下载队列；可用 get_tasks 查询进度和最终文件路径"}
    if name == "get_tasks":
        tid = str(args.get("task_id") or "").strip()
        res = _api("GET", "/api/tasks", timeout=30)
        if not res.get("ok"):
            return True, res
        tasks = res.get("tasks") or []
        if tid:
            t = next((x for x in tasks if x.get("id") == tid), None)
            if not t:
                return True, {"error": "TASK_NOT_FOUND", "message": f"找不到任务 {tid}"}
            return False, t
        return False, {
            "tasks": [{k: t.get(k) for k in ("id", "title", "status", "progress", "stage", "quality",
                                             "format_label", "section_label", "filepath", "error",
                                             "error_code", "error_action")} for t in tasks[:30]],
            "running": sum(1 for t in tasks if t.get("status") == "running"),
            "queued": sum(1 for t in tasks if t.get("status") == "queued"),
        }
    if name == "search_library":
        q = str(args.get("query") or "").strip()
        try:
            limit = max(1, min(100, int(args.get("limit") or 20)))
        except Exception:
            limit = 20
        path = "/api/library?limit=%d&q=%s" % (limit, urllib.request.quote(q))
        res = _api("GET", path, timeout=30)
        if not res.get("ok"):
            return True, res
        return False, {
            "total": res.get("total"),
            "items": [{k: it.get(k) for k in ("id", "title", "uploader", "platform", "duration",
                                              "width", "height", "size", "path", "tags", "exists",
                                              "clip", "live", "created_at")} for it in res.get("items") or []],
        }
    if name == "list_subscriptions":
        res = _api("GET", "/api/subs", timeout=30)
        if not res.get("ok"):
            return True, res
        subs = [{k: s.get(k) for k in ("id", "title", "url", "kind", "platform", "auto_download",
                                       "last_check", "last_error", "new_count", "total")} for s in res.get("subs") or []]
        return False, {"new_count": res.get("new_count"), "subscriptions": subs}
    return True, {"error": "UNKNOWN_TOOL", "message": f"未知工具：{name}"}


def _send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def serve():
    try:
        sys.stdin.reconfigure(encoding="utf-8")
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        mid = msg.get("id")
        method = msg.get("method") or ""
        params = msg.get("params") or {}
        if method == "initialize":
            _send({"jsonrpc": "2.0", "id": mid, "result": {
                "protocolVersion": params.get("protocolVersion") or "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "shizhen", "version": VERSION},
            }})
        elif method == "notifications/initialized":
            continue
        elif method == "ping":
            _send({"jsonrpc": "2.0", "id": mid, "result": {}})
        elif method == "tools/list":
            _send({"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            name = params.get("name") or ""
            args = params.get("arguments") or {}
            try:
                is_err, data = call_tool(name, args)
            except Exception as exc:
                is_err, data = True, {"error": "INTERNAL", "message": str(exc)[:300]}
            text = json.dumps(data, ensure_ascii=False, indent=1)
            _send({"jsonrpc": "2.0", "id": mid, "result": {
                "content": [{"type": "text", "text": text}],
                "isError": bool(is_err),
            }})
        elif mid is not None:
            _send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"未知方法：{method}"}})


if __name__ == "__main__":
    serve()
