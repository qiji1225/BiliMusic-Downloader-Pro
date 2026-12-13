# -*- coding: utf-8 -*-
"""多源音乐元数据刮削：网易云音乐 / iTunes / MusicBrainz+CoverArtArchive / LRCLIB。

设计原则：
1. 全部使用标准库 urllib（零第三方依赖）。
2. 多源并行尝试，按「歌名+歌手」相似度评分选出最优候选。
3. 任一源失败都不影响其它源，最终返回尽可能完整的字段。
"""
import difflib
import html
import json
import re
import ssl
import threading
import urllib.parse
import urllib.request

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

_SSL_CTX = ssl.create_default_context()
_SSL_CTX.check_hostname = False
_SSL_CTX.verify_mode = ssl.CERT_NONE

_DEFAULT_HEADERS = {
    "User-Agent": UA,
    "Accept": "*/*",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}


# --------------------------------------------------------------------------
# 基础 HTTP
# --------------------------------------------------------------------------
def http_get(url, headers=None, data=None, timeout=12, encoding=None):
    h = dict(_DEFAULT_HEADERS)
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, data=data, headers=h,
                                 method="POST" if data else "GET")
    with urllib.request.urlopen(req, timeout=timeout, context=_SSL_CTX) as r:
        raw = r.read()
        if encoding is None:
            encoding = r.headers.get_content_charset() or "utf-8"
            if encoding.lower() in ("gb2312", "gbk"):
                encoding = "gb18030"
        return raw.decode(encoding, "replace") if encoding else raw


def http_json(url, headers=None, data=None, timeout=12):
    txt = http_get(url, headers=headers, data=data, timeout=timeout, encoding="utf-8")
    return json.loads(txt)


def http_bytes(url, headers=None, timeout=20):
    h = dict(_DEFAULT_HEADERS)
    h["Referer"] = "https://music.163.com/"
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=timeout, context=_SSL_CTX) as r:
        ctype = (r.headers.get_content_type() or "image/jpeg").lower()
        return r.read(), ctype


def _norm_mime(mime):
    """把 image/jpg 这类非标准 MIME 归一化为播放器/ID3 认的值。"""
    m = (mime or "").lower()
    if "png" in m:
        return "image/png"
    return "image/jpeg"


# --------------------------------------------------------------------------
# 文本工具
# --------------------------------------------------------------------------
_BRACKET_RE = re.compile(r"[【\[（(]\s*[^】\]）)]*\s*[】\]）)]")
_NOISE_WORDS = [
    "官方", "高清", "完整版", "无损", "MV", "mv", "现场", "live", "Live", "LIVE",
    "翻唱", "翻自", "cover", "COVER", "Cover", "动态歌词", "字幕版", "中文字幕",
    "4K", "1080P", "超清", "原唱", "纯享", "纯享版", "竖屏", "横屏", "完整",
    "演唱会", "MV版", "音频", "合集", "片段", "饭制", "混剪", "伴奏", "消音",
    "哔哩哔哩", "bilibili", "BILIBILI", "A站", "抖音", "TikTok", "tiktok",
]
_QUALITY_TAGS = re.compile(r"(4K|8K|1080P|720P|HDR|60FPS|杜比|Dolby|Hi-Res|flac|FLAC)", re.I)


def strip_noise(text):
    """去掉 B 站标题里的噪声标记，保留核心歌名。"""
    if not text:
        return ""
    t = html.unescape(str(text))
    # 全角转半角（仅标点/字母，保留中文）
    t = t.replace("｜", "|").replace("：", ":").replace("　", " ")
    t = _BRACKET_RE.sub(" ", t)
    t = _QUALITY_TAGS.sub(" ", t)
    for w in _NOISE_WORDS:
        t = t.replace(w, " ")
    t = re.sub(r"\s+", " ", t).strip()
    t = re.sub(r"^[-–—_|:·,，.、]+|[-–—_|:·,，.、]+$", "", t).strip()
    return strip_track_no(t)


_TRACK_NO_RE = re.compile(r"^(0\d|\d)\s*[.\-–—_、:：]?\s*(.+)$")


def strip_track_no(text):
    """去掉标题前的曲序号：「02 天使」→「天使」。

    只在「补零序号（01/02）」或「数字后面紧跟中文」时处理，
    「7 rings」「99 Problems」「2002」这类歌名保持原样。
    """
    if not text:
        return text
    m = _TRACK_NO_RE.match(text)
    if not m:
        return text
    num, rest = m.group(1), (m.group(2) or "").strip()
    if not rest:
        return text
    if num.startswith("0") or re.match(r"^[\u4e00-\u9fff]", rest):
        return rest
    return text


_PART_MARK_RE = re.compile(
    r"(?:^|[\s\-–—_|:·,，、])(?:[pP]\s*0*(\d{1,3})|第\s*(\d{1,3})\s*[pP集话期])(?=$|[\s\-–—_|:·,，、])"
)


