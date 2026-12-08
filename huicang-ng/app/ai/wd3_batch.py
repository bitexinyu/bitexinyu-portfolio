"""wd3 批量推理：解决原件「一次只喂一张」+「锁死 CPU」两大瓶颈。

原件 ai_tagger 第 651 行硬编码 providers=["CPUExecutionProvider"]，
导致 wd3 在 CPU 上跑 448x448 ViT，约 0.2 张/秒（全库 11 小时）。
这里绕开那行硬编码，用内嵌的 GPU 版 onnxruntime 自建 CUDA session，
批量喂图，GTX 1060 上速度提升一个数量级；无 CUDA 时自动回退 CPU。
"""
from __future__ import annotations

import concurrent.futures as cf
import csv
import os
import sys
from typing import Iterator

import numpy as np

from ..core.config import BASE_DIR, settings
from .legacy import get_tagger

_GPU_ORT_DIR = BASE_DIR / "runtime" / "Lib" / "ortgpu122"
# 旧版 1.19 需要 cuDNN 8，而环境里是 cuDNN 9，卷积会退回 CPU（单张 383ms）。
# 1.22 起支持 cuDNN 9，实测同卡同模型降到 131ms，故优先使用。
if not _GPU_ORT_DIR.is_dir():
    _GPU_ORT_DIR = BASE_DIR / "runtime" / "Lib" / "ortgpu12"
_TORCH_LIB = BASE_DIR / "runtime" / "Lib" / "site-packages" / "torch" / "lib"

_dll_ready = False


def _prepare_cuda_dlls() -> None:
    """让 onnxruntime 的 CUDA provider 能找到 torch 自带的 cuDNN/cuBLAS。"""
    global _dll_ready
    if _dll_ready:
        return
    if _TORCH_LIB.is_dir():
        p = str(_TORCH_LIB)
        os.environ["PATH"] = p + os.pathsep + os.environ.get("PATH", "")
        try:
            os.add_dll_directory(p)
        except Exception:
            pass
    if _GPU_ORT_DIR.is_dir():
        try:
            os.add_dll_directory(str(_GPU_ORT_DIR / "onnxruntime" / "capi"))
        except Exception:
            pass
    _dll_ready = True


def _load_ort(prefer_gpu: bool = True):
    """优先加载内嵌 GPU 版 onnxruntime；失败回退系统 CPU 版。"""
    _prepare_cuda_dlls()
    if prefer_gpu and _GPU_ORT_DIR.is_dir():
        p = str(_GPU_ORT_DIR)
        # 放到最前，确保 import 命中 GPU 版而非 site-packages 的 CPU 版
        if p in sys.path:
            sys.path.remove(p)
        sys.path.insert(0, p)
        for mod in list(sys.modules):
            if mod == "onnxruntime" or mod.startswith("onnxruntime."):
                del sys.modules[mod]
        try:
            import onnxruntime as ort
            if "CUDAExecutionProvider" in ort.get_available_providers():
                return ort, True
        except Exception:
            pass
        # GPU 不可用则清理路径，避免污染后续 import
        if p in sys.path:
            sys.path.remove(p)
    import onnxruntime as ort  # noqa: E402
    return ort, False


