"""系统壁纸控制（Windows）。从原绘藏移植并适配独立版。

关键点：
- ctypes 调 user32!SystemParametersInfoW，必须显式声明 argtypes（64 位指针截断坑）
- 三级降级：ctypes → PowerShell EncodedCommand 写注册表 → 读回校验
- 非 jpg 统一转 jpg 到 data/wallpaper_now/，规避 webp/透明 png 兼容问题
- 随机选图优先 ≥4 星，逐个校验文件存在
"""
from __future__ import annotations

import base64
import ctypes
import os
import shutil
import subprocess
from pathlib import Path

from PIL import Image

from . import db
from .config import DATA_DIR

WP_DIR = DATA_DIR / "wallpaper_now"
WP_LOG = DATA_DIR / "wallpaper.log"
SPI_SETDESKWALLPAPER = 20
SPIF_UPDATEINIFILE = 1
SPIF_SENDCHANGE = 2


def _log(msg: str) -> None:
    import datetime
    try:
        WP_DIR.mkdir(parents=True, exist_ok=True)
        with WP_LOG.open("a", encoding="utf-8") as f:
            f.write(f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S} {msg}\n")
    except Exception:
        pass


def read_current() -> str:
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Control Panel\Desktop") as k:
            return str(winreg.QueryValueEx(k, "WallPaper")[0]).strip('"')
    except Exception:
        return ""


def _backup_original() -> None:
    """首次介入前备份当前壁纸文件，供还原。"""
    if db.get_setting("wallpaper_original"):
        return
    cur = read_current()
    if cur and os.path.isfile(cur):
        ext = os.path.splitext(cur)[1].lower() or ".jpg"
        dst = DATA_DIR / f"wallpaper_original{ext}"
        try:
            shutil.copy2(cur, dst)
            db.set_setting("wallpaper_original", cur)
            db.set_setting("wallpaper_original_copy", str(dst))
            _log(f"已备份原壁纸: {cur}")
        except Exception as e:
            _log(f"备份原壁纸失败: {e}")


def _to_jpg(path: str) -> str:
    """把壁纸落到本地稳定文件，并保证是 Windows 能转码的格式。

    两个坑都踩过：
    1) 只看扩展名。这个图库里大量 .jpg 其实内容是 PNG（还是 RGBA 带透明），
       Windows 生成 TranscodedWallpaper 时失败，桌面直接变纯黑。
       必须用 PIL 读真实 format。
    2) 直接把库里的原图路径交给系统。库里文件随时可能被查重/清理移走，
       壁纸就指向不存在的文件，重启后也是黑屏。
       所以一律输出到 data/wallpaper_now/current.jpg。
    """
    WP_DIR.mkdir(parents=True, exist_ok=True)
    dst = WP_DIR / "current.jpg"
    if os.path.abspath(path).lower() == os.path.abspath(str(dst)).lower():
        return str(dst)
    try:
        with Image.open(path) as im:
            im.load()
            fmt = (im.format or "").upper()
            if fmt in ("JPEG", "BMP"):
                # 已经是原生支持格式，原样复制，避免二次压缩掉画质
                shutil.copy2(path, dst)
                return str(dst)
            if im.mode in ("RGBA", "LA", "P"):
                rgba = im.convert("RGBA")
                bg = Image.new("RGB", rgba.size, (0, 0, 0))
                bg.paste(rgba, mask=rgba.split()[-1])
                out = bg
            else:
                out = im.convert("RGB")
            if max(out.size) > 3840:          # 4K 以上缩一下，转码更快
                out.thumbnail((3840, 3840), Image.LANCZOS)
            out.save(dst, "JPEG", quality=95)
            return str(dst)
    except Exception as e:
        _log(f"壁纸转码失败，改用原图: {e}")
        return path


def _set_ctypes(p: str) -> bool:
    try:
        import ctypes.wintypes as wt
        u = ctypes.WinDLL("user32", use_last_error=True)
        fn = u.SystemParametersInfoW
        fn.argtypes = [wt.UINT, wt.UINT, wt.LPCWSTR, wt.UINT]
        fn.restype = wt.BOOL
        for flags in (SPIF_UPDATEINIFILE | SPIF_SENDCHANGE, SPIF_UPDATEINIFILE, 0):
            ctypes.set_last_error(0)
            if fn(SPI_SETDESKWALLPAPER, 0, p, flags):
                _log(f"ctypes flags={flags} OK")
                return True
            _log(f"ctypes flags={flags} err={ctypes.get_last_error()}")
    except Exception as e:
        _log(f"ctypes 失败: {e}")
    return False


