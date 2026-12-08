"""FastAPI 应用：路由、认证中间件、错误处理、健康检查、优雅关闭。"""
from __future__ import annotations

import json
import os
import threading
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from ..core import auth, db
from ..core.config import STATIC_DIR, settings
from ..core.errors import AppError
from ..core.logging import get_logger, new_request_id, request_id, setup_logging

log = get_logger("api")


def lower_priority() -> None:
    """把进程降到「低于正常」优先级。

    扫描/推理本来就该跑满，但跑到满会拖慢前台程序（网页、视频都卡）。
    降到 below-normal 后，系统照样优先照顾用户正在用的窗口，
    代价只是后台扫描慢一点——这正是我们要的取舍。
    """
    if os.name != "nt":
        try:
            os.nice(10)
        except Exception:
            pass
        return
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        # BELOW_NORMAL_PRIORITY_CLASS
        k32.SetPriorityClass(k32.GetCurrentProcess(), 0x00004000)
    except Exception:
        pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    setup_logging()
    settings.validate()
    if settings.nice:
        lower_priority()
    db.init_db()
    auth.get_cfg()  # 触发首次密码初始化

    # 后台预热模型：不阻塞启动，但页面打开时 AI 状态通常已就绪。
    # 失败不影响服务（扫描时仍会按需重试加载）。
    # 默认不预热：模型一旦加载会常驻几百 MB 内存 + 1.7GB 显存，
    # 只浏览图库时完全用不上，改成第一次识别时按需加载更划算。
    import threading

    def _warmup() -> None:
        try:
            from ..ai.engine import engine
            s = engine.load()
            log.info("模型预热完成 clf=%s wd3=%s", s.get("clf"), s.get("wd3"))
        except Exception as e:
            log.warning("模型预热失败（扫描时会重试）: %s", e)

    if os.environ.get("HC_WARMUP", "0") == "1":
        threading.Thread(target=_warmup, daemon=True, name="ai-warmup").start()

    # 自动监控：每隔几分钟检查图库文件夹，有新图/改动就增量扫描。
    # 原版有这个能力（丢新图不用手动扫），NG 之前缺，这里补齐。
    def _watch() -> None:
        import time as _t
        from ..core import scanner
        skip = {"thumbs", "trash", "data", "__pycache__", "wallpaper_now", "webview2-data"}
        try:
            interval = int(db.get_setting("watch_interval", "0") or 0)
        except Exception:
            interval = 0
        # 默认不做自动扫描：只有用户点「扫描」才跑。
        # 旧默认是每 3 分钟自检并在发现新图时开扫，
        # 结果就是「刚打开界面，后台就开始吃满 CPU」。
        if interval <= 0:
            return
        while True:
            _t.sleep(max(120, interval))
            try:
                folders = json.loads(db.get_setting("folders", "[]") or "[]")
                if not folders or scanner.state.running:
                    continue
                with db.connect() as conn:
                    known = {
                        r["path"]: (r["size"], r["mtime"])
                        for r in conn.execute(
                            "SELECT path,size,mtime FROM images WHERE deleted=0"
                        )
                    }
                changed = 0
                # 用 scandir 而不是 walk+stat：目录项自带大小/时间，
                # 少掉 4 万多次系统调用（旧实现每 3 分钟把全库 stat 一遍，
                # 即使只改了一张图也要跑满整轮）。
                for root in folders:
                    if not os.path.isdir(root):
                        continue
                    stack = [root]
                    while stack and changed < 20:
                        cur = stack.pop()
                        try:
                            with os.scandir(cur) as it:
                                for e in it:
                                    if changed >= 20:
                                        break
                                    if e.is_dir(follow_symlinks=False):
                                        if (not e.name.startswith(".")
                                                and e.name.lower() not in skip):
                                            stack.append(e.path)
                                        continue
                                    if os.path.splitext(e.name)[1].lower() not in scanner.EXTS:
                                        continue
                                    full = os.path.normpath(os.path.abspath(e.path))
                                    hit = known.get(full)
                                    if hit is None:
                                        changed += 1
                                        continue
                                    try:
                                        st = e.stat()
                                    except OSError:
                                        continue
                                    if (int(st.st_size) != int(hit[0])
                                            or abs(float(st.st_mtime) - float(hit[1])) > 1):
                                        changed += 1
                        except OSError:
                            continue
                if changed:
                    log.info("自动监控：发现 %d 张新图/改动，开始增量扫描", changed)
                    scanner.start_scan(folders, force=False, resume=False)
            except Exception as e:
                log.warning("自动监控出错（不影响使用）: %s", e)

    try:
        _wi = int(db.get_setting("watch_interval", "0") or 0)
    except Exception:
        _wi = 0
    if _wi > 0:
        threading.Thread(target=_watch, daemon=True, name="auto-watch").start()

    log.info("服务启动 host=%s port=%s remote=%s", settings.host, settings.port, settings.allow_remote)
    yield
    log.info("服务关闭")


