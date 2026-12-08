# -*- coding: utf-8 -*-
"""在线图源客户端（找新图）。

移植自原版绘藏 `app/sources.py`，只保留 NG 需要的部分：

  · 中文关键词 → booru tag：优先用分类器的 CHAR_ZH 反查（覆盖 381 个角色），
    系列名走内置表，纯英文原样透传
  · lolicon（Pixiv 图源）：支持中文关键词、画质最高、有 429 熔断保护
  · safebooru：SFW、稳定，英文 tag
  · 流式下载（.part 落盘再改名，断点安全）

只依赖标准库，不引入新包。
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36 HuiCangNG/1.0")

# 系列 / 通用维度词。角色名不在这里 —— 走 CHAR_ZH 反查，覆盖面大得多。
CN_SERIES = {
    "原神": "genshin_impact",
    "星穹铁道": "honkai:_star_rail",
    "崩坏星穹铁道": "honkai:_star_rail",
    "崩坏3": "honkai_impact_3rd",
    "崩坏": "honkai_(series)",
    "绝区零": "zenless_zone_zero",
    "明日方舟": "arknights",
    "蔚蓝档案": "blue_archive",
    "碧蓝航线": "azur_lane",
    "胜利女神": "goddess_of_victory",
    "初音": "hatsune_miku",
    "fate": "fate_(series)",
}

CN_MODIFIERS = {
    "横屏": "landscape", "横图": "landscape", "竖屏": "portrait",
    "壁纸": "wallpaper", "风景": "scenery", "黑白": "monochrome",
    "全身": "full_body", "半身": "upper_body",
}

# 别名 / 别称 —— 只收「确定对得上」的，宁缺毋滥。
# 猜错会搜到别的角色，比搜不到更糟。
CN_ALIAS = {
    "雷电影": "raiden_shogun",
    "冰之女皇": "signora_(genshin_impact)",
    "女士": "signora_(genshin_impact)",
    "黑塔": "herta_(honkai:_star_rail)",
    "大黑塔": "herta_(honkai:_star_rail)",
    "三月七": "march_7th_(honkai:_star_rail)",
}

# booru 站的这些词是元数据字段，拼进 tags 会返回空结果
BOORU_META_WORDS = {"landscape", "portrait", "wallpaper", "wide_image"}


class SourceError(Exception):
    pass


# --------------------------------------------------------------- 关键词转换
_ZH_TO_RAW: dict[str, str] | None = None
_ZH_LOCK = threading.Lock()


def _zh_map() -> dict[str, str]:
    """中文角色名 → booru tag（来自分类器的 CHAR_ZH，381 条）。"""
    global _ZH_TO_RAW
    if _ZH_TO_RAW is None:
        with _ZH_LOCK:
            if _ZH_TO_RAW is None:
                m: dict[str, str] = {}
                try:
                    from .wd3_batch import get_tagger
                    zh = getattr(get_tagger(), "CHAR_ZH", {}) or {}
                    for raw, cn in zh.items():
                        if cn and raw:
                            m.setdefault(str(cn).strip(), raw)
                except Exception:
                    pass
                _ZH_TO_RAW = m
    return _ZH_TO_RAW


def to_booru_tag(text: str) -> str:
    """把用户输入（可含中文）转成 booru 能用的 tag 串。"""
    zh = _zh_map()
    parts: list[str] = []
    for w in (text or "").split():
        if w in CN_ALIAS:
            parts.append(CN_ALIAS[w])
        elif w in CN_SERIES:
            parts.append(CN_SERIES[w])
        elif w in CN_MODIFIERS:
            tag = CN_MODIFIERS[w]
            if tag not in BOORU_META_WORDS:
                parts.append(tag)
        elif all(ord(c) < 128 for c in w):
            if w.lower() not in BOORU_META_WORDS:
                parts.append(w)
        elif w in zh:
            parts.append(zh[w])
        else:
            # 没直接命中：尝试用包含关系找（「胡桃酱」→ 胡桃）
            hit = next((v for k, v in zh.items() if k and k in w), None)
            if not hit:
                hit = next((v for k, v in CN_ALIAS.items() if k in w), None)
            if not hit:
                hit = next((v for k, v in CN_SERIES.items() if k in w), None)
            if hit:
                parts.append(hit)
    return " ".join(parts)


def keyword_hint(text: str) -> str:
    """给界面显示：这个词会用什么 tag 去搜。"""
    return to_booru_tag(text) or (text or "").strip()


# ------------------------------------------------------------------- 网络层
def _opener():
    proxies = urllib.request.getproxies()
    clean = {}
    for scheme in ("http", "https"):
        p = proxies.get(scheme)
        if p and "127.0.0.1" not in p:
            clean[scheme] = p
    return urllib.request.build_opener(
        urllib.request.ProxyHandler(clean) if clean else urllib.request.ProxyHandler({}))


_OPENER = None
_OPENER_LOCK = threading.Lock()


def _get_opener():
    global _OPENER
    if _OPENER is None:
        with _OPENER_LOCK:
            if _OPENER is None:
                _OPENER = _opener()
    return _OPENER


def _fetch(url: str, timeout: float = 20) -> tuple[bytes, str]:
    # 注意：不要加 Referer。lolicon 的 API 和 i.pixiv.re 图床对
    # Referer: pixiv.net 一律返回 403，实测只有裸 UA 能通。
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept": "*/*",
    })
    with _get_opener().open(req, timeout=timeout) as r:
        return r.read(), r.headers.get("Content-Type", "")


_LAST_CALL: dict[str, float] = {}
_THROTTLE_LOCK = threading.Lock()


def _throttle(name: str, min_interval: float = 1.0) -> None:
    with _THROTTLE_LOCK:
        now = time.time()
        wait = min_interval - (now - _LAST_CALL.get(name, 0))
        if wait > 0:
            time.sleep(wait)
        _LAST_CALL[name] = time.time()


# lolicon 熔断：命中 429 后冷却，继续硬撞只会延长封锁
_BLOCK = {"until": 0.0, "hits": 0}
_BLOCK_LOCK = threading.Lock()
COOLDOWN = 60


def _blocked() -> bool:
    with _BLOCK_LOCK:
        return _BLOCK["until"] > time.time()


def _trip() -> None:
    with _BLOCK_LOCK:
        _BLOCK["hits"] += 1
        # 60s 起步，连撞翻倍，最多 15 分钟：搜两个词就被封十分钟体验太差
        _BLOCK["until"] = time.time() + min(900, COOLDOWN * (2 ** (_BLOCK["hits"] - 1)))


def _reset() -> None:
    with _BLOCK_LOCK:
        if _BLOCK["hits"]:
            _BLOCK["hits"] = 0


def lolicon_status() -> dict:
    with _BLOCK_LOCK:
        left = int(max(0, _BLOCK["until"] - time.time()))
        return {"blocked": left > 0, "seconds_left": left, "hits": _BLOCK["hits"]}


# --------------------------------------------------------------- lolicon
def _kw_for_lolicon(keyword: str) -> str:
    """lolicon 用整串当 pixiv tag，带修饰词会搜不到，这里取主体词。"""
    kw = (keyword or "").strip()
    if not kw:
        return kw
    parts = kw.split()
    if len(parts) == 1:
        return parts[0]
    mods = set(CN_MODIFIERS) | {"landscape", "portrait", "wallpaper", "scenery"}
    core = [p for p in parts if p not in mods]
    return core[0] if core else parts[0]


def search_lolicon(keyword: str, limit: int = 20, orientation: str | None = None,
                   page: int = 1, r18: int = 0) -> list[dict]:
    if _blocked():
        with _BLOCK_LOCK:
            left = int(_BLOCK["until"] - time.time())
        raise SourceError(f"lolicon 限流冷却中，还需 {left} 秒")

    # lolicon 单页固定 20 条，翻页靠 page；一次请求取满 20 张（前端再按页累加）
    limit = max(1, min(20, limit))
    kw = _kw_for_lolicon(keyword)
    out: list[dict] = []
    seen: set = set()
    rounds = 1

    for r in range(rounds):
        if len(out) >= limit:
            break
        _throttle("lolicon", 1.0)
        # 注意 size 必须重复传参，urlencode 会合并同名字段
        qs = "&".join([
            "num=20", f"r18={r18}",
            "keyword=" + urllib.parse.quote(kw),
            "excludeAI=false", f"page={page + r}",
            "size=original", "size=small", "size=thumb",
        ])
        url = "https://api.lolicon.app/setu/v2?" + qs

        body = None
        last = None
        for attempt in range(2):
            try:
                body, _ = _fetch(url, timeout=20)
                break
            except urllib.error.HTTPError as e:
                last = e
                if e.code == 429:
                    _trip()
                break
            except Exception as e:
                last = e
                time.sleep(1.0 * (attempt + 1))
        if body is None:
            if out:
                break
            raise SourceError(f"lolicon 请求失败: {last}")
        _reset()

        try:
            d = json.loads(body.decode("utf-8", "replace"))
        except Exception:
            if out:
                break
            raise SourceError("lolicon 返回非 JSON")

        if d.get("error"):
            raise SourceError(f"lolicon 返回错误: {d['error']}")

        data = d.get("data") or []
        if not data:
            break

        for it in data:
            pid = it.get("pid")
            if pid in seen:
                continue
            urls = it.get("urls") or {}
            file_url = urls.get("original") or urls.get("regular") or ""
            if not file_url:
                continue
            w = int(it.get("width") or 0)
            h = int(it.get("height") or 0)
            if orientation == "landscape" and not (w > h):
                continue
            if orientation == "portrait" and not (h > w):
                continue
            seen.add(pid)
            tags = [str(t) for t in (it.get("tags") or [])][:24]
            small = urls.get("small") or urls.get("thumb") or file_url
            # pixiv.re 支持 c/1200x1200/ 取中图：看大图时不用拉十几 MB 的原图
            big = small.replace("/c/540x540_70/", "/c/1200x1200/")
            out.append({
                "source": "lolicon",
                "source_id": pid,
                "title": it.get("title") or "",
                "author": (it.get("author") or "").strip(),
                "author_id": it.get("uid"),
                "file_url": file_url,
                "preview_url": small,
                "big_url": big if big != small else file_url,
                "full_url": urls.get("regular") or file_url,
                "w": w, "h": h,
                "rating": "explicit" if r18 else "general",
                "score": int(it.get("bookmarkCount") or 0),
                "ai": bool(it.get("aiType")),      # AI 图排后面，观感差不少
                "tags": tags,
                "page_url": f"https://www.pixiv.net/artworks/{pid}" if pid else "",
            })
            if len(out) >= limit:
                break
    return out


# -------------------------------------------------------------- safebooru
def search_safebooru(tags: str, limit: int = 30, page: int = 1,
                     orientation: str | None = None) -> list[dict]:
    tag = tags if all(ord(c) < 128 for c in tags) else to_booru_tag(tags)
    if not tag:
        raise SourceError(f"「{tags}」没有对应的 booru tag，试试英文或换个词")

    limit = max(1, min(80, limit))
    _throttle("safebooru", 0.8)
    q = urllib.parse.urlencode({
        "page": "dapi", "s": "post", "q": "index", "json": "1",
        "limit": limit, "pid": max(1, page), "tags": tag,
    })
    url = "https://safebooru.org/index.php?" + q
    try:
        body, ctype = _fetch(url, timeout=20)
    except Exception as e:
        raise SourceError(f"safebooru 请求失败: {e}")

    if "json" not in ctype and not body.lstrip().startswith(b"["):
        raise SourceError("safebooru 返回非 JSON（可能被限流）")
    try:
        data = json.loads(body.decode("utf-8", "replace"))
    except Exception as e:
        raise SourceError(f"safebooru JSON 解析失败: {e}")
    if isinstance(data, dict):
        data = [data]

    out = []
    for raw in data:
        if not raw or not raw.get("file_url"):
            continue
        if (raw.get("rating") or "").lower() == "explicit":
            continue
        w = int(raw.get("width") or 0)
        h = int(raw.get("height") or 0)
        if w and h:
            if min(w, h) < 320:          # 小图放大到网格里糊得厉害，直接丢
                continue
            if orientation == "landscape" and not w > h:
                continue
            if orientation == "portrait" and not h > w:
                continue
        # 缩略图只有 150×250，铺到 210px 网格会糊；优先用 sample（~850px），
        # 由 /api/webthumb 统一压到目标宽度并缓存。
        preview = raw.get("sample_url") or raw.get("preview_url") or raw["file_url"]
        out.append({
            "source": "safebooru",
            "source_id": raw.get("id"),
            "title": "",
            "author": "",
            "author_id": None,
            "file_url": raw["file_url"],
            "preview_url": preview,
            "full_url": raw.get("sample_url") or raw["file_url"],
            "w": w,
            "h": h,
            "rating": raw.get("rating") or "general",
            "score": int(raw.get("score") or 0),
            "tags": [t for t in (raw.get("tags") or "").split()][:24],
            "page_url": f"https://safebooru.org/index.php?page=post&s=view&id={raw.get('id')}",
        })
    return out


# ---------------------------------------------------------------- 聚合搜索
# 同一关键词短时间内重复搜（切画幅、翻回来）直接复用，少打接口就不容易被 429
_CACHE: dict[tuple, tuple[float, list, dict, dict]] = {}
_CACHE_LOCK = threading.Lock()
_CACHE_TTL = 90


def search_all(keyword: str, per: int = 30, orientation: str | None = None,
               page: int = 1) -> tuple[list[dict], dict, dict]:
    """并发搜两个源，按来源交叉排列，避免总是同一站点的图。

    每页每源自取 ``per`` 条（lolicon 单页上限 20），返回 ``per*2`` 以内的合集；
    翻页时两源用同一个 page，不会漏图也不会重复。
    """
    kw = (keyword or "").strip()
    if not kw:
        raise SourceError("请输入关键词，例如 胡桃 / 流萤 / firefly")

    per = max(6, min(80, int(per or 30)))
    key = (kw.lower(), per, orientation or "", int(page))
    now = time.time()
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit and hit[0] > now:
            return [dict(x) for x in hit[1]], dict(hit[2]), dict(hit[3])

    buckets: dict[str, list] = {}
    errors: dict[str, str] = {}

    def run(name: str, fn) -> None:
        try:
            arr = fn()
            # 同页内先排好序：先看到质量高的，观感差别很大
            # Pixiv 没有热度字段，用「非 AI + 分辨率」当质量代理
            if name == "lolicon":
                arr.sort(key=lambda x: (1 if x.get("ai") else 0,
                                        -(int(x.get("w") or 0) * int(x.get("h") or 0))))
            else:
                arr.sort(key=lambda x: -(x.get("score") or 0))
            buckets[name] = arr
        except Exception as e:
            errors[name] = str(e)[:120]
            buckets[name] = []

    threads = [
        threading.Thread(target=run, args=("lolicon",
                                           lambda: search_lolicon(kw, limit=min(20, per),
                                                                  orientation=orientation,
                                                                  page=page))),
        threading.Thread(target=run, args=("safebooru",
                                           lambda: search_safebooru(kw, limit=per,
                                                                    page=page,
                                                                    orientation=orientation))),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=40)

    for name in ("lolicon", "safebooru"):
        buckets.setdefault(name, [])

    mixed: list[dict] = []
    idx = 0
    order = ["lolicon", "safebooru"]
    while True:
        added = False
        for s in order:
            arr = buckets[s]
            if idx < len(arr):
                mixed.append(arr[idx])
                added = True
        if not added:
            break
        idx += 1

    counts = {k: len(v) for k, v in buckets.items()}
    has_more = counts.get("safebooru", 0) >= per or counts.get("lolicon", 0) >= min(20, per)
    meta = {"counts": counts, "has_more": has_more, "page": page, "per": per}

    with _CACHE_LOCK:
        if len(_CACHE) > 200:
            for k in [k for k, v in _CACHE.items() if v[0] <= now][:100]:
                _CACHE.pop(k, None)
        _CACHE[key] = (now + _CACHE_TTL, [dict(x) for x in mixed], dict(errors), dict(meta))

    return mixed, errors, meta


# ------------------------------------------------------------------- 下载
def _filename(post: dict, url: str) -> str:
    ext = os.path.splitext(urllib.parse.urlparse(url).path)[1].lower() or ".jpg"
    if ext not in (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"):
        ext = ".jpg"
    src = post.get("source") or "web"
    sid = post.get("source_id") or hashlib.md5(url.encode()).hexdigest()[:10]
    return f"{src}_{sid}{ext}"


def download(post: dict, dest_dir: str, timeout: float = 90) -> tuple[str, bool]:
    """下载单张图，返回 (路径, 是否跳过)。先写 .part 再改名，避免半截文件。"""
    url = post.get("file_url") or ""
    if not url:
        raise SourceError("缺少下载地址")
    os.makedirs(dest_dir, exist_ok=True)
    dest = os.path.join(dest_dir, _filename(post, url))
    if os.path.exists(dest) and os.path.getsize(dest) > 1024:
        return dest, True

    tmp = dest + ".part"
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    try:
        with _get_opener().open(req, timeout=timeout) as r, open(tmp, "wb") as f:
            while True:
                chunk = r.read(256 * 1024)
                if not chunk:
                    break
                f.write(chunk)
    except Exception as e:
        try:
            os.path.exists(tmp) and os.remove(tmp)
        except Exception:
            pass
        raise SourceError(f"下载失败: {str(e)[:100]}")

    if os.path.getsize(tmp) < 1024:
        try:
            os.remove(tmp)
        except Exception:
            pass
        raise SourceError("下载的文件过小，可能已失效")
    os.replace(tmp, dest)
    return dest, False


def download_many(posts: list[dict], dest_dir: str,
                  on_progress=None, workers: int = 4) -> list[dict]:
    """并发下载（Pixiv 图床单连接慢，4 路并发能快 3 倍左右）。"""
    from concurrent.futures import ThreadPoolExecutor

    results: list[dict | None] = [None] * len(posts)
    done = 0
    lock = threading.Lock()

    def one(i: int, post: dict) -> None:
        nonlocal done
        try:
            dest, skipped = download(post, dest_dir)
            r = {"ok": True, "path": dest, "skipped": skipped,
                 "source": post.get("source"), "source_id": post.get("source_id")}
        except Exception as e:
            r = {"ok": False, "error": str(e)[:120],
                 "source": post.get("source"), "source_id": post.get("source_id")}
        with lock:
            results[i] = r
            done += 1
            if on_progress:
                on_progress(done, len(posts), r)

    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(posts) or 1))) as ex:
        list(ex.map(lambda a: one(*a), enumerate(posts)))
    return [r or {"ok": False, "error": "未执行"} for r in results]
