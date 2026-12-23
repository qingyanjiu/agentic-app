"""场景话术 → 点位 tag。

`scene_show_camera` 的 `tag` 是设备编号（如 jk_zl_7f_0002），而这套编号用户
说不出来，只会说名字（「打开7F西通道监控」）。这里用设备台账（走 device_query
的缓存）把名字换成编号。

三种输出：

- 唯一命中 → 返回 tag，场景图直接下发；
- 多台命中 → 返回候选列表 + 一句追问，**候选要存进会话态**，
  用户下一轮说「第三个」「第一个」时据此解析；
- 一台没有 → 返回"没找到"，别把名字甩给服务端瞎猜
  （服务端按名称匹配不分设备类型，会误命中非监控点位）。

指代（「这个」「它」）只在候选唯一时采用，多台时再问一次，不猜。

注意：这里只做解析，不下发。场景动作必须由 `SceneMcpClient` 下发
（scene 是 direct_client，要逐请求 X-Session-Id，且动作类不能重试）。
"""
from __future__ import annotations

import logging
import re

from .domains.device_query import find_devices
from .entities import KIND_DEVICE, Entity, EntityList
from .runtime import McpToolbox

logger = logging.getLogger(__name__)

# 一次最多列/记几个候选。7F 一层就有 10 台监控，6 台会把后面几台截掉，
# 用户看得见却点不到；12 能覆盖单层常规数量。
MAX_CANDIDATES = 12

_CN_DIGITS = {
    "一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
    "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
}
# 「第三个」「第 2 台」「3」——注意不能把楼层、编号里的数字当序号
_ORDINAL_RE = re.compile(r"第\s*([一二三四五六七八九十\d]+)\s*(?:个|台|号)?|^([一二三四五六七八九十\d])$")
# 指代词：没有独立语义，只能靠上一轮候选
_PRONOUN_RE = re.compile(r"这个|那个|这台|那台|它|该设备")
# 选择类指代：「其中一个」「随便一台」——比「这个」更需要上一轮列表，
# 多台时也不能直接选，必须追问。
_SELECTION_RE = re.compile(
    r"其中一个|其中一台|里面(?:的)?(?:一个|一台)|随便(?:一个|一台)|"
    r"任意(?:一个|一台)|哪个都行"
)
def _explicit_ordinal_index(query: str) -> int | None:
    """只认「第三个 / 第2台」这种显式序号；裸数字「3」可能是楼层，不算。"""
    match = _ORDINAL_RE.search(query or "")
    if not match or not match.group(1):
        return None
    raw = match.group(1)
    if raw.isdigit():
        return int(raw)
    return _CN_DIGITS.get(raw)


def _candidate_line(row: dict) -> str:
    name = row.get("name") or row.get("rawName") or "未命名"
    code = row.get("code") or "无编号"
    space = row.get("spaceName") or ""
    return f"- {name}（{code}）{(' ' + space) if space else ''}"


def _ordinal_index(query: str) -> int | None:
    """从「第三个」「第2台」「3」里取出 1-based 序号；取不到返回 None。"""
    match = _ORDINAL_RE.search(query or "")
    if not match:
        return None
    raw = match.group(1) or match.group(2) or ""
    if raw.isdigit():
        return int(raw)
    return _CN_DIGITS.get(raw)


_TYPE_WORD_RE = re.compile(r"监控|摄像头|画面|视频|门禁|道闸|梯控|广播|电表|水表")

