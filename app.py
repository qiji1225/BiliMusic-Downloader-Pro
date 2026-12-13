# -*- coding: utf-8 -*-
"""BiliMusic Downloader Pro — 本地 Web 服务（纯标准库 http.server，零额外依赖）。"""
import json
import mimetypes
import os
import re
import shutil
import socket
import sys
import threading
import urllib.parse
import urllib.request
import webbrowser
import zipfile
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)

from core import bili, downloader, jobs, paths, scraper, tagger  # noqa: E402

ROOT = paths.RES_ROOT
sys.path.insert(0, ROOT)
# 源码模式用项目自带 vendor；打包成 exe 后 yt-dlp/mutagen 已随 PyInstaller 打进包里
if not paths.FROZEN:
    sys.path.insert(0, os.path.join(ROOT, "vendor"))

CONFIG_PATH = paths.CONFIG_FILE
STATIC_DIR = os.path.join(ROOT, "static")
TEMPLATE_DIR = os.path.join(ROOT, "templates")

APP_VERSION = "0.5"
APP_VERSION_LABEL = "Beta 0.5"

# 单个合集体量上限，防止误贴超大合集把任务队列撑爆
COLLECTION_LIMIT = 500
JOB_ROWS_LIMIT = 1500

DEFAULT_CONFIG = {
    "out_dir": paths.DOWNLOAD_DIR,
    "filename_template": "{artist} - {title}",
    "quality": "320",
    "format": "mp3",
    "concurrency": 1,
    "embed_lyrics": True,
    "embed_cover": True,
    "translate_lyrics": True,
    "cookies_browser": "",
    "bili_cookie": "",
    "bili_mid": 0,
    "bili_uname": "",
    "bili_face": "",
    "bili_vip": False,
    "bili_level": 0,
    "sources": ["netease", "qq", "kugou", "itunes", "musicbrainz"],
    "sources_ver": 1,
    "port": 8787,
    "autosave": True,
}

MIME = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".wav": "audio/wav",
    ".flac": "audio/flac",
    ".ogg": "audio/ogg",
    ".opus": "audio/ogg",
    ".txt": "text/plain; charset=utf-8",
}


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    try:
        if os.path.isfile(CONFIG_PATH):
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                cfg.update(json.load(f) or {})
    except Exception:
        pass
    out = cfg.get("out_dir") or "downloads"
    if not os.path.isabs(out):
        cfg["out_dir"] = os.path.normpath(os.path.join(ROOT, out))
    # 老配置里没有新数据源（酷狗）时补一次；补过就记版本，之后用户手动取消勾选不会再被加回来
    if int(cfg.get("sources_ver") or 1) < 2:
        srcs = list(cfg.get("sources") or [])
        if "kugou" not in srcs:
            srcs.insert(srcs.index("qq") + 1 if "qq" in srcs else len(srcs), "kugou")
        cfg["sources"] = srcs
        cfg["sources_ver"] = 2
    return cfg


def save_config(new_cfg):
    cfg = load_config()
    for k in DEFAULT_CONFIG:
        if k in new_cfg and new_cfg[k] is not None:
            # 空 Cookie 不覆盖已有登录态（避免前端自动保存把登录冲掉）
            if k == "bili_cookie" and not str(new_cfg[k] or "").strip():
                continue
            cfg[k] = new_cfg[k]
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    return cfg