def _set_powershell(p: str) -> bool:
    """注册表写入 + 读回校验；路径走环境变量，避开中文乱码。"""
    ps = (
        "$ErrorActionPreference='Stop';try{"
        "$k='HKCU:\\Control Panel\\Desktop';"
        "Set-ItemProperty -LiteralPath $k -Name Wallpaper -Value $env:HC_WP -Type String -Force;"
        "Set-ItemProperty -LiteralPath $k -Name WallpaperStyle -Value '10' -Type String -Force;"
        "Set-ItemProperty -LiteralPath $k -Name TileWallpaper -Value '0' -Type String -Force;"
        "Write-Output ('VERIFY=' + (Get-ItemProperty -LiteralPath $k -Name Wallpaper).Wallpaper);"
        "}catch{Write-Output ('FAILED=' + $_.Exception.Message)}"
    )
    enc = base64.b64encode(ps.encode("utf-16-le")).decode("ascii")
    env = dict(os.environ)
    env["HC_WP"] = p
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-EncodedCommand", enc],
            capture_output=True, text=True, timeout=40, env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        out = r.stdout or ""
        if "VERIFY=" in out:
            got = out.split("VERIFY=", 1)[1].strip().splitlines()[0]
            if os.path.abspath(got).lower() == os.path.abspath(p).lower():
                subprocess.run(
                    ["rundll32.exe", "user32.dll,UpdatePerUserSystemParameters", "1,True"],
                    capture_output=True, timeout=20,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                _log("powershell 注册表 OK")
                return True
        _log(f"powershell 失败: {out[:200]} {r.stderr[:200]}")
    except Exception as e:
        _log(f"powershell 异常: {e}")
    return False


def set_wallpaper(path: str) -> bool:
    if not path or not os.path.isfile(path):
        return False
    _backup_original()
    p = _to_jpg(path)
    for fn in (_set_ctypes, _set_powershell):
        if fn(p):
            db.set_setting("wallpaper_current", os.path.basename(path))
            return True
    cur = read_current().strip('"')
    ok = bool(cur) and os.path.abspath(cur).lower() == os.path.abspath(p).lower()
    if ok:
        db.set_setting("wallpaper_current", os.path.basename(path))
    return ok


def restore() -> bool:
    target = db.get_setting("wallpaper_original_copy") or db.get_setting("wallpaper_original")
    if target and isinstance(target, str):
        target = target.strip('"')
    if not target or not os.path.isfile(target):
        # 兜底扫描 data 目录下的备份
        cands = list(DATA_DIR.glob("wallpaper_original*"))
        if not cands:
            return False
        target = str(cands[0])
    ok = set_wallpaper(target)
    if ok:
        db.set_setting("wallpaper_current", "original")
    return ok


def pick_random(min_rating: int = 0) -> str:
    """随机挑一张有效图。

    默认**全库**随机。原来卡 ``rating>=4`` 是个坑：星级只有极少数图被手工标过
    （全库 2 万张里只有 3 张 5 星），结果「随机壁纸」永远在那 3 张里打转，
    点了十次还是同一张。星级现在只作为显式传入时的筛选条件。

    另外避开上一张，连点两次不会出同一张。
    """
    import random

    last = db.get_setting("wallpaper_last", "")
    with db.connect() as c:
        where = ["deleted=0"]
        args: list = []
        if min_rating > 0:
            where.append("rating>=?")
            args.append(int(min_rating))
        if last:
            where.append("path<>?")
            args.append(last)
        rows = c.execute(
            f"SELECT path FROM images WHERE {' AND '.join(where)} ORDER BY random() LIMIT 24", args
        ).fetchall()
        if not rows:
            # 避开的条件导致空了（比如库里只剩一张），退回不排除
            rows = c.execute(
                "SELECT path FROM images WHERE deleted=0 ORDER BY random() LIMIT 24"
            ).fetchall()

    paths = [r["path"] for r in rows if r["path"]]
    random.shuffle(paths)
    for p in paths:
        if os.path.isfile(p):
            db.set_setting("wallpaper_last", p)
            return p
    return ""


def status() -> dict:
    cur = db.get_setting("wallpaper_current") or ""
    original = db.get_setting("wallpaper_original") or ""
    copy = db.get_setting("wallpaper_original_copy") or ""
    return {
        "current": cur,
        "original": original,
        "system_path": read_current(),
        "can_restore": bool(original or copy or list(DATA_DIR.glob("wallpaper_original*"))),
    }
