"""知识库检索结果的近重复去重。

平台按滑窗切分，同一章节会产生多条高度重叠的片段（实测 Jaccard 0.40–0.57），
只判"完全相等"挡不住：top_k 名额会被重复片段占满，真正含答案的片段排不进来。
"""
from mcp_client.knowledge_http_client import (
    KnowledgeHttpClient,
    _is_near_duplicate,
    _sentences,
)


def _client() -> KnowledgeHttpClient:
    # 构造不建连接（httpx client 惰性创建），只是为了调 _format
    return KnowledgeHttpClient("http://127.0.0.1:1", "k")


def _payload(*contents: str) -> dict:
    return {
        "data": [
            {
                "title": "员工手册",
                "content": text,
                "metadata": {"document_name": "员工手册"},
            }
            for text in contents
        ]
    }


# ---------------- 切句 ----------------

def test_sentences_drops_short_fragments():
    """过短的片段（<8 字）不进集合，否则任何两段都会有交集。"""
    buckets = _sentences("好。账号超过三个月不登录会自动冻结。短。")
    assert "账号超过三个月不登录会自动冻结" in buckets
    assert "好" not in buckets and "短" not in buckets


def test_sentences_splits_on_common_punctuation():
    for sep in ("。", "；", "！", "？", "\n"):
        buckets = _sentences(f"第一句话足够长了{sep}第二句话也足够长了")
        assert len(buckets) == 2, f"{sep!r} 没切开"


# ---------------- Jaccard 判重 ----------------

def test_overlapping_windows_are_duplicates():
    previous = _sentences("账号超过三个月不登录会自动冻结。解冻走老OA信息化需求。申请时上传盖章说明。")
    current = _sentences("解冻走老OA信息化需求。申请时上传盖章说明。另外还要联系负责人。")
    assert _is_near_duplicate(current, [previous]) is True


def test_unrelated_segments_are_kept():
    previous = _sentences("账号超过三个月不登录会自动冻结。解冻走老OA信息化需求。")
    current = _sentences("公司全称是安徽省通信产业服务有限公司。加入企业微信即可。")
    assert _is_near_duplicate(current, [previous]) is False


def test_threshold_is_configurable(monkeypatch):
    """调高阈值后，部分重叠就不再算重复。"""
    previous = _sentences("账号超过三个月不登录会自动冻结。解冻走老OA信息化需求。")
    current = _sentences("解冻走老OA信息化需求。另外还要联系负责人。")
    monkeypatch.setenv("KB_DEDUP_OVERLAP", "1.0")
    assert _is_near_duplicate(current, [previous]) is False


def test_empty_buckets_never_duplicate():
    assert _is_near_duplicate(set(), [{"x"}]) is False


# ---------------- _format 端到端 ----------------

def test_format_dedups_windows_but_keeps_answer():
    client = _client()
    common = "账号超过三个月不登录会自动冻结。解冻走老OA信息化需求。申请时上传公司盖章说明。"
    answer = "账号登录时加入「安徽省通信产业服务有限公司」企业，若无法加入请联系张桃。"

    out = client._format(_payload(common, common + "另外还要联系负责人。", answer))

    assert out.count("【来源：") == 2, "高度重叠的两段应合并成一段"
    assert "安徽省通信产业服务有限公司" in out, "答案段不能被当成重复丢掉"


def test_format_keeps_all_when_no_overlap():
    client = _client()
    out = client._format(
        _payload(
            "第一段讲账号冻结后的解冻流程与对应负责人联系方式。",
            "第二段讲门禁权限申请的提交路径和审批人。",
        )
    )
    assert out.count("【来源：") == 2


def test_format_empty_rows_returns_hint():
    from mcp_client.knowledge_http_client import EMPTY_HINT

    assert _client()._format({"data": []}) == EMPTY_HINT
