"""自动分类（原版的「二级标签」）：从特征标签推出 类型:泳装 / 类型:兔女郎 …

移植自原绘藏 server.py 的 classify_image / classify_image_v2：
  · 主路径是数据驱动：categories_auto.json 是「wd3 标签 → (中文名, 类别族)」的映射表，
    建表时按本图库实际出现过的标签统计生成，所以新增图片只要认出特征标签就能归类。
  · 兜底是 17 条手写规则（横版壁纸/多人图/坐姿…），负责数据表覆盖不到的情况。
  · 同一类别族只取一个，避免「横版壁纸+半身像+坐姿」全是构图标签。
"""
from __future__ import annotations

import json
import os

_DATA = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "data", "categories_auto.json")
_FAM: dict[str, tuple[str, str]] | None = None

# (类型名, 判定, 权重) —— 权重：题材/装扮 > 构图 > 场景/外观
_RULES = [
    ("横版壁纸", lambda f, a: a > 1.15, 100),
    ("风景/无人物", lambda f, a: "no_humans" in f or "scenery" in f, 96),
    ("黑白/线稿", lambda f, a: ("monochrome" in f or "greyscale" in f or "sketch" in f), 94),
    ("兔女郎", lambda f, a: ("playboy_bunny" in f or "bunny_ears" in f), 90),
    ("异色瞳", lambda f, a: "heterochromia" in f, 86),
    ("浴巾/裸体", lambda f, a: ("nude" in f or "naked_towel" in f or "towel" in f), 84),
    ("纯色背景", lambda f, a: ("white_background" in f or "simple_background" in f
                               or "grey_background" in f), 82),
    ("泳装", lambda f, a: ("swimsuit" in f or "bikini" in f or "one-piece_swimsuit" in f), 80),
    ("兽耳娘", lambda f, a: ("animal_ears" in f or "cat_ears" in f or "fox_ears" in f), 78),
    ("异色皮肤", lambda f, a: ("colored_skin" in f or "blue_skin" in f), 70),
    ("户外场景", lambda f, a: ("outdoors" in f or "sky" in f or "cloud" in f), 64),
    ("全身立绘", lambda f, a: "full_body" in f or "standing" in f, 60),
    ("半身像", lambda f, a: "upper_body" in f or "cowboy_shot" in f, 55),
    # 原来写成「没有 1girl 就算多人图」，结果风景图/识别失败的图全被打成多人图。
    # 只认明确的多主体标签。
    ("多人图", lambda f, a: any(x in f for x in
                              ("multiple_girls", "2girls", "3girls", "6+girls", "2boys", "3boys")), 50),
    ("近景头像", lambda f, a: ("portrait" in f or "close-up" in f) and a < 0.9, 45),
    ("兽人", lambda f, a: ("animal" in f and "animal_ears" not in f), 35),
    ("坐姿/躺姿", lambda f, a: any(x in f for x in ("sitting", "lying", "on_back", "wariza")), 22),
]

# 可用的分类白名单：就是原版图库里实际在用的那批（38 类）。
# categories_auto.json 覆盖 100+ 个 wd3 标签，其中「单人/长发/看向镜头」这种
# 是属性不是分类，全放出来侧栏会变成两三百个 chip，反而没法用。
_ALLOW = {
    "异色皮肤", "多人图", "坐姿/躺姿", "兽耳娘", "泳装", "横版壁纸", "内衣", "礼服",
    "异色瞳", "纯色背景", "异色皮肤-蓝", "全身立绘", "精灵族", "户外场景", "兔女郎",
    "天使光环", "浴巾/裸体", "金发", "半身像", "黑发", "恶魔角", "女仆装", "校服",
    "和服浴衣", "紫发", "蓝发", "棕发", "近景头像", "粉发", "风景/无人物", "红发",
    "白发", "黑白/线稿", "橙发", "灰发", "绿发", "兽人",
}

