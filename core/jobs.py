# -*- coding: utf-8 -*-
"""批量任务调度 —— 三阶段流水线：

    [下载音频]  →  [FFmpeg 转码]  →  [刮削元数据 / 写标签 / 归档]

三个阶段各自是独立线程池，可以真正同时跑：第 2 条在转码，第 3 条还在下载，
第 1 条同时在刮削写标签。元数据刮削还会提前到「下载开始」那一刻挂到独立线程，
和下载并行进行，不再等下载结束才去查。每个池的并发上限由「并发数」控制（最高 5）。
"""
import os
import queue
import shutil
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

from core import downloader, paths, scraper, tagger

PROJECT_ROOT = paths.APP_ROOT
TMP_ROOT = os.path.join(paths.BUILD_DIR, "tmp")
DEFAULT_OUT = paths.DOWNLOAD_DIR

# 每个阶段的最大并发（用户设置超过这个值会被压到这里）
MAX_WORKERS = 5
# 进度条分段：下载 0-60%，转码 60-88%，标签 88-100%
P_DOWNLOAD_END = 60
P_TRANSCODE_END = 88


class Item(dict):
    pass


class Job:
    def __init__(self, items, options):
        self.id = uuid.uuid4().hex[:12]
        self.created = time.time()
        self.options = options
        self.status = "running"          # running / done / cancelled
        self.items = items
        self.logs = []
        self.lock = threading.RLock()
        self.cancel_flag = threading.Event()
        self.ctx = {}                    # idx → 流水线中间结果（不暴露给前端）

    # ------------------------------------------------------------------
    def log(self, msg, level="info", item_idx=None):
        with self.lock:
            self.logs.append({
                "t": round(time.time() - self.created, 2),
                "msg": msg,
                "level": level,
                "item": item_idx,
            })
            if len(self.logs) > 400:
                del self.logs[:100]

    def update_item(self, idx, **kw):
        with self.lock:
            self.items[idx].update(kw)

    def context(self, idx, **kw):
        """为某一条任务保存流水线中间数据（线程安全）。"""
        with self.lock:
            ctx = self.ctx.setdefault(idx, {})
            ctx.update(kw)
            return ctx

    def ctx_of(self, idx):
        with self.lock:
            return self.ctx.setdefault(idx, {})

    def snapshot(self):
        with self.lock:
            done = sum(1 for it in self.items
                       if it["status"] in ("done", "error", "skipped"))
            total = len(self.items)
            return {
                "id": self.id,
                "status": self.status,
                "created": self.created,
                "elapsed": round(time.time() - self.created, 1),
                "total": total,
                "finished": done,
                "overall": round(done / total * 100) if total else 0,
                "items": [dict(it) for it in self.items],
                "logs": self.logs[-120:],
                "options": self.options,
                "workers": self.options.get("workers_effective", 0),
            }