app = FastAPI(title="绘藏 NG", version="1.0.0", lifespan=lifespan)

# 静态资源
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.middleware("http")
async def ctx_and_auth(request: Request, call_next):
    rid = new_request_id()
    token = request_id.set(rid)
    t0 = time.time()
    path = request.url.path

    # 白名单：登录、健康检查、静态资源、首页
    public = path in ("/", "/login", "/api/login", "/api/health", "/api/ready") \
        or path.startswith("/static/")
    status_code = 500
    try:
        if not public and path.startswith("/api/"):
            auth.authorize(auth.cookie_value(request.headers.get("cookie")),
                           auth.client_ip(request))
        response = await call_next(request)
        status_code = response.status_code
        return response
    except AppError as e:
        status_code = e.status
        return JSONResponse(e.to_dict(), status_code=e.status)
    except Exception as e:
        log.exception("未捕获异常: %s", e)
        return JSONResponse({"error": {"code": "INTERNAL", "message": "服务器内部错误"}},
                            status_code=500)
    finally:
        request_id.reset(token)
        log.info("req", extra={
            "path": path, "method": request.method,
            "status": status_code,
            "ms": round((time.time() - t0) * 1000, 1),
            "ip": auth.client_ip(request),
        })


@app.exception_handler(AppError)
async def app_error_handler(request: Request, exc: AppError):
    return JSONResponse(exc.to_dict(), status_code=exc.status)


@app.get("/api/health")
def health():
    return {"ok": True, "ts": time.time()}


@app.get("/api/ready")
def ready():
    return {"ready": True, "db": settings.db_path.exists()}


@app.post("/api/login")
async def login(request: Request):
    body = await _json(request)
    user = body.get("username", "root")
    pw = body.get("password", "")
    token = auth.login(str(user), str(pw), auth.client_ip(request))
    resp = JSONResponse({"ok": True})
    resp.set_cookie(auth.COOKIE_NAME, token, max_age=settings.session_ttl,
                    httponly=True, samesite="lax",
                    secure=request.url.scheme == "https")
    return resp


@app.post("/api/logout")
def logout():
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(auth.COOKIE_NAME)
    return resp


@app.get("/api/session")
def session(request: Request):
    return {
        "authenticated": True,
        "local": auth.is_local(auth.client_ip(request)),
        "remote_allowed": settings.allow_remote,
    }


@app.get("/api/status")
def status():
    from ..core import scanner
    return scanner.state.as_dict()


@app.get("/api/folders")
def get_folders():
    return {"folders": json.loads(db.get_setting("folders", "[]"))}


@app.post("/api/folders")
async def set_folders(request: Request):
    body = await _json(request)
    folders = body.get("folders", [])
    if not isinstance(folders, list):
        from ..core.errors import ValidationError
        raise ValidationError("folders 必须是数组")
    import json as _json_mod
    db.set_setting("folders", _json_mod.dumps(folders, ensure_ascii=False))
    return {"ok": True, "folders": folders}


@app.post("/api/scan")
async def scan(request: Request):
    from ..core import scanner
    from ..core.errors import ScanBusy
    body = await _json(request) if request.headers.get("content-length", "0") != "0" else {}
    folders = body.get("folders") or json.loads(db.get_setting("folders", "[]"))
    if not folders:
        from ..core.errors import ValidationError
        raise ValidationError("请先配置图库文件夹")
    force = bool(body.get("force", False))
    resume = bool(body.get("resume", True))
    if not scanner.start_scan(folders, force=force, resume=resume):
        raise ScanBusy()
    return {"ok": True, "started": True}