def part_name(raw_title):
    """从「合集标题 p01 分P标题」这种拼接标题里取出分P / 单集名称。

    例：「周杰伦歌曲全收集 p01 晴天」→「晴天」；「第 3 集 稻香」→「稻香」。
    没有 pN / 第N集 标记时，返回去噪后的原标题。
    """
    if not raw_title:
        return ""
    t = html.unescape(str(raw_title)).replace("　", " ").strip()
    m = _PART_MARK_RE.search(t)
    if m:
        tail = t[m.end():].strip(" -–—_|:·,，.、")
        if tail:
            return strip_noise(tail)[:120]
        head = t[:m.start()].strip(" -–—_|:·,，.、")
        if head:
            return strip_noise(head)[:120]
    return strip_noise(t)[:120]


def norm(text, keep_brackets=False):
    """用于相似度比较的归一化。keep_brackets=True 时保留括号内文字（歌手别名常用）。"""
    if not text:
        return ""
    t = html.unescape(str(text)).lower()
    if keep_brackets:
        t = re.sub(r"[（(【\[]|[）)】\]]", "", t)
    else:
        t = re.sub(r"[（(【\[].*?[）)】\]]", "", t)
    t = re.sub(r"[\s\-–—_·•.,，。!！?？'\"“”‘’()（）\[\]【】/\\|&+:：;；~]", "", t)
    t = t.replace("&", "").replace("feat", "").replace("ft.", "")
    return t.strip()


def similarity(a, b, keep_brackets=False):
    a, b = norm(a, keep_brackets), norm(b, keep_brackets)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    if a in b or b in a:
        return 0.85 + 0.15 * (min(len(a), len(b)) / max(len(a), len(b)))
    return difflib.SequenceMatcher(None, a, b).ratio()


def parse_title_artist(raw_title, uploader=""):
    """从 B 站标题/UP 主名里猜测 (歌名, 歌手)。"""
    t = strip_noise(raw_title)
    artist = ""
    title = t
    # 常见格式： 歌手 - 歌名 / 歌手—歌名 / 歌名 - 歌手
    m = re.match(r"^(.*?)\s*[-–—|]\s*(.*)$", t)
    if m:
        left, right = m.group(1).strip(), m.group(2).strip()
        # 《歌名》优先
        book = re.findall(r"《([^》]+)》", t)
        if book:
            title = book[0]
            others = [x for x in (left, right) if x and x != title]
            if others:
                artist = others[0]
        elif left and right:
            # 左侧短 → 更像歌手名
            if 1 <= len(left) <= 12:
                artist, title = left, right
            else:
                title, artist = left, right
    else:
        book = re.findall(r"《([^》]+)》", t)
        if book:
            title = book[0]
    # 「歌名 歌手名」无分隔符时，若歌手出现在标题中则切掉
    up = strip_noise(uploader)
    if not artist and up:
        if norm(up) and norm(up) in norm(title) and len(norm(up)) < len(norm(title)):
            idx = norm(title).find(norm(up))
            title = re.sub(re.escape(up), "", title).strip()
            artist = up
    if not title:
        title = strip_noise(raw_title) or "未知歌曲"
    return title[:120], artist[:120]


def clean_uploader(uploader):
    if not uploader:
        return ""
    u = re.sub(r"^(UP主|up主|作者)\s*:\s*", "", uploader).strip()
    u = u.replace("Official", "").replace("OFFICIAL", "").replace("official", "").strip()
    return u.strip(" -_|.")


# --------------------------------------------------------------------------
# 网易云音乐
# --------------------------------------------------------------------------
_NETEASE_HEADERS = {
    "Referer": "https://music.163.com/",
    "Origin": "https://music.163.com",
    "Cookie": "appver=2.0.2; os=pc;",
}


def netease_search(keyword, limit=8):
    """搜索单曲，返回简化候选列表。"""
    kw = urllib.parse.quote(keyword)
    urls = [
        "https://music.163.com/api/search/get/web?s=%s&type=1&offset=0&limit=%d&total=true" % (kw, limit),
        "https://music.163.com/api/cloudsearch/pc?s=%s&type=1&offset=0&limit=%d" % (kw, limit),
    ]
    songs = []
    for u in urls:
        try:
            data = http_json(u, headers=_NETEASE_HEADERS)
            res = data.get("result") or {}
            songs = res.get("songs") or []
            if songs:
                break
        except Exception:
            continue
    out = []
    for s in songs:
        try:
            artists = " / ".join(a.get("name", "") for a in (s.get("artists") or s.get("ar") or []))
            album = s.get("album") or s.get("al") or {}
            # 搜索结果的 picUrl 才是真实完整地址；仅凭 picId 拼出的 URL 会 404
            pic = album.get("picUrl") or ""
            dur = s.get("duration") or s.get("dt") or 0
            out.append({
                "source": "netease",
                "id": s.get("id"),
                "title": s.get("name", ""),
                "artist": artists,
                "album": album.get("name", ""),
                "album_id": album.get("id"),
                "cover": pic,
                "duration": int(dur / 1000) if dur else 0,
                "alias": " / ".join(s.get("alias") or s.get("alia") or []),
                # 网易云给的热度分（0-100，按播放/收藏热度算），用于同名曲目排序
                "popularity": int(float(s.get("pop") or 0)),
            })
        except Exception:
            continue
    return out