class JobManager:
    def __init__(self):
        self.jobs = {}
        self.lock = threading.Lock()

    def get(self, job_id):
        with self.lock:
            return self.jobs.get(job_id)

    def create(self, rows, options):
        items = []
        for i, r in enumerate(rows):
            items.append({
                "idx": i,
                "url": r.get("url", "").strip(),
                "title_in": (r.get("title") or "").strip(),
                "artist_in": (r.get("artist") or "").strip(),
                "status": "pending",
                "stage": "等待中",
                "percent": 0,
                "speed": "",
                "error": "",
                "meta": {},
                "file": "",
                "filename": "",
                "filesize": 0,
                "duration": 0,
                "bitrate": 0,
                "source": "",
                "confidence": 0,
                "cover": "",
                "has_lyrics": False,
                "started": 0,
                "finished": 0,
                "collection": (r.get("collection") or "").strip(),
            })
        job = Job(items, options)
        with self.lock:
            self.jobs[job.id] = job
            # 清理过期任务，保留最近 30 个
            if len(self.jobs) > 30:
                for k in sorted(self.jobs, key=lambda x: self.jobs[x].created)[:-30]:
                    self.jobs.pop(k, None)
        t = threading.Thread(target=self._run, args=(job,), daemon=True)
        t.start()
        return job

    def cancel(self, job):
        job.cancel_flag.set()
        job.status = "cancelled"
        job.log("已请求取消，正在结束当前任务…", "warn")

    # ------------------------------------------------------------------ 调度
    def _run(self, job):
        opt = job.options
        try:
            want = int(opt.get("concurrency", 1))
        except Exception:
            want = 1
        workers = max(1, min(MAX_WORKERS, want))
        opt["workers_effective"] = workers
        job.log("任务开始：共 %d 条｜下载 / 转码 / 刮削 三阶段各 %d 线程并行"
                % (len(job.items), workers))
        for note in (opt.get("collection_notes") or []):
            job.log("合集展开 → %s" % note, "success")

        q_dl, q_tc, q_tag = queue.Queue(), queue.Queue(), queue.Queue()
        for it in job.items:
            q_dl.put(it)
        for _ in range(workers):
            q_dl.put(None)

        meta_pool = ThreadPoolExecutor(max_workers=workers,
                                       thread_name_prefix="meta")
        threads = []
        for target, args in (
                (self._dl_worker, (job, q_dl, q_tc, meta_pool)),
                (self._tc_worker, (job, q_tc, q_tag)),
                (self._tag_worker, (job, q_tag))):
            for _ in range(workers):
                t = threading.Thread(target=target, args=args, daemon=True)
                t.start()
                threads.append(t)

        for t in threads:
            t.join()
        meta_pool.shutdown(wait=True)

        if job.status != "cancelled":
            job.status = "done"
        ok = sum(1 for it in job.items if it["status"] == "done")
        fail = sum(1 for it in job.items if it["status"] == "error")
        job.log("任务结束：成功 %d 条，失败 %d 条" % (ok, fail),
                "success" if fail == 0 else "warn")

    # ------------------------------------------------------------------ 阶段 1：下载
    def _dl_worker(self, job, q_in, q_out, meta_pool):
        while True:
            it = q_in.get()
            if it is None:
                q_out.put(None)
                return
            if job.cancel_flag.is_set():
                job.update_item(it["idx"], status="skipped", stage="已取消", speed="")
                continue
            try:
                ok = self._stage_download(job, it, meta_pool)
            except Exception as e:
                self._fail(job, it, e)
                ok = False
            if ok:
                q_out.put(it)

    def _stage_download(self, job, it, meta_pool):
        idx = it["idx"]
        opt = job.options
        out_dir = os.path.abspath(opt.get("out_dir") or DEFAULT_OUT)
        os.makedirs(out_dir, exist_ok=True)
        tmp_dir = os.path.join(TMP_ROOT, job.id, str(idx))
        os.makedirs(tmp_dir, exist_ok=True)
        job.context(idx, tmp=tmp_dir, out_dir=out_dir)
        job.update_item(idx, status="running", stage="解析视频信息",
                        started=time.time())

        def on_prog(pct, speed=""):
            job.update_item(idx,
                            percent=round(pct / 100.0 * P_DOWNLOAD_END, 1),
                            speed=speed)

        def on_stage(s):
            job.update_item(idx, stage=s)
            job.log("[%d] %s" % (idx + 1, s), item_idx=idx)

        url = it["url"]
        if not url.startswith(("http://", "https://")):
            # 允许直接粘贴 BV 号
            if url.upper().startswith("BV"):
                url = "https://www.bilibili.com/video/" + url
            elif url.isdigit():
                url = "https://www.bilibili.com/video/av" + url
        job.update_item(idx, url=url)

        cookies = opt.get("bili_cookie") or None
        cookies_browser = opt.get("cookies_browser") or None
        info = downloader.probe(url, cookies_browser, cookies)
        if not info.get("ok"):
            raise downloader.DownloadError(info.get("error", "解析失败"))
        if not it["title_in"]:
            job.update_item(idx, title_in=info["title"])
        job.log("[%d] 识别到：%s / %s / %ds" % (
            idx + 1, info["title"][:60], info["uploader"], info["duration"]),
            item_idx=idx)
        job.context(idx, info=info, url=url)

        # 关键：元数据刮削提前挂到独立线程，和下载同时进行
        job.context(idx, meta_fut=meta_pool.submit(self._scrape_meta, job, it, info))

        on_stage("下载音频")
        raw = downloader.download_stream(
            url, tmp_dir,
            cookies_browser=cookies_browser, cookies_raw=cookies,
            on_progress=on_prog, on_stage=on_stage)
        job.context(idx, raw=raw["path"], raw_ext=raw.get("ext") or "")
        job.update_item(idx, percent=P_DOWNLOAD_END, speed="")
        job.log("[%d] 下载完成 → %s (%.1f MB)，转码排队" % (
            idx + 1, os.path.basename(raw["path"]),
            os.path.getsize(raw["path"]) / 1024 / 1024), item_idx=idx)
        return True

    # ------------------------------------------------------------------ 阶段 2：转码
    def _tc_worker(self, job, q_in, q_out):
        while True:
            it = q_in.get()
            if it is None:
                q_out.put(None)
                return
            if job.cancel_flag.is_set():
                job.update_item(it["idx"], status="skipped", stage="已取消", speed="")
                continue
            try:
                ok = self._stage_transcode(job, it)
            except Exception as e:
                self._fail(job, it, e)
                ok = False
            if ok:
                q_out.put(it)

    def _stage_transcode(self, job, it):
        idx = it["idx"]
        opt = job.options
        ctx = job.ctx_of(idx)
        raw = ctx.get("raw")
        tmp_dir = ctx.get("tmp")
        if not raw or not os.path.isfile(raw):
            raise downloader.DownloadError("下载文件丢失，无法转码")
        fmt = (opt.get("format") or "mp3").lower()
        quality = str(opt.get("quality", "320"))
        duration = int((ctx.get("info") or {}).get("duration") or 0)

        job.update_item(idx, stage="转码中 → %s" % fmt.upper(),
                        percent=P_DOWNLOAD_END)

        def on_prog(pct):
            job.update_item(idx, percent=round(
                P_DOWNLOAD_END + pct / 100.0 * (P_TRANSCODE_END - P_DOWNLOAD_END), 1))

        out = downloader.transcode(raw, tmp_dir, fmt=fmt, quality=quality,
                                   duration=duration, on_progress=on_prog)
        job.context(idx, converted=out["path"])
        try:
            os.remove(raw)
        except Exception:
            pass
        job.update_item(idx, percent=P_TRANSCODE_END)
        job.log("[%d] 转码完成 → %s (%.1f MB)，写标签排队" % (
            idx + 1, fmt.upper(), out["size"] / 1024 / 1024), item_idx=idx)
        return True

    # ------------------------------------------------------------------ 阶段 3：标签归档
    def _tag_worker(self, job, q_in):
        while True:
            it = q_in.get()
            if it is None:
                return
            if job.cancel_flag.is_set():
                job.update_item(it["idx"], status="skipped", stage="已取消", speed="")
                continue
            try:
                self._stage_tag(job, it)
            except Exception as e:
                self._fail(job, it, e)

    def _stage_tag(self, job, it):
        idx = it["idx"]
        opt = job.options
        ctx = job.ctx_of(idx)
        converted = ctx.get("converted")
        if not converted or not os.path.isfile(converted):
            raise downloader.DownloadError("转码文件丢失，无法写入标签")
        info = ctx.get("info") or {}
        tmp_dir = ctx.get("tmp") or os.path.dirname(converted)
        out_dir = ctx.get("out_dir") or os.path.abspath(
            opt.get("out_dir") or DEFAULT_OUT)
        fmt = (opt.get("format") or "mp3").lower()

        job.update_item(idx, stage="刮削元数据 / 写入标签", percent=P_TRANSCODE_END)

        fut = ctx.get("meta_fut")
        meta = fut.result() if fut is not None else None
        if meta is None:
            meta = self._scrape_meta(job, it, info)
        if job.cancel_flag.is_set():
            job.update_item(idx, status="skipped", stage="已取消")
            _rmtree(tmp_dir)
            return False

        if not meta["artist"]:
            meta["artist"] = scraper.clean_uploader(info.get("uploader") or "") or "未知歌手"
        if not meta["title"]:
            meta["title"] = scraper.strip_noise(info.get("title") or "") or "未知歌曲"

        # ---- 命名并归档 ----
        template = opt.get("filename_template") or "{artist} - {title}"
        filename = tagger.build_filename(meta, template, fmt)
        job.update_item(idx, stage="写入标签")
        final_path = _unique_path(out_dir, filename)

        target_tmp = os.path.join(tmp_dir, "tagged" + tagger.format_ext(fmt))
        shutil.move(converted, target_tmp)
        stats = tagger.write_tags(
            target_tmp, meta,
            embed_lyrics=bool(opt.get("embed_lyrics", True)),
            embed_cover=bool(opt.get("embed_cover", True)),
        )
        shutil.move(target_tmp, final_path)
        _rmtree(tmp_dir)

        item_meta = {
            "title": meta["title"],
            "artist": meta["artist"],
            "album": meta.get("album") or "",
            "year": meta.get("year") or "",
            "track": meta.get("track") or "",
            "genre": meta.get("genre") or "",
            "source": meta.get("source") or "",
            "confidence": meta.get("confidence", 0),
            "cover_url": meta.get("cover_url") or "",
            "has_cover": stats["has_cover"],
            "has_lyrics": stats["has_lyrics"],
            "lyrics_preview": (meta.get("lyrics_plain") or "")[:600],
            "candidates": meta.get("candidates") or [],
            "video_title": info.get("title") or "",
            "uploader": info.get("uploader") or "",
            # 分字段换源的结果：缺哪些必需字段、每个字段是哪个源补的
            "missing": meta.get("missing") or [],
            "missing_labels": meta.get("missing_labels") or [],
            "field_sources": meta.get("field_sources") or {},
            "fill_note": meta.get("fill_note") or "",
        }
        job.update_item(
            idx, status="done", stage="完成", percent=100, speed="",
            file=final_path, filename=os.path.basename(final_path),
            filesize=stats["size"], duration=stats["duration"],
            bitrate=stats["bitrate"], meta=item_meta,
            source=item_meta["source"], confidence=item_meta["confidence"],
            has_lyrics=stats["has_lyrics"], finished=time.time(),
            cover="/api/cover/%s/%d" % (job.id, idx),
        )
        job.log("[%d] 完成 → %s (%.1f MB)" % (
            idx + 1, os.path.basename(final_path), stats["size"] / 1024 / 1024),
            "success", item_idx=idx)
        return True

    # ------------------------------------------------------------------ 元数据（与下载并行）
    def _scrape_meta(self, job, it, info):
        idx = it["idx"]
        opt = job.options
        if job.cancel_flag.is_set():
            return None
        title_g = it["title_in"]
        artist_g = it["artist_in"]
        # 合集 / 多P 的 probe 标题是「合集名 p01 分P名」，整体拿去刮削基本撞不上。
        # 这里只取分P名（或单集名）作为歌名去匹配，UP 主留给兜底。
        part = scraper.part_name(info.get("title") or "")
        if part and part != scraper.strip_noise(info.get("title") or ""):
            title_g = part
        if not title_g or not artist_g:
            p_title, p_artist = scraper.parse_title_artist(
                info.get("title") or "", info.get("uploader") or "")
            title_g = title_g or p_title
            artist_g = artist_g or p_artist
        try:
            meta = scraper.scrape(
                title_g, artist_g,
                duration=int(info.get("duration") or 0),
                album_hint="",
                want_translation=bool(opt.get("translate_lyrics", True)),
                sources=tuple(opt.get("sources") or
                              ("netease", "qq", "kugou", "itunes", "musicbrainz")),
            )
        except Exception as e:
            job.log("[%d] 刮削失败，改用视频信息：%s" % (idx + 1, str(e)[:120]),
                    "warn", item_idx=idx)
            meta = _fallback_meta(title_g, artist_g, info)
        # 合集 / 分P 条目本来就知道 UP 主，且分P标题常是「正片」「第1集」这种通用词，
        # 低置信度匹配基本是撞名：整套元数据都不可信，直接退回视频信息，
        # 缺失字段交给低置信度弹窗让人工指定，避免把别人的专辑/歌词写进文件。
        if (it.get("collection") and artist_g and
                float(meta.get("confidence") or 0) < 0.7):
            job.log("[%d] 匹配置信度仅 %.2f（合集/分P 易撞名），保留视频标题与 UP 主，"
                    "元数据缺失留给人工指定" % (
                        idx + 1, float(meta.get("confidence") or 0)), "warn", item_idx=idx)
            meta = _fallback_meta(title_g, artist_g, info)
        meta["video_url"] = info.get("webpage_url") or it.get("url") or ""
        if meta.get("title"):
            job.update_item(idx, title_in=meta["title"])
        if meta.get("artist"):
            job.update_item(idx, artist_in=meta["artist"])
        job.log("[%d] 匹配：%s | %s | %s | %s | 置信度 %.2f%s" % (
            idx + 1, meta.get("source") or "-", (meta.get("title") or "")[:40],
            (meta.get("artist") or "")[:30], meta.get("album") or "-",
            meta.get("confidence", 0),
            (" | 换源补全：" + meta["fill_note"]) if meta.get("fill_note") else ""),
            "success" if meta.get("confidence", 0) >= 0.42 else "warn",
            item_idx=idx)
        if meta.get("missing_labels"):
            job.log("[%d] 元数据缺：%s（所有源都试过了，可在低置信度弹窗里指定）"
                    % (idx + 1, "、".join(meta["missing_labels"])), "warn", item_idx=idx)
        return meta

    # ------------------------------------------------------------------ 失败处理
    def _fail(self, job, it, e):
        idx = it["idx"]
        msg = str(e) or e.__class__.__name__
        job.update_item(idx, status="error", stage="失败", error=msg.rstrip(),
                        speed="", finished=time.time())
        job.log("[%d] 失败：%s" % (idx + 1, msg[:300]), "error", item_idx=idx)
        _rmtree(job.ctx_of(idx).get("tmp") or "")


