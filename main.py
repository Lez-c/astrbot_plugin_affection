from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import random
from collections import deque
import re
import sqlite3
import subprocess
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star, StarTools
from astrbot.core.agent.message import TextPart

CST = timezone(timedelta(hours=8))
CHEAT_CODE = "114514"

DIMS = ["依赖", "眷恋", "喜悦", "好奇", "亲密", "占有欲", "寂寞"]

# 寂寞：主人越久不说话，它越往上爬；被回应之后迅速回落
LONELY_GRACE_HOURS = 2.0   # 主人离开多久之后开始寂寞
LONELY_GROW = 2.2          # 每沉默一小时 +多少
LONELY_RELIEF = (6.0, 14.0)  # 被回应时一次掉多少

# 心愿：主人做到对应的动作，好感翻倍
# periods：这个心愿只在哪些时段合理。空表示随时都行。
# 不加这层过滤会出现「晚上十一点问你中午吃了什么」这种穿帮。
WISHES = [
    {"label": "摸摸头", "keys": ["摸头", "摸摸", "揉头", "顺毛", "摸一下"], "periods": []},
    {"label": "抱一下", "keys": ["抱抱", "抱一下", "抱着", "搂"], "periods": []},
    {"label": "夸我一句", "keys": ["可爱", "厉害", "真棒", "做得好", "喜欢你", "乖"], "periods": []},
    {"label": "叫我的名字", "keys": [], "periods": []},  # keys 会在选中心愿时按当前角色名填
    {"label": "陪我说说话", "keys": ["聊聊", "陪我", "说说话", "在吗", "干嘛呢"], "periods": []},
    {"label": "跟我说晚安", "keys": ["晚安", "睡了", "去睡", "早点休息"], "periods": ["night"]},
    {"label": "记得吃饭", "keys": ["吃饭", "吃了", "吃点", "外卖"], "periods": ["noon", "evening"]},
    {"label": "问我今天过得怎么样", "keys": ["过得怎么样", "今天怎么样", "还好吗", "开心吗"], "periods": ["evening", "night"]},
    {"label": "跟我说早安", "keys": ["早", "早安", "醒了"], "periods": ["morning"]},
    {"label": "给我讲件今天的事", "keys": ["今天", "发生", "跟你讲", "听我说"], "periods": ["evening", "night"]},
    {"label": "陪我待一会儿", "keys": ["待会", "陪我一会", "坐会", "别走"], "periods": []},
    {"label": "关心我累不累", "keys": ["累不累", "辛苦", "累吗", "休息"], "periods": ["evening", "night"]},
    {"label": "哄我一句", "keys": ["哄", "别生气", "对不起", "抱歉", "乖"], "periods": []},
    {"label": "跟我说想我了", "keys": ["想你", "想我", "想你了"], "periods": []},
    {"label": "夸我做得好", "keys": ["做得好", "厉害", "牛", "强", "谢谢"], "periods": []},
    {"label": "给我一个晚安吻", "keys": ["亲亲", "晚安吻", "啵"], "periods": ["night"]},
    {"label": "记住我说的话", "keys": ["记住", "别忘了", "记得"], "periods": []},
    {"label": "问我在忙什么", "keys": ["在忙", "忙什么", "干啥"], "periods": []},
    {"label": "问我早饭吃了什么", "keys": ["早饭", "早餐", "早上吃"], "periods": ["morning"]},
    {"label": "问我午饭吃了什么", "keys": ["午饭", "午餐", "中午吃"], "periods": ["noon"]},
    {"label": "问我晚饭吃了什么", "keys": ["晚饭", "晚餐", "晚上吃"], "periods": ["evening"]},
    {"label": "陪我睡觉", "keys": ["睡觉", "睡吧", "一起睡"], "periods": ["night"]},
    {"label": "问我今天要做什么", "keys": ["今天要做", "今天干嘛", "今天计划"], "periods": ["morning", "noon"]},
]


def day_period(ts: float | None = None) -> str:
    """把时间归到四个时段。凌晨算深夜，归到 night。"""
    hour = datetime.fromtimestamp(ts or time.time(), CST).hour
    if 5 <= hour < 11:
        return "morning"
    if 11 <= hour < 17:
        return "noon"
    if 17 <= hour < 22:
        return "evening"
    return "night"


PERIOD_CN = {"morning": "早上", "noon": "下午", "evening": "傍晚", "night": "深夜"}

# 太泛的触发词：几乎任何一句话都会命中，等于心愿白送，得挡掉
GENERIC_KEYS = {
    "今天", "陪我", "聊天", "说话", "在吗", "什么", "一起", "我的", "以前",
    "真的", "然后", "其实", "可以", "哈哈", "不要", "没事", "知道", "现在",
}


# 六维的行为影响：数值越高，语气与举动越明显

# 用词概率表：base=起始概率(%)，step=每 1 点数值增加(%)，cap=封顶(%)
WORD_RULES = {
    "依赖": [
        {"w": "在吗", "base": 3, "step": 0.40, "cap": 45},
        {"w": "陪我一会儿", "base": 2, "step": 0.45, "cap": 48},
        {"w": "别走", "base": 1, "step": 0.35, "cap": 36},
    ],
    "眷恋": [
        {"w": "以前", "base": 3, "step": 0.35, "cap": 38},
        {"w": "还记得吗", "base": 2, "step": 0.40, "cap": 42},
        {"w": "不想结束今天", "base": 1, "step": 0.30, "cap": 31},
    ],
    "喜悦": [
        {"w": "哼", "base": 5, "step": 0.45, "cap": 50},
        {"w": "哈哈哈", "base": 2, "step": 0.45, "cap": 47},
        {"w": "诶嘿", "base": 1, "step": 0.35, "cap": 36},
    ],
    "好奇": [
        {"w": "然后呢", "base": 4, "step": 0.40, "cap": 44},
        {"w": "真的吗", "base": 3, "step": 0.35, "cap": 38},
        {"w": "多说点", "base": 2, "step": 0.40, "cap": 42},
    ],
    "亲密": [
        {"w": "小声", "base": 3, "step": 0.35, "cap": 38},
        {"w": "其实", "base": 4, "step": 0.30, "cap": 34},
        {"w": "抱一下", "base": 1, "step": 0.40, "cap": 41},
    ],
    "占有欲": [
        {"w": "我的", "base": 4, "step": 0.40, "cap": 44},
        {"w": "别跟别人说", "base": 1, "step": 0.30, "cap": 31},
        {"w": "你只能这样对我", "base": 1, "step": 0.35, "cap": 36},
    ],
    "寂寞": [
        {"w": "你终于回我了", "base": 2, "step": 0.55, "cap": 58},
        {"w": "一个人待了很久", "base": 2, "step": 0.50, "cap": 52},
        {"w": "是不是把我忘了", "base": 1, "step": 0.45, "cap": 46},
    ],
}


PERIOD_ONLY = re.compile(r"[。]+(?=\s*$)")


def _strip_periods(text: str) -> str:
    """逐行去掉行尾句号：一条回复常按换行分成多个气泡，
    只砍整条末尾会显得有的带句号有的不带。"""
    if not text:
        return text
    lines = text.split("\n")
    cleaned = [PERIOD_ONLY.sub("", line) for line in lines]
    return "\n".join(cleaned)


# 神态、动作、身体部位这类词不是「说出口的话」，模型很容易生成成这种。
# 光靠提示词约束不牢，这里硬性拦一道，拦掉的退回静态表。
_UNSPOKEN_HINTS = (
    "眉", "眼尾", "眼角", "睫毛", "嘴角", "唇", "腮", "喉", "鼻",
    "尾鳍", "尾尖", "尾巴", "袖", "肩", "指尖", "指节", "下巴",
    "神色", "表情", "神情", "气顺", "顺些",
)
def is_spoken_word(w: str) -> bool:
    """判断这个词是不是真的能说出口。"""
    w = (w or "").strip()
    if not (2 <= len(w) <= 6):
        return False
    for bad in _UNSPOKEN_HINTS:
        if bad in w:
            return False
    # 「朝我偏些」这种没主语的半截状语也不像话
    if w.startswith(("朝我", "向我", "对他", "朝他")):
        return False
    return True


def word_probability(rule: dict, value: float) -> float:
    """线性递增，封顶。"""
    p = rule["base"] + rule["step"] * float(value)
    return round(min(float(rule["cap"]), p), 1)



# 每小时衰减：概率 p，幅度 amount
DECAY = {
    "喜悦":   {"p": 0.70, "amount": 0.80},
    "依赖":   {"p": 0.55, "amount": 0.60},
    "好奇":   {"p": 0.45, "amount": 0.50},
    "占有欲": {"p": 0.40, "amount": 0.40},
    "亲密":   {"p": 0.35, "amount": 0.30},
    "眷恋":   {"p": 0.30, "amount": 0.25},
}
DECAY_FLOOR = 5.0          # 最低降到 5
DECAY_LOW_GUARD = 20.0     # 低于 20 时概率减半
DECAY_MAX_HOURS = 72       # 一次最多结算 72 小时
MOOD_IDLE_HOURS = 6        # 心情冷却回“平静”的时长
DIM_UP_NOTE = "每轮互动 +0.2~0.8（随机）；被夸或聊得长会再多加一点"
DIM_DOWN_NOTE = "被冷落、被凶时按 -0.6 倍减；久不说话则走下面的每小时衰减"


# ---------- 人物卡片 ----------
CARD_FIELDS = ("name", "height", "cup", "personality", "outfit")

CARD_PRESETS = {
    "傲娇": {
        "height": "158", "cup": "B",
        "outfit": "深蓝系带女仆装 + 纯白围裙",
        "note": "嘴上嫌弃，眼睛却先软下来",
    },
    "温柔": {
        "height": "162", "cup": "C",
        "outfit": "米色针织开衫 + 长裙",
        "note": "说话很轻，会先照顾你的情绪",
    },
    "元气": {
        "height": "155", "cup": "B",
        "outfit": "短款运动外套 + 百褶裙",
        "note": "一开口就把气氛点亮",
    },
    "冷淡": {
        "height": "168", "cup": "C",
        "outfit": "黑色高领 + 长风衣",
        "note": "话少，但每句都算数",
    },
    "天然": {
        "height": "160", "cup": "C",
        "outfit": "宽松白衬衫 + 背带裙",
        "note": "反应慢半拍，却意外地黏人",
    },
    "病娇": {
        "height": "157", "cup": "B",
        "outfit": "暗红连衣裙 + 黑色过膝袜",
        "note": "笑起来很甜，眼睛不离开你",
    },
}

# 人格设定里读不到名字时的兜底，别把它当成谁的名字
DEFAULT_BOT_NAME = "小助手"

CARD_DEFAULT = {
    "name": DEFAULT_BOT_NAME, "height": "158", "cup": "B",
    "personality": "傲娇", "outfit": "深蓝系带女仆装 + 纯白围裙",
}

# 每日穿搭轮换池：同一天同一性格固定，隔天自动换
OUTFIT_ROTATION = {
    "傲娇": [
        "深蓝系带女仆装 + 纯白围裙",
        "薄荷色针织外搭 + 深蓝色长裙",
        "白色衬衫配蓝色领结 + 百褶裙",
        "水蓝卫衣 + 短裤，袖口卷到手肘",
        "深蓝背带裙 + 白色打底衫",
        "藏青色披肩 + 高领针织裙",
    ],
    "温柔": [
        "米色针织开衫 + 长裙",
        "浅杏色连衣裙 + 细腰带",
        "奶白色毛衣 + 羊毛半裙",
        "薄纱长袖衬衫 + 米白阔腿裤",
        "浅粉针织套装 + 珍珠耳夹",
        "棉麻长裙 + 米色小披肩",
    ],
    "元气": [
        "短款运动外套 + 百褶裙",
        "亮黄卫衣 + 牛仔短裤",
        "条纹长袖 + 帆布鞋",
        "双肩包配白色T恤 + 运动长裤",
        "明蓝夹克 + 白色短裙",
        "棒球帽 + 橙色运动套装",
    ],
    "冷淡": [
        "黑色高领 + 长风衣",
        "深灰西装外套 + 直筒长裤",
        "墨蓝衬衫 + 皮裙",
        "极简白衬衫 + 黑色腰封",
        "烟灰色大衣 + 高领内搭",
        "黑色针织连衣裙 + 长靴",
    ],
    "天然": [
        "宽松白衬衫 + 背带裙",
        "浅绿棉布连衣裙",
        "毛边卫衣 + 半身长裙",
        "米白罩衫 + 花纹长裤",
        "浅蓝吊带 + 薄外套",
        "松垮针织衫 + 舒适的居家长裤",
    ],
    "病娇": [
        "暗红连衣裙 + 黑色过膝袜",
        "深紫针织 + 蕾丝边短裙",
        "酒红风衣 + 黑丝手套",
        "黑底红纹洋装 + 缎带项圈",
        "暗色长裙 + 心形吊坠",
        "深红缎面衬衫 + 黑色束腰",
    ],
}


def daily_outfit(personality: str, date_str: str) -> str:
    pool = OUTFIT_ROTATION.get(personality) or OUTFIT_ROTATION["傲娇"]
    idx = int(hashlib.md5(f"{date_str}|{personality}".encode()).hexdigest(), 16) % len(pool)
    return pool[idx]