@app.post("/api/scan/cancel")
def scan_cancel():
    from ..core import scanner
    scanner.cancel()
    return {"ok": True}


@app.get("/api/scan/resume_info")
def scan_resume_info():
    from ..core import scanner
    import json as _j
    raw = db.get_setting(scanner.RESUME_KEY, "")
    if not raw:
        return {"pending": False, "left": 0}
    try:
        d = _j.loads(raw)
        done = int(d.get("done", 0) or 0)
        total = int(d.get("total", 0) or 0)
        left = max(0, total - done)
        return {"pending": left > 0, "left": left, "done": done, "total": total}
    except Exception:
        return {"pending": False, "left": 0}


@app.get("/api/images")
def images(page: int = 1, per_page: int = 60, q: str = "", char: str = "",
           tag: str = "", ori: str = "", sort: str = "added"):
    """分页图库查询。过滤下推到 SQL，不在应用层全表捞。"""
    per_page = min(200, max(1, per_page))
    page = max(1, page)
    where = ["deleted=0"]
    args: list = []
    if tag:
        # 精确匹配一个标签段（如 类型:兔女郎）。段的边界靠两侧空格，
        # 值里本身含空格的标签（旧版 特征:long hair）退化为子串匹配。
        if " " in tag:
            where.append("tags LIKE ?")
            args.append(f"%{tag}%")
        else:
            where.append("(' '||tags||' ') LIKE ?")
            args.append(f"% {tag} %")
    if q:
        # 中文搜索词先反查成英文标签（tags 存英文），让「少女」也能搜到 1girl
        terms = [q]
        try:
            from ..ai.tag_zh import to_raw
            terms += to_raw(q)
        except Exception:
            pass
        terms = list(dict.fromkeys(terms))  # 去重保序
        clauses = ["name LIKE ?", "tags LIKE ?", "folder LIKE ?"]
        args += [f"%{q}%"] * 3
        for t in terms[1:]:
            clauses.append("tags LIKE ?")
            args.append(f"%{t}%")
        where.append("(" + " OR ".join(clauses) + ")")
    if char:
        where.append("char=?")
        args.append(char)
    if ori == "h":
        where.append("w>h")          # 横屏：适合做壁纸
    elif ori == "v":
        where.append("h>w")          # 竖屏：手机壁纸/立绘
    elif ori == "s":
        where.append("w=h")
    order = {
        "added": "added DESC", "rating": "rating DESC",
        "name": "name ASC", "char": "char ASC",
    }.get(sort, "added DESC")
    wsql = " AND ".join(where)
    with db.connect() as conn:
        total = conn.execute(f"SELECT COUNT(*) c FROM images WHERE {wsql}", args).fetchone()["c"]
        rows = conn.execute(
            f"SELECT * FROM images WHERE {wsql} ORDER BY {order} LIMIT ? OFFSET ?",
            args + [per_page, (page - 1) * per_page],
        ).fetchall()
    return {
        "total": total, "page": page, "per_page": per_page,
        "items": [db.image_dict(r) for r in rows],
    }


@app.get("/api/stats")
def stats():
    from ..core import scanner
    with db.connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) c, COALESCE(SUM(size),0) s FROM images WHERE deleted=0"
        ).fetchone()
        chars = conn.execute(
            "SELECT char, COUNT(*) n FROM images WHERE deleted=0 AND char<>'' "
            "GROUP BY char ORDER BY n DESC LIMIT 12"
        ).fetchall()
    return {
        "images": row["c"], "bytes": row["s"],
        "chars": [dict(c) for c in chars],
        "scan": scanner.state.as_dict(),
    }


_TAG_CACHE: dict[str, tuple] = {}


@app.get("/api/orient")
def orient_counts():
    """横屏/竖屏数量，供侧栏筛选 chip 显示。"""
    with db.connect() as conn:
        h = conn.execute("SELECT COUNT(*) c FROM images WHERE deleted=0 AND w>h").fetchone()["c"]
        v = conn.execute("SELECT COUNT(*) c FROM images WHERE deleted=0 AND h>w").fetchone()["c"]
    return {"h": h, "v": v}


