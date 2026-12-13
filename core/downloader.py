# -*- coding: utf-8 -*-
"""基于 yt-dlp 的 B 站音频下载 + FFmpeg 转 MP3。"""
import os
import re
import shutil
import subprocess
import sys
import time

import yt_dlp

from core import bili, paths

PROJECT_ROOT = paths.RES_ROOT
BIN_DIR = os.path.join(PROJECT_ROOT, "bin")


class DownloadError(RuntimeError):
    pass


# --------------------------------------------------------------------------
def find_ffmpeg():
    """优先使用项目内置 bin/ffmpeg.exe，其次系统 PATH。返回目录或 None。"""
    exe = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
    for p in (os.path.join(BIN_DIR, exe), os.path.join(BIN_DIR, "ffmpeg", "bin", exe)):
        if os.path.isfile(p):
            return BIN_DIR
    found = shutil.which("ffmpeg")
    if found:
        return os.path.dirname(os.path.abspath(found))
    return None


def ffmpeg_version():
    loc = find_ffmpeg()
    if not loc:
        return ""
    try:
        exe = os.path.join(loc, "ffmpeg.exe" if os.name == "nt" else "ffmpeg")
        out = subprocess.run([exe, "-version"], capture_output=True, text=True, timeout=10)
        m = re.search(r"ffmpeg version (\S+)", out.stdout or "")
        return m.group(1) if m else "可用"
    except Exception:
        return "可用"


def ytdlp_version():
    try:
        return yt_dlp.version.__version__
    except Exception:
        return "未知"


# --------------------------------------------------------------------------
_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


def _base_opts(cookies_browser=None, cookies_raw=None):
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "noplaylist": True,
        "retries": 3,
        "fragment_retries": 3,
        "socket_timeout": 25,
        "http_headers": {
            "User-Agent": _UA,
            "Referer": "https://www.bilibili.com/",
            "Accept-Language": "zh-CN,zh;q=0.9",
        },
        "extractor_args": {"bilibili": {"prefer_multi_flv": ["false"]}},
    }
    ff = find_ffmpeg()
    if ff:
        opts["ffmpeg_location"] = ff
    if cookies_raw:
        # 粘贴的 SESSDATA Cookie：既带请求头，也写成 cookie 文件供 CDN 请求复用
        opts["http_headers"]["Cookie"] = cookies_raw
        cf = bili.cookie_file(cookies_raw)
        if cf:
            opts["cookiefile"] = cf
    elif cookies_browser:
        opts["cookiesfrombrowser"] = (cookies_browser, None, None, None)
    return opts


def probe(url, cookies_browser=None, cookies_raw=None):
    """只取元信息，不下载。"""
    opts = _base_opts(cookies_browser, cookies_raw)
    opts.update({"skip_download": True, "extract_flat": False})
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
        if info.get("_type") == "playlist":
            info = (info.get("entries") or [{}])[0] or {}
        return {
            "ok": True,
            "title": info.get("title") or "",
            "uploader": info.get("uploader") or info.get("channel") or "",
            "duration": int(info.get("duration") or 0),
            "thumbnail": info.get("thumbnail") or "",
            "upload_date": info.get("upload_date") or "",
            "webpage_url": info.get("webpage_url") or url,
            "id": info.get("id") or "",
            "view_count": info.get("view_count"),
            "description": (info.get("description") or "")[:800],
        }
    except Exception as e:
        return {"ok": False, "error": _friendly_error(e, url)}


def _friendly_error(err, url=""):
    msg = str(err)
    low = msg.lower()
    if "412" in msg or "precondition failed" in low:
        return ("B 站要求登录态（HTTP 412）。请在右上角「B 站账号」里粘贴你的 SESSDATA 登录后重试。")
    if "403" in msg:
        return ("B 站拒绝访问（HTTP 403）。通常是地区限制或需要登录，"
                "可在「B 站账号」粘贴 SESSDATA 后重试。")
    if "ffmpeg" in low or "ffprobe" in low:
        return "缺少 FFmpeg，无法转码。请确认项目 bin 目录中存在 ffmpeg.exe。"
    if "unsupported url" in low or "no suitable" in low or "not a valid url" in low:
        return "无法识别的链接，请确认是 B 站视频地址（如 https://www.bilibili.com/video/BVxxxx）。"
    if "private" in low or "会员" in msg or "vip" in low:
        return "该视频为会员/充电专属，需要登录 Cookie。"
    if "timed out" in low or "timeout" in low:
        return "网络超时，请重试或检查网络/代理。"
    return re.sub(r"\x1b\[[0-9;]*m", "", msg)[:400]


