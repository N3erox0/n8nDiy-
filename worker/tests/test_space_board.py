from datetime import datetime

from app import board, space
from app.clients.livepage import row_ok, row_values
from app.config import TZ


def test_space_cards_schema():
    sch = space.schema_of("选题卡")
    assert list(sch) == ["选题ID", "标题", "一手链接", "关键事实", "短讯正文", "状态"]
    assert "选题登记" not in space.WORKBOOKS["内容工厂总表"]
    assert "短讯" in space.DTYPES
    vals = {"选题ID": "T20261217-01", "标题": "标题", "一手链接": "https://openai.com/x",
            "关键事实": "200 万 token", "短讯正文": "正文", "状态": "待发布", "不存在的列": "x"}
    fv = space.encode("选题卡", vals)
    assert {f["field"] for f in fv} == {"选题ID", "标题", "一手链接", "关键事实", "短讯正文", "状态"}
    back = space.decode(fv)
    assert back["选题ID"] == "T20261217-01" and back["一手链接"] == "https://openai.com/x"
    assert back["状态"] == ["待发布"]


def test_field_defs_have_properties():
    for book in space.WORKBOOKS.values():
        for fields in book.values():
            for f in fields:
                d = space.field_def(f)
                assert any(k.startswith("property_") for k in d), f


def test_lead_action_and_card_html():
    assert board.parse_lead_action({"tid": "T20261217-01", "act": "勾选"}) == {
        "tid": "T20261217-01", "act": "勾选"}
    assert board.parse_lead_action({"tid": "T20261217-01", "act": "勾选长文"})["act"] == "勾选长文"
    assert board.parse_lead_action({"tid": "T20261217-01", "act": "生文"}) is None
    leads = [{"id": "T20261217-01", "title": "OpenAI 发布 GPT-6 <b>", "url": "https://openai.com/gpt6",
              "source": "OpenAI", "category": "模型发布/更新", "direction": "",
              "summary": "上下文 200 万 token。", "key_facts": "上下文 200 万 token",
              "published_at": datetime(2026, 12, 17, 8, tzinfo=TZ)},
             {"id": "T20261217-02", "title": "某银行落地", "url": "https://bank.com/a", "source": "官方博客",
              "category": "行业应用", "direction": "金融", "summary": "覆盖 300 个网点。",
              "key_facts": "300 个网点", "published_at": datetime(2026, 12, 17, 8, tzinfo=TZ)}]
    h = board.leads_html(datetime(2026, 12, 17, 8, tzinfo=TZ), leads)
    assert "模型发布/更新" in h and "行业应用·金融" in h
    assert "OpenAI 发布 GPT-6 &lt;b&gt;" in h and "一手链接" in h and "300 个网点" in h
    assert 'name="tid" value="T20261217-01"' in h and 'action="./_data/lead_act"' in h and "勾选 · 出短讯" in h and "勾选 · 出长文" in h
    assert "确认生文" not in h and "移入待选" not in h


def test_row_helpers():
    assert row_values({"row_id": "r1", "values": {"topic": "x"}}) == {"topic": "x"}
    assert row_values({"row_id": "r1", "topic": "x", "status": "approved"}) == {"topic": "x"}
    assert row_ok({"status": "approved"}) and not row_ok({"status": "rejected"})
    assert not row_ok({"withdrawn_at": "2026-10-29"})
    assert not row_ok({"by": {"kind": "visitor"}})


def test_desk_markdown():
    md = board.desk_markdown([], [{"id": "A20261217-01-短讯", "topic_id": "A20261217-01",
                                   "title": "短讯标题", "lead_title": "OpenAI 发布 GPT-6", "card_no": 2,
                                   "dtype": "短讯", "version_label": "v0.1", "status": "待确认",
                                   "page_url": "https://space.24haowan.com/p/1",
                                   "body_md": "# 短讯标题\n\n第一段 140 字短讯正文。"}],
                             datetime(2026, 12, 17, 9, tzinfo=TZ))
    assert "本轮选题 · 短讯确认" in md and "### 2. OpenAI 发布 GPT-6" in md
    assert "**短讯标题**" in md and "第一段 140 字短讯正文。" in md
    assert "[去改稿 / 定稿](https://space.24haowan.com/p/1)" in md
    assert "订阅采集失败" not in md and "最新提醒" not in md and "说明：" not in md


def test_draft_versions():
    from app import draft_page as dp
    labels = [dp.version_label(n) for n in range(1, dp.MAX_VERSION + 1)]
    assert labels[:3] == ["v0.1", "v0.2", "v0.3"] and labels[8] == "v0.9" and labels[9] == "v0.91"
    assert labels[-1] == "v0.99" and len(set(labels)) == 18
    assert all(dp.version_no(x) == i for i, x in enumerate(labels, 1))


def test_draft_page_html():
    from app import draft_page as dp
    d = {"id": "T20261217-01-短讯", "dtype": "短讯", "style": "官方资讯", "version": 3, "version_label": "v0.3",
         "status": "待确认", "words": 140, "image_slots": 0, "title": "x"}
    md = "# GPT-6 <来了>\n\n第一段。"
    h = dp.page_html(d, md, "素材链接：\n· a")
    assert "<title>v0.3｜GPT-6 &lt;来了&gt;</title>" in h and "<h1>GPT-6 &lt;来了&gt;</h1>" in h
    assert "提交修改建议，出 v0.4" in h and 'data-ver="3"' in h
    assert 'action="./_data/act"' in h and "V1.0" in h and "放弃这篇" in h and "草稿箱" in h
    final = dict(d, status="已定稿", final_url="https://docs.qq.com/aio/x")
    h = dp.page_html(final, md, "")
    assert "<title>V1.0｜" in h and "<h2>修改建议</h2>" not in h
    assert "https://docs.qq.com/aio/x" in h and "草稿箱" in h and "发稿箱" not in h
    assert dp.page_name(final, "标题") == "V1.0｜短讯｜标题"
    assert dp.plain_slots("a\n\n【配图2｜猫｜650×650】\n\n【官方图】\n\nb") == "a\n\n【此行插入配图2：猫（650×650）】\n\nb"
    assert dp.parse_action({"act": "改写", "note": " "}) is None
    assert dp.parse_action({"act": "定稿", "ver": "3"}) == {"act": "定稿", "note": "", "ver": 3}
