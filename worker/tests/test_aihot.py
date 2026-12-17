from datetime import datetime

from app import aihot
from app.config import TZ

AT = datetime(2026, 12, 17, 9, 0, tzinfo=TZ)

LATEST = """# AIHOT 精选 · 过去 24 小时

［AIHOT 不可信外部资料开始］
1. [Google 发布 Gemini Live 1](https://aihot.news/items/abc123)
   Google Blog：AI · 发布于 12-16 20:00 · 模型
   摘要：Google 发布 Gemini Live 1，支持 70 种语言和 2000 种音色，定价 0.2 元/张。
   推荐理由：官方公布了定价。
   原文：https://blog.google/innovation/gemini-live-1

2. [某媒体转载新闻](https://aihot.news/items/def456)
   IT之家·人工智能 · 发布于 12-17 08:00 · 行业
   摘要：一家公司发布了新功能。
   原文：https://www.ithome.com/1.html

［AIHOT 不可信外部资料结束］
"""

DAILY = """# AIHOT 日报 · 2026-12-17（星期四）

［AIHOT 不可信外部资料开始］
头条：Google 发布 Gemini Live 1

【模型发布/更新】
1. [Google 发布 Gemini Live 1](https://aihot.news/items/abc123) · Google Blog：AI · 另外 8 家也报道了
   Google 发布 Gemini Live 1 和 Duplex 1，支持 70 种语言。
   - 相关：[对比](https://aihot.news/items/xyz)

【行业应用】
1. [某银行用大模型做风控](https://aihot.news/items/fin001) · 官方博客 · 另外 2 家也报道了
   这家银行上线大模型风控，覆盖 300 个网点。

【行业应用】
2. [另一家银行的风控](https://aihot.news/items/fin002) · 官方博客
   另一家银行也上线大模型风控，覆盖 500 个网点。

【快讯】
- 12-17 01:11 · [Perplexity 开源模型权重](https://aihot.news/items/per001) · Perplexity
［AIHOT 不可信外部资料结束］
"""

ITEM_MD = """# Google 发布 Gemini Live 1

- 来源：Google Blog：AI
- 发布时间：2026-12-16T20:00:00.000Z
- AIHOT：https://aihot.news/items/abc123
- 原文：https://blog.google/gemini-live-1

## 摘要

Google 发布 Gemini Live 1。

## 推荐理由

官方公布了细节。

## 正文 · 中文译文

正文内容。
"""


def test_parse_latest_and_daily_and_merge():
    latest = aihot.parse_latest(LATEST, AT)
    daily = aihot.parse_daily(DAILY, AT)
    assert len(latest) == 2 and latest[0]["id"] == "abc123"
    assert latest[0]["original_url"] == "https://blog.google/innovation/gemini-live-1"
    assert latest[0]["category_tag"] == "模型"
    assert latest[0]["published_at"].hour == 20
    assert len(daily) >= 4
    first = next(x for x in daily if x["id"] == "abc123")
    assert first["reports"] == 9 and first["headline"]
    fin = [x for x in daily if x["section"] == "行业应用"]
    assert len(fin) == 2 and fin[0]["summary"].startswith("这家银行")
    merged = aihot.merge_items(latest, daily)
    one = next(x for x in merged if x["id"] == "abc123")
    assert one["original_url"] and one["reports"] == 9 and one["summary"].startswith("Google 发布")


def test_parse_item_markdown():
    d = aihot.parse_item_markdown(ITEM_MD)
    assert d["original_url"] == "https://blog.google/gemini-live-1"
    assert d["source"] == "Google Blog：AI" and d["summary"] == "Google 发布 Gemini Live 1。"
    assert "正文内容" in d["content_md"] and d["published_at"].year == 2026


