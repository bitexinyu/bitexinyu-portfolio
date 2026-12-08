"""通用特征标签英文→中文映射。

wd3 的 general 标签是 danbooru 英文标签（1girl / thighhighs / blue_eyes…），
原件没有中文词表。这里提供：
  1. 高频标签精确映射（覆盖实测库里 top 高频）
  2. 颜色/身体/服装等词素表，对组合词按「下划线拆分→逐词翻译→拼接」兜底
  3. 完全查不到时保留英文，不猜测（避免误译）

只做显示层翻译，标签的筛选/搜索仍用英文原值，保证已有数据无需重扫即可显示中文。
"""
from __future__ import annotations

# 高频完整标签精确映射
_EXACT: dict[str, str] = {
    "1girl": "少女", "solo": "单人", "breasts": "胸部", "long_hair": "长发",
    "thighhighs": "过膝袜", "cleavage": "乳沟", "looking_at_viewer": "看向镜头",
    "large_breasts": "巨乳", "animal_ears": "兽耳", "blue_eyes": "蓝瞳",
    "green_eyes": "绿瞳", "underwear": "内衣", "ass": "臀部", "hat": "帽子",
    "hair_ornament": "发饰", "sitting": "坐姿", "lying": "躺姿", "gloves": "手套",
    "panties": "内裤", "navel": "肚脐", "swimsuit": "泳装", "jewelry": "首饰",
    "smile": "微笑", "skirt": "裙子", "blonde_hair": "金发", "fishnets": "渔网袜",
    "dress": "连衣裙", "bikini": "比基尼", "one_eye_closed": "单眼闭合",
    "on_stomach": "俯卧", "feet": "足", "colored_skin": "异色肌肤",
    "bangs": "刘海", "tail": "尾巴", "twintails": "双马尾",
    "black_thighhighs": "黑色过膝袜", "blue_skin": "蓝肤", "shorts": "短裤",
    "mole": "痣", "purple_eyes": "紫瞳", "red_eyes": "红瞳",
    "yellow_eyes": "黄瞳", "orange_eyes": "橙瞳", "pink_eyes": "粉瞳",
    "green_hair": "绿发", "red_hair": "红发", "blue_hair": "蓝发",
    "purple_hair": "紫发", "pink_hair": "粉发", "black_hair": "黑发",
    "white_hair": "白发", "silver_hair": "银发", "brown_hair": "棕发",
    "short_hair": "短发", "very_long_hair": "超长发", "wavy_hair": "波浪发",
    "straight_hair": "直发", "hair_between_eyes": "遮眼发", "ahoge": "呆毛",
    "ponytail": "马尾", "braid": "辫子", "double_bun": "双丸子头",
    "closed_eyes": "闭眼", "open_mouth": "张嘴", "blush": "脸红",
    "standing": "站姿", "kneeling": "跪姿", "crouching": "蹲姿",
    "armpits": "腋下", "thighs": "大腿", "collarbone": "锁骨",
    "medium_breasts": "普通胸部", "small_breasts": "贫乳",
    "huge_breasts": "超巨乳", "nipples": "乳头", "see_through": "透视",
    "bare_shoulders": "露肩", "off_shoulder": "露肩", "cleavage_cutout": "开胸",
    "sleeveless": "无袖", "long_sleeves": "长袖", "short_sleeves": "短袖",
    "hoodie": "连帽衫", "sweater": "毛衣", "shirt": "衬衫", "blouse": "女衬衫",
    "jacket": "夹克", "coat": "外套", "cape": "披风", "scarf": "围巾",
    "belt": "腰带", "ribbon": "丝带", "bow": "蝴蝶结", "hair_ribbon": "发带",
    "hairband": "发箍", "headphones": "耳机", "glasses": "眼镜",
    "earrings": "耳环", "necklace": "项链", "ring": "戒指", "bracelet": "手链",
    "boots": "靴子", "shoes": "鞋", "sandals": "凉鞋", "socks": "袜子",
    "kneehighs": "及膝袜", "stockings": "长筒袜", "pantyhose": "连裤袜",
    "legwear": "腿部服饰", "skirt_lift": "掀裙", "clothes_lift": "掀衣",
    "undressing": "脱衣", "partially_nude": "半裸", "nude": "裸体",
    "topless": "topless", "bottomless": "bottomless", "nipple_slip": "露点",
    "covering": "遮挡", "hands_up": "举手", "peace_sign": "剪刀手",
    "v": "剪刀手", "thumbs_up": "点赞", "clenched_hands": "握拳",
    "holding": "持物", "food": "食物", "drink": "饮品", "book": "书",
    "phone": "手机", "camera": "相机", "weapon": "武器", "sword": "剑",
    "gun": "枪", "city": "城市", " indoors": "室内", "outdoors": "室外",
    "interior": "室内", "exterior": "室外", "nature": "自然", "sky": "天空",
    "clouds": "云", "sunset": "夕阳", "night": "夜晚", "day": "白天",
    "bed": "床", "chair": "椅子", "table": "桌子", "couch": "沙发",
    "floor": "地板", "grass": "草地", "water": "水", "bath": "沐浴",
    "shower": "淋浴", "on_bed": "床上", "bed_sheet": "床单",
    "white_background": "白底", "black_background": "黑底",
    "gradient_background": "渐变背景", "simple_background": "简单背景",
    "blurry_background": "模糊背景", "depth_of_field": "景深",
    "genshin_impact": "原神", "honkai_impact_3rd": "崩坏3",
    "honkai:_star_rail": "崩坏：星穹铁道", "blue_archive": "蔚蓝档案",
    "arknights": "明日方舟", "azur_lane": "碧蓝航线", "fate": "Fate",
    "genshin": "原神", "tumblr": "Tumblr", "pixiv": "Pixiv",
    # 第二轮补充（实测长尾高频）
    "mole_under_eye": "泪痣", "pointy_ears": "尖耳", "tongue": "舌头",
    "crop_top": "露脐上衣", "japanese_clothes": "和服", "multicolored_hair": "多色发",
    "necktie": "领带", "flower": "花", "on_back": "仰躺", "no_shoes": "赤足",
    "bra": "胸罩", "cat_ears": "猫耳", "tongue_out": "吐舌", "heart": "爱心",
    "rabbit_ears": "兔耳", "high_heels": "高跟鞋", "barefoot": "赤脚",
    "detached_sleeves": "脱离袖", "kimono": "和服", "2girls": "双女",
    "toes": "脚趾", "playboy_bunny": "兔女郎", "one-piece_swimsuit": "连体泳装",
    "maid_headdress": "女仆头饰", "apron": "围裙", "halo": "光环",
    "squatting": "蹲姿", "clothing_cutout": "开洞服装", "bonnet": "童帽",
    "crossed_legs": "跷腿", "torn_thighhighs": "破损过膝袜", "cup": "杯子",
    "maid": "女仆", "torn_clothes": "破损衣物", "virtual_youtuber": "虚拟主播",
    "fox_ears": "狐耳", "wolf_ears": "狼耳", "wings": "翅膀",
    "halterneck": "挂脖", "spaghetti_strap": "吊带", "tube_top": "抹胸",
    "midriff": "腰部", "stomach": "腹部",
    "crossdressing": "变装", "genderswap": "性转",
}