@app.get("/api/tags")
def tag_values(prefix: str = "类型", limit: int = 40):
    """某一类标签的取值统计（类型/分级/特征…），带 60 秒缓存。

    原版的「二级标签」就是 类型:横版壁纸 / 类型:兔女郎 这些，迁移时数据都在，
    只是界面没展示。这里按数量倒序给出，用于侧栏 chip。

    prefix 支持逗号分隔多个前缀（如 类型,分级），把分级并进分类区一起返回：
    分组顺序按 prefix 传入顺序，组内按数量倒序，这样 38 个分类不会被打散。
    """
    import time as _t
    from collections import Counter

    prefixes = [p.strip() for p in prefix.split(",") if p.strip()] or ["类型"]
    key = ",".join(prefixes)
    hit = _TAG_CACHE.get(key)
    now = _t.time()
    if not hit or now - hit[0] > 60:
        cnt: Counter = Counter()
        marks = [p + ":" for p in prefixes]
        where = " OR ".join(["tags LIKE ?"] * len(marks))
        with db.connect() as conn:
            rows = conn.execute(
                f"SELECT tags FROM images WHERE deleted=0 AND ({where})",
                tuple(f"%{m}%" for m in marks),
            ).fetchall()
        for r in rows:
            for seg in (r["tags"] or "").split():
                for pf, m in zip(prefixes, marks):
                    if seg.startswith(m):
                        cnt[(pf, seg[len(m):])] += 1
                        break
        order = {p: i for i, p in enumerate(prefixes)}
        items = []
        for (pf, val), n in sorted(cnt.items(), key=lambda kv: (order[kv[0][0]], -kv[1])):
            label = val
            if pf == "特征":
                try:
                    from ..ai.tag_zh import zh_with_raw
                    label = zh_with_raw(val)
                except Exception:
                    label = val
            items.append({"v": val, "n": n, "label": label,
                          "full": f"{pf}:{val}", "group": pf})
        hit = (now, items)
        _TAG_CACHE[key] = hit
    items = hit[1]
    return {"prefix": prefix, "total": len(items), "items": items[: max(1, min(limit, 200))]}


@app.get("/api/chars")
def chars(q: str = "", limit: int = 60):
    """角色列表：支持搜索，默认按图数排序。图库有 600+ 角色，只给 Top12 不够用。"""
    with db.connect() as conn:
        if q:
            total = conn.execute(
                "SELECT COUNT(DISTINCT char) c FROM images WHERE deleted=0 AND char<>'' "
                "AND (char LIKE ? OR tags LIKE ?)",
                (f"%{q}%", f"%{q}%"),
            ).fetchone()["c"]
        else:
            total = conn.execute(
                "SELECT COUNT(DISTINCT char) c FROM images WHERE deleted=0 AND char<>''"
            ).fetchone()["c"]
        if q:
            rows = conn.execute(
                "SELECT char, COUNT(*) n FROM images WHERE deleted=0 AND char<>'' "
                "AND (char LIKE ? OR tags LIKE ?) GROUP BY char ORDER BY n DESC LIMIT ?",
                (f"%{q}%", f"%{q}%", max(1, min(limit, 300))),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT char, COUNT(*) n FROM images WHERE deleted=0 AND char<>'' "
                "GROUP BY char ORDER BY n DESC LIMIT ?",
                (max(1, min(limit, 300)),),
            ).fetchall()
    return {"total": total, "items": [dict(r) for r in rows]}


@app.get("/api/ai/status")
def ai_status():
    from ..ai.engine import engine
    return engine.stats()


# ------------------------------------------------------- 找新图（在线图源）
def _owned_ids() -> set[str]:
    """图库里已有图的 ``source:source_id``（下载时文件名就带这个）。"""
    ids: set[str] = set()
    try:
        with db.connect() as conn:
            rows = conn.execute(
                "SELECT name FROM images WHERE name LIKE 'lolicon_%' OR name LIKE 'safebooru_%'"
            ).fetchall()
        for r in rows:
            base = os.path.splitext(r["name"] or "")[0]
            if "_" in base:
                src, _, sid = base.partition("_")
                ids.add(f"{src}:{sid}")
    except Exception:
        pass
    return ids