# 有用程度分级：题材/装扮 > 构图 > 场景/画风 > 发色/瞳色/发型
_TIER = {
    "兔女郎": 0, "浴巾/裸体": 0, "泳装": 0, "内衣": 0, "礼服": 0, "女仆装": 0,
    "校服": 0, "和服浴衣": 0, "异色皮肤": 0, "异色皮肤-蓝": 0, "兽耳娘": 0,
    "异色瞳": 0, "精灵族": 0, "恶魔角": 0, "天使光环": 0, "兽人": 0,
    "横版壁纸": 1, "全身立绘": 1, "半身像": 1, "近景头像": 1, "多人图": 1, "坐姿/躺姿": 1,
    "纯色背景": 2, "户外场景": 2, "风景/无人物": 2, "黑白/线稿": 2,
}

_GROUP = {
    "横版壁纸": "构图", "全身立绘": "构图", "半身像": "构图",
    "近景头像": "构图", "多人图": "构图", "坐姿/躺姿": "构图",
    "泳装": "装扮", "兔女郎": "装扮", "浴巾/裸体": "装扮",
    "兽耳娘": "特征", "异色瞳": "特征", "异色皮肤": "特征", "兽人": "特征",
    "纯色背景": "场景", "户外场景": "场景", "风景/无人物": "场景",
    "黑白/线稿": "画风",
}


def _families() -> dict[str, tuple[str, str]]:
    global _FAM
    if _FAM is not None:
        return _FAM
    flat: dict[str, tuple[str, str]] = {}
    try:
        with open(_DATA, encoding="utf-8") as f:
            obj = json.load(f)
        for fam, entries in (obj.get("categories") or {}).items():
            for e in entries:
                flat[e["tag"]] = (e["name"], fam)
    except Exception:
        flat = {}
    _FAM = flat
    return flat


def _words(tags) -> set[str]:
    return {t[3:] for t in tags if t.startswith("特征:")}


def _rules(words: set[str], aspect: float) -> list[str]:
    hits = []
    for name, test, weight in _RULES:
        try:
            if test(words, aspect or 1.0):
                hits.append((name, weight))
        except Exception:
            continue
    hits.sort(key=lambda x: -x[1])
    out, used = [], set()
    for name, _ in hits:
        g = _GROUP.get(name, "其他")
        if g in used:
            continue
        used.add(g)
        out.append(name)
        if len(out) >= 3:
            break
    return out


def classify(tags, aspect: float = 1.0) -> list[str]:
    """返回该图的类型标签（不含 类型: 前缀），最多 4 个。"""
    words = _words(tags or [])
    fam = _families()

    # 候选 = 数据表命中的（按标签族去重）+ 规则命中的，一起按「有用程度」排序。
    # 不排序的话，set 的随机顺序会让「黑发」压过「兔女郎」，用户想找的分类就沉底了。
    cand: list[str] = []
    seen_fam = set()
    for w in sorted(words):
        if w in fam:
            name, f = fam[w]
            if f in seen_fam:
                continue
            seen_fam.add(f)
            cand.append(name)
    cand += _rules(words, aspect)

    cand = [n for n in dict.fromkeys(cand) if allowed(n)]
    cand.sort(key=lambda n: _TIER.get(n, 3))   # 题材/装扮 > 构图 > 场景 > 发色瞳色

    out, used = [], set()
    for n in cand:
        g = _GROUP.get(n, "tier%d" % _TIER.get(n, 3))
        if g in used:
            continue
        used.add(g)
        out.append(n)
        if len(out) >= 3:
            break
    return out


def allowed(name: str) -> bool:
    """是否属于精选分类（原创角色× 这类按目录来的动态分类保留）。"""
    return name in _ALLOW or name.startswith("原创角色")


def tags_for(tags, aspect: float = 1.0) -> list[str]:
    """直接给出带前缀的标签段，供入库时拼接。"""
    return [f"类型:{c}" for c in classify(tags, aspect)]


def merge(tags, aspect: float = 1.0) -> list[str]:
    """补类型标签：已有就保留（可能是更准的上级判断），没有才现算。

    只补不覆盖，避免把 wd3 全量特征算出来的分类，用入库的 8 个特征重算后弄丢。
    """
    tags = list(tags or [])
    if any(t.startswith("类型:") for t in tags):
        return tags
    return tags_for(tags, aspect) + tags
