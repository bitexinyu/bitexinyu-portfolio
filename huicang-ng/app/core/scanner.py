"""扫描引擎：增量预筛 + 批量识别 + 批量落库 + 断点续扫。

相对原件 server.py:scan_loop 的改进：
1. 指纹预筛：先比对 (mtime,size)，未变化的图完全不进 AI 管线 —— 原件是
   每张都重新 detect_tags + 分类器 + wd3 + 哈希，49022 张反复算。
2. 批量识别：收集一批后统一送 engine.recognize()，GPU/ONNX 都是批量。
3. 批量落库：一批一次 executemany + 单事务 —— 原件每张一次 DB_LOCK 查询。
4. 断点续扫：进度落 settings，重启接着扫（原件有 resume 但写得很重）。

单张图片元信息（尺寸/dHash/特征）仍需逐张，但用线程池并行解码。
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

from . import db
from .config import settings
from .logging import get_logger

log = get_logger("scanner")

EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif"}
STATE_KEY = "scan_state"
RESUME_KEY = "scan_resume"

_scan_lock = threading.Lock()
_cancel_event = threading.Event()


class ScanState:
    def __init__(self) -> None:
        self.running = False
        self.done = 0
        self.total = 0
        self.new = 0
        self.skipped = 0
        self.failed = 0
        self.current = ""
        self.started = 0.0
        self.error = ""

    def as_dict(self) -> dict:
        elapsed = time.time() - self.started if self.started else 0
        rate = self.done / elapsed if elapsed > 0 else 0
        eta = (self.total - self.done) / rate if rate > 0 else 0
        return {
            "running": self.running, "done": self.done, "total": self.total,
            "new": self.new, "skipped": self.skipped, "failed": self.failed,
            "current": self.current, "elapsed": round(elapsed, 1),
            "rate": round(rate, 2), "eta": round(eta, 1), "error": self.error,
            "canceling": _cancel_event.is_set(),
        }


state = ScanState()


def collect_files(folders: list[str]) -> list[str]:
    """递归收集图片路径。跳过隐藏目录与系统目录。"""
    out: list[str] = []
    seen: set[str] = set()
    skip = {"thumbs", "trash", "data", "__pycache__", "wallpaper_now", "webview2-data"}
    for root in folders:
        if not root or not os.path.isdir(root):
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames
                           if not d.startswith(".") and d.lower() not in skip]
            for fn in filenames:
                if Path(fn).suffix.lower() not in EXTS:
                    continue
                # 统一规范化：合并重复斜杠、修正大小写盘符，保证同一文件
                # 无论用户填 D:/... 还是 D://... 都得到唯一路径，避免重复入库。
                full = os.path.normpath(os.path.abspath(os.path.join(dirpath, fn)))
                real = os.path.normcase(full)
                if real in seen:
                    continue
                seen.add(real)
                out.append(full)
    return out


def _meta(path: str) -> tuple:
    """读取尺寸 + dHash（原件 features 的轻量版，不做全套特征）。"""
    from PIL import Image
    try:
        st = os.stat(path)
        with Image.open(path) as im:
            w, h = im.size
            small = im.convert("L").resize((9, 8), Image.LANCZOS)
            px = list(small.getdata())
        bits = "".join("1" if px[r * 9 + c] > px[r * 9 + c + 1] else "0"
                       for r in range(8) for c in range(8))
        dhash = f"{int(bits, 2):016x}"
        return (path, os.path.basename(path), os.path.dirname(path),
                st.st_size, w, h, st.st_mtime, dhash)
    except Exception:
        return (path, os.path.basename(path), os.path.dirname(path),
                0, 0, 0, 0, "")


def _hamming(a: str, b: str) -> int:
    try:
        return bin(int(a, 16) ^ int(b, 16)).count("1")
    except Exception:
        return 99


def start_scan(folders: list[str], force: bool = False, resume: bool = True) -> bool:
    """返回是否成功启动。force=True 时忽略指纹预筛，全部重扫。"""
    if not _scan_lock.acquire(blocking=False):
        return False
    _cancel_event.clear()
    threading.Thread(target=_scan_worker, args=(folders, force, resume),
                     daemon=True).start()
    return True


def _mark_resume(done: int, total: int) -> None:
    """只记进度数字，不再回写整个路径列表（旧实现每 200 张写 1.8MB）。"""
    try:
        db.set_setting(RESUME_KEY, json.dumps({"done": done, "total": total}))
    except Exception:
        pass


def _clear_resume() -> None:
    try:
        db.set_setting(RESUME_KEY, "")
    except Exception:
        pass


def _scan_worker(folders: list[str], force: bool, resume: bool) -> None:
    from app.ai.engine import engine  # 延迟导入，避免主线程加载模型

    state.__init__()
    state.running = True
    state.started = time.time()
    try:
        db.init_db()

        saved = None
        if resume and not force:
            raw = db.get_setting(RESUME_KEY, "")
            if raw:
                try:
                    saved = json.loads(raw)
                except Exception:
                    saved = None

        # 续扫不再依赖保存的路径列表：旧实现把「剩余文件 + 绝对下标」塞进
        # settings，每 200 张重写一遍（1.8MB），恢复时又拿绝对下标去切
        # 已经截短的列表，必然错位——要么从头重扫，要么直接空跑。
        # 现在已入库的图由下面的指纹预筛跳过，重扫成本只有一次目录遍历。
        all_files = collect_files(folders)
        start_at = 0
        files = all_files
        state.total = len(all_files)
        state.done = 0
        if saved:
            log.info("检测到未完成的扫描（上次进度 %s/%s），已按指纹跳过已完成部分",
                     saved.get("done"), saved.get("total"))
        log.info("扫描开始: 总 %d, 待处理 %d, force=%s", len(all_files), len(files), force)

        if not files:
            _clear_resume()
            return

        # 加载 AI 模型（一次）
        engine.load()

        known = {} if force else db.fingerprint_map()
        BATCH = max(16, settings.clf_batch)  # 识别批大小
        FLUSH_EVERY = 200  # 每 200 张落一次盘
        pending_rows: list[dict] = []
        processed = start_at

        canceled = False
        for i in range(0, len(files), BATCH):
            # 真中断：在批次边界检查，立即落盘已识别数据并保存断点
            if _cancel_event.is_set():
                canceled = True
                log.info("扫描收到停止请求，于批次边界中断 (done=%d)", state.done)
                break
            chunk = files[i:i + BATCH]
            state.current = os.path.basename(chunk[-1])

            # 1) 指纹预筛：未变化直接跳过整个 AI 管线
            need: list[str] = []
            for p in chunk:
                try:
                    st = os.stat(p)
                    fp = known.get(p)
                    if fp and abs((fp[0] or 0) - st.st_mtime) < 1 and fp[1] == st.st_size:
                        state.skipped += 1
                        continue
                except OSError:
                    continue
                need.append(p)

            # 2) 元信息（线程池并行）：先算，宽高比顺手喂给识别，
            #    省掉识别阶段为了判「横版壁纸」再开一次图。
            metas = {}
            if need:
                import concurrent.futures as cf
                with cf.ThreadPoolExecutor(max_workers=settings.scan_workers) as ex:
                    for p, m in zip(need, ex.map(_meta, need)):
                        metas[p] = m

            # 3) 批量识别
            aspects = {p: (m[4] / m[5]) for p, m in metas.items()
                       if m and m[4] and m[5]}
            recog = engine.recognize(need, aspects) if need else {}

            now = time.time()
            for p in need:
                m = metas.get(p)
                if not m or not m[1]:  # 尺寸为 0 = 坏图
                    state.failed += 1
                    continue
                r = recog.get(p, {})
                pending_rows.append({
                    "path": p, "name": m[1], "folder": m[2], "size": m[3],
                    "w": m[4], "h": m[5], "mtime": m[6], "dhash": m[7],
                    "feat": "", "tags": " ".join(r.get("tags", [])),
                    "char": r.get("char", ""),
                    "char_conf": r.get("char_conf", 0),
                    "series": r.get("series", ""),
                    "source": r.get("source", ""),
                    "added": now, "updated": now,
                })
                state.new += 1

            processed += len(chunk)
            state.done = processed
            if len(pending_rows) >= FLUSH_EVERY or i + BATCH >= len(files):
                db.upsert_images(pending_rows)
                pending_rows = []
                _mark_resume(processed, len(files))

        if pending_rows:
            db.upsert_images(pending_rows)

        if canceled:
            # 已入库的数据就是断点，下次扫描靠指纹预筛跳过；这里只记个数字
            _mark_resume(state.done, state.total)
            state.error = "已停止（进度已保存，可续扫）"
            log.info("扫描已停止: 新增 %d, 跳过 %d, 耗时 %.1fs",
                     state.new, state.skipped, time.time() - state.started)
            return

        # 收尾：标记已消失的文件
        try:
            alive = set(files) | set(known.keys())
            missing = [p for p in known if p not in alive]
            db.mark_deleted(missing)
        except Exception:
            pass

        _clear_resume()
        log.info("扫描完成: 新增 %d, 跳过 %d, 失败 %d, 耗时 %.1fs",
                 state.new, state.skipped, state.failed, time.time() - state.started)
    except Exception as e:
        state.error = str(e)[:300]
        log.exception("扫描异常: %s", e)
        db.log_event("scan_error", state.error)
    finally:
        state.running = False
        _scan_lock.release()
        # 扫完就放显存：模型常驻要占 1.7GB，笔记本显卡扛不住长期占用
        try:
            from app.ai.engine import engine as _eng
            _eng.unload()
        except Exception:
            pass


def cancel() -> None:
    """请求停止：置取消标志，扫描线程在批次边界真中断并保存断点。"""
    _cancel_event.set()
    state.current = "正在停止..."


def scan_files(paths: list[str], force: bool = True) -> dict:
    """对指定文件立即识别入库（「找新图」下载完就用它，不遍历整个目录）。

    与 start_scan 的区别：不动全局 ScanState，所以前端轮询不会看到"扫描中"，
    也不会和正在跑的目录扫描抢锁。同步执行，几十张图几秒内返回。
    """
    from app.ai.engine import engine  # 延迟导入，避免主线程加载模型

    db.init_db()
    need = []
    for p in paths:
        try:
            if os.path.isfile(p) and os.path.getsize(p) > 512:
                need.append(p)
        except OSError:
            continue
    if not need:
        return {"ok": 0, "failed": 0, "skipped": len(paths)}

    todo = need
    if not force:
        known = db.fingerprint_map()
        todo = []
        for p in need:
            try:
                st = os.stat(p)
                fp = known.get(p)
                if fp and abs((fp[0] or 0) - st.st_mtime) < 1 and fp[1] == st.st_size:
                    continue
            except OSError:
                continue
            todo.append(p)
        if not todo:
            return {"ok": 0, "failed": 0, "skipped": len(need)}

    engine.load()

    # 元信息先算好，宽高比一并喂给识别，避免识别时重复开图
    import concurrent.futures as cf
    metas: dict[str, tuple] = {}
    with cf.ThreadPoolExecutor(max_workers=settings.scan_workers) as ex:
        for p, m in zip(todo, ex.map(_meta, todo)):
            metas[p] = m
    aspects = {p: (m[4] / m[5]) for p, m in metas.items() if m and m[4] and m[5]}

    recog = engine.recognize(todo, aspects)

    # 文件夹名兜底（找新图下载常落在这条路）只给角色名，没有特征/分类。
    # 补跑一次 wd3，否则新收藏的图按分类、标签都筛不出来。
    need_wd3 = [p for p in todo
                if not any(t.startswith("类型:") for t in recog.get(p, {}).get("tags", []))]
    if need_wd3:
        try:
            from app.ai.wd3_batch import wd3

            wd3.load()
            extra = wd3.predict(need_wd3)
            for p in need_wd3:
                e = extra.get(p) or {}
                etags = [t for t in (e.get("tags") or []) if not t.startswith("角色:")]
                if not etags:
                    continue
                r = recog.setdefault(p, {})
                r["tags"] = list(dict.fromkeys(list(r.get("tags") or []) + etags))
                if not r.get("series") and e.get("series"):
                    r["series"] = e["series"]
        except Exception as e:
            log.warning("补跑 wd3 失败（不影响入库）: %s", e)

    now = time.time()
    rows: list[dict] = []
    failed = 0
    for p in todo:
        m = metas.get(p)
        if not m or not m[1]:  # 尺寸为 0 = 坏图
            failed += 1
            continue
        r = recog.get(p, {})
        rows.append({
            "path": p, "name": m[1], "folder": m[2], "size": m[3],
            "w": m[4], "h": m[5], "mtime": m[6], "dhash": m[7],
            "feat": "", "tags": " ".join(r.get("tags", [])),
            "char": r.get("char", ""),
            "char_conf": r.get("char_conf", 0),
            "series": r.get("series", ""),
            "source": r.get("source", ""),
            "added": now, "updated": now,
        })
    if rows:
        db.upsert_images(rows)
    log.info("单文件入库: 成功 %d, 失败 %d, 跳过 %d", len(rows), failed,
             len(paths) - len(todo))
    # 临时任务用完就放显存，别让下载几十张图也把模型常驻到后台
    try:
        engine.unload()
    except Exception:
        pass
    return {"ok": len(rows), "failed": failed, "skipped": len(paths) - len(todo)}