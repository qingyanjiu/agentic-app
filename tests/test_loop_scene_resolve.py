"""场景话术 → 点位 tag 的解析测试。

用户说「打开7F西通道监控」，`scene_show_camera` 要的却是设备编号。
这里验证：能唯一定位就给 tag；多台就列候选并引导补设备类型；
用户下一轮说「第三个」「这个」时按候选解析。
"""
import asyncio
import json

import agent.loop.domains.device_query as dq
from agent.loop.domains.device_query import clear_device_cache
from agent.loop.scene_resolve import resolve_scene_device_tag


class _FakeToolbox:
    def __init__(self, rows):
        self.rows = rows
        self.calls = 0

    async def call(self, server, tool, args):
        self.calls += 1
        return json.dumps(self.rows, ensure_ascii=False)


def _row(name, code, space="园区/科研办公楼/7F"):
    return {
        "id": f"id-{code}", "name": name, "rawName": name, "code": code,
        "spaceName": space, "status": "1", "syncSource": "3",
    }


def _resolve(box, query, candidates=None):
    return asyncio.run(resolve_scene_device_tag(box, query, candidates))


def _fresh(monkeypatch):
    monkeypatch.setattr(dq, "_cache_ttl", lambda: 300.0)
    clear_device_cache()


# ------------------------------------------------------------
# 名称 → tag
# ------------------------------------------------------------
def test_unique_match_returns_tag(monkeypatch):
    _fresh(monkeypatch)
    box = _FakeToolbox([_row("7F西通道西向东", "jk_zl_7f_0002")])

    tag, clarify, _ = _resolve(box, "打开监控7F西通道西向东")

    assert tag == "jk_zl_7f_0002"
    assert clarify is None


def test_trailing_type_word_is_extracted(monkeypatch):
    """「打开7F西通道监控」（类型词在句末）也要能定位。"""
    _fresh(monkeypatch)
    box = _FakeToolbox([_row("7F西通道西向东", "jk_zl_7f_0002")])

    tag, clarify, _ = _resolve(box, "打开7F西通道监控")

    assert tag == "jk_zl_7f_0002"
    assert clarify is None


def test_multiple_matches_return_candidates(monkeypatch):
    """多台命中：给候选（供下轮按序号选），并引导补设备类型。"""
    _fresh(monkeypatch)
    box = _FakeToolbox([
        _row("7F西通道西向东", "jk_zl_7f_0002"),
        _row("7F西通道东向西", "jk_zl_7f_0003"),
    ])

    tag, clarify, candidates = _resolve(box, "打开7F西通道监控")

    assert tag is None
    # 用户已经说了「监控」，就别再让他补设备类型
    assert "点位名称" in clarify
    assert [c["code"] for c in candidates] == ["jk_zl_7f_0002", "jk_zl_7f_0003"]


def test_no_match_says_not_found(monkeypatch):
    _fresh(monkeypatch)
    box = _FakeToolbox([_row("别处的监控", "jk_zl_1f_0001", space="园区/科研办公楼/1F")])

    tag, clarify, _ = _resolve(box, "打开监控9F不存在的点位")

    assert tag is None
    assert "没有找到" in clarify


def test_missing_code_asks_for_code(monkeypatch):
    _fresh(monkeypatch)
    row = _row("7F西通道西向东", "")
    row.pop("code")
    box = _FakeToolbox([row])

    tag, clarify, _ = _resolve(box, "打开监控7F西通道西向东")

    assert tag is None
    assert "没有设备编号" in clarify


# ------------------------------------------------------------
# 候选记忆：序号 / 指代
# ------------------------------------------------------------
def _six_candidates():
    return [
        _row("7F西通道西向东", "jk_zl_7f_0002"),
        _row("7F中通道西向东", "jk_zl_7f_0003"),
        _row("7F中通道东向西", "jk_zl_7f_0001"),
    ]


def test_ordinal_picks_from_candidates(monkeypatch):
    """用户回「第三个」→ 取候选里的第 3 个，不再查台账。"""
    _fresh(monkeypatch)
    box = _FakeToolbox([])          # 台账根本不用查

    tag, clarify, _ = _resolve(box, "第三个", _six_candidates())

    assert tag == "jk_zl_7f_0001"
    assert clarify is None
    assert box.calls == 0