def netease_detail(song_id):
    """歌曲详情：专辑发布时间、曲目号等。"""
    try:
        data = http_json("https://music.163.com/api/song/detail?ids=[%s]" % song_id,
                         headers=_NETEASE_HEADERS)
        s = (data.get("songs") or [{}])[0]
        al = s.get("album") or {}
        ts = al.get("publishTime") or 0
        year = ""
        if ts and ts > 0:
            import datetime
            year = str(datetime.datetime.fromtimestamp(ts / 1000).year)
        return {
            "album": al.get("name", ""),
            "cover": al.get("picUrl", ""),
            "year": year,
            "track": s.get("no") or "",
            "track_total": (al.get("size") or "") if isinstance(al.get("size"), int) else "",
            "isrc": s.get("isrc") or "",
            "duration": int((s.get("duration") or 0) / 1000),
            "artists": " / ".join(a.get("name", "") for a in (s.get("artists") or [])),
            "composer": "",
        }
    except Exception:
        return {}


def netease_lyric(song_id, with_translation=True):
    """返回 (lrc, plain)。"""
    try:
        data = http_json(
            "https://music.163.com/api/song/lyric?id=%s&lv=-1&kv=-1&tv=%d"
            % (song_id, -1 if with_translation else 0),
            headers=_NETEASE_HEADERS,
        )
        lrc = ((data.get("lrc") or {}).get("lyric") or "").strip()
        tlrc = ((data.get("tlyric") or {}).get("lyric") or "").strip()
        if lrc and tlrc and with_translation:
            lrc = _merge_translation(lrc, tlrc)
        plain = _lrc_to_plain(lrc)
        return lrc, plain
    except Exception:
        return "", ""


_TIME_TAG = re.compile(r"\[(\d{1,2}):(\d{1,2}(?:[.:]\d{1,3})?)\]")


def _merge_translation(lrc, tlrc):
    """把翻译按时间戳插到原歌词行下方。"""
    tr = {}
    for line in tlrc.splitlines():
        m = _TIME_TAG.match(line)
        if m:
            key = _tag_key(m)
            text = _TIME_TAG.sub("", line).strip()
            if text:
                tr[key] = text
    out = []
    for line in lrc.splitlines():
        out.append(line)
        m = _TIME_TAG.match(line)
        if m:
            key = _tag_key(m)
            zh = tr.get(key)
            if zh:
                out.append(zh)
    return "\n".join(out)


def _tag_key(m):
    return "%d:%02d" % (int(m.group(1)), int(float(m.group(2).replace(":", "."))))


def _lrc_to_plain(lrc):
    if not lrc:
        return ""
    lines = []
    for line in lrc.splitlines():
        t = _TIME_TAG.sub("", line).strip()
        # 只剩 [ar:xxx] / [ti:xxx] 这类元数据标签的行直接丢掉，别混进纯歌词预览
        if re.match(r"^\[[a-zA-Z]{1,10}:.*\]$", t):
            continue
        if not t or re.match(r"^(作词|作曲|编曲|制作|混音|母带|和声|监制|出品|发行|OP|SP|词|曲)\s*[:：]", t):
            if not lines:
                continue
        if t:
            lines.append(t)
    return "\n".join(lines)


# --------------------------------------------------------------------------
# QQ 音乐（中文曲库补充，网易云缺版权的歌这里经常有）
# --------------------------------------------------------------------------
_QQ_HEADERS = {"Referer": "https://y.qq.com/", "User-Agent": UA}
QQ_COVER = "https://y.gtimg.cn/music/photo_new/T002R800x800M000%s.jpg"


def qq_search(keyword, limit=8):
    try:
        url = ("https://c.y.qq.com/soso/fcgi-bin/client_search_cp?p=1&n=%d&w=%s&format=json&t=0"
               % (limit, urllib.parse.quote(keyword)))
        data = http_json(url, headers=_QQ_HEADERS, timeout=12)
        out = []
        for s in ((data.get("data") or {}).get("song") or {}).get("list") or []:
            album_mid = s.get("albummid") or ""
            out.append({
                "source": "qq",
                "id": s.get("songmid") or "",
                "title": s.get("songname") or "",
                "artist": " / ".join(x.get("name", "") for x in (s.get("singer") or [])),
                "album": s.get("albumname") or "",
                "album_id": album_mid,
                "cover": QQ_COVER % album_mid if album_mid else "",
                "duration": int(s.get("interval") or 0),
                "year": "",
                "popularity": 0,
            })
        return out
    except Exception:
        return []


def qq_album_info(album_mid, song_mid):
    """专辑详情：发行日期、公司、风格、曲目号。"""
    if not album_mid:
        return {}
    try:
        data = http_json(
            "https://c.y.qq.com/v8/fcg-bin/fcg_v8_album_info_cp.fcg?albummid=%s&format=json"
            % album_mid, headers=_QQ_HEADERS, timeout=12)
        a = data.get("data") or {}
        songs = a.get("list") or []
        track = ""
        for i, s in enumerate(songs, 1):
            if s.get("songmid") == song_mid:
                track = i
                break
        date = a.get("aDate") or ""
        return {
            "album": a.get("name") or "",
            "year": date[:4],
            "date": date,
            "track": track,
            "track_total": len(songs),
            "genre": (a.get("genre") or "").replace("Pop 流行", "流行").strip(),
            "publisher": a.get("company") or "",
            "cover": QQ_COVER % album_mid,
        }
    except Exception:
        return {}