def _websearch_dest(char: str) -> str:
    """下载落点：角色库里有这个目录就存进去（文件夹名=100% 正确角色），
    否则落散图区（走 wd3 标签，不硬贴角色）。"""
    try:
        roots = json.loads(db.get_setting("folders", "[]")) or []
    except Exception:
        roots = []
    lib = next((r for r in roots if "所有角色合并库" in r), None)
    scatter = next((r for r in roots if "识别不了" in r), None)
    if char and lib and os.path.isdir(os.path.join(lib, char)):
        return os.path.join(lib, char)
    return scatter or (roots[0] if roots else os.path.join(str(settings.db_path.parent), "downloads"))


@app.get("/api/websearch")
def websearch(q: str = "", page: int = 1, per: int = 30, ori: str = "",
              limit: int = 0):
    """在线搜图（只搜不下载）：lolicon=Pixiv 图源，safebooru=英文 tag 图源。"""
    from ..ai import sources
    from ..core.errors import ValidationError

    q = (q or "").strip()
    if not q:
        raise ValidationError("请输入角色名或关键词，例如 胡桃 / 流萤 / firefly")
    # limit 是旧参数，保留兼容
    per = max(6, min(80, int(per or limit or 30)))
    page = max(1, min(60, int(page or 1)))
    orientation = {"h": "landscape", "v": "portrait"}.get(ori) or None
    try:
        items, errors, meta = sources.search_all(q, per=per, orientation=orientation,
                                                 page=page)
    except sources.SourceError as e:
        raise ValidationError(str(e))

    owned = _owned_ids()
    for it in items:
        it["owned"] = f'{it.get("source")}:{it.get("source_id")}' in owned

    return {
        "keyword": q,
        "tag": sources.keyword_hint(q),
        "dest": _websearch_dest(q),
        "items": items,
        "errors": errors,
        "page": page,
        "per": per,
        "counts": meta.get("counts", {}),
        "has_more": bool(meta.get("has_more")),
        "lolicon": sources.lolicon_status(),
    }


_THUMB_CACHE: dict = {}
_THUMB_LOCK = threading.Lock()
_THUMB_MAX = 900


@app.get("/api/webthumb")
def webthumb(u: str = "", f: str = "", w: int = 480):
    """在线图缩略图代理。

    图站对 Referer/UA 有要求，浏览器直连常被 403；统一由后端取一次，
    顺便压到目标宽度（原图动辄几 MB，直接塞给网格又慢又糊），并缓存在内存。
    f 是备用地址：sample 挂了就回落到缩略图，尽量减少「一片黑」。
    """
    import io
    import urllib.parse

    from fastapi.responses import Response
    from PIL import Image

    from ..ai import sources
    from ..core.errors import NotFound, ValidationError

    allowed = ("pixiv.re", "safebooru.org", "donmai.us", "lolicon.app")

    def ok(url: str) -> bool:
        if not url.startswith(("http://", "https://")):
            return False
        host = (urllib.parse.urlparse(url).hostname or "").lower()
        return any(host == d or host.endswith("." + d) for d in allowed)

    if not ok(u):
        raise ValidationError("非法地址")

    width = max(160, min(1800, int(w or 480)))
    key = f"{width}|{u}"
    with _THUMB_LOCK:
        hit = _THUMB_CACHE.get(key)
    if hit:
        return Response(hit[0], media_type=hit[1],
                        headers={"Cache-Control": "public, max-age=604800"})

    body = b""
    ctype = ""
    for url in [u] + ([f] if f and f != u and ok(f) else []):
        try:
            body, ctype = sources._fetch(url, timeout=22)
            if body:
                break
        except Exception:
            body = b""
    if not body:
        raise NotFound()

    if "gif" in (ctype or "").lower():
        payload, media = body, ctype
    else:
        try:
            with Image.open(io.BytesIO(body)) as im:
                im = im.convert("RGB")
                if im.width > width:
                    im.thumbnail((width, width * 3), Image.LANCZOS)
                buf = io.BytesIO()
                im.save(buf, format="JPEG", quality=82, optimize=True)
                payload, media = buf.getvalue(), "image/jpeg"
        except Exception:
            payload, media = body, ctype or "image/jpeg"

    with _THUMB_LOCK:
        _THUMB_CACHE[key] = (payload, media)
        while len(_THUMB_CACHE) > _THUMB_MAX:
            try:
                _THUMB_CACHE.pop(next(iter(_THUMB_CACHE)))
            except Exception:
                break

    return Response(payload, media_type=media,
                    headers={"Cache-Control": "public, max-age=604800"})