def test_ordinal_accepts_arabic(monkeypatch):
    _fresh(monkeypatch)
    box = _FakeToolbox([])

    tag, _, _ = _resolve(box, "第2个", _six_candidates())

    assert tag == "jk_zl_7f_0003"


def test_pronoun_with_single_candidate(monkeypatch):
    """候选只有一个时，「这个」可以直接用。"""
    _fresh(monkeypatch)
    box = _FakeToolbox([])

    tag, clarify, _ = _resolve(box, "打开这个监控", [_row("7F西通道西向东", "jk_zl_7f_0002")])

    assert tag == "jk_zl_7f_0002"
    assert clarify is None


def test_pronoun_with_multiple_candidates_escapes_followup(monkeypatch):
    """候选多台时说「这个」等于没选：跳出追问，不再二连问绕圈子。"""
    from agent.loop.scene_resolve import ESCAPE_CLARIFY

    _fresh(monkeypatch)
    box = _FakeToolbox([])

    tag, clarify, candidates = _resolve(box, "打开这个监控", _six_candidates())

    assert tag is None
    assert clarify == ESCAPE_CLARIFY
    assert candidates == []          # 候选一并清掉，调用方据此清会话态


def test_ordinal_out_of_range_keeps_candidates(monkeypatch):
    """序号超出候选数时不要瞎取，也不要拿序号去查全量台账。"""
    _fresh(monkeypatch)
    box = _FakeToolbox([])

    tag, clarify, candidates = _resolve(box, "第九个", _six_candidates())

    assert tag is None
    assert clarify and "前 6 台" in clarify
    assert candidates == _six_candidates()
    assert box.calls == 0


def test_reuses_device_cache(monkeypatch):
    _fresh(monkeypatch)
    box = _FakeToolbox([
        _row("7F西通道西向东", "jk_zl_7f_0002"),
        _row("7F中通道东向西", "jk_zl_7f_0003"),
    ])

    _resolve(box, "打开监控7F西通道西向东")
    _resolve(box, "打开监控7F中通道东向西")

    assert box.calls == 1


# ------------------------------------------------------------ 追问候选 → 结构化
def _ten_cameras_7f():
    names = [
        "7F东通道东向西", "7F中通道东向西", "7F西通道西向东", "7F中通道西向东",
        "7F西消防电梯厅", "7F东消防电梯厅", "7F西步梯间", "7F东步梯间",
        "7F西通道东向西", "7F中通道西向东2",
    ]
    return [
        _row(name, f"jk_zl_7f_{index:04d}")
        for index, name in enumerate(names)
    ]


def test_seven_floor_monitor_question_returns_structured_candidates(monkeypatch):
    """复现线上：「7楼有哪些监控」进了场景分支 → 必须给可点候选，而不是一段纯文本。"""
    from agent.loop.scene_resolve import candidate_entities, clarify_headline

    _fresh(monkeypatch)
    box = _FakeToolbox(_ten_cameras_7f())

    tag, clarify, candidates = _resolve(box, "7楼有哪些监控")

    assert tag is None
    assert clarify and "点位名称" in clarify
    assert len(candidates) == 10                    # 7F 整层，MAX_CANDIDATES=12 不截断
    assert all(c["code"].startswith("jk_zl_7f_") for c in candidates)

    entities = candidate_entities(candidates)
    assert entities is not None
    data = entities.to_dict()
    assert data["kind"] == "device"
    assert len(data["items"]) == 10
    assert data["items"][0]["id"] == candidates[0]["code"]
    assert data["items"][0]["label"] == candidates[0]["name"]

    # 文本只留标题句，候选明细交给 list 事件，避免同一个清单显示两遍
    headline = clarify_headline(clarify)
    assert "匹配到 10 台设备" in headline
    assert "7F" in headline
    assert "jk_zl_7f_" not in headline
    assert "\n" not in headline


def test_clarify_headline_keeps_first_sentence_only():
    from agent.loop.scene_resolve import clarify_headline

    text = "「7F西」匹配到 2 台设备，请补充设备类型…：\n- a（code1）\n- b（code2）"
    assert clarify_headline(text) == "「7F西」匹配到 2 台设备，请补充设备类型…："
    assert clarify_headline(None) == ""
    assert clarify_headline("没有找到对应的设备") == "没有找到对应的设备"