def _apply_fields_to_item(job, idx, fields, extra=None, rename=True):
    """把歌名/歌手/歌词等字段写回某条任务的音频文件，并同步任务快照。"""
    item = job.items[idx]
    fp = item.get("file")
    if not fp or not os.path.isfile(fp):
        raise FileNotFoundError("音频文件不存在")
    meta = dict(item.get("meta") or {})
    for k in ("title", "artist", "album", "year", "track", "genre"):
        if fields.get(k) is not None:
            meta[k] = fields.get(k) or ""
    if extra:
        meta.update({k: v for k, v in extra.items() if v is not None})
    if fields.get("lyrics") is not None:
        lyr = fields.get("lyrics") or ""
        meta["lyrics"] = lyr
        meta["lyrics_plain"] = scraper._lrc_to_plain(lyr) if "[" in lyr else lyr
    old = tagger.read_tags(fp)
    # 新匹配没带封面 / 歌词时，保留文件里原有的，别顺手清掉
    if not meta.get("cover_bytes") and old.get("cover_bytes"):
        meta["cover_bytes"] = old["cover_bytes"]
        meta["cover_mime"] = old.get("cover_mime")
    if not meta.get("lyrics") and old.get("lyrics_text"):
        meta["lyrics"] = old["lyrics_text"]
    stats = tagger.write_tags(fp, meta, embed_lyrics=True, embed_cover=True)
    meta.pop("cover_bytes", None)
    meta.pop("cover_mime", None)
    if rename:
        newname = tagger.build_filename(
            meta, load_config().get("filename_template"), tagger.fmt_of_path(fp))
        if os.path.basename(fp) != newname:
            newpath = jobs._unique_path(os.path.dirname(fp), newname)
            try:
                os.rename(fp, newpath)
                item["file"] = newpath
                item["filename"] = os.path.basename(newpath)
            except Exception:
                pass
    item["meta"] = meta
    item["title_in"] = meta.get("title", item.get("title_in", ""))
    item["artist_in"] = meta.get("artist", item.get("artist_in", ""))
    item["source"] = meta.get("source", item.get("source", ""))
    item["confidence"] = meta.get("confidence", item.get("confidence", 0))
    item["has_lyrics"] = stats.get("has_lyrics", item.get("has_lyrics", False))
    item["filesize"] = stats.get("size", item.get("filesize", 0))
    item["duration"] = stats.get("duration", item.get("duration", 0))
    item["bitrate"] = stats.get("bitrate", item.get("bitrate", 0))
    # 重写标签后重新算一次「缺哪些必需字段」，让低置信度弹窗按最新状态显示
    miss = []
    if not (meta.get("album") or "").strip():
        miss.append("album")
    if not str(meta.get("year") or "").strip():
        miss.append("year")
    if not stats.get("has_cover", meta.get("has_cover")):
        miss.append("cover")
    if not item.get("has_lyrics"):
        miss.append("lyrics")
    meta["has_cover"] = bool(stats.get("has_cover", meta.get("has_cover")))
    meta["missing"] = miss
    meta["missing_labels"] = [scraper.FIELD_LABELS.get(f, f) for f in miss]
    meta["incomplete"] = bool(miss)
    return item, meta


def public_config(cfg):
    out = dict(cfg)
    raw = out.pop("bili_cookie", "") or ""
    out["bili_cookie_set"] = bool(raw)
    out["bili_cookie_hint"] = ("SESSDATA=" + bili.sessdata_of(raw)[:6] + "…") if raw else ""
    return out