def qq_lyric(song_mid):
    if not song_mid:
        return "", ""
    try:
        txt = http_get(
            "https://c.y.qq.com/lyric/fcgi-bin/fcg_query_lyric_new.fcg?songmid=%s&format=json&nobase64=1"
            % song_mid, headers=_QQ_HEADERS, timeout=12)
        data = json.loads(txt)
        lrc = html.unescape(data.get("lyric") or "").strip()
        if not lrc:
            return "", ""
        return lrc, _lrc_to_plain(lrc)
    except Exception:
        return "", ""


# --------------------------------------------------------------------------
# 酷狗音乐（老歌 / 网络歌曲 / 部分网易云 QQ 都缺版权的曲目，这里常能补到）
# --------------------------------------------------------------------------
_KG_HEADERS = {"Referer": "https://www.kugou.com/", "User-Agent": UA}


def _kg_cover(url):
    """酷狗封面地址里的 {size} 占位符换成 480。"""
    return (url or "").replace("{size}", "480").replace("http://", "https://")


def kugou_search(keyword, limit=8):
    out = []
    try:
        url = ("https://songsearch.kugou.com/song_search_v2?keyword=%s&page=1&pagesize=%d"
               "&userid=-1&clientver=&platform=WebFilter&filter=2&iscorrection=1&privilege_filter=0"
               % (urllib.parse.quote(keyword), limit))
        data = http_json(url, headers=_KG_HEADERS, timeout=12)
        for s in ((data.get("data") or {}).get("lists") or []):
            h = (s.get("FileHash") or "").lower()
            if not h:
                continue
            date = (s.get("PublishDate") or "").strip()
            out.append({
                "source": "kugou",
                "id": h,
                "title": s.get("SongName") or "",
                "artist": (s.get("SingerName") or "").replace("、", " / "),
                "album": s.get("AlbumName") or "",
                "album_id": str(s.get("AlbumID") or ""),
                "cover": _kg_cover(s.get("Image") or ""),
                "duration": int(float(s.get("Duration") or 0)),
                "year": date[:4],
                "date": date,
                # 酷狗只给 0-5 的热度等级，折算成和网易云可比的 0-100
                "popularity": min(100, int(float(s.get("HeatLevel") or 0)) * 20),
            })
    except Exception:
        out = []
    if out:
        return out
    # 备用接口（song_search_v2 偶尔 403）
    try:
        url = ("https://mobilecdn.kugou.com/api/v3/search/song?format=json&keyword=%s"
               "&page=1&pagesize=%d&showtype=1" % (urllib.parse.quote(keyword), limit))
        data = http_json(url, timeout=12)
        for s in ((data.get("data") or {}).get("info") or []):
            h = (s.get("hash") or "").lower()
            if not h:
                continue
            tp = s.get("trans_param") or {}
            out.append({
                "source": "kugou",
                "id": h,
                "title": s.get("songname") or "",
                "artist": (s.get("singername") or "").replace("、", " / "),
                "album": s.get("album_name") or "",
                "album_id": str(s.get("album_id") or ""),
                "cover": _kg_cover(tp.get("union_cover") or ""),
                "duration": int(float(s.get("duration") or 0)),
                "year": "",
                "date": "",
                "popularity": 0,
            })
    except Exception:
        pass
    return out


def kugou_album_info(album_id):
    """专辑详情：补发行年份、封面、曲目数。"""
    if not album_id:
        return {}
    try:
        data = http_json("https://mobilecdn.kugou.com/api/v3/album/info?albumid=%s" % album_id,
                         timeout=12)
        a = data.get("data") or {}
        year = ""
        ts = a.get("publishtime") or 0
        try:
            v = int(float(ts))
            if v > 10 ** 12:
                v //= 1000
            if v > 0:
                import datetime
                year = str(datetime.datetime.fromtimestamp(v).year)
        except Exception:
            year = ""
        return {
            "album": a.get("albumname") or "",
            "year": year,
            "date": year,
            "cover": _kg_cover(a.get("imgurl") or ""),
            "track_total": a.get("songcount") or "",
        }
    except Exception:
        return {}


def kugou_lyric(file_hash, duration=0):
    """按文件 hash 找歌词，返回 (lrc, plain)。"""
    if not file_hash:
        return "", ""
    try:
        u = ("https://krcs.kugou.com/search?ver=1&man=yes&client=mobi&keyword=&duration=%d&hash=%s"
             % (int(duration or 0), file_hash))
        data = http_json(u, headers={"Referer": "https://www.kugou.com/",
                                     "KG-RC": "1", "KG-TID": "38"}, timeout=12)
        best = None
        for c in (data.get("candidates") or []):
            if not c.get("id") or not c.get("accesskey"):
                continue
            d = abs(int(float(c.get("duration") or 0)) / 1000 - int(duration or 0))
            if best is None or d < best[0]:
                best = (d, c)
        if not best:
            return "", ""
        c = best[1]
        data2 = http_json(
            "https://lyrics.kugou.com/download?ver=1&client=pc&id=%s&accesskey=%s&fmt=lrc&charset=utf8"
            % (c["id"], c["accesskey"]), timeout=12)
        import base64
        raw = base64.b64decode(data2.get("content") or "").decode("utf-8", "replace")
        lrc = raw.lstrip("\ufeff").strip()
        # 酷狗歌词头里的 hash / sign / qq / total 等私有标签清掉，保持文件干净
        lrc = "\n".join(x for x in lrc.splitlines()
                        if not re.match(r"^\[(hash|sign|qq|total|offset|id|kana):", x.strip()))
        if not lrc.strip():
            return "", ""
        return lrc, _lrc_to_plain(lrc)
    except Exception:
        return "", ""