@app.post("/api/websearch/save")
async def websearch_save(request: Request):
    """把选中的在线图下载进图库并立即识别入库。

    一次最多 12 张：lolicon 是 Pixiv 原图（几 MB），批量太大前端会等太久，
    前端按批循环调用即可。
    """
    from ..ai import sources
    from ..core import scanner
    from ..core.errors import ValidationError

    body = await _json(request)
    items = body.get("items") or []
    char = (body.get("char") or "").strip()
    if not items:
        raise ValidationError("没有选中任何图片")
    items = items[:12]

    dest = _websearch_dest(char)

    # 下载 + 识别都是阻塞操作（可能几十秒），必须丢到线程池，
    # 否则 async 路由会卡死事件循环，整个界面（含轮询）都无响应。
    from starlette.concurrency import run_in_threadpool

    def work():
        res = sources.download_many(items, dest)
        paths = [r["path"] for r in res if r.get("ok") and r.get("path")]
        indexed = scanner.scan_files(paths, force=True) if paths else {
            "ok": 0, "failed": 0, "skipped": 0}
        return res, paths, indexed

    res, paths, indexed = await run_in_threadpool(work)

    return {
        "ok": True,
        "dest": dest,
        "downloaded": len(paths),
        "failed": sum(1 for r in res if not r.get("ok")),
        "indexed": indexed,
        "errors": [r.get("error") for r in res if not r.get("ok")][:4],
    }


@app.get("/api/thumbs/{image_id}")
def thumb(image_id: int):
    """缩略图按需生成（原件预生成 1.5 万张，这里省磁盘）。"""
    from PIL import Image
    from io import BytesIO
    from fastapi.responses import Response
    with db.connect() as conn:
        row = conn.execute("SELECT path FROM images WHERE id=?", (image_id,)).fetchone()
    if not row:
        from ..core.errors import NotFound
        raise NotFound()
    try:
        with Image.open(row["path"]) as im:
            im = im.convert("RGB")
            im.thumbnail((420, 420), Image.LANCZOS)
            buf = BytesIO()
            im.save(buf, format="JPEG", quality=78)
        return Response(buf.getvalue(), media_type="image/jpeg",
                        headers={"Cache-Control": "public, max-age=86400"})
    except Exception:
        from ..core.errors import NotFound
        raise NotFound()


@app.get("/api/file/{image_id}")
def original_file(image_id: int):
    """原图：灯箱全屏/新窗口打开用。"""
    from fastapi.responses import FileResponse
    from ..core.errors import NotFound
    with db.connect() as conn:
        row = conn.execute("SELECT path FROM images WHERE id=?", (image_id,)).fetchone()
    if not row or not os.path.isfile(row["path"]):
        raise NotFound()
    return FileResponse(row["path"])


@app.get("/api/wallpaper")
def wallpaper_status():
    from ..core import wallpaper
    return wallpaper.status()


@app.post("/api/wallpaper")
async def wallpaper_set(request: Request):
    from ..core import wallpaper
    from ..core.errors import ValidationError
    body = await _json(request) if request.headers.get("content-length", "0") != "0" else {}
    if body.get("restore"):
        ok = wallpaper.restore()
        return {"ok": ok, "restored": True}
    image_id = body.get("id")
    if image_id:
        with db.connect() as conn:
            row = conn.execute("SELECT path FROM images WHERE id=?", (int(image_id),)).fetchone()
        if not row:
            raise ValidationError("图片不存在")
        target = row["path"]
    else:
        target = wallpaper.pick_random()
        if not target:
            raise ValidationError("图库里还没有可用的图片")
    ok = wallpaper.set_wallpaper(target)
    return {"ok": ok, "path": target}