def expand_collection_rows(rows, cfg):
    """把「合集 / 系列 / 收藏夹」链接、多分 P 视频链接展开成一条条视频链接。

    单 P 视频链接原样通过；合集链接会调用 B 站接口取全部条目；
    多分 P 视频（链接里没写 ?p=）会展开成 P1、P2… 每个分 P 一条。
    返回 (新 rows, 展开说明列表)。
    """
    cookie = cfg.get("bili_cookie") or ""
    out = []
    notes = []

    # 先并行探测多分 P 视频，避免逐条串行请求把「开始处理」的响应拖慢
    cand = []
    seen = set()
    for r in rows:
        url = (r.get("url") or "").strip()
        if not url or url in seen or bili.parse_collection(url):
            continue
        v = bili.parse_video(url)
        if v and not v.get("page"):
            seen.add(url)
            cand.append(url)
    parts_map = {}
    if cand:
        def _probe(u):
            try:
                return u, bili.video_parts(bili.parse_video(u), cookie)
            except Exception:
                return u, None
        with ThreadPoolExecutor(max_workers=6) as pool:
            for u, data in pool.map(_probe, cand):
                if data and len(data.get("items") or []) > 1:
                    parts_map[u] = data

    for r in rows:
        url = (r.get("url") or "").strip()
        if url and url in parts_map:
            data = parts_map[url]
            items = data["items"]
            title = data.get("title") or "视频"
            artist = (r.get("artist") or "").strip()
            for it in items:
                # 分P 展开：歌名留空（交给分P名去匹配），用户填了歌手就带过去
                out.append({
                    "url": it["url"], "title": "", "artist": artist,
                    "collection": title,
                })
            notes.append("%s：分 P %d 条" % (title, len(items)))
            if len(out) >= JOB_ROWS_LIMIT:
                break
            continue
        parsed = bili.parse_collection(url) if url else None
        if not parsed:
            out.append(r)
            continue
        data = bili.collection_all(parsed, cookie, limit=COLLECTION_LIMIT)
        items = data.get("items") or []
        if not items:
            raise bili.BiliError("「%s」里没有可下载的视频（可能全是失效/充电专属投稿）"
                                 % (data.get("title") or url))
        title = data.get("title") or "合集"
        artist = (r.get("artist") or "").strip()
        for it in items:
            out.append({
                "url": it["url"], "title": "", "artist": artist,
                "collection": title,
            })
        notes.append("%s：%d 条%s" % (
            title, len(items),
            "（合集共 %d 条，已按上限取前 %d 条）"
            % (data.get("total") or len(items), COLLECTION_LIMIT) if data.get("truncated") else ""))
        if len(out) >= JOB_ROWS_LIMIT:
            break
    return out, notes