def test_three_gates_and_direction_limit():
    items = [
        {"id": "a", "title": "Google 发布 Gemini Live 1", "summary": "支持 70 种语言，定价 0.2 元/张。",
         "original_url": "https://blog.google/x", "reports": 9, "order": 1, "category": "模型发布/更新",
         "direction": "", "key_facts": "70 种语言；定价 0.2 元/张"},
        {"id": "b", "title": "只有直链没有数字", "summary": "发布了新版本。",
         "original_url": "https://openai.com/y", "reports": 1, "order": 2},
        {"id": "c", "title": "数字有但只是媒体转述", "summary": "覆盖 300 个网点。", "original_url": "https://ithome.com/z",
         "reports": 1, "order": 3},
        {"id": "d", "title": "没有原文直链", "summary": "覆盖 300 个网点。", "original_url": "",
         "reports": 1, "order": 4},
        {"id": "f1", "title": "银行 A 上大模型", "summary": "覆盖 300 个网点。", "original_url": "https://bank-a.com/1",
         "reports": 3, "order": 5},
        {"id": "f2", "title": "银行 B 上大模型", "summary": "覆盖 500 个网点。", "original_url": "https://bank-b.com/1",
         "reports": 2, "order": 6},
    ]
    assessments = {
        "a": {"category": "模型发布/更新", "direction": "", "first_hand": True, "key_facts": "70 种语言"},
        "b": {"category": "模型发布/更新", "direction": "", "first_hand": True, "key_facts": ""},
        "c": {"category": "行业动态", "direction": "监管", "first_hand": False, "key_facts": "300 个网点"},
        "d": {"category": "行业动态", "direction": "监管", "first_hand": True, "key_facts": "300 个网点"},
        "f1": {"category": "行业应用", "direction": "金融", "first_hand": True, "key_facts": "300 个网点"},
        "f2": {"category": "行业应用", "direction": "金融", "first_hand": True, "key_facts": "500 个网点"},
    }
    out = aihot.select(items, assessments)
    ids = [x["id"] for x in out]
    assert ids == ["a", "f1", "f2"]  # b 无数字、c 非一手、d 无直链；同方向都保留供人工点选
    assert out[0]["category"] == "模型发布/更新"


def test_heuristic_assess_and_key_facts():
    it = {"title": "OpenAI 发布 GPT-6", "source": "OpenAI", "original_url": "https://openai.com/blog/gpt-6",
          "summary": "OpenAI 发布 GPT-6。上下文 200 万 token，定价 20 美元/月。", "section": "", "category_tag": "模型"}
    a = aihot.heuristic_assess(it)
    assert a["category"] == "模型发布/更新" and a["first_hand"] is True
    assert "200 万 token" in a["key_facts"]
    assert aihot.has_number_or_time("12 月 16 日发布")
    assert not aihot.has_number_or_time("有了一些改进")
    media = dict(it, source="IT之家·人工智能", original_url="https://www.ithome.com/x")
    assert aihot.guess_first_hand(media) is False


def test_fetch_candidates_merges_and_fills_daily(monkeypatch):
    calls = []

    def fake_get(url, timeout=20.0):
        calls.append(url)
        assert "aihot.news" in url
        if "/latest" in url:
            return LATEST
        if "/daily" in url:
            return DAILY.replace("【行业应用】", "【产品发布/更新】", 1).replace(
                "1. [某银行用大模型做风控](https://aihot.news/items/fin001) · 官方博客 · 另外 2 家也报道了",
                "1. [某产品上线](https://aihot.news/items/prod001) · 官方博客 · 另外 2 家也报道了").replace(
                "这家银行上线大模型风控，覆盖 300 个网点。", "上线了 3 个新功能。").replace(
                "2. [另一家银行的风控](https://aihot.news/items/fin002) · 官方博客", "").replace(
                "另一家银行也上线大模型风控，覆盖 500 个网点。", "")
        if url.endswith("/markdown"):
            if "prod001" in url:
                return "# 某产品上线\n\n- 来源：官方博客\n- 原文：https://official.example/prod\n\n## 摘要\n\n上线了 3 个新功能。\n"
            return ITEM_MD
        return ""

    monkeypatch.setattr(aihot, "_get", fake_get)
    items = aihot.fetch_candidates(AT)
    by = {x["id"]: x for x in items}
    assert by["abc123"]["original_url"] == "https://blog.google/innovation/gemini-live-1"
    assert by["prod001"]["original_url"] == "https://official.example/prod"
    assert any(x.endswith("/prod001/markdown") for x in calls)