# 环境指令（时间/天气）永远不需要设备解析。漏了这张表，「时间切到晚上」
# 「切到下雨天」会被当成设备名去查台账，回一句「匹配到 12 台设备，请选择」。
# 必须放在 _TYPE_WORD_RE 之后判断：「打开晚上的监控」仍要解析设备。
#
# 天气词要覆盖 scene_set_env.env_weather 的**全部枚举**（晴天|多云|阴天|
# 小雨|中雨|大雨|暴雨|雷阵雨|雾|小雪|中雪|大雪|暴雪|雨夹雪）。只写常用几种
# 会漏：「切到多云」曾不在表里，被当成设备名查台账，回了
# 「这个条件匹配到 579 台设备」，再问一轮变成「没听明白你要看哪台设备」。
_ENV_WORD = re.compile(
    r"时间|几点|\d{1,2}\s*[点:：]|"
    r"晚上|白天|傍晚|中午|上午|下午|清晨|早上|夜晚|夜间|深夜|凌晨|"
    r"天气|下雨|雨天|阵雨|小雨|中雨|大雨|暴雨|雷阵雨|雷雨|雨夹雪|"
    r"下雪|小雪|中雪|大雪|暴雪|"
    r"晴天|晴朗|放晴|天晴|多云|阴天|雾天|大雾|雾霾|雾(?!化)|台风"
)

# 人员/访客轨迹是场景绘制（scene_show_person_track / scene_show_visitor_track），
# 不是设备名。漏了这条：「张三的轨迹」被当成设备名去查台账，回了
# 「这个条件匹配到 579 台设备」+ 一串门禁。
# 放在 _TYPE_WORD_RE 之后判断：「监控轨迹」这类仍按设备处理。
_PERSON_TRACK_WORD = re.compile(r"轨迹|行踪")

# 「张三现在在哪」「张三去哪了」也是人员轨迹（scene_show_person_track），
# 不能当设备名去查台账（否则回「匹配到 N 台设备」而不是弹轨迹）。
_PERSON_LOCATE = re.compile(
    r"[\u4e00-\u9fa5]{2,4}\s*(?:现在|目前|此刻|刚才|刚刚)?\s*"
    r"(?:在(?:哪儿|哪里|哪)|去哪(?:儿|里)?了?)(?:呢|吗|啊)?\s*[?？。.!！]*$"
)

# 追问态出口话术：用户既没给序号、也没说出设备名 → 不再猜，直接放开追问。
# 调用方（app.py）看到这句要清掉会话态，否则下一句还会被当成补答。
ESCAPE_CLARIFY = (
    "我没听明白你要看哪台设备。请直接给出完整的要求，"
    "比如「打开7F西通道西向东的监控」，或者用「第三个」这样选。"
)


def _ask_which_no_context() -> str:
    return (
        "要操作哪一台？我这边没有上一轮的设备清单，"
        "请说设备名称/编号，或先让我列出设备。"
    )


def _ask_which_with_pool(count: int) -> str:
    return (
        f"要操作哪一台？当前列表有 {count} 台，"
        "可以点上方设备标签，或说「第几个」/设备名称/编号。"
    )
# 动作词：判断「这句话除动作之外还说了什么」时要先剥掉。
# 裸的「切 / 去 / 转 / 上 / 跳 / 回 / 进」必须收进来：`切2楼` 和 `切到2楼`
# 语义一样，漏掉裸「切」时前者会残留 `切2楼`，被后面的长度阈值误判成设备线索。
_STRIP_ACTION = re.compile(
    r"^(?:切回|切到|切换到|切换|回到|返回|退出|关闭|关掉|打开|开启|查看|调出|显示|展示|看看|看一下|看下|看|"
    r"恢复|复原|还原|重置|复位|切|去|转|上|跳|回|进)+"
)

# 楼层表达：2楼 / 3F / 一层 / 负一层 / B1。
# 判定“是不是在说某台设备”时先整体剥掉，剩下的才是设备线索。
_FLOOR_PHRASE = re.compile(
    r"(?:第)?[0-9一二两三四五六七八九十]+\s*(?:楼|层|[Ff])"
    r"|(?:[Bb]|负)\s*(?:1|一)\s*(?:楼|层)?"
    r"|地下\s*(?:一|1)\s*层"
)
# 范围词：整栋楼/全部楼层这种是场景视角，不是设备名。
# 「楼栋」「整楼」必须在这里：用户说「恢复楼栋」「切回楼栋」时指的是整栋楼
# 视角，漏掉就会被当成设备名去查台账，回一句「匹配到 12 台设备，请选择」。
_SCOPE_WORD = re.compile(
    r"整栋|全楼|整楼|全栋|楼栋|整个|全部|所有|园区|整层|全层|楼层|大楼|这栋|该栋|本栋|"
    # 「主楼 / 科研办公楼」= 整栋楼视角；`主楼(?!梯)` 排除设备名「主楼梯」
    r"主楼(?!梯)|科研办公楼"
)