def bili_session(cfg):
    cookie = cfg.get("bili_cookie") or ""
    if not cookie:
        return None
    mid = int(cfg.get("bili_mid") or 0)
    return {
        "ok": True,
        "logged_in": True,
        "mid": mid,
        "uname": cfg.get("bili_uname") or "",
        "face": cfg.get("bili_face") or "",
        "vip": bool(cfg.get("bili_vip")),
        "level": int(cfg.get("bili_level") or 0),
        "cookie_hint": "SESSDATA=" + bili.sessdata_of(cookie)[:6] + "…",
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "BiliMusicDownloaderPro/0.5"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # 静音访问日志
        pass

    # ------------------------------------------------------------------ utils
    def _send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json_body(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            return json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            return {}

    def _serve_file(self, path, download_name=None, inline=False):
        if not os.path.isfile(path):
            self._send(404, {"error": "文件不存在"})
            return
        ctype = MIME.get(os.path.splitext(path)[1].lower())
        if not ctype:
            ctype = mimetypes.guess_type(path)[0] or "application/octet-stream"
        size = os.path.getsize(path)
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "no-store")
        if download_name:
            disp = "inline" if inline else "attachment"
            ascii_name = re.sub(r"[^\x20-\x7e]", "_", download_name).replace('"', "'")
            quoted = urllib.parse.quote(download_name)
            self.send_header("Content-Disposition",
                             '%s; filename="%s"; filename*=UTF-8\'\'%s'
                             % (disp, ascii_name, quoted))
        self.end_headers()
        try:
            with open(path, "rb") as f:
                while True:
                    chunk = f.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    # ------------------------------------------------------------------ GET
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = urllib.parse.unquote(parsed.path)
        query = urllib.parse.parse_qs(parsed.query)

        if path == "/" or path == "/index.html":
            fp = os.path.join(TEMPLATE_DIR, "index.html")
            if os.path.isfile(fp):
                with open(fp, "r", encoding="utf-8") as f:
                    return self._send(200, f.read(), "text/html; charset=utf-8")
            return self._send(404, "<h1>index.html 缺失</h1>", "text/html; charset=utf-8")

        if path.startswith("/static/"):
            name = path[len("/static/"):]
            fp = os.path.normpath(os.path.join(STATIC_DIR, name))
            if os.path.commonpath([STATIC_DIR, fp]) != STATIC_DIR:
                return self._send(403, {"error": "forbidden"})
            return self._serve_file(fp)

        if path == "/favicon.ico":
            return self._send(204, b"")

        if path == "/api/health":
            cfg = load_config()
            return self._send(200, {
                "ok": True,
                "version": APP_VERSION,
                "version_label": APP_VERSION_LABEL,
                "workers_max": jobs.MAX_WORKERS,
                "python": sys.version.split()[0],
                "ytdlp": downloader.ytdlp_version(),
                "ffmpeg": downloader.ffmpeg_version() or "未找到",
                "ffmpeg_path": downloader.find_ffmpeg() or "",
                "config": public_config(cfg),
                "formats": [{"key": k, "label": v[1], "ext": v[0]}
                            for k, v in tagger.FORMATS.items()],
                "out_dir": cfg.get("out_dir"),
                "root": ROOT,
                "bili": bili_session(cfg),
            })

        if path == "/api/job":
            job = jobs.manager.get((query.get("id") or [""])[0])
            if not job:
                return self._send(404, {"error": "任务不存在"})
            return self._send(200, job.snapshot())

        if path.startswith("/api/cover/"):
            parts = path.strip("/").split("/")
            if len(parts) != 4:
                return self._send(400, {"error": "bad request"})
            job = jobs.manager.get(parts[2])
            if not job:
                return self._send(404, {"error": "任务不存在"})
            try:
                item = job.items[int(parts[3])]
            except Exception:
                return self._send(404, {"error": "条目不存在"})
            fp = item.get("file")
            if not fp or not os.path.isfile(fp):
                return self._send(404, {"error": "文件不存在"})
            tags = tagger.read_tags(fp)
            data = tags.get("cover_bytes")
            if not data:
                return self._send(404, {"error": "无封面"})
            return self._send(200, data, tags.get("cover_mime") or "image/jpeg",
                              {"Cache-Control": "max-age=3600"})

        if path.startswith("/api/lyrics/"):
            parts = path.strip("/").split("/")
            if len(parts) != 4:
                return self._send(400, {"error": "bad request"})
            job = jobs.manager.get(parts[2])
            if not job:
                return self._send(404, {"error": "任务不存在"})
            try:
                item = job.items[int(parts[3])]
            except Exception:
                return self._send(404, {"error": "条目不存在"})
            fp = item.get("file")
            if not fp or not os.path.isfile(fp):
                return self._send(404, {"error": "文件不存在"})
            tags = tagger.read_tags(fp)
            return self._send(200, {"lyrics": tags.get("lyrics_text") or ""})

        if path.startswith("/api/file/"):
            parts = path.strip("/").split("/")
            if len(parts) != 4:
                return self._send(400, {"error": "bad request"})
            job = jobs.manager.get(parts[2])
            if not job:
                return self._send(404, {"error": "任务不存在"})
            try:
                item = job.items[int(parts[3])]
            except Exception:
                return self._send(404, {"error": "条目不存在"})
            fp = item.get("file")
            if not fp:
                return self._send(404, {"error": "尚未生成"})
            return self._serve_file(fp, os.path.basename(fp),
                                    inline=(query.get("inline") or ["0"])[0] == "1")

        if path.startswith("/api/zip/"):
            job_id = path[len("/api/zip/"):]
            job = jobs.manager.get(job_id)
            if not job:
                return self._send(404, {"error": "任务不存在"})
            files = [(it["file"], it["filename"]) for it in job.items
                     if it["status"] == "done" and os.path.isfile(it["file"] or "")]
            if not files:
                return self._send(404, {"error": "没有可打包的文件"})
            zip_dir = os.path.join(ROOT, "_build", "zip")
            os.makedirs(zip_dir, exist_ok=True)
            zp = os.path.join(zip_dir, "BiliMusicDownloaderPro_%s.zip" % job_id)
            with zipfile.ZipFile(zp, "w", zipfile.ZIP_STORED) as z:
                used = set()
                for fp, name in files:
                    base = name
                    i = 2
                    while base in used:
                        stem, ext = os.path.splitext(name)
                        base = "%s (%d)%s" % (stem, i, ext)
                        i += 1
                    used.add(base)
                    z.write(fp, base)
            return self._serve_file(zp, "BiliMusicDownloaderPro_%s.zip" % job_id)

        if path == "/api/config":
            return self._send(200, public_config(load_config()))

        if path == "/api/bili/status":
            return self._send(200, {"bili": bili_session(load_config())})

        if path == "/api/bili/collection":
            raw = (query.get("url") or [""])[0]
            parsed = bili.parse_collection(raw)
            if not parsed:
                return self._send(400, {"error": "无法识别合集链接。支持合集/系列/收藏夹页面地址，例如 "
                                                 "https://space.bilibili.com/946974/channel/collectiondetail?sid=2046621"})
            cfg = load_config()
            cookie = cfg.get("bili_cookie") or ""
            try:
                if (query.get("all") or ["0"])[0] == "1":
                    limit = int((query.get("limit") or [COLLECTION_LIMIT])[0] or COLLECTION_LIMIT)
                    limit = max(1, min(limit, COLLECTION_LIMIT))
                    data = bili.collection_all(parsed, cookie, limit=limit)
                    data["has_more"] = False
                    return self._send(200, data)
                page = int((query.get("page") or ["1"])[0] or 1)
                size = int((query.get("size") or ["30"])[0] or 30)
                size = max(1, min(size, 50))
                return self._send(200, bili.collection_page(parsed, cookie, page, size))
            except bili.BiliError as e:
                return self._send(400, {"error": str(e)})

        if path == "/api/bili/parts":
            raw = (query.get("url") or [""])[0]
            parsed = bili.parse_video(raw)
            if not parsed:
                return self._send(400, {"error": "无法识别视频链接。支持 BV / av 号或 "
                                                 "https://www.bilibili.com/video/BV1xx411c7mD 这类地址"})
            cfg = load_config()
            try:
                data = bili.video_parts(parsed, cfg.get("bili_cookie") or "")
            except bili.BiliError as e:
                return self._send(400, {"error": str(e)})
            return self._send(200, data)

        if path == "/api/bili/img":
            src = (query.get("url") or [""])[0]
            host = ""
            try:
                host = (urllib.parse.urlparse(src).netloc or "").lower()
            except Exception:
                pass
            if not src.startswith(("http://", "https://")) or not any(
                    host == h or host.endswith("." + h)
                    for h in ("hdslb.com", "biliimg.com", "bilivideo.com", "biliapi.net")):
                return self._send(403, {"error": "只允许代理 B 站图床"})
            if src.startswith("http://"):
                src = "https://" + src[7:]
            req = urllib.request.Request(src, headers={
                "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                               "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
                "Referer": "https://www.bilibili.com/",
            })
            try:
                with urllib.request.urlopen(req, timeout=15) as r:
                    data = r.read()
                    ctype = r.headers.get("Content-Type") or "image/jpeg"
                return self._send(200, data, ctype, {"Cache-Control": "max-age=86400"})
            except Exception as e:
                return self._send(404, {"error": "封面获取失败：%s" % e})

        if path == "/api/bili/folders":
            cfg = load_config()
            cookie = cfg.get("bili_cookie") or ""
            if not cookie:
                return self._send(401, {"error": "还没登录，请先粘贴 SESSDATA"})
            try:
                mid = int(cfg.get("bili_mid") or 0) or bili.nav(cookie)["mid"]
                return self._send(200, {"folders": bili.folders(cookie, mid)})
            except bili.BiliError as e:
                return self._send(400, {"error": str(e)})

        if path == "/api/bili/fav":
            cfg = load_config()
            cookie = cfg.get("bili_cookie") or ""
            if not cookie:
                return self._send(401, {"error": "还没登录，请先粘贴 SESSDATA"})
            try:
                media_id = (query.get("media_id") or [""])[0]
                page = int((query.get("page") or ["1"])[0] or 1)
                size = int((query.get("size") or ["20"])[0] or 20)
                if not media_id:
                    return self._send(400, {"error": "缺少收藏夹 id"})
                return self._send(200, bili.folder_page(cookie, media_id, page, size))
            except bili.BiliError as e:
                return self._send(400, {"error": str(e)})

        return self._send(404, {"error": "not found"})

    # ------------------------------------------------------------------ POST
    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        body = self._json_body()

        try:
            if path == "/api/config":
                return self._send(200, public_config(save_config(body)))

            if path == "/api/bili/login":
                raw = (body.get("cookie") or "").strip()
                cookie = bili.normalize_cookie(raw)
                if not cookie:
                    return self._send(400, {"error": "请先粘贴 SESSDATA 或整行 Cookie"})
                try:
                    info = bili.nav(cookie)
                except bili.BiliError as e:
                    return self._send(400, {"error": str(e)})
                cfg = save_config({
                    "bili_cookie": cookie,
                    "bili_mid": info["mid"],
                    "bili_uname": info["uname"],
                    "bili_face": info["face"],
                    "bili_vip": info["vip"],
                    "bili_level": info["level"],
                })
                try:
                    bili.cookie_file(cookie)
                except Exception:
                    pass
                return self._send(200, {"ok": True, "bili": bili_session(cfg)})

            if path == "/api/bili/logout":
                cfg = save_config({
                    "bili_cookie": "__clear__",
                    "bili_mid": 0, "bili_uname": "", "bili_face": "",
                    "bili_vip": False, "bili_level": 0,
                })
                # save_config 会拦截空 Cookie，这里显式清空
                cfg["bili_cookie"] = ""
                with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                    json.dump(cfg, f, ensure_ascii=False, indent=2)
                return self._send(200, {"ok": True, "bili": bili_session(cfg)})

            if path == "/api/probe":
                urls = [u.strip() for u in (body.get("urls") or []) if u.strip()]
                cfg = load_config()
                out = []
                for u in urls[:8]:
                    info = downloader.probe(u, cfg.get("cookies_browser") or None,
                                            cfg.get("bili_cookie") or None)
                    if info.get("title") and not info.get("uploader"):
                        pass
                    out.append(info)
                return self._send(200, {"results": out})

            if path == "/api/start":
                rows = body.get("rows") or []
                if not rows:
                    return self._send(400, {"error": "请至少填写一条链接"})
                cfg = load_config()
                try:
                    rows, notes = expand_collection_rows(rows, cfg)
                except bili.BiliError as e:
                    return self._send(400, {"error": "合集解析失败：%s" % e})
                if not rows:
                    return self._send(400, {"error": "没有可处理的任务"})
                opts = dict(cfg)
                opts.update(body.get("options") or {})
                opts["collection_notes"] = notes
                job = jobs.manager.create(rows, opts)
                return self._send(200, {"job_id": job.id, "expanded": len(rows), "notes": notes})

            if path.startswith("/api/cancel/"):
                job = jobs.manager.get(path[len("/api/cancel/"):])
                if not job:
                    return self._send(404, {"error": "任务不存在"})
                jobs.manager.cancel(job)
                return self._send(200, {"ok": True})

            if path == "/api/rescrape":
                title = (body.get("title") or "").strip()
                artist = (body.get("artist") or "").strip()
                if not title:
                    return self._send(400, {"error": "请填写歌名"})
                meta = scraper.scrape(
                    title, artist,
                    duration=int(body.get("duration") or 0),
                    want_translation=bool(body.get("translate_lyrics", True)))
                cover_preview = ""
                if meta.get("cover_bytes"):
                    import base64
                    cover_preview = "data:%s;base64,%s" % (
                        meta.get("cover_mime") or "image/jpeg",
                        base64.b64encode(meta["cover_bytes"]).decode())
                return self._send(200, {
                    "title": meta["title"], "artist": meta["artist"],
                    "album": meta.get("album", ""), "year": meta.get("year", ""),
                    "track": meta.get("track", ""), "genre": meta.get("genre", ""),
                    "source": meta.get("source", ""),
                    "confidence": meta.get("confidence", 0),
                    "lyrics": (meta.get("lyrics") or "")[:3000],
                    "candidates": meta.get("candidates") or [],
                    "missing": meta.get("missing") or [],
                    "missing_labels": meta.get("missing_labels") or [],
                    "fill_note": meta.get("fill_note") or "",
                    "field_sources": meta.get("field_sources") or {},
                    "cover": cover_preview,
                })

            if path == "/api/retag":
                job = jobs.manager.get(body.get("job_id") or "")
                if not job:
                    return self._send(404, {"error": "任务不存在"})
                idx = int(body.get("idx", -1))
                try:
                    item, meta = _apply_fields_to_item(
                        job, idx, body.get("fields") or {},
                        rename=bool(body.get("rename", True)))
                except FileNotFoundError as e:
                    return self._send(404, {"error": str(e)})
                return self._send(200, {"ok": True, "filename": item.get("filename"),
                                        "meta": meta})

            if path == "/api/rematch":
                job = jobs.manager.get(body.get("job_id") or "")
                if not job:
                    return self._send(404, {"error": "任务不存在"})
                idx = int(body.get("idx", -1))
                if idx < 0 or idx >= len(job.items):
                    return self._send(400, {"error": "条目不存在"})
                item = job.items[idx]
                query = (body.get("query") or "").strip() or jobs.part_query(item)
                if not query:
                    return self._send(400, {"error": "这条没有可用的分P名称"})
                artist = (body.get("artist") or "").strip()
                meta = scraper.scrape(
                    query, artist,
                    duration=int(item.get("duration") or 0),
                    want_translation=bool(load_config().get("translate_lyrics", True)))
                cands = meta.get("candidates") or []
                snap_meta = dict(item.get("meta") or {})
                snap_meta["candidates"] = cands
                snap_meta["rematch_query"] = query
                snap_meta["fill_note"] = meta.get("fill_note") or ""
                snap_meta["field_sources"] = meta.get("field_sources") or {}
                snap_meta["rematch_missing"] = meta.get("missing_labels") or []
                item["meta"] = snap_meta
                job.log("[%d] 重新匹配（查询词：%s）→ %s / %s，置信度 %.2f%s" % (
                    idx + 1, query, meta.get("title") or "-",
                    meta.get("artist") or "-", float(meta.get("confidence") or 0),
                    ("，仍缺：" + "、".join(meta.get("missing_labels") or []))
                    if meta.get("missing_labels") else ""),
                    "info", item_idx=idx)
                return self._send(200, {
                    "query": query,
                    "title": meta.get("title") or query,
                    "artist": meta.get("artist") or artist,
                    "album": meta.get("album") or "",
                    "year": meta.get("year") or "",
                    "confidence": meta.get("confidence", 0),
                    "source": meta.get("source") or "",
                    "candidates": cands,
                    "missing": meta.get("missing") or [],
                    "missing_labels": meta.get("missing_labels") or [],
                    "fill_note": meta.get("fill_note") or "",
                    "field_sources": meta.get("field_sources") or {},
                })

            if path == "/api/apply-meta":
                job = jobs.manager.get(body.get("job_id") or "")
                if not job:
                    return self._send(404, {"error": "任务不存在"})
                idx = int(body.get("idx", -1))
                if idx < 0 or idx >= len(job.items):
                    return self._send(400, {"error": "条目不存在"})
                item = job.items[idx]
                title = (body.get("title") or "").strip()
                artist = (body.get("artist") or "").strip()
                if not title:
                    return self._send(400, {"error": "缺少歌名"})
                try:
                    meta = scraper.scrape(
                        title, artist,
                        duration=int(item.get("duration") or 0),
                        want_translation=bool(load_config().get("translate_lyrics", True)))
                except Exception:
                    meta = {}
                fields = {
                    "title": meta.get("title") or title,
                    "artist": meta.get("artist") or artist,
                    "album": meta.get("album") or "",
                    "year": meta.get("year") or "",
                    "track": meta.get("track") or "",
                    "genre": meta.get("genre") or "",
                    # 没刮到歌词就传 None，让 helper 保留文件里原来的歌词
                    "lyrics": meta.get("lyrics") or None,
                }
                extra = {
                    "source": meta.get("source") or "手动匹配",
                    "confidence": meta.get("confidence", 0),
                    "candidates": meta.get("candidates") or [],
                    "cover_url": meta.get("cover_url") or "",
                    "fill_note": meta.get("fill_note") or "",
                    "field_sources": meta.get("field_sources") or {},
                }
                if meta.get("cover_bytes"):
                    extra["cover_bytes"] = meta["cover_bytes"]
                    extra["cover_mime"] = meta.get("cover_mime") or "image/jpeg"
                try:
                    item, new_meta = _apply_fields_to_item(
                        job, idx, fields, extra=extra)
                except FileNotFoundError as e:
                    return self._send(404, {"error": str(e)})
                job.log("[%d] 已应用新匹配：%s / %s，置信度 %.2f" % (
                    idx + 1, new_meta.get("title") or "-",
                    new_meta.get("artist") or "-",
                    float(new_meta.get("confidence") or 0)),
                    "success", item_idx=idx)
                return self._send(200, {"ok": True, "filename": item.get("filename"),
                                        "meta": new_meta})

            if path == "/api/open-folder":
                d = load_config().get("out_dir") or jobs.DEFAULT_OUT
                os.makedirs(d, exist_ok=True)
                if os.name == "nt":
                    os.startfile(d)  # noqa: S606
                else:
                    import subprocess
                    subprocess.Popen(["open", d])
                return self._send(200, {"ok": True, "dir": d})

            return self._send(404, {"error": "not found"})
        except Exception as e:
            import traceback
            traceback.print_exc()
            return self._send(500, {"error": "%s: %s" % (e.__class__.__name__, e)})


class LocalHTTPServer(ThreadingHTTPServer):
    """只允许本机访问 + 独占端口。

    Windows 上 SO_REUSEADDR 会让「两个实例绑同一个端口」都成功，
    于是新版窗口可能被旧版进程的页面服务（表现为版本号、并发选项还是旧的）。
    这里改用 SO_EXCLUSIVEADDRUSE，端口被占就直接换下一个。
    """

    allow_reuse_address = False
    daemon_threads = True

    def server_bind(self):
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            try:
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            except OSError:
                pass
        super().server_bind()


def create_server(host="127.0.0.1", port=None):
    """建好 HTTP 服务但不阻塞，返回 (httpd, url, cfg)。供 exe 外壳与命令行共用。"""
    cfg = load_config()
    want = int(port or cfg.get("port") or 8787)
    paths.ensure_dirs()
    os.makedirs(cfg.get("out_dir") or jobs.DEFAULT_OUT, exist_ok=True)

    httpd = None
    got = want
    for p in range(want, want + 60):
        try:
            httpd = LocalHTTPServer((host, p), Handler)
            got = p
            break
        except OSError:
            continue
    if httpd is None:
        raise RuntimeError("端口被占用，无法启动。请关闭占用 %d 的程序后重试。" % want)
    print("BiliMusic Downloader Pro %s 服务地址：http://%s:%d/"
          % (APP_VERSION_LABEL, host, got))
    return httpd, "http://%s:%d/" % (host, got), cfg


def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()

    try:
        httpd, url, cfg = create_server(args.host, args.port)
    except RuntimeError as e:
        print(e)
        return 1

    print("=" * 56)
    print("  BiliMusic Downloader Pro %s 已启动" % APP_VERSION_LABEL)
    print("  地址：%s" % url)
    print("  输出：%s" % cfg.get("out_dir"))
    print("  FFmpeg：%s" % (downloader.ffmpeg_version() or "未找到"))
    print("  关闭此窗口即停止服务")
    print("=" * 56)
    if not args.no_browser:
        threading.Timer(1.2, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