def test_candidate_entities_skips_rows_without_code_or_id():
    from agent.loop.scene_resolve import candidate_entities

    rows = [
        {"name": "有编号", "code": "jk_zl_7f_0001"},
        {"name": "没编号没id"},
        {"name": "只有内部id", "id": "9999"},
    ]
    data = candidate_entities(rows).to_dict()

    assert [item["id"] for item in data["items"]] == ["jk_zl_7f_0001", "9999"]
    assert candidate_entities([]) is None


def test_orientation_word_falls_back_to_candidates(monkeypatch):
    """「打开7F西侧监控」不再直接「没有找到」，而是列出西侧候选。"""
    _fresh(monkeypatch)
    box = _FakeToolbox([
        _row("7F西通道西向东", "jk_zl_7f_0002"),
        _row("7F西通道东向西", "jk_zl_7f_0004"),
        _row("7F中通道西向东", "jk_zl_7f_0003"),
    ])

    tag, clarify, candidates = _resolve(box, "打开7F西侧监控")

    assert tag is None
    assert clarify and "没有找到" not in clarify
    assert [c["code"] for c in candidates] == ["jk_zl_7f_0002", "jk_zl_7f_0004"]


def test_clarify_entities_skips_candidates_when_not_found():
    """「没有找到 X」时不要把上一轮候选当可点清单发出去（线上出现过自相矛盾的输出）。"""
    from agent.loop.scene_resolve import clarify_entities

    rows = [_row("7F西通道西向东", "jk_zl_7f_0002")]
    assert clarify_entities("没有找到「打开X」对应的设备", rows) is None
    assert clarify_entities("这台设备没有设备编号", rows) is None

    multi = "「7F西」匹配到 2 台设备，请补充设备类型（监控/门禁/广播等）或直接说序号/编号：\n- a"
    assert clarify_entities(multi, rows) is not None


def test_specific_name_resolves_after_a_clarify(monkeypatch):
    """线上问题：追问过一次之后，说完整设备名仍然定位不到（拼接句把名称带歪了）。"""
    _fresh(monkeypatch)
    box = _FakeToolbox([
        _row("7F西消防电梯厅", "jk_zl_7f_0004"),
        _row("7F西通道西向东", "jk_zl_7f_0002"),
        _row("7F西步梯间", "jk_zl_7f_0009"),
    ])

    tag, clarify, candidates = _resolve(box, "打开7F西侧的监控")
    assert tag is None and len(candidates) == 3

    for query in [
        "打开7F西通道西向东监控",
        "打开 7F西通道西向东 监控",
        "打开 7F西通道西向东",
        "打开监控7F西通道西向东",
    ]:
        _fresh(monkeypatch)
        tag, clarify, _ = _resolve(box, query, candidates)
        assert tag == "jk_zl_7f_0002", query
        assert clarify is None, query


def test_merged_query_still_resolves(monkeypatch):
    """防御：万一上游仍然把上一轮原话拼进来，也要能解析出来。"""
    _fresh(monkeypatch)
    box = _FakeToolbox([
        _row("7F西消防电梯厅", "jk_zl_7f_0004"),
        _row("7F西通道西向东", "jk_zl_7f_0002"),
    ])

    tag, clarify, _ = _resolve(box, "打开7F西侧的监控 打开7F西通道西向东监控")

    assert tag == "jk_zl_7f_0002"
    assert clarify is None


# ------------------------------------------------------------ 楼层级请求 / 视角指令
def test_has_device_reference_truth_table():
    """追问态下要知道这句话有没有"具体设备"：视角指令不能被拿去查台账。"""
    from agent.loop.scene_resolve import has_device_reference

    for query in [
        "打开7F监控", "第三个", "这个", "打开7F西通道西向东", "7楼有哪些监控",
    ]:
        assert has_device_reference(query) is True, query
    for query in [
        "切回整栋楼", "切回1楼", "全部楼层", "返回到园区",
        "张三现在在哪", "张三去哪了", "查看张三今日轨迹", "查询张三今天的位置轨迹",
    ]:
        assert has_device_reference(query) is False, query