# 场景视角类词：剥掉动作词后剩下的「视角」「画面」是场景概念，不是设备名。
# 「恢复视角」「重置视角」曾因 bool(residual) 判据被当成设备名去查台账，
# 回了用户「这个条件匹配到 579 台设备」。这里显式排除。
_SCENE_VIEW_WORD = re.compile(r"视角|画面|镜头|场景|弹窗|全景|俯视|视图")
_RESTORE_VIEW = re.compile(
    r"^(?:恢复|复原|还原|重置|复位|回到|返回)\s*(?:到)?\s*"
    r"(?:视角|画面|镜头|场景|弹窗|全景|俯视|视图)[。！!]?$"
)
def _has_device_name_residue(query: str) -> bool:
    """剥掉动作/类型词/指代后，是否还有具体名称或楼层线索。

    「打开这个监控」剥完只剩空 → 没有具体对象，不能拿这句去查全表；
    「打开7F西通道的这个监控」还剩「7F西通道」→ 可以正常按名称/楼层解析。
    """
    text = _STRIP_ACTION.sub("", query or "")
    text = _TYPE_WORD_RE.sub("", text)
    text = _PRONOUN_RE.sub("", text)
    text = _SELECTION_RE.sub("", text)
    text = re.sub(r"[\s的，,。：:楼层整全所有设备点位对象]+", "", text)
    return bool(text)


def has_device_reference(query: str) -> bool:
    """本轮话术里有没有"具体设备"的线索。

    追问态下不能见到什么都去查台帐：`切回整栋楼` 没有设备线索，
    之前却被拿去查全表，回了用户一句「匹配到 268 台设备」。
    """
    text = (query or "").strip()
    if not text:
        return False
    if _ORDINAL_RE.search(text) or _PRONOUN_RE.search(text):
        return True
    # 「恢复画面」「重置画面」是视角操作，不是要看某一路监控；
    # 而「打开画面」确实要画面，所以只认"恢复类动词 + 视角类名词"的整句形态。
    if _RESTORE_VIEW.match(text):
        return False
    if _TYPE_WORD_RE.search(text):
        return True
    # 环境指令（时间/天气）交给 scene_set_env，不查台账。放在设备类型词之后：
    # 「打开晚上的监控」仍是设备诉求。
    if _ENV_WORD.search(text):
        return False
    # 人员/访客轨迹同样不是设备名，交给 scene_show_person_track 绘制。
    if _PERSON_TRACK_WORD.search(text) or _PERSON_LOCATE.search(text):
        return False
    residual = _STRIP_ACTION.sub("", text).strip(" 的，,。：:")
    # 范围词（整栋楼/全楼层）与场景视角词（视角/画面/镜头…）都不是设备名。
    # 「恢复视角」剥掉动作词后剩「视角」，没有这条就会去查台账并回一句
    # 「这个条件匹配到 579 台设备」。
    if _SCOPE_WORD.search(residual) or _SCENE_VIEW_WORD.search(residual):
        return False
    # 楼层/范围表达不是设备名：`切2楼` / `去2楼` 剥完动作词后只剩 `2楼`，
    # 不能被当成“说了某个设备”。剩下的文本才是真正的名称/位置线索。
    residual = _FLOOR_PHRASE.sub("", residual)
    residual = re.sub(r"[\s的，,。：:楼层整全所有]+", "", residual)
    return bool(residual)


