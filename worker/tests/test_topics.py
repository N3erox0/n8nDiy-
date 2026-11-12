from datetime import datetime, timedelta

from app import topics
from app.config import TZ


def test_density_and_grade():
    assert topics.density_score({"subject": 2.5, "numbers": 2, "conditions": 1, "traceable": 9}) == 8.0
    assert topics.grade(0.85) == "A" and topics.grade(0.65) == "B" and topics.grade(0.3) == "C"


def test_score_modes():
    at = datetime(2026, 10, 29, 7, 30, tzinfo=TZ)
    fresh = topics.timeliness(at - timedelta(hours=1), at)
    with_heat = topics.topic_score(9, 80, fresh, "normal")
    no_heat = topics.topic_score(9, None, fresh, "none")
    assert 0 < with_heat <= 1 and 0 < no_heat <= 1
    heats, mode = topics.fill_heat([None, None])
    assert mode == "none"
    heats, mode = topics.fill_heat([50, None, 70])
    assert heats[1] == 60 and mode == "filled"


def test_cluster_and_dup():
    items = [{"id": "a", "title": "OpenAI 发布 GPT-6", "event_key": "OpenAI|发布 GPT-6"},
             {"id": "b", "title": "GPT-6 正式发布，OpenAI 公布细节", "event_key": "OpenAI|发布 GPT-6"},
             {"id": "c", "title": "DeepSeek 开源新模型", "event_key": "DeepSeek|开源新模型"}]
    groups = topics.cluster(items)
    assert sorted(len(g) for g in groups) == [1, 2]
    assert topics.is_duplicate_topic("OpenAI 发布 GPT-6", "OpenAI|发布 GPT-6",
                                     [{"title": "x", "cluster_key": "OpenAI|发布 GPT-6"}])


def test_card_markdown_archive():
    md = topics.card_markdown(datetime(2026, 10, 29, 8, tzinfo=TZ), [("热点", [
        {"id": "T20261029-01", "title": "测试选题", "grade": "A", "origin": "热点", "reasons": ["新", "大"],
         "links": [{"author": "OpenAI", "time": "2026-10-29 06:00", "url": "https://openai.com/x"}],
         "official": {"doc_url": "https://docs.qq.com/aio/x", "doc_title": "原文"}}]), ("日历", []), ("待选", [])],
        2, "https://docs.qq.com/smartsheet/x")
    assert "推荐1　测试选题" in md and "T20261029-01" not in md and "others：本场另有 2 个候选" in md
    assert "选题分" in md
    assert "[原文](https://docs.qq.com/aio/x)" in md and "[OpenAI｜2026-10-29 06:00](https://openai.com/x)" in md
    assert "本场采集" not in md


def test_topic_input_has_heat():
    s = topics.topic_input([{"id": "S1", "platform": "news.ycombinator.com", "author": "x", "title": "t",
                             "engagement": "HN 356 分 · 248 评论"}, {"id": "S2", "platform": "36kr", "title": "u"}])
    assert "共 2 条素材，来自 2 个平台" in s and "HN 356 分" in s and "无热度数据" in s


def test_hn_heat():
    from app import collect
    feed = ("<rss><channel><item><title>A</title><link>https://a.com/x</link>"
            "<description><![CDATA[<p>Points: 356</p><p># Comments: 248</p>]]></description>"
            "<pubDate>Mon, 26 Oct 2026 21:24:18 +0000</pubDate></item></channel></rss>")
    it = collect._hn(feed)[0]
    assert it.engagement == "HN 356 分 · 248 评论" and it.heat == topics.heat_norm(604)


def test_pool_rank_manual_first_and_signals():
    at = datetime(2026, 10, 30, 18, tzinfo=TZ)

    def h(n):
        return at - timedelta(hours=n)

    cands = [
        {"id": "T1", "origin": "手工", "status": "推荐", "title": "小红书 上线 AI 搜索", "score": 0.4, "created_at": h(30)},
        {"id": "T2", "origin": "热点", "status": "待选", "title": "OpenAI 发布 GPT-6 推理提速", "score": 0.8,
         "created_at": h(60), "held_at": h(50), "pushed_at": h(40), "card_count": 1, "cluster_key": "openai-gpt6"},
        {"id": "T3", "origin": "热点", "status": "待选", "title": "谷歌 Gemini 降价", "score": 0.9,
         "created_at": h(150), "held_at": h(140), "pushed_at": h(2), "card_count": 3},
        {"id": "T4", "origin": "手工", "status": "推荐", "title": "抖音 测试 AI 剪辑", "score": 0.5, "created_at": h(10)},
        {"id": "T5", "origin": "手工", "status": "推荐", "title": "快手 可灵 新版本", "score": 0.5, "created_at": h(20)},
    ]
    own = {"T1": [{"id": "M1", "created_at": h(30), "platform": "xhs", "is_key": True}],
           "T2": [{"id": "M2", "published_at": h(70), "platform": "openai.com", "event_key": "openai-gpt6",
                   "created_at": h(70), "brand": "OpenAI"}],
           "T3": [{"id": "M3", "published_at": h(150), "platform": "google", "created_at": h(150)}],
           "T4": [{"id": "M4", "created_at": h(10), "platform": "douyin"}],
           "T5": [{"id": "M5", "created_at": h(20), "platform": "kuaishou"}]}
    library = [{"id": "L1", "event_key": "openai-gpt6", "platform": "36kr", "published_at": h(5), "created_at": h(5)},
               {"id": "L2", "title": "OpenAI 发布 GPT-6 推理提速 3 倍", "brand": "OpenAI", "platform": "qbitai",
                "published_at": h(6), "created_at": h(6)},
               {"id": "L3", "title": "无关新闻", "platform": "x", "created_at": h(1)}]
    ranked = topics.pool_rank(cands, own, library, at)
    by = {t["id"]: t for t in ranked}
    assert by["T2"]["pool_parts"]["印证"] > 0 and by["T2"]["pool_parts"]["新增"] == 2
    assert "上次推荐后新增 2 条相关报道" in by["T2"]["pool_note"] and "第 2 次推荐" in by["T2"]["pool_note"]
    assert by["T1"]["pool_parts"]["来源"] == 0.9 and "重点" not in by["T1"]["pool_note"]
    assert ranked[-1]["id"] == "T3" and by["T3"]["pool_recent"]  # 上一张卡刚推过 → 排最后
    picked = [t["id"] for t in topics.pick_pool(ranked, 3)]
    assert set(picked[:2]) <= {"T1", "T4", "T5"} and "T3" not in picked  # 手工先占 2 个，刚推过的不上
    # 只有一个候选、而且刚推过：照样用
    assert [t["id"] for t in topics.pick_pool(topics.pool_rank([cands[2]], own, library, at), 3)] == ["T3"]