class WD3Batch:
    def __init__(self, batch_size: int | None = None):
        self.batch_size = batch_size or settings.wd3_batch
        self._sess = None
        self._names = None
        self._cats = None
        self._size = 448
        self._iname = None
        self._ready = False
        self._device = "unknown"
        # 最近一批的原始概率向量：仅在做 kNN 兜底时保留，避免白占几百 MB
        self.last_probs: dict[str, np.ndarray] = {}

    def unload(self) -> None:
        """释放会话占用的显存/内存。

        扫描结束后模型不卸载的话，这 1.7GB 显存会一直挂在后台，
        6GB 的笔记本显卡被吃掉一大块，桌面合成/浏览器视频都可能受影响。
        """
        sess = self._sess
        self._sess = None
        self._ready = False
        self._iname = None
        try:
            self.last_probs.clear()
        except Exception:
            pass
        del sess
        import gc
        gc.collect()
        try:
            import torch
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except Exception:
            pass

    def load(self) -> bool:
        if self._ready:
            return True
        tagger = get_tagger()
        # 让 tagger 的模块级 ort 也指向 GPU 版（其 load() 内部 import onnxruntime）
        ort, has_gpu = _load_ort(prefer_gpu=True)

        # 自己找模型与标签路径，绕开原件硬编码的 CPUExecutionProvider
        d, mp, tp, label = tagger._find_model()
        if not mp or not tp:
            return False
        # 优先用动态 batch 版本：原模型符号维度在 CUDA EP 下被固化为 1，
        # 无法批量；改为完全动态维度后 CUDA 可 batch（实测 17× 提速）。
        dyn = os.path.join(d, "model_dynamic.onnx")
        if has_gpu and os.path.isfile(dyn):
            mp = dyn

        sess = None
        device = "CPUExecutionProvider"
        if has_gpu:
            try:
                opts = ort.SessionOptions()
                opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
                # CPU 侧只做解码前置/结果解析，线程放到物理核数量即可；
                # 交给 ORT 默认值会按逻辑核开满，扫描时和 UI、系统抢核。
                opts.intra_op_num_threads = max(2, min(4, (os.cpu_count() or 4) // 2))
                opts.inter_op_num_threads = 1
                sess = ort.InferenceSession(
                    mp, sess_options=opts,
                    providers=["CUDAExecutionProvider", "CPUExecutionProvider"],
                )
                device = sess.get_providers()[0]
            except Exception as e:
                print(f"[wd3] CUDA session 失败，回退 CPU: {e}", flush=True)
                sess = None
        if sess is None:
            # 回退：仍用 GPU 版 ort 但强制 CPU（比原件多线程设置更稳）
            try:
                opts = ort.SessionOptions()
                opts.intra_op_num_threads = max(2, min(4, (os.cpu_count() or 4) // 2))
                opts.inter_op_num_threads = 1
                sess = ort.InferenceSession(
                    mp, sess_options=opts, providers=["CPUExecutionProvider"],
                )
            except Exception:
                sess = None
        if sess is None:
            return False

        names, cats = [], []
        with open(tp, "r", encoding="utf-8", newline="") as f:
            for row in csv.DictReader(f):
                names.append(row["name"])
                cats.append(int(row["category"]))

        inp = sess.get_inputs()[0]
        size = 448
        for dim in inp.shape[1:3]:
            if isinstance(dim, int) and dim > 0:
                size = dim
                break

        self._sess = sess
        self._names = names
        self._cats = cats
        self._size = size
        self._iname = inp.name
        self._device = device

        # 同步给 tagger，让 _preprocess / _parse 等逻辑正常复用
        st = tagger._state
        st["session"] = sess
        st["names"] = names
        st["cats"] = cats
        st["size"] = size
        st["input_name"] = inp.name
        st["model"] = label
        st["dir"] = d
        self._ready = True
        # 实测可用批大小：模型 batch 维若被固化成 1，批量调用会整批失败，
        # 旧逻辑每批都先抛一次异常再逐张重跑（全库扫描白烧一倍算力）。
        # 加载时探一次，后面就按真实可用的批大小喂。
        self.batch_size = self._probe_batch()
        print(f"[wd3] 就绪 device={device} batch={self.batch_size} size={size}", flush=True)
        return True

    def _probe_batch(self) -> int:
        """用零张量试跑，返回该模型真正能接受的最大批大小。"""
        try:
            shape = list(self._sess.get_inputs()[0].shape)
            tail = [int(s) for s in shape[1:]]
        except Exception:
            return 1
        for cand in (int(self.batch_size), 16, 8, 4, 2):
            if cand < 2:
                continue
            try:
                x = np.zeros([cand] + tail, dtype=np.float32)
                out = self._sess.run(None, {self._iname: x})[0]
                if out.shape[0] != cand:
                    continue
                return cand
            except Exception:
                continue
        return 1

    def _decode(self, paths: list[str]) -> list[tuple[str, np.ndarray]]:
        tagger = get_tagger()
        workers = max(1, settings.wd3_workers)
        out: list[tuple[str, np.ndarray]] = []
        with cf.ThreadPoolExecutor(max_workers=workers) as ex:
            futs = []
            for p in paths:
                futs.append((p, ex.submit(self._one, p, tagger)))
            for p, f in futs:
                try:
                    arr = f.result()
                    if arr is not None:
                        out.append((p, arr))
                except Exception:
                    continue
        return out

    @staticmethod
    def _one(path: str, tagger) -> np.ndarray | None:
        from PIL import Image
        try:
            with Image.open(path) as im:
                return tagger._preprocess(im, tagger._state["size"])[0]
        except Exception:
            return None

    def predict(self, paths: list[str]) -> dict[str, dict]:
        """批量推理，返回 {path: parsed_result}。"""
        if not paths:
            return {}
        if not self.load():
            return {}
        decoded = self._decode(paths)
        if not decoded:
            return {}

        results: dict[str, dict] = {}
        keep = bool(settings.knn_enabled)
        if keep:
            self.last_probs = {}
        bs = max(1, self.batch_size)
        for i in range(0, len(decoded), bs):
            chunk = decoded[i:i + bs]
            x = np.stack([a for _, a in chunk], axis=0)
            try:
                probs_arr = self._sess.run(None, {self._iname: x})[0]
            except Exception:
                # 整批失败则退回逐张，避免一张坏图毁掉整批；
                # 同时把批大小永久降为 1，否则每批都要先抛一次异常再重跑。
                if self.batch_size > 1:
                    self.batch_size = 1
                    print("[wd3] 批量推理不可用，已降级为逐张（后续不再重试批量）",
                          flush=True)
                for p, a in chunk:
                    try:
                        pr = self._sess.run(None, {self._iname: a[None, ...]})[0][0]
                        results[p] = self._parse(pr)
                        if keep:
                            self.last_probs[p] = pr
                    except Exception:
                        continue
                continue
            for (p, _), probs in zip(chunk, probs_arr):
                results[p] = self._parse(probs)
                if keep:
                    self.last_probs[p] = probs
        return results

    def _parse(self, probs: np.ndarray) -> dict:
        """复用原件阈值逻辑，解析成 tags。"""
        tagger = get_tagger()
        chars, series, general = [], [], []
        rating: dict[str, float] = {}
        for name, cat, p in zip(self._names, self._cats, probs):
            p = float(p)
            if cat == 9:
                # 评分头：general / sensitive / questionable / explicit
                rating[name] = p
                continue
            if cat == 4 and p >= 0.45:
                chars.append({"raw": name, "zh": tagger._zh_of(name, tagger.CHAR_ZH), "score": round(p, 4)})
            elif cat == 3 and p >= 0.35:
                series.append({"raw": name, "zh": tagger._zh_of(name, tagger.SERIES_ZH), "score": round(p, 4)})
            elif cat != 4 and p >= 0.35:
                general.append({"raw": name, "score": round(p, 4)})
                if name in tagger.SERIES_TAGS:
                    series.append({"raw": name, "zh": tagger.SERIES_ZH.get(name, ""), "score": round(p, 4)})
        chars.sort(key=lambda x: -x["score"])
        series.sort(key=lambda x: -x["score"])
        general.sort(key=lambda x: -x["score"])

        # 多角色只留可信的 1~2 个（沿用原件标定）
        keep = []
        if chars:
            top = chars[0]["score"]
            keep = [c for c in chars[:3] if c["score"] >= max(0.45, top * 0.82)][:2]
        tags = []
        for c in keep:
            zh = c["zh"] or tagger._clean_name(c["raw"])
            tags.append(f"角色:{zh}")
        seen = set()
        for s in series[:4]:
            zh = s["zh"] or tagger._clean_name(s["raw"])
            if zh and f"系列:{zh}" not in seen:
                seen.add(f"系列:{zh}")
                tags.append(f"系列:{zh}")
        for g in general[:8]:
            if g["score"] >= 0.6:
                tags.append(f"特征:{g['raw']}")
        # 二级标签（类型:兔女郎/泳装/裸体…）用全部特征判，不只用入库的前 8 个，
        # 否则 playboy_bunny 这种排在第 10 位的标签会被漏掉。
        try:
            from . import autocat
            all_feat = [f"特征:{g['raw']}" for g in general if g["score"] >= 0.35]
            types = autocat.tags_for(all_feat, 1.0)
            if types:
                tags[0:0] = types
        except Exception:
            pass
        # 分级：沿用原件的阈值（explicit/questionable > 0.5）
        if rating.get("explicit", 0) > 0.5:
            tags.append("分级:R18")
        elif rating.get("questionable", 0) > 0.5:
            tags.append("分级:略微")
        return {
            "char": keep[0]["zh"] if keep else "",
            "series": next((t.split(":", 1)[1] for t in tags if t.startswith("系列:")), ""),
            "tags": tags,
            "top_char_score": round(chars[0]["score"], 4) if chars else 0.0,
            "rating": {k: round(float(v), 4) for k, v in rating.items()},
        }

    def stats(self) -> dict:
        return {
            "ready": self._ready,
            "device": self._device,
            "batch": self.batch_size,
            "tags": len(self._names) if self._names else 0,
        }


wd3 = WD3Batch()