def test_restore_building_is_scene_not_device():
    """「恢复楼栋」「切回楼栋」是视角指令：整栋楼 = floor 99。

    线上事故：用户说「恢复楼栋」，被当成设备名去查台账，回了
    「匹配到 12 台设备，请选择」+ 一串门禁。漏的是两个词表 ——
    「恢复」不在动作词里，「楼栋」不在范围词里。
    """
    from agent.loop.scene_resolve import has_device_reference

    for query in ["恢复楼栋", "切回楼栋", "恢复整栋楼", "回到楼栋"]:
        assert has_device_reference(query) is False, query

    # 真·设备线索不能被顺带放过
    for query in ["打开7F西通道监控", "恢复7楼的门禁", "7楼有哪些监控"]:
        assert has_device_reference(query) is True, query


def test_restore_building_plans_switch_floor_99():
    """场景图的规则兜底要把它落到 scene_switch_floor(99)，别落到 LLM 猜。"""
    from graph.scene_control_langgraph import _extract_floor, _rule_based_plan

    assert _extract_floor("恢复楼栋") == 99
    assert _extract_floor("切回楼栋") == 99
    assert _extract_floor("切回整栋楼") == 99
    # 具体楼层不能被整栋规则吞掉
    assert _extract_floor("切到3楼") == 3
    assert _extract_floor("恢复视角") is None

    assert _rule_based_plan("恢复楼栋", {}) == {
        "tool": "scene_switch_floor",
        "arguments": {"floor": 99, "focus": True},
    }
    # 「恢复视角」仍是另一个动作，不能被整栋规则截走
    assert _rule_based_plan("恢复视角", {}) == {
        "tool": "scene_recover_view",
        "arguments": {},
    }


def test_env_commands_are_not_device_references():
    """时间/天气是 scene_set_env 的活，不能被当成设备名去查台账。

    线上事故：「时间切到晚上」「切到下雨天」都回了「匹配到 12 台设备，请选择」
    ＋「这个条件匹配到 579 台设备」。环境解析本身是对的（能算出 20:00:00 /
    小雨），纯粹是被设备解析在进场景图之前劫走了。
    """
    from agent.loop.scene_resolve import has_device_reference
    from graph.scene_control_langgraph import _rule_based_plan

    for query in ["时间切到晚上", "时间切到20点", "切到下雨天", "改成晴天", "切到20点"]:
        assert has_device_reference(query) is False, query
        plan = _rule_based_plan(query, {})
        assert plan is not None and plan["tool"] == "scene_set_env", (query, plan)

    # 天气枚举要全覆盖。线上「切到多云」漏在表外，被当成设备名查台账，
    # 回了「这个条件匹配到 579 台设备」，下一轮变成「没听明白你要看哪台设备」。
    for weather in [
        "多云", "阵雨", "中雨", "大雨", "暴雨", "雷阵雨", "雨夹雪",
        "中雪", "大雪", "暴雪", "雾天", "阴天",
    ]:
        query = f"切到{weather}"
        assert has_device_reference(query) is False, query
        plan = _rule_based_plan(query, {})
        assert plan is not None and plan["tool"] == "scene_set_env", (query, plan)
        assert plan["arguments"].get("env_weather"), (query, plan)

    # 设备类型词优先：「打开晚上的监控」仍然要解析设备
    assert has_device_reference("打开晚上的监控") is True


def test_person_track_is_not_a_device_reference():
    """线上事故：「张三的轨迹」被当成设备名去查台账，回了
    「这个条件匹配到 579 台设备（先列出前 12 台）」+ 一串门禁。

    轨迹是 scene_show_person_track 的活（参数只有人名），被设备解析
    在进场景图之前劫走了 —— 与「恢复视角」「时间切到晚上」同一类。
    """
    from agent.loop.scene_resolve import has_device_reference
    from graph.scene_control_langgraph import _rule_based_plan

    for query in ["张三的轨迹", "张三的轨迹、", "轨迹", "人员轨迹", "看张三的轨迹"]:
        assert has_device_reference(query) is False, query

    # 反例：句子里有设备类型词时仍要解析设备
    assert has_device_reference("监控轨迹") is True

    # 场景图要能直接落到工具，别等 LLM
    tool_map = {"scene_show_person_track": {"name": "scene_show_person_track"}}
    assert _rule_based_plan("张三的轨迹", tool_map) == {
        "tool": "scene_show_person_track",
        "arguments": {"name": "张三"},
    }