# 词素级映射（用于组合词拆分翻译）
_MORPH: dict[str, str] = {
    # 颜色
    "red": "红", "blue": "蓝", "green": "绿", "black": "黑", "white": "白",
    "purple": "紫", "pink": "粉", "yellow": "黄", "orange": "橙", "brown": "棕",
    "blonde": "金", "silver": "银", "gray": "灰", "grey": "灰", "gold": "金",
    "colored": "异色", "light": "浅", "dark": "深",
    # 身体/部位
    "hair": "发", "eyes": "瞳", "eye": "眼", "breasts": "胸", "thighhighs": "过膝袜",
    "thigh": "大腿", "legs": "腿", "feet": "足", "foot": "足", "hands": "手",
    "ass": "臀", "navel": "脐", "shoulders": "肩", "clavicle": "锁骨",
    "mouth": "嘴", "ears": "耳", "tail": "尾", "skin": "肤", "nipples": "乳头",
    "waist": "腰", "hips": "胯", "back": "背", "face": "脸",
    # 发色/瞳色组合用
    "long": "长", "short": "短", "very": "超", "wavy": "波浪", "straight": "直",
    "twintails": "双马尾", "ponytail": "马尾", "braid": "辫",
    # 服装
    "skirt": "裙", "dress": "连衣裙", "shirt": "衬衫", "sweater": "毛衣",
    "hoodie": "连帽衫", "jacket": "夹克", "coat": "外套", "gloves": "手套",
    "socks": "袜", "boots": "靴", "shoes": "鞋", "hat": "帽", "ribbon": "丝带",
    "bow": "蝴蝶结", "underwear": "内衣", "panties": "内裤", "bikini": "比基尼",
    "swimsuit": "泳装", "sleeves": "袖", "collar": "领", "belt": "腰带",
    "fishnets": "渔网袜", "stockings": "长筒袜", "torn": "破损",
    "clothes": "衣物", "clothing": "衣物", "kimono": "和服", "apron": "围裙",
    "headdress": "头饰", "high_heels": "高跟鞋", "barefoot": "赤脚",
    # 动作/姿态
    "sitting": "坐姿", "standing": "站姿", "lying": "躺姿", "kneeling": "跪姿",
    "smile": "微笑", "blush": "脸红", "closed": "闭", "open": "张",
    "looking": "看向", "viewer": "镜头", "solo": "单人", "squatting": "蹲姿",
    "cat": "猫", "rabbit": "兔", "fox": "狐", "wolf": "狼", "pointy": "尖",
    "heart": "爱心", "flower": "花", "tongue": "舌", "bonnet": "童帽",
    # 场景
    "interior": "室内", "exterior": "室外", "background": "背景",
    "simple": "简单", "gradient": "渐变", "blurry": "模糊",
    # 数量/其他
    "girl": "少女", "girls": "少女", "boy": "少年", "boys": "少年",
    "multiple": "多人", "two": "双", "one": "单",
    "large": "大", "small": "小", "huge": "巨大", "medium": "中",
}

