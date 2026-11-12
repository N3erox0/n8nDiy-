from datetime import datetime

from app import board, space
from app.clients.livepage import row_ok, row_values
from app.config import TZ


def test_space_encode_decode_roundtrip():
    vals = {"确认": True, "主题": "AI产品", "官方原件": ("原文", "https://openai.com"),
            "选题分": 0.83, "不存在的列": "x", "备注": None}
    fv = space.encode("选题登记", vals)
    assert {f["field"] for f in fv} == {"主题", "官方原件", "选题分"}
    back = space.decode(fv)
    assert back["主题"] == "AI产品" and back["官方原件"] == "https://openai.com" and back["选题分"] == 0.83
    assert "选题ID" not in space.schema_of("选题登记") and "素材ID" not in space.schema_of("素材收集")
    assert "事件时间" in space.schema_of("选题日历") and "推送渠道" in space.schema_of("发文登记")


def test_field_defs_have_properties():
    for book in space.WORKBOOKS.values():
        for fields in book.values():
            for f in fields:
                d = space.field_def(f)
                assert any(k.startswith("property_") for k in d), f  # 不带 property_* 会报 22019


def test_parse_action_and_desk():
    a = board.parse_action({"tid": "T20261029-02", "act": "生文", "types": "图文、长文", "style": "观点金句",
                            "opinion": "我觉得…", "remark": "突出开发者角度"})
    assert a == {"tid": "T20261029-02", "act": "生文", "types": ["长文", "图文"], "style": "观点金句",
                 "opinion": "我觉得…", "remark": "突出开发者角度"}
    assert board.parse_action({"tid": "T20261029-02", "act": "待选"})["act"] == "待选"
    assert board.parse_action({"tid": "x", "act": "生文"}) is None
    assert board.parse_action({"tid": "T20261029-02", "act": "删除"}) is None
    d = board.parse_desk({"draft": "T20261029-02-长文-2 标题", "action": "确认"})
    assert d == {"draft_id": "T20261029-02-长文-2", "action": "确认", "note": ""}


def test_clean_options():
    opts = board.clean_options(["T20261029-91 小红书、抖音都在做", "T20261029-91 小红书、抖音都在做", " "])
    assert opts == ["T20261029-91 小红书，抖音都在做"]


def test_card_html():
    t = {"id": "T20261029-01", "title": "OpenAI 发布 GPT-6 <b>", "grade": "B", "origin": "热点", "status": "推荐",
         "reasons": ["量子位（量子位）报道，3 家媒体跟进", "推荐角度：热度高"],
         "links": [{"author": "量子位", "platform": "qbitai.com", "title": "GPT-6 来了", "url": "https://qbitai.com/x"}],
         "official": {"media_only": True}}
    held = dict(t, id="T20261028-05", status="已推荐", held_at=datetime(2026, 10, 29, 7, tzinfo=TZ),
                origin="手工", title="待选的")
    h = board.card_html(datetime(2026, 10, 29, 8, tzinfo=TZ), [("热点", [t]), ("日历", []), ("待选", [held])], 4,
                        "https://docs.qq.com/smartsheet/x")
    assert "推荐1" in h and "推荐2" in h and "&lt;b&gt;" in h and "<b>媒体信源</b>" in h
    assert 'name="tid" value="T20261029-01"' in h and 'action="./_data/topic_act"' in h
    assert '<a href="https://qbitai.com/x"' in h and "qbitai.com · 量子位｜GPT-6 来了" in h
    assert "日历选题" not in h and "待选题" in h and "已在待选" in h
    assert 'others：本场另有 4 个候选 &gt;&gt; <a href="https://docs.qq.com/smartsheet/x"' in h
    assert "选题ID" not in h and "remark" in h and "选题分" in h


def test_report_markdown():
    rows = [{"grp": "G1", "source_name": "源A", "method": "rss", "status": "成功", "new_items": 3, "stored": 2, "reason": None},
            {"grp": "G1", "source_name": "源|B", "method": "x", "status": "失败", "new_items": 0, "stored": 0,
             "reason": "HTTP 503"},
            {"grp": "G2", "source_name": "源C", "method": "rss", "status": "无更新", "new_items": 0, "stored": 0,
             "reason": None}]
    md = board.report_markdown(datetime(2026, 10, 29, 8, tzinfo=TZ), "2026-10-29-早场", rows, ["源B"])
    assert "有新内容 1，无更新 1，失败 1" in md and "| 源／B | G1 | x | HTTP 503 |" in md
    assert "HTTP 错误 1" in md and "连续 7 天都失败的源（1）" in md


def test_parse_inbox():
    v = board.parse_inbox({"text": "看这篇 https://mp.weixin.qq.com/s/AbC-d_1 ，写得好\nhttps://a.com/x.", "ref": "1"})
    assert v["urls"] == ["https://mp.weixin.qq.com/s/AbC-d_1", "https://a.com/x"] and v["ref"] and not v["key"]
    assert v["rest"].startswith("看这篇") and "http" not in v["rest"]
    assert board.parse_inbox({"text": "  "}) is None
    t = board.parse_inbox({"text": "一段话", "key": "1"})
    assert t["urls"] == [] and t["text"] == "一段话" and t["key"]
    old = board.parse_inbox({"link": "https://b.com/y", "text": "", "key": "是"})  # 旧表单的行
    assert old["urls"] == ["https://b.com/y"] and old["key"]
    h = board.inbox_html()
    assert "看到喜欢的文章顺手贴在这里吧。" in h and 'name="ref"' in h and "选题参考" in h
    assert 'action="./_data/clip"' in h and h.count("<textarea") == 1