# ------------------------------------------------------------- 重复图清理
@app.get("/api/dupes")
def dupes_scan(mode: str = "all", limit: int = 200, offset: int = 0):
    """查重（只读）。dhash 完全相同即同画面，分「字节级重复」和「同画面不同分辨率」两类。"""
    from ..core import dupes
    from ..core.errors import ValidationError
    if mode not in ("all", "exact", "visual"):
        raise ValidationError("mode 只能是 all / exact / visual")
    return dupes.scan(mode=mode, limit=max(1, min(600, limit)), offset=max(0, offset))


@app.post("/api/dupes/trash")
async def dupes_trash(request: Request):
    """把选中的图移进回收站（不是删除），可整批还原。"""
    from ..core import dupes
    from ..core.errors import ValidationError
    body = await _json(request) if request.headers.get("content-length", "0") != "0" else {}
    ids = body.get("ids") or []
    if not isinstance(ids, list) or not ids:
        raise ValidationError("请先勾选要清理的图")
    return dupes.trash(ids, note=str(body.get("note") or ""))


@app.get("/api/dupes/trash")
def dupes_trash_list(limit: int = 20):
    from ..core import dupes
    return {"batches": dupes.trash_list(limit=max(1, min(100, limit)))}


@app.post("/api/dupes/restore")
async def dupes_restore(request: Request):
    from ..core import dupes
    from ..core.errors import ValidationError
    body = await _json(request) if request.headers.get("content-length", "0") != "0" else {}
    batch = str(body.get("batch") or "").strip()
    if not batch:
        raise ValidationError("缺少批次号")
    return dupes.restore(batch)


@app.get("/api/audit/pending")
def audit_pending():
    """还有多少张角色标着「待确认」。"""
    from ..ai import audit
    return {"count": audit.pending_count()}


@app.post("/api/audit/check")
async def audit_check(request: Request):
    """用 AI 复核某个角色标签，只出清单不改库（可能要跑几分钟）。"""
    from starlette.concurrency import run_in_threadpool
    from ..ai import audit
    from ..core import scanner
    from ..core.errors import ValidationError
    body = await _json(request) if request.headers.get("content-length", "0") != "0" else {}
    char = str(body.get("char") or "").strip()
    if not char:
        raise ValidationError("缺少角色名")
    if scanner.state.running:
        raise ValidationError("正在扫描入库，等它跑完再校对（避免抢显卡）")
    return await run_in_threadpool(audit.check, char)


@app.post("/api/audit/fix")
async def audit_fix(request: Request):
    """按复核结论改写角色（AI 给的名字），标签同步替换。"""
    from starlette.concurrency import run_in_threadpool
    from ..ai import audit
    from ..core.errors import ValidationError
    body = await _json(request) if request.headers.get("content-length", "0") != "0" else {}
    char = str(body.get("char") or "").strip()
    ids = body.get("ids") or []
    if not char or not isinstance(ids, list) or not ids:
        raise ValidationError("缺少角色名或勾选项")
    n = await run_in_threadpool(audit.fix, char, [int(i) for i in ids])
    return {"updated": n}


@app.post("/api/audit/mark")
async def audit_mark(request: Request):
    """只打标记不动角色：置信度降到 0.5，界面标黄待你确认。"""
    from ..ai import audit
    from ..core.errors import ValidationError
    body = await _json(request) if request.headers.get("content-length", "0") != "0" else {}
    char = str(body.get("char") or "").strip()
    ids = body.get("ids") or []
    if not char or not isinstance(ids, list) or not ids:
        raise ValidationError("缺少角色名或勾选项")
    return {"marked": audit.mark(char, [int(i) for i in ids])}


@app.get("/{full_path:path}")
def spa(full_path: str):
    """SPA 回退：未匹配的路由返回首页。"""
    return FileResponse(STATIC_DIR / "index.html")


async def _json(request: Request) -> dict:
    try:
        body = await request.json()
        return body if isinstance(body, dict) else {}
    except Exception:
        return {}