# --------------------------------------------------------------------------
# iTunes Search API
# --------------------------------------------------------------------------
_COUNTRY_MAP = [(re.compile(r"[\u4e00-\u9fff]"), "cn")]


def itunes_search(term, limit=6, country=None):
    try:
        if country is None:
            country = "cn" if re.search(r"[\u4e00-\u9fff]", term) else "us"
        url = ("https://itunes.apple.com/search?term=%s&media=music&entity=song&limit=%d&country=%s"
               % (urllib.parse.quote(term), limit, country))
        data = http_json(url, timeout=15)
        out = []
        for r in data.get("results") or []:
            art = (r.get("artworkUrl100") or "").replace("100x100bb", "800x800bb")
            out.append({
                "source": "itunes",
                "id": r.get("trackId"),
                "title": r.get("trackName", ""),
                "artist": r.get("artistName", ""),
                "album": r.get("collectionName", ""),
                "album_id": r.get("collectionId"),
                "cover": art,
                "duration": int((r.get("trackTimeMillis") or 0) / 1000),
                "year": (r.get("releaseDate") or "")[:4],
                "track": r.get("trackNumber"),
                "track_total": r.get("trackCount"),
                "genre": r.get("primaryGenreName", ""),
                "composer": r.get("composerName", ""),
                "isrc": r.get("isrc") or "",
            })
        return out
    except Exception:
        return []


# --------------------------------------------------------------------------
# MusicBrainz + Cover Art Archive
# --------------------------------------------------------------------------
def musicbrainz_search(title, artist="", limit=5):
    try:
        q = 'recording:"%s"' % title.replace('"', "")
        if artist:
            q += ' AND artist:"%s"' % artist.replace('"', "")
        url = ("https://musicbrainz.org/ws/2/recording?query=%s&fmt=json&limit=%d"
               % (urllib.parse.quote(q), limit))
        data = http_json(url, headers={"User-Agent": "BiliMusicTagger/1.0 (local tool)"}, timeout=15)
        out = []
        for r in data.get("recordings") or []:
            ac = " / ".join(a.get("name", "") for a in (r.get("artist-credit") or [])
                            if isinstance(a, dict))
            rel = (r.get("releases") or [{}])[0]
            rg = (rel.get("release-group") or {})
            date = (rel.get("date") or rg.get("first-release-date") or "")
            track_no = ""
            total = ""
            for m in (rel.get("media") or []):
                for t in (m.get("tracks") or []):
                    track_no = t.get("number", "")
                    total = t.get("count", "")
                    break
                break
            out.append({
                "source": "musicbrainz",
                "id": r.get("id"),
                "title": r.get("title", ""),
                "artist": ac,
                "album": rel.get("title", ""),
                "album_id": rel.get("id"),
                "release_group": rg.get("id"),
                "cover": "",
                "duration": int((r.get("length") or 0) / 1000),
                "year": date[:4],
                "date": date,
                "track": track_no,
                "track_total": total,
                "genre": (rg.get("primary-type") or "").lower(),
                "isrc": ((r.get("isrcs") or [""])[0]) if r.get("isrcs") else "",
            })
        return out
    except Exception:
        return []


def coverart_from_mbid(release_id, rg_id=None):
    for mbid in [x for x in (release_id, rg_id) if x]:
        for url in ("https://coverartarchive.org/release/%s/front-500" % mbid,
                    "https://coverartarchive.org/release-group/%s/front-500" % mbid):
            try:
                body, ctype = http_bytes(url, timeout=15)
                if body and len(body) > 2000:
                    return url, ctype
            except Exception:
                continue
    return "", ""


# --------------------------------------------------------------------------
# LRCLIB 歌词兜底
# --------------------------------------------------------------------------
def lrclib_lyrics(title, artist="", album="", duration=0):
    try:
        params = {"track_name": title}
        if artist:
            params["artist_name"] = artist
        if album:
            params["album_name"] = album
        if duration:
            params["duration"] = int(duration)
        url = "https://lrclib.net/api/search?" + urllib.parse.urlencode(params)
        data = http_json(url, headers={"User-Agent": "BiliMusicTagger/1.0"})
        best = None
        for d in data or []:
            synced = d.get("syncedLyrics") or ""
            if synced:
                score = similarity(d.get("trackName", ""), title) + \
                        (similarity(d.get("artistName", ""), artist) if artist else 0)
                if best is None or score > best[0]:
                    best = (score, synced)
        if best and best[0] > 0.4:
            return best[1], lrclib_plain(best[1])
    except Exception:
        pass
    return "", ""