def test_floor_only_request_lists_whole_floor(monkeypatch):
    """「打开7F监控」是看整层，不是选一台：把该层全部点位列出来，别只说 6 台。"""
    from agent.loop.scene_resolve import clarify_entities, clarify_headline

    _fresh(monkeypatch)
    box = _FakeToolbox(_ten_cameras_7f())

    tag, clarify, candidates = _resolve(box, "打开7F监控")

    assert tag is None
    assert len(candidates) == 10
    headline = clarify_headline(clarify)
    assert "10 台设备" in headline
    assert "7F 楼层" in headline               # 说清是"这一层"，不是某个名字
    # 用户已经说了「监控」，不该再让他补充设备类型
    assert "补充设备类型" not in headline
    assert "点位名称" in headline

    entities = clarify_entities(clarify, candidates)
    assert entities is not None and len(entities.items) == 10


def test_floor_without_type_asks_for_type(monkeypatch):
    """「打开7楼的」没说类型：这时让他补类型才是对的。"""
    from agent.loop.scene_resolve import clarify_headline

    _fresh(monkeypatch)
    box = _FakeToolbox(_ten_cameras_7f())

    _, clarify, _ = _resolve(box, "打开7楼的")

    assert "补充设备类型" in clarify_headline(clarify)


# ------------------------------------------------------------ 追问出口（防死循环）
def test_followup_escapes_when_user_says_nothing_pickable(monkeypatch):
    """追问态下只说「打开7F监控」「切回整栋楼」之类 → 跳出，不再追问第二遍。"""
    from agent.loop.scene_resolve import ESCAPE_CLARIFY

    _fresh(monkeypatch)
    box = _FakeToolbox(_ten_cameras_7f())
    pool = _six_candidates()

    for query in [
        "打开7F监控",      # 楼层级请求，没说具体点位
        "切回整栋楼",      # 视角指令
        "看下8楼",         # 换楼层
        "这个",            # 多台时指代等于没选
    ]:
        tag, clarify, candidates = _resolve(box, query, pool)
        assert tag is None, query
        assert clarify == ESCAPE_CLARIFY, query
        assert candidates == [], query      # 候选清空 → 调用方清会话态


def test_followup_accepts_ordinal_and_full_name(monkeypatch):
    """追问态下只认序号和设备名，其余都跳出。"""
    box = _FakeToolbox(_ten_cameras_7f())
    pool = _six_candidates()          # 7F西通道西向东 / 7F中通道西向东 / 7F中通道东向西

    for query, expected in [
        ("第三个", "jk_zl_7f_0001"),
        ("第2个", "jk_zl_7f_0003"),
        ("3", "jk_zl_7f_0001"),
        ("打开7F西通道西向东", "jk_zl_7f_0002"),
        ("7F东步梯间", "jk_zl_7f_0007"),
    ]:
        _fresh(monkeypatch)
        tag, clarify, _ = _resolve(box, query, pool)
        assert tag == expected, query
        assert clarify is None, query


def test_first_time_ambiguity_still_lists_candidates(monkeypatch):
    """没有追问态时（第一次就歧义）仍要列候选，别一上来就跳出。"""
    from agent.loop.scene_resolve import ESCAPE_CLARIFY

    _fresh(monkeypatch)
    box = _FakeToolbox(_ten_cameras_7f())

    _, clarify, candidates = _resolve(box, "打开7F监控")

    assert clarify != ESCAPE_CLARIFY
    assert len(candidates) == 10


def test_restore_view_is_not_a_device_reference():
    """「恢复视角」「重置视角」是视角操作，不能拿去查台账。

    线上现象：说「恢复视角」回的是
      「这个条件匹配到 579 台设备（先列出前 12 台）…」+ 一串门禁/广播设备。

    根因：has_device_reference 的判据被改成 bool(residual) —— 剥掉「恢复」
    后剩「视角」，只要非空就算"说了设备名"。类似的还有「恢复画面」，
    它走的是 _TYPE_WORD_RE 里的「画面」分支。
    """
    from agent.loop.scene_resolve import has_device_reference

    for query in ["恢复视角", "重置视角", "恢复上一个视角", "恢复画面", "重置画面"]:
        assert has_device_reference(query) is False, query

    # 反例：真的要画面/真要某台设备时，仍必须去解析
    for query in ["打开画面", "查看7F监控", "恢复7楼的门禁", "打开西电梯"]:
        assert has_device_reference(query) is True, query
