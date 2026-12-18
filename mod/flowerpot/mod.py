# -*- coding: utf-8 -*-
"""花盆：跨天浇水才计数，按次数进阶；开花后随机花色。"""
from __future__ import annotations

import random

NAME = "flowerpot"
DESCRIPTION = "会随浇水长大的花盆"
IMAGES = True

TOTAL = 8                      # 到第 8 次浇水就成熟
RAINBOW_RATE = 0.05

COLORS = ["violet", "yellow", "green", "blue", "indigo", "orange", "red"]
COLOR_NAME = {
    "violet": "紫罗兰",
    "yellow": "鹅黄",
    "green": "青绿",
    "blue": "天蓝",
    "indigo": "靛蓝",
    "orange": "橘黄",
    "red": "朱红",
    "rainbow": "彩虹",
}

STAGES = [
    {"key": "seed", "until": 2, "name": "花盆_种子", "label": "种子期", "image": "pot_seed.png"},
    {"key": "sprout", "until": 5, "name": "花盆_幼苗", "label": "幼苗期", "image": "pot_sprout.png"},
    {"key": "flower", "until": 10 ** 6, "name": "花盆_鲜花", "label": "开花", "image": None},
]

LOOKS = {
    "seed": [
        "土面结了一层浅浅的干壳，底下什么都看不见。",
        "土是深褐色的，表面有几道细细的裂纹。",
        "盆里的土鼓着一个小包，像底下有东西在顶。",
    ],
    "sprout": [
        "两片嫩叶刚展开一半，叶尖还卷着，颜色偏黄绿。",
        "土面裂开一道小缝，绿芽从缝里探出来，顶着一点土渣。",
        "小苗朝着窗户那边歪，叶子摸上去凉凉的。",
    ],
    "flower": [
        "一朵{color}的小花立在盆中央，五片花瓣，边缘微微卷着。",
        "花开在最高的那根枝上，{color}的一小团，凑近能闻到一点甜味。",
        "花瓣是{color}的，层层叠着，底下还有两三个没开的花苞。",
    ],
    "rainbow": [
        "一朵彩虹色的花！花瓣从红到紫一圈一圈地变，太阳底下像有光在里头流。",
        "开出了一朵彩虹色的花，每一片花瓣的颜色都不一样，风一吹就晃出一层光。",
    ],
}

TODAY_WATERED = [
    "刚浇过，土是湿的，指尖按下去有点软。",
    "水渗下去了，土面颜色深了一层。",
    "盆底那个孔滴了两滴水，土正湿着。",
]

TODAY_DRY = [
    "今天还没浇水，土面有点发干。",
    "土摸着是干的，边缘有一圈浅浅的白。",
    "还没浇，叶子蔫了一点点。",
]

BLOOM_SMELL = "闻起来有股淡淡的甜味。"


def _stage_of(count: int):
    for stage in STAGES:
        if count <= stage["until"]:
            return stage
    return STAGES[-1]


def _rng(key: str) -> random.Random:
    return random.Random(key)


def _next_hint(stage_key: str, count: int) -> str:
    if stage_key == "seed":
        return "再浇 %d 次就发芽" % max(1, 3 - count)
    if stage_key == "sprout":
        return "再浇 %d 次就开花" % max(1, 6 - count)
    return "已经开花了，之后浇水就是照看它"


def _describe(data: dict, today: str) -> str:
    count = int(data.get("waterings", 0))
    stage = _stage_of(count)
    key = stage["key"]
    color = data.get("color") or ""
    seed = "%s|%d|%s" % (key, count, today)
    rng = _rng(seed)

    if key == "flower" and color:
        color_cn = COLOR_NAME.get(color, color)
        look = rng.choice(LOOKS["rainbow"] if color == "rainbow" else LOOKS["flower"])
        look = look.replace("{color}", color_cn)
        if color == "rainbow":
            variety = "彩虹（稀有）"
        else:
            variety = "%s（普通）" % color_cn
        smell = " " + BLOOM_SMELL
    else:
        look = rng.choice(LOOKS[key])
        variety = ""
        smell = ""

    today_line = rng.choice(
        TODAY_WATERED if data.get("last_watered") == today else TODAY_DRY)

    head = "【花盆 · %s】第 %d 次浇水（共 %d 次）" % (stage["label"], count, TOTAL)
    lines = [head, "样子：" + look + smell, "今天：" + today_line]
    if variety:
        lines.append("品种：" + variety)
    lines.append("下一步：" + _next_hint(key, count) + "。")
    lines.append("（用法：item_use 一次 = 浇一次水；一天只算一次）")
    return "\n".join(lines)


def _pick_color(rng: random.Random):
    if not COLORS:
        return "rainbow", "pot_flower_rainbow.png"
    if rng.random() < RAINBOW_RATE:
        return "rainbow", "pot_flower_rainbow.png"
    color = rng.choice(COLORS)
    return color, "pot_flower_%s.png" % color


def _image_of(ctx, filename: str) -> str:
    if not filename or ctx is None:
        return ""
    try:
        return ctx.image(filename)
    except Exception:
        return ""


def water(ctx, item, params):
    data = dict(item.get("extraData") or {})
    today = ctx.now().strftime("%Y-%m-%d")
    count = int(data.get("waterings", 0))
    name = data.get("name") or item.get("name") or ""

    # 今天已经浇过
    if data.get("last_watered") == today:
        return {
            "result": "今天已经浇过水了，土还是湿的",
            "description": _describe(data, today),
            "consume": False,
            "say": "今天浇过了，明天再来～",
        }

    count += 1
    data["waterings"] = count
    data["last_watered"] = today
    stage = _stage_of(count)
    data["stage"] = stage["name"]
    data["stage_key"] = stage["key"]

    say = "水渗下去了。"
    image = _image_of(ctx, stage["image"])
    display_name = stage["name"]

    if stage["key"] == "flower":
        if not data.get("color"):
            color, filename = _pick_color(_rng("bloom|%d" % count))
            data["color"] = color
            data["rarity"] = "rare" if color == "rainbow" else "common"
            data["image_file"] = filename
            data["bloomed_at"] = count
        filename = data.get("image_file") or ("pot_flower_%s.png" % data.get("color"))
        image = _image_of(ctx, filename)
        color_cn = COLOR_NAME.get(data.get("color"), "花")
        display_name = "花盆_鲜花（%s）" % color_cn
        if data.get("rarity") == "rare":
            say = "开花了——是彩虹色的！这种很少见。"
        else:
            say = "开花了，是%s的。" % color_cn
        # 开花后浇水：加心情
        if count > int(data.get("bloomed_at", count)):
            mood = ctx.state.mood
            ctx.set_mood(valence=min(100, mood["valence"] + 2),
                         curiosity=min(100, mood["curiosity"] + 1))
            say = "又浇了一次，%s的花瓣抖了抖。" % color_cn

    return {
        "result": "浇了第 %d 次水，现在是「%s」" % (count, display_name),
        "description": _describe(data, today),
        "extraData": data,
        "image": image,
        "say": say,
    }


ACTIONS = {"water": water}