# 翻译后若仍是这些纯词素拼接、没有可读意义，则保留英文
_NO_TRANSLATE = {
    "sensitive", "questionable", "explicit", "general", "safe",
}


def zh(raw: str) -> str:
    """把英文标签翻译成中文。查不到就原样返回，不猜测。"""
    if not raw:
        return raw
    key = raw.strip().lower().replace(" ", "_")
    if key in _NO_TRANSLATE:
        return ""
    if key in _EXACT:
        return _EXACT[key]

    # 组合词：按下划线拆分，每个词素能翻译才翻，否则整体保留英文
    parts = key.split("_")
    if len(parts) < 2:
        return raw
    out: list[str] = []
    for p in parts:
        if p in _EXACT:
            out.append(_EXACT[p])
        elif p in _MORPH:
            out.append(_MORPH[p])
        else:
            return raw  # 有词素查不到 → 保留英文，避免半中半英的怪异结果
    return "".join(out)


def zh_with_raw(raw: str) -> str:
    """返回「中文(英文)」形式，用于标签展示时兼顾可读性与可搜索性。"""
    c = zh(raw)
    return f"{c}({raw})" if c and c != raw else raw


def to_raw(q: str) -> list[str]:
    """把中文搜索词反查成对应英文标签，供搜索框用中文也能命中。

    返回所有中文含义命中 q 的英文标签（可能多个，如「发」→ 多个发色标签）。
    """
    q = q.strip().lower()
    if not q:
        return []
    hits = []
    for en, cn in _EXACT.items():
        if q == cn.lower() or q in cn.lower():
            hits.append(en)
    # 词素级：中文词素命中时也把含该词素的完整标签找出来
    for en, cn in _EXACT.items():
        if en in hits:
            continue
        for mo, mz in _MORPH.items():
            if mz and q == mz and mo in en:
                hits.append(en)
                break
    return hits