def _answers_pick(query: str, keyword: str | None) -> bool:
    """追问态下，这句话有没有在回答"选哪一台"。

    只认两种：序号（「第三个」「3」），或者说得出的设备名/编号
    （`_filter_rows` 会把它落到 keyword 上）。

    多台候选时说「这个」不算 —— 它等于没选，再问一遍只会绕圈子；
    候选只有一个时「这个」在前面就被处理掉了。
    """
    if _ordinal_index(query) is not None:
        return True
    return bool(keyword)


def _question(
    rows: list[dict],
    scope: str,
    *,
    total: int | None = None,
    hint: str | None = None,
) -> str:
    count = total if total is not None else len(rows)
    head = f"{scope}匹配到 {count} 台设备"
    if count > len(rows):
        head += f"（先列出前 {len(rows)} 台）"
    return (
        f"{head}。{hint or '请说序号/编号，或补充设备名称'}：\n"
        + "\n".join(_candidate_line(row) for row in rows)
    )


def clarify_headline(clarify: str | None) -> str:
    """追问话术的第一句（去掉候选明细行）。

    候选明细改由 `list` 事件下发（可点），文本里再列一遍用户会看到两份。
    拿不到结构化候选时（有的设备没有编号）调用方应原样发完整话术。
    """
    if not clarify:
        return ""
    lines = [
        line.strip()
        for line in clarify.splitlines()
        if line.strip() and not line.lstrip().startswith(("-", "•", "*"))
    ]
    return " ".join(lines)


def clarify_entities(clarify: str | None, rows: list[dict], scope: str = "") -> EntityList | None:
    """只有「多台命中、请用户选」这类追问才配可点候选。

    「没有找到 X」的追问也把上一轮候选带回来了（供「第二个」继续用），
    但那批候选和本轮这句话无关 —— 发出去就是「请选择 3 台」+「没有找到 X」
    自相矛盾，线上已经踩过。
    """
    if not clarify or "匹配到" not in clarify:
        return None
    # 追问话术里的总数是“过滤后总量”，rows 只是前 N 台；标题要带上真实总量，
    # 否则用户会以为系统只找到 12 台。
    match = re.search(r"匹配到\s*(\d+)\s*台", clarify)
    total = int(match.group(1)) if match else None
    # 标题直接用追问话术的第一句：前端按 `文本.startsWith(title)` 去重，
    # 两边不一致会把同一份清单显示两遍。
    headline = clarify_headline(clarify)
    return candidate_entities(rows, scope, total=total, title=headline or None)


def candidate_entities(
    rows: list[dict],
    scope: str = "",
    total: int | None = None,
    title: str | None = None,
) -> EntityList | None:
    """把追问候选转成前端可点的结构化列表（kind=device）。"""
    items: list[Entity] = []
    for row in rows:
        code = str(row.get("code") or "").strip()
        target = code or str(row.get("id") or "").strip()
        if not target:
            continue
        attrs: dict = {}
        if code:
            attrs["code"] = code
        space = row.get("spaceName") or ""
        if space:
            attrs["space"] = str(space)
        items.append(
            Entity(
                kind=KIND_DEVICE,
                id=target,
                label=str(row.get("name") or row.get("rawName") or target),
                attrs=attrs,
            )
        )
    if not items:
        return None
    count = total if total is not None else len(items)
    if title:
        final_title = title
    else:
        prefix = f"{scope}匹配到 {count} 台设备" if scope else f"匹配到 {count} 台设备"
        if count > len(items):
            prefix += f"（先列出前 {len(items)} 台）"
        final_title = f"{prefix}，请选择"
    return EntityList(
        kind=KIND_DEVICE,
        title=final_title,
        items=items,
        total=count,
    )