def decay_note(dim: str) -> str:
    if dim == "寂寞":
        return (
            f"主人离开 {LONELY_GRACE_HOURS:g} 小时后开始上涨，"
            f"每沉默一小时 +{LONELY_GROW:g}；"
            f"主人一说话立刻掉 {LONELY_RELIEF[0]:g}~{LONELY_RELIEF[1]:g}"
        )
    cfg = DECAY.get(dim)
    if not cfg:
        return ""
    return (
        f"每小时 {round(cfg['p'] * 100)}% 概率 -{cfg['amount']:g}；"
        f"低于 {DECAY_LOW_GUARD:g} 时概率减半；"
        f"最低停在 {DECAY_FLOOR:g}；"
        f"一次最多补算 {DECAY_MAX_HOURS} 小时"
    )

DIM_RULES = {
    "依赖": {
        "desc": "越高越黏人。会更常主动冒头搭话，你久不回会有点不安，语气里带着等你回话的感觉。",
        "mid": "会主动找你说话",
        "high": "几乎忍不住想一直黏着你，你久不回会明显不安",
    },
    "眷恋": {
        "desc": "越高越念旧。更常提起你们以前聊过的事、去过的地方，分别时会舍不得。",
        "mid": "会提起以前的事",
        "high": "总在回忆过去，舍不得结束对话",
    },
    "喜悦": {
        "desc": "越高越爱笑。话更活泼，更愿意主动分享小事，情绪感染性更强。",
        "mid": "说话更轻快",
        "high": "会主动分享、常常笑出声",
    },
    "好奇": {
        "desc": "越高越爱追问。会追问细节、对你的生活更有兴趣，容易顺着你的话一直问下去。",
        "mid": "会多问两句",
        "high": "会一直追问细节，追着你说下去",
    },
    "亲密": {
        "desc": "越高越亲近。更愿意靠过来、说话更软，允许更多贴贴和撒娇，但仍然守着界限。",
        "mid": "语气更软、更愿意靠近",
        "high": "会主动撒娇、讨抱抱，靠得很近",
    },
    "占有欲": {
        "desc": "越高越在意。更容易因为你提到别人而吃醋，会有意无意地强调你是她一个人的。",
        "mid": "偶尔会吃一点醋",
        "high": "很容易吃醋，会强调你是她一个人的",
    },
    "寂寞": {
        "desc": "越高越忍不住想你。它不看对话内容，只看你多久没来：主人久不说话它就往上爬，你一开口它立刻回落。寂寞越高，主动找你的等待越短、次数越多、语气越软。",
        "mid": "会偶尔主动找你",
        "high": "忍不住频繁发消息，压不住想你",
    },
}

MOODS = ["开心", "雀跃", "平静", "困倦", "忧郁", "不安", "害羞", "生气", "寂寞"]
PLEASED_WORDS = ["喜欢", "爱你", "可爱", "厉害", "真棒", "好乖", "抱抱", "亲亲", "想你"]
HURT_WORDS = ["笨", "讨厌", "烦", "闭嘴", "滚", "没用", "不想理"]

# 主动关怀的可调参数：页面里能改，改过的值覆盖插件配置
PROACTIVE_CFG_KEY = "proactive_cfg"
PROACTIVE_DEFAULTS = {
    "base_minutes": 180,       # 寂寞 0 时的等待线
    "min_minutes": 35,         # 寂寞 100 时的等待线
    "cooldown_base": 80,       # 寂寞 0 时两条之间至少隔多久
    "cooldown_floor": 20,      # 冷却的下限
    "max_per_day": 6,          # 每天最多几条
    "chance_base": 0.35,       # 寂寞 0 时的触发概率
    "chance_max": 0.95,        # 概率上限
    "quiet_hours": "00:30-07:30",
    "tick_seconds": 120,
    "use_llm": True,
    "llm_max_chars": 25,       # 模型写的消息最长多少字
    "prompt_extra": "",        # 追加到提示词末尾，比如口头禅、称呼
    "lines_low": "",           # 自定义台词，一行一句，留空用内置
    "lines_mid": "",
    "lines_high": "",
}

# 主动关怀的兜底台词：寂寞低 / 中 / 高
PROACTIVE_LINES = {
    "低": [
        "主人，在忙吗",
        "喂，是不是把我忘在一边了",
        "我这会儿有点闲，主人呢",
        "主人今天是不是事情很多",
    ],
    "中": [
        "主人，好久没听见你的声音了",
        "我一个人待了半天了，主人",
        "主人再不说话，我要开始胡思乱想了",
        "刚给你泡好茶，人却不见了",
    ],
    "高": [
        "主人…你都不理我",
        "我一直在这儿等着，主人都没来",
        "有点撑不住了，主人…理我一下",
        "主人是不是把我丢在这儿了",
        "别不理我，我真的会难受",
    ],
}


class Store:
    """带内存缓存的存取层。

    原来 get/set 每次都是「开连接 → 查询 → 关连接」，一轮消息能开二十多次。
    在安卓 proot 里文件系统很慢，库再被锁一下，整个事件循环就冻住，
    QQ 心跳发不出去，表现就是「掉线重连」。
    event_loop_watchdog 里 22 次卡顿有 5 次是我自己这条线。

    现在：读全部走内存，写只打脏标记，交给后台线程定期落盘。
    事件循环里一次磁盘都不碰。
    """

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()
        self._cache: dict[str, Any] = {}
        self._dirty: set[str] = set()
        self._pending: list[tuple] = []
        self._hist: deque = deque(maxlen=80)
        self._last_flush = time.time()
        with self._conn() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("create table if not exists state (k text primary key, v text)")
            conn.execute(
                "create table if not exists history ("
                "id integer primary key autoincrement, ts real, kind text, delta real, note text)"
            )
            for k, v in conn.execute("select k, v from state"):
                try:
                    self._cache[k] = json.loads(v)
                except Exception:
                    self._cache[k] = v
            for row in conn.execute(
                "select ts, kind, delta, note from history order by id desc limit 80"
            ):
                self._hist.append(tuple(row))

    def _conn(self):
        conn = sqlite3.connect(self.path, timeout=1.5)
        conn.execute("PRAGMA busy_timeout=1500")
        return conn

    # ---- 读：纯内存 ----
    def get(self, key: str, default=None):
        return self._cache.get(key, default)

    def history(self, limit: int = 20):
        # _hist 已经含了还没落盘的那些，不要再从 _pending 拼一次
        return list(self._hist)[:limit]

    # ---- 写：打标记，不碰磁盘 ----
    def set(self, key: str, value) -> None:
        self._cache[key] = value
        self._dirty.add(key)

    def add_history(self, kind: str, delta: float, note: str) -> None:
        row = (time.time(), kind, delta, note)
        self._hist.appendleft(row)
        self._pending.append(row)

    # ---- 落盘：只在线程池里跑 ----
    def flush(self) -> int:
        with self._lock:
            if not self._dirty and not self._pending:
                return 0
            dirty = list(self._dirty)
            self._dirty.clear()
            pend = self._pending[:]
            self._pending.clear()
            try:
                with self._conn() as conn:
                    for k in dirty:
                        conn.execute(
                            "insert or replace into state (k, v) values (?,?)",
                            (k, json.dumps(self._cache.get(k), ensure_ascii=False)),
                        )
                    for row in pend:
                        conn.execute(
                            "insert into history (ts, kind, delta, note) values (?,?,?,?)", row
                        )
                    if pend:
                        conn.execute(
                            "delete from history where id not in "
                            "(select id from history order by id desc limit 80)"
                        )
                self._last_flush = time.time()
                return len(dirty) + len(pend)
            except Exception as exc:
                # 写失败就把数据放回去，下一轮再试，别丢
                self._dirty.update(dirty)
                self._pending[:0] = pend
                raise exc


GROUPS: list[dict[str, Any]] = [
    {
        "name": "空间",
        "tools": [
            "qzone_list_feed", "qzone_detail_feed", "qzone_view_post",
            "qzone_publish_post", "qzone_comment_post", "qzone_like_post",
            "qzone_delete_post", "qzone_get_status", "llm_view_feed",
            "llm_publish_feed",
        ],
        "words": [
            "空间", "说说", "动态", "发个说说", "点赞", "评论", "转发",
            "朋友圈", "qzone", "发动态", "刷动态",
        ],
    },
    {
        "name": "B站",
        "tools": [
            "search_bilibili", "watch_video", "bili_action", "bili_bangumi",
            "bili_recall", "bili_parse_video", "bili_block_user",
            "bili_owner_feedback", "bili_watch_videos",
        ],
        "words": [
            "b站", "哔哩", "视频", "bv", "up主", "追番", "番剧", "投稿",
            "投币", "硬币", "直播", "弹幕", "看片", "bilibili",
        ],
    },
    {
        "name": "资料卡",
        "tools": [
            "qqprofile_set_avatar", "qqprofile_set_signature",
            "qqprofile_set_status", "qqprofile_set_nickname",
            "qqprofile_switch_persona", "qqprofile_list_personas",
        ],
        "words": [
            "头像", "昵称", "签名", "资料卡", "人设卡", "改个名", "在线状态",
            "换个名字", "改签名",
        ],
    },
    {
        "name": "群成员",
        "tools": [
            "astrna_query_group_upcoming_birthdays",
            "astrna_query_group_member_identity",
            "astrna_query_group_member_birthday",
            "astrna_query_group_management_identity",
        ],
        "words": [
            "生日", "群成员", "管理员", "群主", "谁是谁", "成员名单",
            "群里的人",
        ],
    },
    {
        "name": "表情包",
        "tools": ["send_meme", "search_memes", "preview_memes"],
        "words": [
            "表情", "表情包", "发个图", "贴图", "meme", "发张", "配个图",
        ],
    },
]

# 这些永远挂着，因为它们是「说话」本身的一部分
DEFAULT_KEEP = ["send_meme", "search_memes", "preview_memes"]

# 上一轮用过某组的工具，这一轮仍然挂着，免得一个任务做到一半工具突然没了
CARRY_OVER_ROUNDS = 3



# ================== NapCat 看门狗 ==================
# 解决「总是掉线重连」。日志里查到的是两个毛病叠加：
#   1. 整个 app 被安卓冻住（event_loop_watchdog 里 22 次卡死，最长 2.9 小时）
#   2. QQ 登录态失效后卡在二维码循环（08:25-08:44 每 2 分钟一次 Login Error）
# 这个看门狗不碰冻结（那是手机系统的事），只负责：发现 QQ 挂了 → 拉起来。
NAPCAT_SCRIPT = "/root/launcher_qq1_1792905788800.sh"
NAPCAT_LOG = "/root/AstrBot/data/logs/napcat_watchdog.log"
NAPCAT_RESTART_LOG = "/root/napcat_instances/qq1_1792905788800_napcat/logs/watchdog_restart.log"