def lrclib_plain(lrc):
    return _lrc_to_plain(lrc)


# --------------------------------------------------------------------------
# 评分与主流程
# --------------------------------------------------------------------------
_COMPILATION_RE = re.compile(
    r"(精选|合辑|合集|金曲|珍藏|纪念|典藏|Playlist|Greatest|Hits|Collection|Anthology|Best\s*of|OST|原声)",
    re.I)


_BAD_VERSION_RE = re.compile(
    r"(伴奏|纯音乐|instrumental|karaoke|remix|dj版|慢摇|铃声|消音|demo|试听版|原唱|翻唱|翻自|cover|模仿|致敬|现场版|live版|\blive\b|演唱会|concert"
    r"|钢琴|吉他|吉它|指弹|童声|合唱|八音盒|古筝|二胡|口琴|萨克斯|小提琴|手风琴|尤克里里|串烧|改编|填词|恶搞|鬼畜|治愈版|铃声版|片段)",
    re.I)


def score_candidate(c, want_title, want_artist, want_duration=0):
    s = similarity(c.get("title"), want_title) * 0.62
    # 用户没要求伴奏/DJ版时，这类版本明显降权
    if _BAD_VERSION_RE.search(str(c.get("title") or "")) and not _BAD_VERSION_RE.search(str(want_title or "")):
        s -= 0.15
    if str(c.get("title") or "").strip().lower() == str(want_title or "").strip().lower():
        s += 0.05
    if want_artist:
        s += similarity(c.get("artist"), want_artist, keep_brackets=True) * 0.33
    else:
        s += 0.10
    # 精选集/合辑里的同名曲目通常不是原始版本，轻微降权
    if c.get("album") and _COMPILATION_RE.search(str(c["album"])):
        s -= 0.07
    if want_duration and c.get("duration"):
        diff = abs(int(c["duration"]) - int(want_duration))
        # 时长只作为辅助信号，避免因视频剪辑版/翻唱版把正确歌曲挤掉
        if diff <= 5:
            s += 0.06
        elif diff <= 15:
            s += 0.02
        elif diff > 45:
            s -= 0.08
    return round(max(0.0, min(1.0, s)), 3)


def _rank_key(c):
    """同名曲目排序：匹配置信度为主，播放热度作为同分附近的加权（最多 +0.05）。"""
    base = float(c.get("score") or 0)
    pop = float(c.get("popularity") or 0)
    return base + 0.05 * min(1.0, pop / 100.0)


# 数据源顺序 = 换源顺序（界面上的勾选可以裁剪）
DEFAULT_SOURCES = ("netease", "qq", "kugou", "itunes", "musicbrainz")
SOURCE_LABELS = {"netease": "网易云音乐", "qq": "QQ音乐", "kugou": "酷狗音乐",
                 "itunes": "iTunes", "musicbrainz": "MusicBrainz",
                 "lrclib": "LRCLIB"}
# 换源遍历深度：每个源最多看到第几个候选（第1轮 → 第2轮 → 第3轮）
MAX_ROUNDS = 3
# 换源补字段的最低门槛，低于此分的候选不许贡献字段（避免张冠李戴）
MIN_FILL_SCORE = 0.42
# 缺任一个就算「元数据不完整」，进低置信度弹窗
REQUIRED_FIELDS = ("album", "year", "cover", "lyrics")
FIELD_LABELS = {"album": "专辑", "year": "年份", "cover": "封面", "lyrics": "歌词",
                "track": "曲序", "track_total": "曲目数", "genre": "风格",
                "composer": "作曲", "isrc": "ISRC", "publisher": "发行公司"}
_OPTIONAL_FIELDS = ("track", "track_total", "genre", "composer", "isrc", "publisher")

_DETAIL_CACHE = {}
_COVER_CACHE = {}
_CACHE_LOCK = threading.Lock()


def _enrich(c):
    """按候选所属源拉一次详情（专辑/年份/曲序/风格/封面），带缓存避免重复请求。"""
    key = (c.get("source"), str(c.get("id") or ""), str(c.get("album_id") or ""))
    with _CACHE_LOCK:
        if key in _DETAIL_CACHE:
            return _DETAIL_CACHE[key]
    src = c.get("source")
    d = {}
    try:
        if src == "netease" and c.get("id"):
            d = netease_detail(c["id"]) or {}
        elif src == "qq" and c.get("id"):
            d = qq_album_info(c.get("album_id"), c["id"]) or {}
        elif src == "kugou" and c.get("album_id"):
            d = kugou_album_info(c.get("album_id")) or {}
    except Exception:
        d = {}
    with _CACHE_LOCK:
        _DETAIL_CACHE[key] = d
    return d


_DETAIL_FIELDS = ("album", "year", "date", "track", "track_total", "genre",
                  "composer", "isrc", "publisher")