# --------------------------------------------------------------------------
# 导出格式 → (yt-dlp 编码, 文件扩展名)
AUDIO_CODECS = {
    "mp3": ("mp3", ".mp3"),
    "m4a": ("m4a", ".m4a"),
    "wav": ("wav", ".wav"),
    "flac": ("flac", ".flac"),
    "ogg": ("vorbis", ".ogg"),
}
LOSSY_FORMATS = ("mp3", "m4a", "ogg")


def _fmt_pair(fmt):
    return AUDIO_CODECS.get((fmt or "mp3").lower(), AUDIO_CODECS["mp3"])


def download_stream(url, out_dir, cookies_browser=None, cookies_raw=None,
                    on_progress=None, on_stage=None):
    """阶段 1：只下载最佳音轨的原始文件，不做转码。

    返回 dict(path, ext, size, title, uploader, duration, thumbnail,
              video_id, upload_date, webpage_url)。
    """
    os.makedirs(out_dir, exist_ok=True)
    uid = str(int(time.time() * 1000))[-8:]
    opts = _base_opts(cookies_browser, cookies_raw)
    opts.update({
        "format": "bestaudio/best",
        "outtmpl": os.path.join(out_dir, "%(id)s." + uid + ".%(ext)s"),
        "overwrites": True,
    })

    def hook(d):
        if not on_progress:
            return
        try:
            if d.get("status") == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                done = d.get("downloaded_bytes") or 0
                pct = (done / total * 100) if total else 0
                on_progress(min(99, pct), _fmt_speed(d.get("speed") or 0))
            elif d.get("status") == "finished":
                on_progress(100, "")
        except Exception:
            pass

    opts["progress_hooks"] = [hook]
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
    except Exception as e:
        raise DownloadError(_friendly_error(e, url))

    if info.get("_type") == "playlist":
        entries = [x for x in (info.get("entries") or []) if x]
        if not entries:
            raise DownloadError("该链接没有可下载的音频。")
        info = entries[0]

    # 找到刚下载的原始音轨（yt-dlp 用的是 id + 时间戳命名，不会和别的任务撞）
    prefix = "%s.%s" % (info.get("id") or "", uid)
    audio_exts = (".m4a", ".mp3", ".wav", ".flac", ".ogg", ".opus",
                  ".webm", ".m4s", ".aac", ".mp4")
    target = ""
    for f in os.listdir(out_dir):
        if not f.startswith(prefix):
            continue
        if f.endswith((".part", ".ytdl", ".temp", ".json")):
            continue
        cand = os.path.join(out_dir, f)
        if os.path.splitext(cand)[1].lower() in audio_exts:
            target = cand
            break
    if not target:
        raise DownloadError("下载未生成音频文件（可能被 B 站风控，请稍后重试或登录后重试）。")
    return {
        "path": target,
        "ext": os.path.splitext(target)[1].lower().lstrip("."),
        "size": os.path.getsize(target),
        "title": info.get("title") or "",
        "uploader": info.get("uploader") or info.get("channel") or "",
        "duration": int(info.get("duration") or 0),
        "thumbnail": info.get("thumbnail") or "",
        "video_id": info.get("id") or "",
        "upload_date": info.get("upload_date") or "",
        "webpage_url": info.get("webpage_url") or url,
    }


def _ffmpeg_exe():
    loc = find_ffmpeg()
    if not loc:
        return None
    exe = os.path.join(loc, "ffmpeg.exe" if os.name == "nt" else "ffmpeg")
    return exe if os.path.isfile(exe) else None