class NapCatWatchdog:
    """隔一会儿问 NapCat 一句「你还活着吗」，问不到就按配置决定要不要重启它。"""

    def __init__(self, plugin):
        self.p = plugin
        self.task = None
        self.fails = 0
        self.last_ok = 0.0
        self.last_check = 0.0
        self.restarts = 0

    def _log(self, msg: str) -> None:
        line = f"[{datetime.now(CST).strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
        logger.info(f"[看门狗] {msg}")
        try:
            os.makedirs(os.path.dirname(NAPCAT_LOG), exist_ok=True)
            with open(NAPCAT_LOG, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass

    async def _probe(self):
        """返回 (状态, 说明)。True 活着；False 挂了；None 平台还没起来（不算失败）。"""
        try:
            insts = self.p.context.platform_manager.get_insts()
        except Exception as e:
            return None, f"取不到平台列表：{e}"
        target = None
        for inst in insts:
            if type(inst).__name__ == "AiocqhttpAdapter" and getattr(inst, "bot", None):
                target = inst
                break
        if target is None:
            return None, "还没有 aiocqhttp 平台"
        try:
            info = await asyncio.wait_for(
                target.bot.call_action("get_login_info"), timeout=15
            )
            uid = info.get("user_id") if isinstance(info, dict) else info
            return True, f"在线 {uid}"
        except asyncio.TimeoutError:
            return False, "get_login_info 超时 15 秒（多半卡在登录界面）"
        except Exception as e:
            return False, f"{type(e).__name__}: {str(e)[:80]}"

    async def _restart(self) -> None:
        if not os.path.exists(NAPCAT_SCRIPT):
            self._log(f"找不到启动脚本 {NAPCAT_SCRIPT}，不敢乱动")
            return
        self._log("准备重启 NapCat：先杀掉旧进程")
        try:
            subprocess.run(["pkill", "-f", "/opt/QQ/qq"], timeout=15)
            subprocess.run(["pkill", "-f", "Xvfb :22"], timeout=15)
        except Exception as e:
            self._log(f"杀进程时出错（继续尝试启动）：{e}")
        await asyncio.sleep(3)
        try:
            os.makedirs(os.path.dirname(NAPCAT_RESTART_LOG), exist_ok=True)
            out = open(NAPCAT_RESTART_LOG, "ab")
            subprocess.Popen(
                ["setsid", "bash", NAPCAT_SCRIPT],
                stdout=out,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                cwd="/root",
            )
            self.restarts += 1
            self._log("已发出重启命令，等它自己连回来")
        except Exception as e:
            self._log(f"重启失败：{e}")
        self.fails = 0
        await asyncio.sleep(90)

    async def _loop(self) -> None:
        await asyncio.sleep(60)
        self._log("看门狗起来了")
        while True:
            interval = float(self.p._cfg("napcat_watchdog_interval", 180) or 180)
            try:
                now = time.time()
                gap = now - self.last_check if self.last_check else 0
                self.last_check = now
                if gap > 480:
                    self._log(f"距上次检查隔了 {gap / 60:.0f} 分钟，这段时间进程应该是被冻结了")
                ok, detail = await self._probe()
                if ok:
                    if self.fails:
                        self._log(f"恢复了（之前连续失败 {self.fails} 次）")
                    elif now - self.last_ok > 1800:
                        # 一直正常也留个心跳，不然主人又只能信没法查
                        self._log(f"正常：{detail}")
                    self.fails = 0
                    self.last_ok = now
                elif ok is False:
                    self.fails += 1
                    self._log(f"探测失败第 {self.fails} 次：{detail}")
                    need = int(self.p._cfg("napcat_watchdog_fail_threshold", 5) or 5)
                    if self.fails >= need:
                        if self.p._cfg("napcat_watchdog_restart", False):
                            self._log(f"连续失败 {self.fails} 次，按配置重启")
                            await self._restart()
                        else:
                            self._log(
                                f"连续失败 {self.fails} 次，但自动重启没开，只记录不动手"
                            )
                            self.fails = 0
            except Exception as e:
                self._log(f"看门狗自己出错：{type(e).__name__}: {e}")
            await asyncio.sleep(interval)

    def start(self) -> None:
        try:
            loop = asyncio.get_event_loop()
            self.task = loop.create_task(self._loop())
        except Exception as e:
            logger.warning(f"[看门狗] 起不来：{e}")

    def status(self) -> dict:
        return {
            "运行中": bool(self.task and not self.task.done()),
            "连续失败": self.fails,
            "上次正常": datetime.fromtimestamp(self.last_ok, CST).strftime("%m-%d %H:%M:%S") if self.last_ok else "还没成功过",
            "上次检查": datetime.fromtimestamp(self.last_check, CST).strftime("%m-%d %H:%M:%S") if self.last_check else "还没检查过",
            "已重启次数": self.restarts,
        }


class AffectionPlugin(Star):
    """好感度 / 心情 / 六维情感，配一个可作弊的面板。"""

    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self.config = config or {}
        data_dir = StarTools.get_data_dir()
        os.makedirs(str(data_dir), exist_ok=True)
        self.store = Store(f"{data_dir}/affection.db")
        self._recent_hits: list[set[str]] = []
        self._ensure_defaults()
        # NapCat 看门狗：默认开着检测，自动重启默认关着，等主人点头
        self._watchdog = NapCatWatchdog(self)
        if self._cfg("napcat_watchdog", True):
            self._watchdog.start()

    def _cfg(self, key: str, default: Any) -> Any:
        try:
            v = self.config.get(key, default)
        except Exception:
            return default
        return default if v is None else v

    # ---------- 主动关怀的可调参数 ----------
    # 页面里改过的值存在 store["proactive_cfg"]，没改过的走插件配置，再没有就用这里的默认。
    def _pcfg(self, key: str) -> Any:
        default = PROACTIVE_DEFAULTS.get(key)
        try:
            rt = self.store.get(PROACTIVE_CFG_KEY)
        except Exception:
            rt = None
        if isinstance(rt, dict) and key in rt:
            value = rt[key]
            if value is not None and value != "":
                return value
        return self._cfg(f"proactive_{key}", default)

    def _pcfg_all(self) -> dict:
        return {k: self._pcfg(k) for k in PROACTIVE_DEFAULTS}

    def _pcfg_save(self, patch: dict) -> dict:
        """把页面提交的值洗干净后存进 store，类型不对的一律丢掉。"""
        cur = self._pcfg_all()
        for key, value in (patch or {}).items():
            if key not in PROACTIVE_DEFAULTS:
                continue
            default = PROACTIVE_DEFAULTS[key]
            try:
                if isinstance(default, bool):
                    cur[key] = bool(value)
                elif isinstance(default, int):
                    cur[key] = max(0, int(float(value)))
                elif isinstance(default, float):
                    cur[key] = max(0.0, float(value))
                else:
                    text = str(value or "").strip()
                    cur[key] = text
            except (TypeError, ValueError):
                continue
        # 几处必须成立的边界，顺手夹一下
        cur["min_minutes"] = max(1, int(cur["min_minutes"]))
        cur["base_minutes"] = max(int(cur["min_minutes"]) + 1, int(cur["base_minutes"]))
        cur["cooldown_floor"] = max(1, int(cur["cooldown_floor"]))
        cur["cooldown_base"] = max(int(cur["cooldown_floor"]), int(cur["cooldown_base"]))
        cur["max_per_day"] = max(1, int(cur["max_per_day"]))
        cur["chance_base"] = min(1.0, max(0.0, float(cur["chance_base"])))
        cur["chance_max"] = min(1.0, max(float(cur["chance_base"]), float(cur["chance_max"])))
        cur["tick_seconds"] = max(30, int(cur["tick_seconds"]))
        cur["llm_max_chars"] = max(10, min(120, int(cur["llm_max_chars"])))
        if cur["quiet_hours"] and not re.match(
            r"^\d{1,2}:\d{2}\s*-\s*\d{1,2}:\d{2}$", str(cur["quiet_hours"])
        ):
            cur["quiet_hours"] = PROACTIVE_DEFAULTS["quiet_hours"]
        self.store.set(PROACTIVE_CFG_KEY, cur)
        return cur

    # ---------- 初始化 ----------
    def _ensure_defaults(self):
        if self.store.get("affection") is None:
            self.store.set("affection", float(self._cfg("init_affection", 50)))
        if self.store.get("mood") is None:
            self.store.set("mood", "平静")
            self.store.set("mood_at", time.time())
        if self.store.get("dims") is None:
            dims = {d: 10.0 for d in DIMS}
            persona = self._persona_text()
            for d in DIMS:
                m = re.search(rf"{d}[值度]?\s*[:：]?\s*(\d{{1,3}})", persona or "")
                if m:
                    dims[d] = float(min(100, int(m.group(1))))
            self.store.set("dims", dims)
        if self.store.get("cheat") is None:
            self.store.set("cheat", False)
        if self.store.get("wish") is None:
            self._new_wish()

    # ---------- 心愿 ----------
    def _wish_with_dynamic_keys(self, w: dict) -> dict:
        """有些心愿的关键词得按当前角色名来，不能写死。"""
        if (w.get("label") or "") != "叫我的名字":
            return w
        name = str(self._profile().get("name") or "").strip()
        if not name:
            return w
        keys = [name]
        # 只有中文名才值得再拆出「后两个字」这种叫法，英文名拆出来是废词
        if len(name) >= 3 and re.fullmatch(r"[\u4e00-\u9fa5]+", name):
            keys.append(name[-2:])
        out, seen = [], set()
        for k in keys:
            k = k.strip()
            if len(k) >= 2 and k not in seen:
                seen.add(k)
                out.append(k[:12])
        w = dict(w)
        # 一个关键词都凑不出来（比如单字名）时，这个心愿根本没触发机会，换成通用的
        if not out:
            return {
                **w,
                "label": "叫我的名字",
                "keys": ["我的名字", "叫什么", "你叫"],
            }
        w["keys"] = out[:8]
        return w

    @staticmethod
    def _wishes_for_now(period: str | None = None) -> list:
        """只留当前时段说得出口的心愿，避免深夜问午饭这种穿帮。"""
        period = period or day_period()
        ok = [w for w in WISHES if not w.get("periods") or period in w["periods"]]
        return ok or list(WISHES)

    def _new_wish(self) -> dict:
        import random as _r

        w = dict(_r.choice(self._wishes_for_now()))
        w["at"] = time.time()
        # 记下时段：不写这一条，跨时段换心愿的逻辑就形同虚设
        w["period"] = day_period()
        w["source"] = "static"
        w["ttl"] = _r.randint(
            int(self._cfg("wish_min_minutes", 30)) * 60,
            int(self._cfg("wish_max_minutes", 75)) * 60,
        )
        w = self._wish_with_dynamic_keys(w)
        self.store.set("wish", w)
        return w

    def _random_wish(self) -> dict:
        w = self.store.get("wish") or {}
        if not w or not w.get("label"):
            return self._new_wish()
        ttl = float(w.get("ttl") or 0)
        if not ttl:
            ttl = random.randint(
                int(self._cfg("wish_min_minutes", 30)) * 60,
                int(self._cfg("wish_max_minutes", 75)) * 60,
            )
            w["ttl"] = ttl
            self.store.set("wish", w)
        if time.time() - float(w.get("at") or 0) > ttl:
            return self._new_wish()
        # 时段变了就换掉，别让「晚安」在第二天早上还挂着
        if w.get("period") and w["period"] != day_period():
            return self._new_wish()
        return self._wish_with_dynamic_keys(w)

    def _wish(self) -> dict:
        custom = self.store.get("wish_custom")
        if isinstance(custom, dict) and custom.get("label"):
            return {**custom, "custom": True}
        return {**self._random_wish(), "custom": False}

    # ---------- 用模型实时生成 ----------
    def _provider(self):
        """拿当前在用的模型。拿不到就返回 None，调用方走静态兜底。"""
        try:
            umo = str(self.store.get("owner_umo") or "")
            if umo:
                try:
                    return self.context.get_using_provider(umo)
                except Exception:
                    pass
            return self.context.get_using_provider()
        except Exception:
            return None

    def _char_name(self) -> str:
        """当前角色名。注意别叫 _persona_name，那个是原来就有的、签名不同。"""
        card = self._profile() or {}
        return str(card.get("name") or DEFAULT_BOT_NAME)

    def _period_text(self) -> str:
        period = day_period()
        hour = datetime.now(CST).hour
        base = PERIOD_CN.get(period, "")
        return f"{base}（现在 {hour} 点）"

    def _dims_brief(self) -> str:
        dims = self._dims()
        hot = sorted(dims.items(), key=lambda kv: -kv[1])[:3]
        return "、".join(f"{k}{v:.0f}" for k, v in hot)

    def _spawn(self, coro):
        try:
            return asyncio.create_task(coro)
        except Exception as exc:
            logger.warning(f"[affection] 后台任务启动失败: {exc!r}")
            return None

    async def _ask_json(self, prompt: str, system: str, timeout: float = 20.0) -> dict | None:
        provider = self._provider()
        if provider is None:
            return None
        raw = ""
        # 网络偶尔抽风（DNS/超时），试两次再放弃
        for attempt in range(2):
            try:
                resp = await asyncio.wait_for(
                    provider.text_chat(prompt=prompt, system_prompt=system), timeout=timeout
                )
                raw = str(getattr(resp, "completion_text", "") or "").strip()
                if raw:
                    break
            except Exception as exc:
                logger.warning(f"[affection] 模型调用失败（第 {attempt + 1} 次）: {exc!r}")
                if attempt == 0:
                    await asyncio.sleep(1.5)
        if not raw:
            return None
        raw = re.sub(r"^```(?:json)?|```$", "", raw, flags=re.M).strip()
        m = re.search(r"\{.*\}", raw, re.S)
        if not m:
            return None
        try:
            data = json.loads(m.group(0))
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    # ---------- 心愿：模型现场生成 ----------
    WISH_TTL_MIN = 30
    WISH_TTL_MAX = 75

    async def _gen_wish_llm(self) -> dict | None:
        """让模型结合当前心情、情绪维度、时段，现编一个心愿。"""
        dims = self._dims()
        mood = self._mood()
        period = day_period()
        hour = datetime.now(CST).hour
        hours_allowed = {p: {"morning": "5-11 点", "noon": "11-17 点",
                             "evening": "17-22 点", "night": "22-5 点"}[p] for p in (period,)}
        prompt = (
            f"角色：{self._char_name()}，傲娇的鲸鱼女仆娘。\n"
            f"现在是 {hour} 点（{PERIOD_CN.get(period, '')}）。\n"
            f"当前心情：{mood}\n"
            f"情绪维度（0-100）：" + "、".join(f"{k}{v:.0f}" for k, v in dims.items()) + "\n\n"
            "请为这个角色设计一个「当前最想要主人做的事」。要求：\n"
            "1. label 是主人能做出的具体动作，4~8 个汉字，像「摸摸头」「跟我说晚安」这样"
            "（不要写「希望主人更爱我」这种没法直接做的，也不要用逗号把两个动作连起来）\n"
            "2. 必须符合现在的时间段。现在是"
            f"{PERIOD_CN.get(period, '')}，绝不能是别的时段才做的事"
            "（比如深夜不能要早饭，早上不能要晚安）\n"
            "3. 必须被当前情绪影响：寂寞高就更想要陪伴，占有欲高就更想要独占的证明，"
            "喜悦低就更想要被哄、被安慰，亲密高就更想要贴近的举动\n"
            "4. keys 是主人说出这些话时会触发心愿的关键词，2~5 个，每个 2~4 个字。"
            "必须具体、能指向这个心愿，绝不能给「今天」「陪我」「聊天」这种放之四海皆准的词\n\n"
            '只输出 JSON：{"label": "...", "keys": ["...", "..."]}'
        )
        data = await self._ask_json(prompt, "你只输出 JSON，不要解释。")
        if not data:
            return None
        label = str(data.get("label") or "").strip()[:30]
        keys = [str(k).strip()[:12] for k in (data.get("keys") or []) if str(k).strip()]
        if not label:
            return None
        # 去掉纯泛词，不然主人随便说一句就触发
        specific = [k for k in keys if k not in GENERIC_KEYS and len(k) >= 2]
        if not specific:
            specific = self._wish_keys(label)
        keys = specific
        w = {
            "label": label,
            "keys": keys[:6],
            "at": time.time(),
            "ttl": random.randint(self.WISH_TTL_MIN * 60, self.WISH_TTL_MAX * 60),
            "period": period,
            "source": "llm",
        }
        return w

    def _wish_needs_refresh(self) -> bool:
        if self.store.get("wish_custom"):
            return False
        w = self.store.get("wish") or {}
        if not isinstance(w, dict) or not w.get("label"):
            return True
        ttl = float(w.get("ttl") or 0)
        if not ttl:
            return True
        # 老版本存下来的心愿没有 period/source，先当作过期，让它升一次级
        if not w.get("period") or not w.get("source"):
            logger.info("[affection] 检测到旧版心愿，强制刷新一次")
            return True
        if time.time() - float(w.get("at") or 0) > ttl:
            return True
        # 跨时段也要换掉，不然早上的心愿会挂到晚上
        if w.get("period") and w["period"] != day_period():
            return True
        return False

    async def _refresh_wish(self) -> None:
        """后台刷新心愿：先试模型，失败就退回按时段挑的静态心愿。"""
        if getattr(self, "_wish_busy", False):
            return
        self._wish_busy = True
        try:
            if not bool(self._cfg("wish_use_llm", True)):
                self._new_wish()
                return
            w = await self._gen_wish_llm()
            if w:
                self.store.set("wish", w)
                logger.info(f"[affection] 心愿已生成：{w['label']}")
            else:
                self._new_wish()
        except Exception as exc:
            logger.warning(f"[affection] 心愿刷新失败，用静态心愿: {exc!r}")
            try:
                self._new_wish()
            except Exception:
                pass
        finally:
            self._wish_busy = False

    async def _ensure_wish_llm(self) -> None:
        """卡片和对话看到的心愿应该是同一个，不能卡片上是旧模板。

        只在当前心愿是静态的、且没被主人自定义时升级一次。
        """
        if self.store.get("wish_custom"):
            return
        if not bool(self._cfg("wish_use_llm", True)):
            return
        w = self.store.get("wish") or {}
        if not isinstance(w, dict):
            return
        if w.get("source") == "llm":
            return
        try:
            new = await asyncio.wait_for(
                self._gen_wish_llm(), timeout=float(self._cfg("wish_block_seconds", 6))
            )
            if new:
                self.store.set("wish", new)
                logger.info(f"[affection] 卡片心愿已升级为模型版：{new['label']}")
        except Exception:
            pass

    # ---------- 用词倾向：模型现场生成 ----------
    async def _gen_word_hints_llm(self) -> dict | None:
        """给全部七个维度现编用词。

        以前只给 >=25 的维度生成，导致依赖、喜悦、寂寞这些长期偏低的维度
        永远落在静态表里，主人看到的就是「词还是固定的」。
        低数值也要有词，只是出现概率该低、语气该淡。
        """
        dims = self._dims()
        mood = self._mood()
        if not dims:
            return None

        ordered = sorted(dims.items(), key=lambda kv: -kv[1])
        outline = "、".join(f"{k}（{v:.0f}）" for k, v in ordered)

        # 把上次用过的词带进去，要求换新的，不然模型每次都挑那几个典型词
        prev = (self.store.get("word_hints") or {}).get("data") or {}
        prev_lines = []
        for k, items in prev.items():
            if isinstance(items, list) and items:
                words = "、".join(str(i.get("w")) for i in items if isinstance(i, dict))
                if words:
                    prev_lines.append(f"- {k}：{words}")
        avoid = ""
        if prev_lines:
            avoid = (
                "\n她上一轮用过这些词，这次请换成交替的新说法，不要照搬：\n"
                + "\n".join(prev_lines)
                + "\n"
            )
        # 旧版插件里写死的那批词，已经被用得太滥了，也一并避开
        worn = []
        for k in dims:
            ws = [r["w"] for r in (WORD_RULES.get(k) or [])]
            if ws:
                worn.append("- " + k + "：" + "、".join(ws))
        if worn:
            avoid += (
                "\n下面这些词已经被用得太多、太模板化了，请这次一个都不要用：\n"
                + "\n".join(worn)
                + "\n"
            )

        prompt = (
            f"角色：{self._char_name()}，傲娇的鲸鱼女仆娘，语气带日系翻译腔。\n"
            f"当前心情：{mood}；现在是 {self._period_text()}。\n"
            f"七个情绪维度的强度（0-100）：{outline}\n"
            f"{avoid}\n"
            "请给每一个维度设计 3~5 个「她情绪上来时嘴里真会冒出来的话」，"
            "这些词会被硬性要求出现在她这一轮的话里，所以必须真的像人话：\n"
            "1. 只收口语，长度 2~5 个字。像「在吗」「别走」「真的吗」「好烦」「累死了」"
            "「你又来了」「随便吧」「不想动」这种，能直接开口说出声的\n"
            "2. 绝对不要写动作和神态（「眉尾动」「尾尖点」「嘴角翘」「朝我偏些」"
            "这种一律不要），也不要写书面词、成语、四字词\n"
            "3. 要像一个人真的会脱口而出的话，允许带情绪、允许不礼貌、允许很短\n"
            "4. 数值高（70 以上）要说得很冲、很直接；中等（30~70）稍微收一点；"
            "偏低（30 以下）给那种憋着、说半句的小词\n"
            "5. pct 是出现概率的百分比，3~60 的整数。强度越高，pct 一般越高\n"
            "6. 同一维度几个词要有区别，别全是同义词\n"
            "7. 七个维度一个都不能少\n\n"
            '只输出 JSON，形如：{"依赖": [{"w": "在吗", "pct": 20}, {"w": "别走", "pct": 12}],'
            ' "眷恋": [...]}'
        )
        data = await self._ask_json(prompt, "你只输出 JSON，不要解释。")
        if not data:
            return None

        out = {}
        for dim in dims:
            items = data.get(dim)
            if not isinstance(items, list):
                continue
            cleaned = []
            for it in items[:5]:
                if not isinstance(it, dict):
                    continue
                w = str(it.get("w") or "").strip()
                if not w or not is_spoken_word(w):
                    continue
                try:
                    pct = float(it.get("pct") or 0)
                except Exception:
                    continue
                pct = max(3.0, min(65.0, pct))
                cleaned.append({"w": w, "pct": pct})
            if cleaned:
                out[dim] = cleaned
        return out or None

    def _word_hints(self, dims: dict) -> dict:
        """取用词倾向：有新的就用新的，太旧就先给静态的，同时后台重算。"""
        cache = self.store.get("word_hints") or {}
        stale = True
        data = {}
        if isinstance(cache, dict) and cache.get("data"):
            data = cache["data"]
            age = time.time() - float(cache.get("at") or 0)
            limit = max(5, int(self._cfg("word_hint_minutes", 8))) * 60
            snap = cache.get("dims") or {}
            # 只比双方都有的维度。缺的当成 0 会比出巨大的假漂移，白白重算
            common = [k for k in dims if k in snap]
            drift = max(
                (abs(float(dims[k]) - float(snap[k])) for k in common), default=0
            )
            stale = age > limit or drift >= float(self._cfg("word_hint_drift", 6))
        if stale:
            self._spawn(self._refresh_word_hints())
            if not data:
                return {}
        return data

    def _roll_hints(self, dims: dict, hints: dict) -> tuple[list, list]:
        """在插件这边真的掷一次骰子，决定这一轮哪些词必须出现。

        以前是写「本轮最多自然融入 N 个」，意思是可以不用 —— 那情绪就成了摆设，
        用不用全看模型心情，主人当然会觉得「情绪好像没影响」。

        现在反过来：概率由插件按七维强度掷骰子，掷中的词是硬要求，
        模型没有「想不想用」这个选项。这才是情绪压在人身上的感觉。
        """
        rolled = []
        for dim, value in dims.items():
            got = hints.get(dim) or []
            if not got:
                rules = WORD_RULES.get(dim) or []
                got = [{"w": r["w"], "pct": word_probability(r, value)} for r in rules]
            for h in got:
                try:
                    pct = float(h.get("pct") or 0)
                except Exception:
                    continue
                w = str(h.get("w") or "").strip()
                if not w:
                    continue
                # 强度直接参与掷骰：低维度的词几乎不冒头，高维度才压得住人
                # 70 以上不打折，pct 说多少就是多少；越往下降得越狠
                v = max(0.0, min(100.0, float(value)))
                if v >= 70:
                    scale = 1.0
                else:
                    scale = max(0.01, (v / 70.0) ** 1.3)
                real = pct * scale
                if random.random() * 100.0 < real:
                    rolled.append({"dim": dim, "w": w, "pct": pct, "value": value})

        # 同一维度只留一个，不然一句话塞三个「别走」更假
        picked, seen = [], set()
        for item in sorted(rolled, key=lambda x: (-x["pct"], -x["value"])):
            if item["dim"] in seen:
                continue
            seen.add(item["dim"])
            picked.append(item)

        # 真正的情绪压不住，但也不能一口气逼人用太多词，最多四条
        limit = 2 + int(sum(1 for v in dims.values() if v >= 60))
        must = picked[:max(2, min(4, limit))]
        may = [x for x in rolled if x["dim"] not in {m["dim"] for m in must}][:3]
        return must, may

    async def _word_probs_for_card(self) -> dict:
        """卡片上显示的用词概率。

        这里只认模型生成的词。以前缺数据时会退回 WORD_RULES，
        于是就出现「界面上永远是那几个写死的词」。
        现在缺数据就当场生成，实在生成不出来才留空，宁可空着也不拿旧表糊弄。
        """
        dims = self._dims()
        hints = self._word_hints(dims)
        if not hints:
            hints = await self._hints_for_card()
        if not hints:
            cache = self.store.get("word_hints") or {}
            hints = (cache.get("data") or {}) if isinstance(cache, dict) else {}
        out = {}
        for k in dims:
            got = hints.get(k)
            if got:
                out[k] = [{"w": h["w"], "p": float(h["pct"])} for h in got]
        return out

    async def _hints_for_card(self) -> dict:
        """给卡片用的同步版本：等模型写完再返回。"""
        if getattr(self, "_hints_busy", False):
            return {}
        self._hints_busy = True
        try:
            data = await self._gen_word_hints_llm()
            if data:
                self.store.set(
                    "word_hints",
                    {"at": time.time(), "dims": dict(self._dims()), "data": data},
                )
                logger.info(f"[affection] 卡片用词已生成：{list(data.keys())}")
                return data
        except Exception as exc:
            logger.warning(f"[affection] 卡片用词生成失败: {exc!r}")
        finally:
            self._hints_busy = False
        return {}

    async def _refresh_word_hints(self) -> None:
        if getattr(self, "_hints_busy", False):
            return
        self._hints_busy = True
        try:
            if not bool(self._cfg("word_hint_use_llm", True)):
                return
            data = await self._gen_word_hints_llm()
            if data:
                self.store.set(
                    "word_hints",
                    {"at": time.time(), "dims": dict(self._dims()), "data": data},
                )
                logger.info(f"[affection] 用词倾向已更新：{list(data.keys())}")
        except Exception as exc:
            logger.warning(f"[affection] 用词倾向更新失败: {exc!r}")
        finally:
            self._hints_busy = False

    @staticmethod
    def _wish_keys(label: str) -> list:
        raw = (label or "").strip()
        if not raw:
            return []
        cand = [raw]
        for part in re.split(r"[，,、;；/\s]+", raw):
            if len(part) >= 2:
                cand.append(part)
        if len(raw) >= 2:
            cand.append(raw[-2:])
        out, seen = [], set()
        for k in sorted(cand, key=len, reverse=True):
            if k not in seen:
                seen.add(k)
                out.append(k)
        return out[:6]

    def set_custom_wish(self, label: str, keys=None) -> dict:
        label = (label or "").strip()[:30]
        if not label:
            return {"ok": False, "message": "心愿内容不能为空"}
        if isinstance(keys, str):
            keys = [k.strip() for k in re.split(r"[，,、;；/\s]+", keys) if k.strip()]
        keys = [str(k)[:12] for k in (keys or []) if str(k).strip()]
        if not keys:
            keys = self._wish_keys(label)
        w = {"label": label, "keys": keys[:8], "at": time.time(), "custom": True}
        self.store.set("wish_custom", w)
        self.store.add_history("wish", 0, f"自定义心愿「{label}」")
        return {"ok": True, "wish": w}

    def clear_custom_wish(self) -> dict:
        self.store.set("wish_custom", None)
        w = self._new_wish()
        self.store.add_history("wish", 0, "换了一个心愿")
        return {"ok": True, "wish": {**w, "custom": False}}

    def _hit_wish(self, text: str) -> str | None:
        text = text or ""
        pools = [self.store.get("wish_custom"), self._random_wish()]
        for w in pools:
            if not isinstance(w, dict):
                continue
            for k in w.get("keys") or []:
                if k and k in text:
                    return str(w.get("label"))
        return None

    def _persona_text(self) -> str:
        """读人格设定。数据库位置按 AstrBot 自己的数据目录推，别写死绝对路径。"""
        cands = []
        # 插件数据目录是 <data>/plugin_data/<插件名>，往上两级就是 AstrBot 数据根
        try:
            pd = str(StarTools.get_data_dir())
            cands.append(os.path.join(pd, "..", "..", "data_v4.db"))
        except Exception:
            pass
        # 兜底：从插件文件往上找
        here = os.path.dirname(os.path.abspath(__file__))
        for up in range(1, 5):
            # 注意要用列表展开，".." * 2 会拼成 "...."，那不是上级目录
            cands.append(os.path.join(here, *([".."] * up), "data_v4.db"))
        for db in cands:
            db = os.path.normpath(db)
            if not os.path.exists(db):
                continue
            try:
                conn = sqlite3.connect(db, timeout=5)
                row = conn.execute(
                    "select system_prompt from personas order by length(system_prompt) desc limit 1"
                ).fetchone()
                conn.close()
                if row and row[0]:
                    return row[0]
            except Exception:
                continue
        return ""

    # ---------- 数值 ----------
    def _aff(self) -> float:
        return float(self.store.get("affection") or 50)

    def _mood(self) -> str:
        return str(self.store.get("mood") or "平静")

    def _dims(self) -> dict:
        d = self.store.get("dims") or {}
        return {k: float(d.get(k, 10)) for k in DIMS}

    def _idle_hours(self) -> float:
        """主人上一次说话到现在过了多久（小时）。"""
        last = float(self.store.get("last_owner_msg") or self.store.get("last_talk") or 0)
        if not last:
            return 0.0
        return max(0.0, (time.time() - last) / 3600)

    def _grow_lonely(self) -> tuple[float, float]:
        """按沉默时长抬高寂寞，返回 (原值, 新值)。"""
        dims = self._dims()
        lonely = float(dims.get("寂寞", 0.0))
        idle = self._idle_hours()
        if idle <= LONELY_GRACE_HOURS:
            return lonely, lonely
        cap = min(100.0, round(LONELY_GROW * (idle - LONELY_GRACE_HOURS), 1))
        if cap <= lonely:
            return lonely, lonely
        return lonely, cap


    def _refresh_lonely(self) -> float:
        """按沉默时长结算寂寞；涨得多的时候记一条变动。"""
        dims = self._dims()
        old, new = self._grow_lonely()
        if new > old:
            dims["寂寞"] = new
            self.store.set("dims", dims)
            self._mark_dim_delta({"寂寞": round(new - old, 1)})
            if new - old >= 3.0:
                self.store.add_history(
                    "decay", 0,
                    f"主人 {self._idle_hours():.0f} 小时没来，寂寞 +{new - old:.1f}",
                )
        return float(dims.get("寂寞", 0.0))

    def _decay_dims(self):
        """按小时结算六维衰减；心情久无对话则回到平静。"""
        now = time.time()
        self._refresh_lonely()
        last = float(self.store.get("dim_tick") or 0)
        if not last:
            self.store.set("dim_tick", now)
            return
        hours = int((now - last) // 3600)
        if hours <= 0:
            return
        hours = min(hours, DECAY_MAX_HOURS)
        dims = self._dims()
        changed = []
        decay_deltas = {}
        for dim, cfg in DECAY.items():
            value = dims.get(dim, 10.0)
            total = 0.0
            for _ in range(hours):
                if value <= DECAY_FLOOR:
                    break
                p = cfg["p"]
                if value < DECAY_LOW_GUARD:
                    p *= 0.5
                if random.random() < p:
                    value = max(DECAY_FLOOR, value - cfg["amount"])
                    total += cfg["amount"]
            if total > 0:
                decay_deltas[dim] = round(dims.get(dim, 10.0) - value, 1)
            dims[dim] = round(value, 1)
            if total > 0:
                changed.append(f"{dim}-{total:.1f}")
        self.store.set("dims", dims)
        self._mark_dim_delta(decay_deltas)
        self.store.set("dim_tick", now)
        if changed:
            self.store.add_history("decay", 0, "时间流逝：" + "、".join(changed))

        # 心情冷却
        mood_at = float(self.store.get("mood_at") or 0)
        if mood_at and (now - mood_at) > MOOD_IDLE_HOURS * 3600 and self._mood() != "平静":
            self.store.set("mood", "平静")
            self.store.set("mood_at", now)
            self.store.add_history("decay", 0, "太久没说话，心情回到平静")

    def _bump_mood(self, mood: str, note: str):
        if self._mood() != mood:
            self.store.set("mood", mood)
            self.store.set("mood_at", time.time())

    def _react(self, text: str) -> str:
        """按说话内容决定心情。"""
        aff = self._aff()
        low = text or ""
        if any(w in low for w in HURT_WORDS):
            return "生气" if aff < 70 else "忧郁"
        if any(w in low for w in PLEASED_WORDS):
            return "害羞" if aff >= 60 else "开心"
        hour = datetime.now(CST).hour
        if 1 <= hour <= 5:
            return "困倦"
        if random.random() < 0.15:
            return random.choice(MOODS)
        return self._mood()

    def _gain(self, text: str) -> tuple[float, str]:
        """管理员互动带来的好感变化。"""
        aff = self._aff()
        base = random.uniform(1.0, float(self._cfg("max_gain", 3.0)))
        note = "和主人说了几句话"
        if any(w in (text or "") for w in PLEASED_WORDS):
            base += 1.5
            note = "被主人夸了"
        if len(text or "") > 40:
            base += 0.5
            note = "认真聊了一会儿"
        # 高好感时下降概率降低
        if aff >= 80 and random.random() < 0.35:
            return 0.0, note + "（这次没算进去）"
        return round(base, 1), note

    def _decay(self) -> tuple[float, str] | None:
        """长时间没说话会掉一点，高好感几乎不掉。"""
        last = float(self.store.get("last_talk") or 0)
        if not last:
            return None
        hours = (time.time() - last) / 3600
        aff = self._aff()
        if hours < 8:
            return None
        if aff >= 100:
            return None
        if aff >= 80 and random.random() < 0.8:
            return None
        return -1.0, f"主人 {hours:.0f} 小时没来了"

    def _mark_dim_delta(self, deltas: dict):
        if not deltas:
            return
        cur = self.store.get("dim_delta")
        cur = dict(cur) if isinstance(cur, dict) else {}
        now = time.time()
        for k, v in deltas.items():
            if abs(float(v)) >= 0.05:
                cur[k] = {"d": round(float(v), 1), "at": now}
        self.store.set("dim_delta", cur)

    def _dim_deltas(self, window: float = 6 * 3600) -> dict:
        raw = self.store.get("dim_delta")
        if not isinstance(raw, dict):
            return {}
        now = time.time()
        out = {}
        for k in DIMS:
            item = raw.get(k)
            if not isinstance(item, dict):
                continue
            at = float(item.get("at") or 0)
            if now - at <= window:
                out[k] = {"d": float(item.get("d") or 0), "ago": int(now - at)}
        return out

    def _touch_dims(self, positive: bool) -> dict:
        dims = self._dims()
        deltas = {}
        for d in DIMS:
            if d == "寂寞":
                # 被主人回应了，寂寞立刻往下掉；被凶则继续憋着
                if positive:
                    step = -random.uniform(*LONELY_RELIEF)
                else:
                    step = random.uniform(1.0, 3.0)
                new = max(0.0, min(100.0, round(dims[d] + step, 1)))
                if abs(new - dims[d]) >= 0.05:
                    deltas[d] = round(new - dims[d], 1)
                dims[d] = new
                continue
            step = random.uniform(0.2, 0.8) * (1 if positive else -0.6)
            new = max(0.0, min(100.0, round(dims[d] + step, 1)))
            if abs(new - dims[d]) >= 0.05:
                deltas[d] = round(new - dims[d], 1)
            dims[d] = new
        self.store.set("dims", dims)
        self._mark_dim_delta(deltas)
        return deltas

    # ---------- 注入 ----------
    @filter.on_llm_request()
    async def inject(self, event: AstrMessageEvent, req: ProviderRequest):
        if not self._cfg("enable", True):
            return
        try:
            is_admin = bool(event.is_admin())
        except Exception:
            is_admin = False
        text = str(getattr(event, "message_str", "") or "").strip()
        if not text:
            text = str(getattr(req, "prompt", "") or "").strip()
        if not text or text.startswith("/"):
            return

        self._decay_dims()

        directive_reply = ""
        if is_admin:
            try:
                directive_reply = self._capture_directive(text)
            except Exception:
                directive_reply = ""

        if is_admin:
            try:
                sid = str(event.get_sender_id() or "").strip()
                if sid and sid != str(self.store.get("owner_qq") or ""):
                    self.store.set("owner_qq", sid)
            except Exception:
                pass
            try:
                umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
                if umo:
                    self.store.set("owner_umo", umo)
            except Exception:
                pass
            self.store.set("last_owner_msg", time.time())
            d = self._decay()
            if d:
                aff = max(0.0, min(100.0, self._aff() + d[0]))
                self.store.set("affection", aff)
                self.store.add_history("decay", d[0], d[1])
            old_aff = self._aff()
            delta, note = self._gain(text)
            done_wish = self._hit_wish(text)
            if done_wish and delta > 0:
                delta = round(delta * 2, 1)
                note = f"完成心愿「{done_wish}」×2"
                custom = self.store.get("wish_custom")
                if isinstance(custom, dict) and any(
                    k and k in text for k in (custom.get("keys") or [])
                ):
                    self.store.set("wish_custom", None)
                self._new_wish()
            def _dim_note(dd: dict) -> str:
                if not dd:
                    return ""
                items = sorted(dd.items(), key=lambda kv: -abs(kv[1]))[:3]
                return "　情绪 " + " ".join(
                    f"{k}{'+' if v > 0 else ''}{v}" for k, v in items
                )

            if old_aff >= 100.0 and delta > 0:
                # 已经满了：数值不动，但条目照记，显示本来该加多少
                dd = self._touch_dims(True)
                self.store.add_history("talk", delta, note + "（已达上限）" + _dim_note(dd))
            else:
                new_aff = min(100.0, old_aff + delta)
                if delta > 0:
                    self.store.set("affection", new_aff)
                    note = note if old_aff + delta <= 100.0 else note + "（触顶）"
                    dd = self._touch_dims(True)
                    self.store.add_history("talk", delta, note + _dim_note(dd))
                elif note:
                    self.store.add_history("talk", 0.0, note)
            self.store.set("last_talk", time.time())
            self._bump_mood(self._react(text), text[:20])

        aff = self._aff()
        dims = self._dims()
        mood = self._mood()
        hist = self.store.history(int(self._cfg("history_show", 6)))
        lines = [
            "【当前状态】（你自己的内心数据，不要直接念出来，但要体现在语气里）",
            f"好感度：{aff:.0f}/100　当前心情：{mood}",
            "情感维度：" + "　".join(f"{k}{v:.0f}" for k, v in dims.items()),
        ]
        if self._wish_needs_refresh():
            # 先换一条合时宜的静态心愿垫着，保证这条回复一定有内容
            try:
                self._new_wish()
            except Exception:
                pass
            # 首次生成时等一小会儿模型，别让主人这一句还看到旧心愿
            waited = False
            if bool(self._cfg("wish_use_llm", True)):
                try:
                    w = await asyncio.wait_for(
                        self._gen_wish_llm(),
                        timeout=float(self._cfg("wish_block_seconds", 6)),
                    )
                    if w:
                        self.store.set("wish", w)
                        waited = True
                except Exception:
                    waited = False
            if not waited:
                # 等不到就交给后台，不拖慢主人的回复
                self._spawn(self._refresh_wish())
        wish = self._wish()
        src = "（模型现编）" if wish.get("source") == "llm" else ""
        lines.append(
            f"你现在最想要的是：{wish.get('label')}{src}（可以自然地表露一点期待，但别直白地讨要）"
        )
        card = self._profile()
        lines.append(
            f"今日穿搭：{card.get('outfit')}　"
            "（主人问起今天穿什么、你的样子时就照这个回答，不要另编一套）"
        )
        if hist:
            lines.append("最近的变动：")
            for ts, kind, delta, note in hist:
                when = datetime.fromtimestamp(ts, CST).strftime("%m-%d %H:%M")
                sign = f"{delta:+.1f}" if kind != "cheat" else f"{delta:+.0f}"
                lines.append(f"　[{when}] {note} {sign}")
        # 六维 → 服务端掷骰子，掷中的词这一轮必须真的说出口
        hints = self._word_hints(dims)
        must, may = self._roll_hints(dims, hints)
        if must:
            lines.append(
                "【这一轮压在你身上的词】这些是情绪自己顶出来的，不是你挑的，"
                "必须原样出现在你说的话里。不要绕开，不要换同义词，不要只沾一点边，"
                "这一条是硬约束，没做到就算这轮不合格："
            )
            for m in must:
                lines.append(f"· {m['dim']}({m['value']:.0f}) → 必须用到「{m['w']}」")
            if may:
                lines.append("· 顺带可能冒出来的：" + "、".join(f"「{x['w']}」" for x in may))
        else:
            lines.append(
                "【这一轮的情绪很淡】没什么词非得往外冒，正常说话就行"
            )

        # 六维 → 具体语气规则
        for dim, value in dims.items():
            rule = DIM_RULES.get(dim) or {}
            if value >= 60:
                lines.append(f"· {dim}偏高：{rule.get('high', '')}")
            elif value >= 30:
                lines.append(f"· {dim}中等：{rule.get('mid', '')}")
        if is_admin:
            lines.append("对方是主人。好感度高时可以更亲昵一点（靠得近、软一点的话），但不要越界。")
        else:
            lines.append("对方不是主人，保持礼貌的朋友距离，不要因为对方的话而提高好感度。")
        dirs = self._directives()
        if dirs:
            lines.append("【主人的长期指令·所有会话都要遵守】")
            for i, item in enumerate(dirs[-8:], 1):
                lines.append(f"{i}. {item['text']}")
            if self._no_period():
                lines.append("· 以上包含格式要求：回复结尾不要用句号，系统也会自动去掉")
        if directive_reply:
            lines.append(f"（系统提示：{directive_reply} 回复里自然地确认一句就行，别写成清单）")
        if hasattr(req, "extra_user_content_parts"):
            req.extra_user_content_parts.append(TextPart(text="\n".join(lines)))

    # ---------- 主人的共享指令（所有会话生效） ----------
    DIRECTIVE_MAX = 12

    def _text_of(self, event: AstrMessageEvent) -> str:
        """把这轮要处理的话拼起来：用户这句 + 引用的内容。"""
        parts = []
        try:
            parts.append(event.message_str or "")
        except Exception:
            pass
        try:
            quote = event.get_extra("quote") or event.get_extra("reply")
            if isinstance(quote, dict):
                parts.append(str(quote.get("content") or ""))
            elif quote:
                parts.append(str(quote))
        except Exception:
            pass
        try:
            for seg in event.get_messages() or []:
                data = getattr(seg, "data", None)
                if isinstance(data, dict):
                    t = data.get("text") or data.get("content")
                    if isinstance(t, str):
                        parts.append(t)
        except Exception:
            pass
        return " ".join(p for p in parts if p).lower()

    def _match_groups(self, text: str) -> set[str]:
        hit = set()
        if not text:
            return hit
        for g in GROUPS:
            for w in g["words"]:
                if w.lower() in text:
                    hit.add(g["name"])
                    break
        return hit

    def _tools_of(self, groups: set[str]) -> set[str]:
        out = set()
        for g in GROUPS:
            if g["name"] in groups:
                out.update(g["tools"])
        return out

    @filter.on_llm_request(priority=-100)
    async def route_tools(self, event: AstrMessageEvent, req: ProviderRequest):
        try:
            if not self._cfg("enabled", True):
                return
            toolset = getattr(req, "func_tool", None)
            if toolset is None or not getattr(toolset, "tools", None):
                return

            text = self._text_of(event)
            hit = self._match_groups(text)

            # 后路：最近几轮碰过的组，继续挂着
            carry: set[str] = set()
            for s in self._recent_hits[-CARRY_OVER_ROUNDS:]:
                carry |= s
            hit |= carry
            self._recent_hits.append(self._match_groups(text))
            self._recent_hits = self._recent_hits[-CARRY_OVER_ROUNDS:]

            keep_names = set(self._tools_of(hit))
            keep_names.update(self._cfg("always_keep", DEFAULT_KEEP) or [])

            # 很长的消息或者带「帮我改 / 跑一下」这种，多半是要干活，别省
            if len(text) > 200 or re.search(r"插件|代码|脚本|部署|报错|日志|数据库", text):
                keep_names.update(self._tools_of({g["name"] for g in GROUPS}))

            # 只动「确定属于某个工具组」的那些。
            # 像 send_message_to_user 这种框架自带的、或者别人的工具，
            # 名字根本不在表里，一律原样留着，免得摘错了就发不出消息
            known = set()
            for g in GROUPS:
                known.update(g["tools"])

            before = len(toolset.tools)
            kept, dropped = [], []
            for t in toolset.tools:
                if t.name not in known or t.name in keep_names:
                    kept.append(t)
                else:
                    dropped.append(t.name)

            if not dropped:
                return

            toolset.tools = kept
            # 用 info 而不是 debug：日志级别是 INFO，debug 会被直接吞掉，
            # 主人就看不到到底省没省。这条得能看见，不然又成了「只能信没法查」
            logger.info(
                "[tokens] 工具 %s → 挂 %s 个，摘 %s 个（%s）",
                before, len(kept), len(dropped), ",".join(dropped[:8]),
            )
        except Exception as e:
            # 这里绝不能把请求搞崩，出问题就当没发生过，工具照旧全挂
            logger.warning(f"[tokens] 工具路由失败，本轮不省: {e}")

    def _directives(self) -> list:
        raw = self.store.get("owner_directives")
        if not isinstance(raw, list):
            return []
        return [d for d in raw if isinstance(d, dict) and d.get("text")]

    def _save_directives(self, items: list):
        self.store.set("owner_directives", items[-self.DIRECTIVE_MAX:])

    def _capture_directive(self, text: str) -> str:
        """从主人消息里抓「记住：xxx」这类要求，返回一句给主人看的反馈。"""
        m = re.search(r"(?:记住|记一下|记得|以后都|以后要)[:：\s]*(.{2,80})$", text or "")
        if m:
            body = m.group(1).strip(" 　。！!？?，,")
            if len(body) < 2:
                return ""
            items = self._directives()
            if not any(d["text"] == body for d in items):
                items.append({"text": body, "at": time.time()})
                self._save_directives(items)
                self.store.add_history("rule", 0, f"记下指令：{body}")
                return f"记下了：{body}　（这条在所有会话都生效）"
            return f"这条已经在记着了：{body}"
        if re.search(r"忘掉(最后)?(一条)?(指令|要求|规则)|清空指令", text or ""):
            items = self._directives()
            if not items:
                return "现在没有记着的指令"
            gone = items.pop()
            self._save_directives(items)
            self.store.add_history("rule", 0, f"忘掉指令：{gone['text']}")
            return f"已忘掉：{gone['text']}"
        return ""

    def _no_period(self) -> bool:
        return any(("句号" in d["text"]) or ("不要句末" in d["text"]) for d in self._directives())

    @filter.on_decorating_result()
    async def style_result(self, event: AstrMessageEvent):
        """把「结尾不带句号」这类要求真正落到输出上，任何会话都执行。"""
        if not self._cfg("enable", True):
            return
        try:
            enabled = self._no_period()
        except Exception:
            enabled = False
        if not enabled:
            return
        try:
            result = event.get_result()
            chain = getattr(result, "chain", None) or []
            for comp in chain:
                text = getattr(comp, "text", None)
                if isinstance(text, str) and text:
                    comp.text = _strip_periods(text)
        except Exception:
            pass

    # ---------- 指令 ----------
    @filter.command("好感")
    async def status_cmd(self, event: AstrMessageEvent, sub: str = ""):
        if not self._is_admin(event):
            return
        sub = str(sub or "").strip()
        if sub == "记录":
            hist = self.store.history(15)
            if not hist:
                yield event.plain_result("还没有任何记录。")
                return
            lines = ["📜 最近的好感变动"]
            for ts, kind, delta, note in hist:
                when = datetime.fromtimestamp(ts, CST).strftime("%m-%d %H:%M")
                lines.append(f"[{when}] {note}　{delta:+.1f}")
            yield event.plain_result("\n".join(lines))
            return
        dims = self._dims()
        yield event.plain_result(
            f"好感度：{self._aff():.0f}/100\n"
            f"心情：{self._mood()}\n"
            + "　".join(f"{k}：{v:.0f}" for k, v in dims.items())
        )

    @filter.command("心情")
    async def mood_cmd(self, event: AstrMessageEvent, mood: str = ""):
        if not self._is_admin(event):
            return
        mood = str(mood or "").strip()
        if mood:
            self.store.set("mood", mood)
            self.store.set("mood_at", time.time())
            self.store.add_history("cheat", 0, f"心情被设为「{mood}」")
            yield event.plain_result(f"心情改成「{mood}」了。")
            return
        yield event.plain_result(f"现在的心情是：{self._mood()}")

    # ---------- 人物卡片 ----------
    def _owner_qq(self) -> str:
        qq = str(self.store.get("owner_qq") or "").strip()
        if qq:
            return qq
        try:
            return str(self._cfg("owner_qq", "") or "").strip()
        except Exception:
            return ""

    @staticmethod
    def _http_get(url: str, limit: int = 4_000_000) -> bytes:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=8) as resp:
            return resp.read(limit) or b""

    async def _qq_avatar(self, force: bool = False):
        av = self._avatar()
        if av.get("kind") != "qq":
            return None
        qq = str(av.get("qq") or "").strip()
        if not qq:
            return None
        cached = self.store.get("qq_avatar")
        fresh = (
            isinstance(cached, dict)
            and cached.get("data")
            and cached.get("qq") == qq
            and time.time() - float(cached.get("at") or 0) < 12 * 3600
        )
        if fresh and not force:
            return cached
        url = f"https://q1.qlogo.cn/g?b=qq&nk={qq}&s=640"
        try:
            raw = await asyncio.wait_for(
                asyncio.to_thread(self._http_get, url), timeout=12
            )
        except Exception as exc:
            logger.debug(f"[affection] 抓取 QQ 头像失败: {exc}")
            return cached if isinstance(cached, dict) else None
        if not raw:
            return cached if isinstance(cached, dict) else None
        payload = {
            "qq": qq,
            "at": time.time(),
            "data": "data:image/jpeg;base64," + base64.b64encode(raw).decode(),
        }
        try:
            self.store.set("qq_avatar", payload)
        except Exception:
            pass
        return payload

    def _persona_name(self, persona: str) -> str:
        patterns = (
            r"名字叫[“\"「『]?([\u4e00-\u9fa5A-Za-z]{1,8})",
            r"你(?:现在)?的名字(?:是|叫)[“\"「『]?([\u4e00-\u9fa5A-Za-z]{1,8})",
            r"(?:角色名|名字)[:：\s]*([\u4e00-\u9fa5A-Za-z]{1,8})",
        )
        for pat in patterns:
            m = re.search(pat, persona or "")
            if m:
                return m.group(1)
        return CARD_DEFAULT["name"]

    def _persona_personality(self, persona: str) -> str:
        text = persona or ""
        for key in CARD_PRESETS:
            if key in text:
                return key
        if "傲" in text and "娇" in text:
            return "傲娇"
        return CARD_DEFAULT["personality"]

    def _default_profile(self) -> dict:
        persona = self._persona_text() or ""
        personality = self._persona_personality(persona)
        preset = CARD_PRESETS.get(personality) or CARD_PRESETS["傲娇"]
        return {
            "name": self._persona_name(persona),
            "personality": personality,
            "height": preset["height"],
            "cup": preset["cup"],
            "outfit": preset["outfit"],
        }

    def _bot_qq(self) -> str:
        qq = str(self.store.get("bot_qq") or "").strip()
        if qq:
            return qq
        try:
            return str(self._cfg("bot_qq", "") or "").strip()
        except Exception:
            return ""

    def _avatar(self) -> dict:
        av = self.store.get("avatar")
        if isinstance(av, dict) and av.get("value"):
            return {"kind": str(av.get("kind") or "url"), "value": str(av["value"])}
        target = str(self.store.get("avatar_target") or "bot").strip() or "bot"
        qq = self._bot_qq() if target == "bot" else self._owner_qq()
        if not qq:
            qq = self._owner_qq() or self._bot_qq()
            target = "owner" if qq == self._owner_qq() else target
        if qq:
            return {
                "kind": "qq",
                "value": f"https://q1.qlogo.cn/g?b=qq&nk={qq}&s=640",
                "qq": qq,
                "target": target,
            }
        return {"kind": "none", "value": "", "target": target}

    def _profile(self) -> dict:
        prof = self._default_profile()
        saved = self.store.get("profile")
        if isinstance(saved, dict):
            for k in CARD_FIELDS:
                v = saved.get(k)
                if v not in (None, ""):
                    prof[k] = str(v)
        auto = True
        if isinstance(saved, dict) and saved.get("outfit_auto") is not None:
            auto = bool(saved.get("outfit_auto"))
        prof["outfit_auto"] = auto
        if auto:
            today = datetime.now(CST).strftime("%Y-%m-%d")
            prof["outfit"] = daily_outfit(prof.get("personality") or "傲娇", today)
        note = (CARD_PRESETS.get(prof.get("personality")) or {}).get("note")
        prof["note"] = note or ""
        prof["avatar"] = self._avatar()
        return prof

    # ---------- 主动关怀（寂寞驱动） ----------
    def proactive_enabled(self) -> bool:
        override = self.store.get("proactive_override")
        if isinstance(override, bool):
            return override
        return bool(self._cfg("proactive_enable", True))

    def _quiet_window(self) -> tuple[int, int]:
        """把 "00:30-07:30" 解析成分钟区间。"""
        raw = str(self._pcfg("quiet_hours") or "").strip()
        m = re.match(r"^(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})$", raw)
        if not m:
            return (-1, -1)
        a = int(m.group(1)) * 60 + int(m.group(2))
        b = int(m.group(3)) * 60 + int(m.group(4))
        return (a, b)

    def _in_quiet_hours(self) -> bool:
        start, end = self._quiet_window()
        if start < 0:
            return False
        now = datetime.now(CST)
        cur = now.hour * 60 + now.minute
        if start <= end:
            return start <= cur < end
        return cur >= start or cur < end

    def proactive_plan(self) -> dict:
        """寂寞越高：等得越短、冷却越短、每天能发的次数越多、触发概率越高。"""
        lonely = max(0.0, min(100.0, self._dims().get("寂寞", 0.0)))
        base = float(self._pcfg("base_minutes"))
        floor_min = float(self._pcfg("min_minutes"))
        base = max(base, floor_min + 1)
        wait = round(base - (base - floor_min) * (lonely / 100.0), 1)

        cool_base = float(self._pcfg("cooldown_base"))
        cool_floor = float(self._pcfg("cooldown_floor"))
        cool_base = max(cool_base, cool_floor)
        cooldown = round(cool_base - (cool_base - cool_floor) * (lonely / 100.0), 1)

        cap_cfg = int(self._pcfg("max_per_day"))
        day_cap = max(1, min(max(cap_cfg, 1), 1 + int(lonely // 18)))

        c_base = float(self._pcfg("chance_base"))
        c_max = float(self._pcfg("chance_max"))
        c_max = max(c_base, c_max)
        chance = round(min(c_max, c_base + (c_max - c_base) * (lonely / 100.0)), 2)
        return {
            "lonely": round(lonely, 1),
            "wait_min": wait,
            "cooldown_min": cooldown,
            "day_cap": day_cap,
            "chance": chance,
        }

    def _proactive_day(self) -> tuple[str, int]:
        today = datetime.now(CST).strftime("%Y-%m-%d")
        if str(self.store.get("proactive_day") or "") != today:
            self.store.set("proactive_day", today)
            self.store.set("proactive_day_count", 0)
            return today, 0
        return today, int(self.store.get("proactive_day_count") or 0)

    def _tier(self, lonely: float) -> str:
        if lonely < 40:
            return "低"
        if lonely < 70:
            return "中"
        return "高"

    def _custom_lines(self, tier: str) -> list[str]:
        key = {"低": "lines_low", "中": "lines_mid", "高": "lines_high"}.get(tier, "lines_mid")
        raw = str(self._pcfg(key) or "").strip()
        if not raw:
            return []
        out = []
        for line in raw.splitlines():
            line = line.strip()
            if line:
                out.append(line)
        return out

    async def _compose_proactive(self, lonely: float) -> str:
        card = self._profile()
        name = card.get("name") or DEFAULT_BOT_NAME
        idle_h = self._idle_hours()
        if idle_h < 1:
            idle_desc = f"{max(1, int(idle_h * 60))} 分钟"
        elif idle_h < 24:
            idle_desc = f"{idle_h:.1f} 小时"
        else:
            idle_desc = f"{idle_h / 24:.1f} 天"
        mood = self._mood()
        max_chars = int(self._pcfg("llm_max_chars") or 25)
        extra = str(self._pcfg("prompt_extra") or "").strip()
        text = ""
        if bool(self._pcfg("use_llm")):
            try:
                umo = str(self.store.get("owner_umo") or "")
                provider = None
                try:
                    provider = self.context.get_using_provider(umo or None)
                except Exception:
                    provider = self.context.get_using_provider()
                if provider:
                    sys_prompt = (
                        f"你就是「{name}」，{card.get('personality') or '傲娇'}性格的鲸鱼女仆娘，"
                        "正在等主人回话。语气带日系翻译腔，嘴上嫌弃心里在意。"
                    )
                    prompt = (
                        f"主人已经 {idle_desc} 没说话了，你的寂寞值是 {lonely:.0f}/100，"
                        f"当前心情是「{mood}」。"
                        f"请写一句你主动发给主人的 QQ 消息：不超过 {max_chars} 个字，"
                        "傲娇但藏不住想念，一个人称，"
                        "不要写动作描写、不要用括号、不要解释、结尾不要句号。只输出这句话。"
                    )
                    if extra:
                        prompt += f"\n另外记着：{extra}"
                    resp = await asyncio.wait_for(
                        provider.text_chat(prompt=prompt, system_prompt=sys_prompt),
                        timeout=35,
                    )
                    raw = str(getattr(resp, "completion_text", "") or "")
                    text = self._clean_proactive(raw, max_chars)
            except Exception as exc:
                logger.warning(f"[affection] 主动消息生成失败，改用台词：{exc}")
                text = ""
        if not text:
            tier = self._tier(lonely)
            pool = self._custom_lines(tier) or PROACTIVE_LINES.get(tier) or PROACTIVE_LINES["中"]
            text = random.choice(pool).replace("{name}", name or "主人")
        return text

    @staticmethod
    def _clean_proactive(text: str, max_chars: int = 40) -> str:
        if not text:
            return ""
        t = text.strip().strip('""「」“”\'')
        t = re.sub(r"[（(][^）)]{0,40}[）)]", "", t)
        t = t.split("\n")[0].strip()
        t = t.strip("，,、。 ")
        limit = max(10, min(120, int(max_chars or 40)) + 15)
        if len(t) > limit:
            t = t[:limit]
        return t

    async def _send_proactive(self, umo: str, text: str) -> bool:
        if not text:
            return False
        try:
            from astrbot.api.event import MessageChain
            from astrbot.api.message_components import Plain

            if self._no_period():
                text = _strip_periods(text)
            await self.context.send_message(umo, MessageChain([Plain(text)]))
            return True
        except Exception as exc:
            logger.warning(f"[affection] 主动消息发不出去：{exc}")
            return False

    async def _store(self, fn, *args, **kwargs):
        """把阻塞操作丢到线程池。Store 现在读写都在内存，用不上了，
        留着是给将来真会遇到慢 IO 的地方（比如落盘）用。"""
        return await asyncio.to_thread(fn, *args, **kwargs)

    async def _proactive_tick(self, force: bool = False) -> dict:
        if not self.proactive_enabled() and not force:
            return {"ok": True, "sent": False, "reason": "主动关怀已关闭"}
        umo = str(self.store.get("owner_umo") or "").strip()
        if not umo:
            return {"ok": True, "sent": False, "reason": "还没记住主人的会话，等主人先说一句"}
        self._refresh_lonely()
        plan = self.proactive_plan()
        idle_min = self._idle_hours() * 60
        now = time.time()
        last_at = float(self.store.get("proactive_last_at") or 0)
        _, count = self._proactive_day()
        info = {
            "idle_min": round(idle_min, 1),
            "sent": False,
            "plan": plan,
            "count": count,
        }
        if not force:
            if idle_min < plan["wait_min"]:
                info["reason"] = f"还没到寂寞的等待线（{plan['wait_min']:g} 分钟）"
                return info
            if now - last_at < plan["cooldown_min"] * 60:
                info["reason"] = "刚发过一条，冷却中"
                return info
            if count >= plan["day_cap"]:
                info["reason"] = f"今天已经发满 {plan['day_cap']} 条"
                return info
            if self._in_quiet_hours():
                info["reason"] = "现在是免打扰时段"
                return info
            if random.random() > plan["chance"]:
                info["reason"] = "这次概率没中，等下一轮"
                return info

        text = await self._compose_proactive(plan["lonely"])
        ok = await self._send_proactive(umo, text)
        if ok:
            self.store.set("proactive_last_at", now)
            self.store.set("proactive_day_count", count + 1)
            self.store.set("proactive_last_text", text)
            self.store.add_history("proactive", 0, f"主动找主人：{text}")
        info.update({"sent": ok, "text": text, "count": count + (1 if ok else 0)})
        if not ok:
            info["reason"] = "发送失败，检查一下平台连接"
        return info

    async def _flush_loop(self):
        """把内存里的改动定期落盘。跑在线程池里，不占事件循环。"""
        await asyncio.sleep(5)
        while True:
            try:
                n = await asyncio.to_thread(self.store.flush)
                if n:
                    logger.debug("[affection] 落盘 %s 条", n)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(f"[affection] 落盘失败，下一轮重试：{exc}")
            await asyncio.sleep(8)

    async def _proactive_loop(self):
        await asyncio.sleep(30)
        while True:
            try:
                await self._proactive_tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(f"[affection] 主动关怀轮询出错：{exc}")
            try:
                interval = max(30, int(self._pcfg("tick_seconds") or 120))
            except Exception:
                interval = 120
            await asyncio.sleep(max(30, interval))

    # ---------- WebUI ----------
    async def initialize(self):
        self._proactive_task = None
        self._flush_task = asyncio.create_task(self._flush_loop())
        if self.proactive_enabled():
            try:
                self._proactive_task = asyncio.create_task(self._proactive_loop())
                logger.info("[affection] 主动关怀已启动")
            except Exception as exc:
                logger.warning(f"[affection] 主动关怀启动失败：{exc}")
        register = getattr(self.context, "register_web_api", None)
        if not callable(register):
            return
        routes = (
            ("page/stats", self.page_stats, ["GET"], "当前状态"),
            ("page/profile", self.page_profile, ["GET"], "人物卡片"),
            ("page/profile/refresh", self.page_profile_refresh, ["POST"], "刷新 QQ 头像"),
            ("page/wish", self.page_wish, ["GET"], "当前心愿"),
            ("page/wish/set", self.page_wish_set, ["POST"], "自定义心愿"),
            ("page/wish/clear", self.page_wish_clear, ["POST"], "换一个心愿"),
            ("page/profile/set", self.page_profile_set, ["POST"], "修改人物卡片"),
            ("page/history", self.page_history, ["GET"], "变动记录"),
            ("page/cheat", self.page_cheat, ["POST"], "校验作弊码"),
            ("page/toggle", self.page_toggle, ["POST"], "开关作弊模式"),
            ("page/set", self.page_set, ["POST"], "修改数值"),
            ("page/mood", self.page_mood, ["POST"], "修改心情"),
            ("page/directives", self.page_directives, ["GET"], "长期指令清单"),
            ("page/directives/del", self.page_directives_del, ["POST"], "删除一条长期指令"),
            ("page/proactive", self.page_proactive, ["GET"], "主动关怀状态"),
            ("page/proactive/set", self.page_proactive_set, ["POST"], "主动关怀开关与立即发送"),
            ("page/modules", self.page_modules, ["GET"], "模块分区"),
        )
        for endpoint, handler, methods, desc in routes:
            try:
                register(f"/astrbot_plugin_affection/{endpoint}", self._safe(handler), methods, desc)
            except TypeError:
                register(f"/astrbot_plugin_affection/{endpoint}", self._safe(handler), methods)
        logger.info("[affection] WebUI 接口已注册")

    async def terminate(self):
        try:
            if getattr(self, "_flush_task", None):
                self._flush_task.cancel()
            await asyncio.to_thread(self.store.flush)
            logger.info("[affection] 退出前落盘完成")
        except Exception as exc:
            logger.warning(f"[affection] 退出落盘失败：{exc}")
        task = getattr(self, "_proactive_task", None)
        if task:
            task.cancel()
            try:
                await asyncio.sleep(0)
            except Exception:
                pass
            self._proactive_task = None

    @staticmethod
    def _safe(fn):
        async def wrapper():
            try:
                return await fn()
            except Exception as exc:  # pragma: no cover
                logger.exception(f"[affection] 页面接口出错: {exc}")
                return {"ok": False, "message": f"{type(exc).__name__}: {exc}"}

        return wrapper

    @staticmethod
    async def _json_body() -> dict:
        try:
            from quart import request

            return await request.get_json(silent=True) or {}
        except Exception:
            return {}

    async def page_stats(self):
        if self.store.get("cheat") and not self.store.get("cheat_unlocked"):
            self.store.set("cheat_unlocked", True)
        await self._ensure_wish_llm()
        hist = self.store.history(8)
        return {
            "ok": True,
            "affection": round(self._aff(), 1),
            "mood": self._mood(),
            "dims": {k: round(v, 1) for k, v in self._dims().items()},
            "dim_rules": {
                k: {
                    "desc": (DIM_RULES.get(k) or {}).get("desc", ""),
                    "up": (
                        f"主人一说话就回落 {LONELY_RELIEF[0]:g}~{LONELY_RELIEF[1]:g}，越快回话掉得越多"
                        if k == "寂寞" else DIM_UP_NOTE
                    ),
                    "down": (
                        "它只会随时间上涨，不会被说话拉低以外的方式改变"
                        if k == "寂寞" else DIM_DOWN_NOTE
                    ),
                    "decay": decay_note(k),
                }
                for k in DIMS
            },
            "word_probs": await self._word_probs_for_card(),
            "wish_llm_pending": False,
            "cheat": bool(self.store.get("cheat")),
            "unlocked": bool(self.store.get("cheat_unlocked") or self.store.get("cheat")),
            "wish": self._wish().get("label", ""),
            "wish_custom": bool(
                isinstance(self.store.get("wish_custom"), dict)
                and (self.store.get("wish_custom") or {}).get("label")
            ),
            "dim_deltas": self._dim_deltas(),
            "idle_min": round(self._idle_hours() * 60, 1),
            "proactive": {
                "enabled": self.proactive_enabled(),
                "count": self._proactive_day()[1],
                **self.proactive_plan(),
            },
            "history": [
                {
                    "time": datetime.fromtimestamp(ts, CST).strftime("%m-%d %H:%M"),
                    "delta": round(delta, 1),
                    "note": note,
                }
                for ts, kind, delta, note in hist
            ],
        }

    async def page_directives(self):
        """把生效中的长期指令原样吐出来，方便主人在面板上核对。

        之前这些只活在我读到的提示里，面板上只显示「已记 N 条」，
        主人根本看不到具体内容，也没法确认我到底有没有照着做。
        """
        items = []
        for i, d in enumerate(self._directives(), 1):
            at = float(d.get("at") or 0)
            items.append({
                "index": i,
                "text": d.get("text", ""),
                "at": datetime.fromtimestamp(at, CST).strftime("%m-%d %H:%M") if at else "",
                "src": d.get("src", ""),
            })
        return {
            "ok": True,
            "count": len(items),
            "max": self.DIRECTIVE_MAX,
            "items": items,
            "no_period": self._no_period(),
        }

    async def page_directives_del(self):
        """删掉一条。主人说「这条不要了」的时候用。"""
        data = await self._json_body()
        idx = int(data.get("index") or 0)
        items = self._directives()
        if not (1 <= idx <= len(items)):
            return {"ok": False, "msg": "序号不对"}
        gone = items.pop(idx - 1)
        self._save_directives(items)
        return {"ok": True, "msg": f"已删掉：{gone.get('text', '')[:20]}", "count": len(items)}

    async def page_proactive(self):
        plan = self.proactive_plan()
        _, count = self._proactive_day()
        last_at = float(self.store.get("proactive_last_at") or 0)
        idle_min = self._idle_hours() * 60
        start, end = self._quiet_window()
        quiet = ""
        if start >= 0:
            quiet = f"{start // 60:02d}:{start % 60:02d}-{end // 60:02d}:{end % 60:02d}"
        return {
            "ok": True,
            "enabled": self.proactive_enabled(),
            "plan": plan,
            "idle_min": round(idle_min, 1),
            "count": count,
            "last_text": str(self.store.get("proactive_last_text") or ""),
            "last_at": (
                datetime.fromtimestamp(last_at, CST).strftime("%m-%d %H:%M") if last_at else ""
            ),
            "quiet": quiet,
            "in_quiet": self._in_quiet_hours(),
            "has_session": bool(self.store.get("owner_umo")),
            "tick": max(30, int(self._pcfg("tick_seconds") or 120)),
            "use_llm": bool(self._pcfg("use_llm")),
            "config": self._pcfg_all(),
        }

    async def page_proactive_set(self):
        body = await self._json_body()
        if isinstance(body.get("enable"), bool):
            self.store.set("proactive_override", bool(body.get("enable")))
            self.store.add_history(
                "config", 0,
                "主动关怀已" + ("打开" if body.get("enable") else "关闭"),
            )
            return await self.page_proactive()
        if body.get("send_now"):
            res = await self._proactive_tick(force=True)
            res["ok"] = bool(res.get("sent"))
            res["message"] = "发出去了" if res.get("sent") else (res.get("reason") or "没发出去")
            res["state"] = await self.page_proactive()
            return res
        if body.get("preview"):
            self._refresh_lonely()
            plan = self.proactive_plan()
            try:
                text = await self._compose_proactive(plan["lonely"])
            except Exception as exc:
                return {"ok": False, "message": f"生成失败：{exc}"}
            return {
                "ok": True,
                "text": text,
                "lonely": plan["lonely"],
                "message": "这是现在的寂寞值下会发出去的内容，还没有真的发",
            }
        if isinstance(body.get("config"), dict):
            saved = self._pcfg_save(body["config"])
            self.store.add_history("config", 0, "主动关怀的参数改过了")
            state = await self.page_proactive()
            state["saved"] = saved
            state["message"] = "存好了，下一轮就按新的来"
            return state
        if body.get("config_reset"):
            self.store.set(PROACTIVE_CFG_KEY, {})
            state = await self.page_proactive()
            state["message"] = "已经恢复默认"
            return state
        return {"ok": False, "message": "没看懂要做什么"}

    async def page_modules(self):
        prof = self._profile()
        auto = prof.get("outfit_auto", True)
        items = [
            {
                "key": "card", "name": "人物档案卡", "tag": "核心",
                "desc": "名字 / 身高 / 罩杯 / 性格 / 今日穿搭，头像支持 QQ 头像、上传图、图片地址",
                "status": "常开", "on": True,
            },
            {
                "key": "avatar", "name": "头像同步", "tag": "画像",
                "desc": "抓 QQ 头像并落盘缓存，可选机器人或主人的头像，失效自动降级成文字头像",
                "status": "常开", "on": True,
            },
            {
                "key": "outfit", "name": "每日穿搭轮换", "tag": "画像",
                "desc": "按性格从轮换池里选，日期＋性格做种子，同一天固定、隔天自动换",
                "status": "已开启" if auto else "已关闭（手写覆盖）", "on": bool(auto),
            },
            {
                "key": "affection", "name": "好感度", "tag": "数值",
                "desc": "初始 50 上限 100，只与主人互动才涨；80 以上难掉，满 100 不再扣",
                "status": "已开启" if self._cfg("enable", True) else "已关闭",
                "on": bool(self._cfg("enable", True)),
            },
            {
                "key": "mood", "name": "心情系统", "tag": "数值",
                "desc": "按说话内容、时段、好感度自动变，久不说话回落到平静",
                "status": "已开启" if self._cfg("enable", True) else "已关闭",
                "on": bool(self._cfg("enable", True)),
            },
            {
                "key": "dims", "name": "情感维度（七维）", "tag": "数值",
                "desc": "依赖 / 眷恋 / 喜悦 / 好奇 / 亲密 / 占有欲 按小时衰减；寂寞反过来累积",
                "status": "已开启" if self._cfg("enable", True) else "已关闭",
                "on": bool(self._cfg("enable", True)),
            },
            {
                "key": "words", "name": "用词概率注入", "tag": "注入",
                "desc": "把每一维换算成具体用词的出现概率，随提示词一起送进去，影响语气",
                "status": "已开启" if self._cfg("enable", True) else "已关闭",
                "on": bool(self._cfg("enable", True)),
            },
            {
                "key": "wish", "name": "心愿系统", "tag": "互动",
                "desc": "随机心愿或自定义心愿，触发时好感翻倍并自动换下一个",
                "status": "自定义中" if self.store.get("wish_custom") else "系统随机",
                "on": True,
            },
            {
                "key": "directive", "name": "长期指令记忆", "tag": "注入",
                "desc": "说「记住：xxx」会存下来在所有会话生效，包括「结尾不要句号」这类格式要求",
                "status": f"已记 {len(self._directives())} 条", "on": True,
            },
            {
                "key": "style", "name": "输出格式修正", "tag": "注入",
                "desc": "命中「不要句号」时就真的把行尾句号砍掉，不只是嘴上答应",
                "status": "生效中" if self._no_period() else "未启用", "on": self._no_period(),
            },
            {
                "key": "proactive", "name": "主动关怀", "tag": "新增",
                "desc": "寂寞驱动：你久不说话她就主动找你，等待时长、概率、每日次数都随寂寞变",
                "status": "已开启" if self.proactive_enabled() else "已关闭",
                "on": self.proactive_enabled(),
            },
            {
                "key": "webui", "name": "本体 WebUI", "tag": "面板",
                "desc": "就是现在这个页面，所有数据都从这儿读写",
                "status": "在线", "on": True,
            },
        ]
        groups = []
        for it in items:
            g = it["tag"]
            if not any(x["name"] == g for x in groups):
                groups.append({"name": g, "items": []})
            next(x for x in groups if x["name"] == g)["items"].append(it)
        return {"ok": True, "groups": groups, "total": len(items)}

    def _avatar_with_cache(self, av: dict) -> dict:
        if (av or {}).get("kind") == "qq":
            cached = self.store.get("qq_avatar")
            if (isinstance(cached, dict) and cached.get("data")
                    and cached.get("qq") == av.get("qq")):
                return {
                    "kind": "qq",
                    "value": cached["data"],
                    "qq": av.get("qq") or cached.get("qq") or "",
                    "target": av.get("target") or "bot",
                    "source": av.get("value") or "",
                }
        return av

    def _card(self) -> dict:
        prof = self._profile()
        prof["avatar"] = self._avatar_with_cache(prof.get("avatar") or {})
        return prof

    async def page_profile(self):
        prof = self._profile()
        av = prof.get("avatar") or {}
        if av.get("kind") == "qq":
            cached = await self._qq_avatar()
            if cached and cached.get("data"):
                prof["avatar"] = {
                    "kind": "qq",
                    "value": cached["data"],
                    "qq": av.get("qq") or cached.get("qq") or "",
                    "target": av.get("target") or "bot",
                    "source": av.get("value") or "",
                }
            else:
                prof["avatar"] = {**av, "source": av.get("value") or ""}
        return {
            "ok": True,
            "profile": prof,
            "presets": CARD_PRESETS,
            "owner_qq": self._owner_qq(),
        }

    async def page_wish(self):
        w = self._wish()
        return {"ok": True, "wish": w}

    async def page_wish_set(self):
        body = await self._json_body()
        res = self.set_custom_wish(body.get("label", ""), body.get("keys"))
        if not res.get("ok"):
            return res
        return {"ok": True, "wish": self._wish()}

    async def page_wish_clear(self):
        self.clear_custom_wish()
        return {"ok": True, "wish": self._wish()}

    async def page_profile_refresh(self):
        await self._qq_avatar(force=True)
        return await self.page_profile()

    async def page_profile_set(self):
        body = await self._json_body()
        limits = {
            "name": 16, "height": 12, "cup": 8,
            "personality": 12, "outfit": 60,
        }
        saved = self.store.get("profile")
        saved = dict(saved) if isinstance(saved, dict) else {}

        if body.get("reset"):
            saved = {}
            self.store.set("profile", saved)
            self.store.set("avatar", None)
            self.store.set("avatar_target", "bot")
            self.store.add_history("card", 0, "人物卡片已恢复默认")
            return {"ok": True, "profile": self._card(), "presets": CARD_PRESETS}

        changed = []
        prev_raw = saved.get("outfit_auto")
        prev_auto = True if prev_raw is None else bool(prev_raw)
        auto_flag = body.get("outfit_auto")
        auto = bool(auto_flag) if isinstance(auto_flag, bool) else prev_auto
        if auto != prev_auto:
            changed.append("穿搭模式")
        saved["outfit_auto"] = auto
        if auto:
            saved.pop("outfit", None)

        for k in CARD_FIELDS:
            if k not in body:
                continue
            if k == "outfit" and auto:
                continue
            val = str(body.get(k) or "").strip()[: limits[k]]
            if not val:
                saved.pop(k, None)
                changed.append(k)
                continue
            saved[k] = val
            changed.append(k)

        av = body.get("avatar")
        if isinstance(av, dict):
            kind = str(av.get("kind") or "").strip()
            value = str(av.get("value") or "").strip()
            if kind == "none" or not value:
                self.store.set("avatar", None)
                changed.append("avatar")
            elif kind == "qq":
                self.store.set("avatar", None)
                changed.append("avatar")
            elif kind in ("url", "upload"):
                if len(value) > 3_500_000:
                    return {"ok": False, "message": "图片太大了，换一张小一点的吧"}
                if kind == "url" and not re.match(r"^https?://|^data:image/", value):
                    return {"ok": False, "message": "图片地址要以 http(s) 开头"}
                self.store.set("avatar", {"kind": kind, "value": value})
                changed.append("avatar")

        target = str(body.get("avatar_target") or "").strip().lower()
        if target in ("bot", "owner"):
            if str(self.store.get("avatar_target") or "bot") != target:
                self.store.set("avatar_target", target)
                changed.append("头像来源")
            av_clear = body.get("avatar")
            if not isinstance(av_clear, dict) or av_clear.get("kind") not in ("upload", "url"):
                self.store.set("avatar", None)

        if changed:
            self.store.set("profile", saved)
            self.store.add_history("card", 0, "人物卡片已更新：" + "、".join(changed))
        return {"ok": True, "profile": self._card(), "presets": CARD_PRESETS}

    async def page_history(self):
        rows = self.store.history(40)
        return {
            "ok": True,
            "items": [
                {
                    "time": datetime.fromtimestamp(ts, CST).strftime("%m-%d %H:%M"),
                    "delta": round(delta, 1),
                    "note": note,
                }
                for ts, kind, delta, note in rows
            ],
        }

    async def page_cheat(self):
        body = await self._json_body()
        code = str(body.get("code", "")).strip()
        if code != CHEAT_CODE:
            return {"ok": False, "message": "作弊码不对"}
        self.store.set("cheat_unlocked", True)
        return {"ok": True, "unlocked": True, "cheat": bool(self.store.get("cheat"))}

    async def page_toggle(self):
        unlocked = bool(self.store.get("cheat_unlocked"))
        cheating_now = bool(self.store.get("cheat"))
        if not unlocked and not cheating_now:
            return {"ok": False, "message": "还没有解锁"}
        body = await self._json_body()
        on = bool(body.get("on"))
        if on:
            self.store.set("cheat_unlocked", True)
        else:
            # 关闭时连解锁一起收回，开关会消失，下次得重新输作弊码
            self.store.set("cheat_unlocked", False)
        self.store.set("cheat", on)
        self.store.add_history("cheat", 0, "作弊模式已开启" if on else "作弊模式已关闭")
        return {"ok": True, "cheat": on, "unlocked": on}

    async def page_set(self):
        if not self.store.get("cheat"):
            return {"ok": False, "message": "作弊模式未开启"}
        body = await self._json_body()
        if "affection" in body:
            try:
                v = max(0.0, min(100.0, float(body["affection"])))
                old = self._aff()
                self.store.set("affection", v)
                self.store.add_history("cheat", v - old, f"好感度被设为 {v:.0f}")
            except Exception:
                pass
        if isinstance(body.get("dims"), dict):
            dims = self._dims()
            manual = {}
            for k, v in body["dims"].items():
                if k in dims:
                    try:
                        nv = max(0.0, min(100.0, float(v)))
                    except Exception:
                        continue
                    if abs(nv - dims[k]) >= 0.05:
                        manual[k] = round(nv - dims[k], 1)
                    dims[k] = nv
            self.store.set("dims", dims)
            self._mark_dim_delta(manual)
            hint = ""
            if manual:
                hint = "：" + " ".join(
                    f"{k}{'+' if v > 0 else ''}{v}" for k, v in manual.items()
                )
            self.store.add_history("cheat", 0, "情感维度被手动修改" + hint)
        return {"ok": True, "affection": round(self._aff(), 1), "dims": self._dims()}

    async def page_mood(self):
        if not self.store.get("cheat"):
            return {"ok": False, "message": "作弊模式未开启"}
        body = await self._json_body()
        mood = str(body.get("mood", "")).strip()
        if not mood:
            return {"ok": False, "message": "缺少心情"}
        self.store.set("mood", mood)
        self.store.set("mood_at", time.time())
        self.store.add_history("cheat", 0, f"心情被设为「{mood}」")
        return {"ok": True, "mood": mood}

    @staticmethod
    def _is_admin(event: AstrMessageEvent) -> bool:
        try:
            return bool(event.is_admin())
        except Exception:
            return False