def _field_of(c, name):
    """取单个候选的单个字段：先看详情接口，再看搜索结果本身。"""
    v = ""
    if name in _DETAIL_FIELDS:
        d = _enrich(c)
        v = d.get(name) or c.get(name) or ""
    elif name == "cover":
        d = _enrich(c)
        v = d.get("cover") or c.get("cover") or ""
        if not v and c.get("source") == "musicbrainz":
            v, _ct = coverart_from_mbid(c.get("album_id"), c.get("release_group"))
    else:
        v = c.get(name) or ""
    if v is None or v == "" or v == "None":
        return ""
    if isinstance(v, (int, float)) and not v:
        return ""
    return v


def _lyrics_of(c, want_translation=True):
    src, cid = c.get("source"), c.get("id")
    if src == "netease" and cid:
        return netease_lyric(cid, want_translation)
    if src == "qq" and cid:
        return qq_lyric(cid)
    if src == "kugou" and cid:
        return kugou_lyric(cid, c.get("duration") or 0)
    return "", ""


def _cover_bytes(url):
    """下载封面（同地址只下一次）。"""
    if not url:
        return b"", "image/jpeg"
    with _CACHE_LOCK:
        if url in _COVER_CACHE:
            return _COVER_CACHE[url]
    body, mime = b"", "image/jpeg"
    try:
        u = url
        if "music.126.net" in u and "param=" not in u:
            u += "?param=800y800"
        hdr = {"Referer": "https://y.qq.com/"} if "gtimg" in u else None
        b, ctype = http_bytes(u, headers=hdr)
        if len(b) > 2000:
            body, mime = b, _norm_mime(ctype)
    except Exception:
        pass
    with _CACHE_LOCK:
        _COVER_CACHE[url] = (body, mime)
    return body, mime


def _dedup(cands):
    seen, out = set(), []
    for c in cands:
        key = (c.get("source"), str(c.get("id") or ""),
               norm(c.get("title") or ""), norm(c.get("artist") or ""))
        if key in seen:
            continue
        seen.add(key)
        out.append(c)
    return out


def _search_loop(fn, want_title, want_artist, duration):
    """一个源内按关键词逐个试，够匹配（≥0.72）就不再多查。"""
    out = []
    for kw in _keywords(want_title, want_artist):
        cands = fn(kw) or []
        for c in cands:
            c["score"] = score_candidate(c, want_title, want_artist, duration)
        out += cands
        if cands and max(c["score"] for c in cands) >= 0.72:
            break
    return _dedup(out)