def transcode(src_path, out_dir=None, fmt="mp3", quality="320", duration=0,
              timeout=1800, on_progress=None):
    """阶段 2：用 FFmpeg 把原始音轨转成目标格式（mp3/m4a/wav/flac/ogg）。

    on_progress(pct 0-100)：读 ffmpeg 的 -progress 输出实时上报，不是假进度。
    """
    fmt = (fmt or "mp3").lower()
    if fmt not in AUDIO_CODECS:
        fmt = "mp3"
    _, ext = _fmt_pair(fmt)
    exe = _ffmpeg_exe()
    if not exe:
        raise DownloadError("缺少 FFmpeg，无法转换音频格式。")
    if not src_path or not os.path.isfile(src_path):
        raise DownloadError("待转码文件不存在。")

    out_dir = out_dir or os.path.dirname(src_path)
    os.makedirs(out_dir, exist_ok=True)
    stem = os.path.splitext(os.path.basename(src_path))[0][-16:]
    dst = os.path.join(out_dir, "audio_%s%s" % (stem, ext))

    q = str(quality or "320").rstrip("k")
    best = q in ("0", "", "best")
    args = [exe, "-y", "-hide_banner", "-nostdin", "-i", src_path,
            "-vn", "-map", "0:a:0"]
    if fmt == "mp3":
        args += ["-q:a", "0"] if best else ["-c:a", "libmp3lame", "-b:a", q + "k"]
    elif fmt == "m4a":
        args += ["-c:a", "aac", "-b:a", ("192" if best else q) + "k"]
    elif fmt == "wav":
        args += ["-c:a", "pcm_s16le"]
    elif fmt == "flac":
        args += ["-c:a", "flac", "-compression_level", "8"]
    else:
        args += ["-c:a", "libvorbis", "-q:a", "5" if best else "6"]
    args += ["-progress", "pipe:1", "-loglevel", "error", dst]

    kw = {"stdout": subprocess.PIPE, "stderr": subprocess.STDOUT,
          "universal_newlines": True, "encoding": "utf-8", "errors": "replace"}
    if os.name == "nt":
        kw["creationflags"] = 0x08000000  # CREATE_NO_WINDOW，别闪黑框
    proc = subprocess.Popen(args, **kw)
    deadline = time.time() + max(60, timeout)
    last = -1.0
    err_tail = []
    try:
        for raw in proc.stdout:
            line = (raw or "").strip()
            if "=" not in line:
                if line:
                    err_tail.append(line)
                    del err_tail[:-6]
                continue
            key, val = line.split("=", 1)
            if key in ("out_time_us", "out_time_ms") and duration > 0:
                try:
                    secs = float(val) / 1e6
                except Exception:
                    continue
                pct = max(0.0, min(99.0, secs / float(duration) * 100.0))
                if on_progress and pct - last >= 1.0:
                    last = pct
                    on_progress(pct)
            elif key == "progress" and val == "end" and on_progress:
                on_progress(100)
            if time.time() > deadline:
                proc.kill()
                raise DownloadError("转码超时（超过 %d 秒）。" % int(deadline - time.time() + timeout))
    finally:
        rc = proc.wait()

    if rc != 0 or not os.path.isfile(dst):
        msg = " / ".join(err_tail[-2:]) or ("ffmpeg 退出码 %s" % rc)
        raise DownloadError("转码失败：%s" % msg[:200])
    return {"path": dst, "size": os.path.getsize(dst), "format": fmt}


def download_audio(url, out_dir, quality="0", cookies_browser=None, cookies_raw=None,
                   fmt="mp3", on_progress=None, on_stage=None):
    """兼容旧调用：下载 + 转码一步到位（内部就是上面两个阶段串起来）。"""
    raw = download_stream(url, out_dir, cookies_browser=cookies_browser,
                          cookies_raw=cookies_raw, on_progress=on_progress,
                          on_stage=on_stage)
    out = transcode(raw["path"], out_dir, fmt=fmt, quality=quality,
                    duration=raw["duration"])
    try:
        os.remove(raw["path"])
    except Exception:
        pass
    return {
        "path": out["path"],
        "title": raw["title"],
        "uploader": raw["uploader"],
        "duration": raw["duration"],
        "thumbnail": raw["thumbnail"],
        "video_id": raw["video_id"],
        "upload_date": raw["upload_date"],
    }

def _fmt_speed(bps):
    if not bps:
        return ""
    if bps > 1024 * 1024:
        return "%.1f MB/s" % (bps / 1024 / 1024)
    return "%.0f KB/s" % (bps / 1024)