def test_row_helpers():
    assert row_values({"row_id": "r1", "values": {"topic": "x"}}) == {"topic": "x"}
    assert row_values({"row_id": "r1", "topic": "x", "status": "approved"}) == {"topic": "x"}
    assert row_ok({"status": "approved"}) and not row_ok({"status": "rejected"})
    assert not row_ok({"withdrawn_at": "2026-10-29"})
    assert not row_ok({"by": {"kind": "visitor"}})


def test_desk_markdown():
    md = board.desk_markdown([{"title": "新草稿·长文：x", "url": "https://space.24haowan.com/p/1",
                               "created_at": datetime(2026, 10, 29, 9, tzinfo=TZ)}],
                             [{"id": "T20261029-01-长文", "title": "x", "dtype": "长文", "version_label": "v0.3",
                               "status": "待确认", "page_url": "https://space.24haowan.com/p/1"}],
                             datetime(2026, 10, 29, 9, tzinfo=TZ))
    assert "| x（长文） | v0.3 | 待确认 | [打开](https://space.24haowan.com/p/1) |" in md and "10-29 09:00" in md


def test_draft_versions():
    from app import draft_page as dp
    labels = [dp.version_label(n) for n in range(1, dp.MAX_VERSION + 1)]
    assert labels[:3] == ["v0.1", "v0.2", "v0.3"] and labels[8] == "v0.9" and labels[9] == "v0.91"
    assert labels[-1] == "v0.99" and len(set(labels)) == 18
    assert all(dp.version_no(x) == i for i, x in enumerate(labels, 1))


def test_draft_page_html():
    from app import draft_page as dp
    d = {"id": "T20261029-01-长文", "dtype": "长文", "style": "官方资讯", "version": 3, "version_label": "v0.3",
         "status": "待确认", "words": 1200, "image_slots": 1, "title": "x"}
    md = "# GPT-6 <来了>\n\n第一段。\n\n【配图1｜一把钥匙打开发光的盒子｜1200×675】\n\n【官方图】\n\n第二段。"
    h = dp.page_html(d, md, "素材链接：\n· a", official_url="https://openai.com/a.png")
    assert "<title>v0.3｜GPT-6 &lt;来了&gt;</title>" in h and "<h1>GPT-6 &lt;来了&gt;</h1>" in h
    assert '<p class="slot">此行插入配图1：一把钥匙打开发光的盒子（1200×675）</p>' in h
    assert "此行插入官方图" in h and "提交修改建议，出 v0.4" in h and 'data-ver="3"' in h
    assert 'action="./_data/act"' in h and "V1.0" in h and "放弃这篇" in h
    final = dict(d, status="已定稿", pushes=[{"target": "腾讯文档", "status": "已推送", "url": "https://docs.qq.com/aio/x"}])
    h = dp.page_html(final, md, "")
    assert "<title>V1.0｜" in h and "<h2>修改建议</h2>" not in h and "https://docs.qq.com/aio/x" in h
    assert dp.page_name(final, "标题") == "V1.0｜长文｜标题"
    assert dp.plain_slots("a\n\n【配图2｜猫｜650×650】\n\n【官方图】\n\nb") == "a\n\n【此行插入配图2：猫（650×650）】\n\nb"
    assert dp.parse_action({"act": "改写", "note": " "}) is None
    assert dp.parse_action({"act": "定稿", "targets": "腾讯文档、微信", "ver": "3"}) == {
        "act": "定稿", "note": "", "targets": ["腾讯文档"], "ver": 3}


def test_material_doc_title():
    from app.jobs import material_doc_title, material_md
    m = {"id": "S20261030-139", "title": "英伟达团队基于 MiniMax H3 开源视频增强方案，最高支持 4K 重生成"}
    assert material_doc_title(m) == "英伟达团队基于 MiniMax H3 开源视频增强方案，最高支持 4K…"
    assert "S2026" not in material_doc_title(m) and len(material_doc_title(m)) == 36
    en = {"title": "Meta 低调推出 AI 时尚应用 Style Sketch（Meta quietly launches an AI fashion app called Style Sketch）"}
    assert material_doc_title(en) == "Meta 低调推出 AI 时尚应用 Style Sketch"
    assert material_doc_title({"title": "OpenAI（美国）发布新模型"}) == "OpenAI（美国）发布新模型"
    assert material_md(en).startswith("标题：Meta 低调推出 AI 时尚应用 Style Sketch（Meta quietly")


def test_migration_map_supports_resume_without_duplicates():
    sp = space.Space.__new__(space.Space)
    sp.layout = {"legacy_sheets": {"素材收集": {"file_id": "old", "sheet_id": "s"}}, "migrated_tables": []}

    class TD:
        def sheet_list_records(self, file_id, sheet_id):
            return [{"record_id": "old-row", "field_values": []}]

    class C:
        def __init__(self):
            self.updates = []

        def execute(self, sql, params):
            self.updates.append(params)

    sp.td, sp.c = TD(), C()
    calls = []
    sp.add_records = lambda table, rows: calls.append(rows) or ["new-row"]
    sp.save = lambda: None
    sp._migrate_records()
    assert calls == [[{}]] and sp.layout["migration_map"]["素材收集"]["old-row"] == "new-row"
    sp.layout["migrated_tables"] = []
    sp._migrate_records()
    assert calls == [[{}]] and sp.c.updates[-1] == ("new-row", "old-row")