def part_query(item):
    """重新匹配用的查询词：优先分P / 单集名称，绝不把合集名一起带上。"""
    title = (item.get("meta") or {}).get("video_title") \
        or item.get("title_in") or ""
    return scraper.part_name(title) or scraper.strip_noise(title)[:120]


def _fallback_meta(title_g, artist_g, info):
    """刮削全程失败时的兜底元数据：直接用视频标题/UP 主。

    必需字段全部记为缺失，界面上会进低置信度弹窗。
    """
    missing = list(scraper.REQUIRED_FIELDS)
    return {
        "title": title_g or scraper.strip_noise(info.get("title") or "") or "未知歌曲",
        "artist": artist_g or scraper.clean_uploader(info.get("uploader") or "")
        or "未知歌手",
        "album": "", "album_artist": "", "year": "", "date": "",
        "track": "", "track_total": "", "genre": "", "composer": "",
        "publisher": "", "isrc": "", "lyrics": "", "lyrics_plain": "",
        "cover_bytes": b"", "cover_mime": "image/jpeg", "cover_url": "",
        "source": "用户输入", "confidence": 0, "candidates": [],
        "field_sources": {}, "fill_note": "",
        "missing": missing,
        "missing_labels": [scraper.FIELD_LABELS.get(f, f) for f in missing],
        "incomplete": True,
    }


def _unique_path(dir_path, filename):
    path = os.path.join(dir_path, filename)
    if not os.path.exists(path):
        return path
    stem, ext = os.path.splitext(filename)
    for i in range(2, 200):
        p = os.path.join(dir_path, "%s (%d)%s" % (stem, i, ext))
        if not os.path.exists(p):
            return p
    return os.path.join(dir_path, "%s (%s)%s" % (stem, int(time.time()), ext))


def _rmtree(path):
    try:
        if path and os.path.isdir(path):
            shutil.rmtree(path, ignore_errors=True)
    except Exception:
        pass


manager = JobManager()