def scrape(title, artist="", duration=0, album_hint="", want_translation=True,
           sources=None):
    """主入口：多源搜索 + **按字段逐个换源补全**。

    换源顺序：各源的第 1 个候选（网易云 → QQ → 酷狗 → iTunes → MusicBrainz），
    凑不齐就再走各源第 2 个，最后第 3 个；某个字段全都没有时记入 missing，
    交给界面上的低置信度弹窗让人工指定，而不是直接写个空标签。
    """
    want_title = strip_noise(title) or title
    want_artist = clean_uploader(artist)
    want_sources = list(sources) if sources else list(DEFAULT_SOURCES)
    order = [s for s in DEFAULT_SOURCES if s in want_sources] or list(DEFAULT_SOURCES)

    groups = {}
    if "netease" in order:
        groups["netease"] = _search_loop(netease_search, want_title, want_artist, duration)
    if "qq" in order:
        groups["qq"] = _search_loop(qq_search, want_title, want_artist, duration)
    if "kugou" in order:
        groups["kugou"] = _search_loop(kugou_search, want_title, want_artist, duration)
    if "itunes" in order:
        groups["itunes"] = _search_loop(itunes_search, want_title, want_artist, duration)
    if "musicbrainz" in order:
        best_now = max([float(c.get("score") or 0)
                        for lst in groups.values() for c in lst] or [0])
        if best_now < 0.80:
            mbs = musicbrainz_search(want_title, want_artist) or []
            for c in mbs:
                c["score"] = score_candidate(c, want_title, want_artist, duration)
            groups["musicbrainz"] = _dedup(mbs)

    # 每个源内部先排「匹配分 + 热度」，再按 1、2、3 的顺序跨源轮流取
    for src in list(groups):
        groups[src].sort(key=lambda x: (_rank_key(x), int(x.get("popularity") or 0)),
                         reverse=True)
    all_cands = [c for src in order for c in (groups.get(src) or [])]
    all_cands.sort(key=lambda x: (_rank_key(x), int(x.get("popularity") or 0)), reverse=True)
    top = all_cands[0] if all_cands else None
    conf = float(top["score"]) if top else 0.0

    # 连第一个候选都够不上匹配门槛时（多半是「正片」「第1集」这种通用标题），
    # 只走第 1 轮就收手，别为了凑字段把 15 个候选全爬一遍
    max_rounds = MAX_ROUNDS if conf >= MIN_FILL_SCORE else 1
    seq = []
    for rnd in range(max_rounds):
        for src in order:
            lst = groups.get(src) or []
            if rnd < len(lst):
                seq.append(lst[rnd])
    # 全局最高分的候选放最前：它的专辑/年份/曲序/封面/歌词是一整套，
    # 先让它把字段填满，剩下的空缺才按 1、2、3 的顺序去别的源补，
    # 避免出现「专辑来自 A 版本、曲序来自 B 版本」这种自相矛盾的标签。
    if top is not None:
        seq = [c for c in seq if c is not top]
        seq.insert(0, top)

    def pick(name):
        """按换源顺序找第一个提供了该字段的候选。"""
        for c in seq:
            if float(c.get("score") or 0) < MIN_FILL_SCORE:
                continue
            v = _field_of(c, name)
            if v:
                return v, c
        return "", None

    # 歌名 / 歌手：用全局最高分的那个候选（置信度太低就保留用户输入）
    ok_top = bool(top) and conf >= MIN_FILL_SCORE
    meta_title = (top.get("title") if ok_top else "") or want_title
    meta_artist = (top.get("artist") if ok_top else "") or want_artist

    prov = {}
    values = {}
    for name in ("album", "year", "date") + _OPTIONAL_FIELDS:
        v, c = pick(name)
        if v:
            values[name] = str(v)
            prov[name] = c
    if album_hint and not values.get("album"):
        values["album"] = album_hint
    if not values.get("year") and values.get("date"):
        values["year"] = str(values["date"])[:4]
    if not values.get("date") and values.get("year"):
        values["date"] = str(values["year"])

    # 封面：谁有图就用谁，图下载失败继续换下一个源
    cover_bytes, cover_mime, cover_url = b"", "image/jpeg", ""
    for c in seq:
        if float(c.get("score") or 0) < MIN_FILL_SCORE:
            continue
        u = _field_of(c, "cover")
        if not u:
            continue
        b, m = _cover_bytes(u)
        if b:
            cover_bytes, cover_mime, cover_url = b, m, u
            prov["cover"] = c
            break

    # 歌词：同样按换源顺序取，最后兜底 LRCLIB
    lyrics, lyrics_plain = "", ""
    for c in seq:
        if float(c.get("score") or 0) < MIN_FILL_SCORE:
            continue
        lrc, plain = _lyrics_of(c, want_translation)
        if lrc:
            lyrics, lyrics_plain = lrc, plain
            prov["lyrics"] = c
            break
    if not lyrics:
        lrc, plain = lrclib_lyrics(meta_title, meta_artist, values.get("album", ""),
                                   duration or (top or {}).get("duration", 0))
        if lrc:
            lyrics, lyrics_plain = lrc, plain
            prov["lyrics"] = {"source": "lrclib"}

    have = {"album": bool(values.get("album")), "year": bool(values.get("year")),
            "cover": bool(cover_bytes), "lyrics": bool(lyrics)}
    missing = [f for f in REQUIRED_FIELDS if not have[f]]

    field_sources = {}
    for name, c in prov.items():
        field_sources[name] = SOURCE_LABELS.get(c.get("source"), str(c.get("source") or ""))
    used = []
    for name in ("album", "year", "track", "genre", "cover", "lyrics"):
        lb = field_sources.get(name)
        if lb and lb not in used:
            used.append(lb)

    if ok_top:
        src_label = SOURCE_LABELS.get(top.get("source"), top.get("source") or "")
    elif lyrics or cover_bytes:
        src_label = "部分匹配"
    else:
        src_label = "未匹配（仅用输入信息）"

    cands_out = []
    for c in all_cands[:6]:
        item = {k: v for k, v in c.items() if k != "score"}
        item["score"] = c.get("score", 0)
        item["source_label"] = SOURCE_LABELS.get(c.get("source"), c.get("source") or "")
        cands_out.append(item)

    meta = {
        "title": meta_title,
        "artist": meta_artist,
        "album": values.get("album", ""),
        "album_artist": meta_artist,
        "year": values.get("year", ""),
        "date": values.get("date", ""),
        "track": values.get("track", ""),
        "track_total": values.get("track_total", ""),
        "genre": values.get("genre", ""),
        "composer": values.get("composer", ""),
        "publisher": values.get("publisher", ""),
        "isrc": values.get("isrc", ""),
        "lyrics": lyrics,
        "lyrics_plain": lyrics_plain,
        "cover_bytes": cover_bytes,
        "cover_mime": cover_mime,
        "cover_url": cover_url,
        "source": src_label,
        "confidence": round(conf, 2),
        # 换源补全的结果：每个字段最后是由哪个源提供的
        "field_sources": field_sources,
        "fill_note": " / ".join(used),
        # 缺哪几个必需字段（缺任一 → 界面弹低置信度窗，让人工指定）
        "missing": missing,
        "missing_labels": [FIELD_LABELS.get(f, f) for f in missing],
        "incomplete": bool(missing),
        "candidates": cands_out,
    }
    return meta



def _keywords(title, artist):
    kws = []
    if title and artist:
        kws.append("%s %s" % (title, artist))
        kws.append("%s %s" % (artist, title))
    if title:
        kws.append(title)
    if artist and not title:
        kws.append(artist)
    # 去重
    seen, out = set(), []
    for k in kws:
        k = re.sub(r"\s+", " ", k).strip()
        if k and k not in seen:
            seen.add(k)
            out.append(k)
    return out[:3]


def fetch_cover_bytes(url):
    if not url:
        return b"", "image/jpeg"
    if "music.126.net" in url and "param=" not in url:
        url += "?param=800y800"
    return http_bytes(url)