async def resolve_scene_device_tag(
    toolbox: McpToolbox,
    query: str,
    candidates: list[dict] | None = None,
) -> tuple[str | None, str | None, list[dict]]:
    """按用户原话定位一台设备并取出它的点位 tag。

    :param candidates: 上一轮追问时列给用户的候选（会话态里存的）
    :return: (tag, 追问话术, 候选列表)。
             tag 有值 → 直接下发；追问话术有值 → 需要用户澄清，
             同时把候选回传，调用方存进会话态供下一轮解析「第三个」。
    """
    pool = list(candidates or [])

    # 0) 选择类指代必须落在上一轮清单上：
    #    「其中一个」多台时不能随机选，也不能拿这句话去查全表。
    if _SELECTION_RE.search(query):
        if pool:
            return None, _ask_which_with_pool(len(pool)), pool
        return None, _ask_which_no_context(), []

    # 0.1) 裸指代（「打开这个监控」「打开那个」）没有候选，也没有具体名称/楼层时：
    #      直接追问，不要退化成“查全园区前 12 台”。
    if not pool \
            and (_PRONOUN_RE.search(query) or _SELECTION_RE.search(query)) \
            and not _has_device_name_residue(query):
        return None, _ask_which_no_context(), []

    # 1) 用户用序号/指代回复上一轮的候选
    index = _ordinal_index(query) if pool else None
    if pool and index is not None and index > len(pool):
        return None, (
            f"当前列表只展示了前 {len(pool)} 台，请说列表里的序号，"
            "或补充设备名称/编号。"
        ), pool
    if not pool and _explicit_ordinal_index(query) is not None:
        return None, "请先让我列出设备清单，或直接说设备名称/编号。", []

    picked = pool[index - 1] if index and 0 < index <= len(pool) else None
    if picked is None and pool and len(pool) == 1 and _PRONOUN_RE.search(query):
        picked = pool[0]

    if picked is not None:
        code = str(picked.get("code") or "").strip()
        name = picked.get("name") or picked.get("rawName") or ""
        if code:
            logger.info(f"[scene] 按序号/指代解析 → tag={code}（{name}）")
            return code, None, pool
        return None, "这台设备没有设备编号，无法作为场景点位 tag。", pool

    # 多台候选时说「这个/那个」等于没选：交给下面的 _answers_pick 判定为跳出，
    # 不再二次追问（问一遍「你指的是哪一台」用户还是不知道从哪选）。

    # 2) 正常按名称查台账
    _, matched, floor, keyword = await find_devices(toolbox, query)

    # 追问态出口：既没给序号/指代，也没说出设备名 → 不再追问第二遍。
    # 这一条是"防止追问无限循环"的总闸：否则用户说什么都会被当成补答。
    if pool and not _answers_pick(query, keyword):
        logger.info(f"[scene] 追问态下没识别出设备，跳出追问：{query[:30]}")
        return None, ESCAPE_CLARIFY, []

    if not matched:
        hint = f"「{keyword}」" if keyword else ""
        return None, f"没有找到{hint}对应的设备，请确认一下名称或编号。", pool

    if len(matched) == 1:
        code = str(matched[0].get("code") or "").strip()
        if not code:
            return None, "这台设备没有设备编号，无法作为场景点位 tag。", pool
        logger.info(f"[scene] 设备名称「{keyword}」→ tag={code}")
        return code, None, pool

    # 3) 多台：给候选，后续可以按序号选
    rows = matched[:MAX_CANDIDATES]
    typed = bool(_TYPE_WORD_RE.search(query))
    if keyword:
        scope = f"「{keyword}」"
    elif floor:
        # 「打开7F监控」这类：说了楼层和类型，没说具体点位
        scope = f"{floor} 楼层"
    else:
        scope = "这个条件"
    if typed and not keyword:
        hint = "该层点位比较多，请说具体点位名称或序号"
    elif typed:
        hint = "请说具体点位名称或序号"
    else:
        hint = "请补充设备类型（监控/门禁/广播等），或直接说点位名称/序号"
    return None, _question(rows, scope, total=len(matched), hint=hint), rows
