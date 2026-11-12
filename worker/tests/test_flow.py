"""端到端流程测试：打分入库 → 聚类出题 → 选题卡 → 确认 → 生文 → 改稿 → 定稿。

LLM、腾讯文档、活页、全网检索用假的；数据库用真的（cf_test 库）。没有 TEST_DATABASE_URL 时跳过。
在容器里跑：docker compose exec -e TEST_DATABASE_URL=postgresql://…/cf_test worker pytest -q
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta

import pytest

from app import collect, config, db, hooks, jobs, notify, prompts
from app.clients.deepseek import LLMError
from app.config import TZ
from app.extract import Article

DSN = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DSN, reason="需要 TEST_DATABASE_URL")
AT = datetime(2026, 10, 29, 7, 30, tzinfo=TZ)


class FakeLLM:
    ready = True

    def __init__(self):
        self.calls: list[str] = []
        self.p = {n: prompts.load(n) for n in ("score", "topic", "fact_check", "revise", "image_prompts", "fact_base",
                                                "supplement")}
        self.need: dict | None = None      # 补料判断的返回；None = 不需要补料
        self.revise_fail = 0               # 改稿接连失败几次（模拟长 JSON 解析失败）

    def model(self):
        return "fake"

    def _kind(self, system: str) -> str:
        for k, v in self.p.items():
            if system.startswith(v[:60]):
                return k
        return "write"

    def chat(self, system, user, **kw):
        k = self._kind(system)
        self.calls.append(k)
        if k == "fact_base":
            return "1. OpenAI 于 2026-10-29 发布 GPT-6。\n2. 上下文 200 万 token。"
        return "# GPT-6 来了\n\n第一段：OpenAI 发布 GPT-6。\n\n第二段：上下文 200 万 token。\n\n第三段：结尾。"

    def chat_json(self, system, user, **kw):
        k = self._kind(system)
        self.calls.append(k)
        if k == "score":
            items = json.loads(user)
            out = []
            for it in items:
                off = "openai.com" in it.get("title", "") or it["author"] == "OpenAI"
                scope = "漏洞" not in it["title"]
                out.append({"id": it["id"], "in_scope": scope,
                            "density": {"subject": 2.5, "numbers": 2.5, "conditions": 1.5 if off else 1, "traceable": 2.5},
                            "brand": "OpenAI", "theme": "大模型", "event_key": "OpenAI|发布 GPT-6",
                            "facts": "OpenAI 发布 GPT-6；上下文 200 万 token", "quotes": "",
                            "title_zh": "OpenAI 发布 GPT-6", "summary": "摘要"})
            return {"items": out}
        if k == "topic":
            return {"title": "OpenAI 发布 GPT-6", "reasons": ["新一代旗舰模型", "上下文大幅提升"]}
        if k == "fact_check":
            text = user.split("稿件：\n", 1)[1]
            return {"text": text, "numbers_ok": 2, "quotes_ok": 0, "unverified": 0, "issues": []}
        if k == "image_prompts":
            return {"slots": []}
        if k == "supplement":
            return self.need or {"need": False, "queries": []}
        if k == "revise":
            if self.revise_fail:
                self.revise_fail -= 1
                raise LLMError("JSON 解析失败")
            nums = re.findall(r"^\[(\d+)\] 改", user, re.M)
            overall = user.rsplit("整体意见：", 1)[-1].strip()
            if overall and overall != "（无）":
                nums += [m for m in re.findall(r"^\[(\d+)\]\n第二段", user, re.M)]
            return {"blocks": {n: "第二段：改得更口语了，上下文有 200 万 token。" for n in nums},
                    "log": [{"what": "第二段改口语", "status": "已改"}]}
        return {}


class FakeSpace:
    ready = True
    sheets_ok = False

    def __init__(self):
        self.docs: list[tuple[str, str, str]] = []

    def create_doc(self, folder, title, markdown):
        self.docs.append((folder, title, markdown))
        return f"doc-{len(self.docs)}", f"https://docs.qq.com/aio/{len(self.docs)}"

    def sheet_url(self, table):
        return None


class FakeBoard:
    ready = True

    def __init__(self):
        self.actions: list[dict] = []
        self.dom_actions: list[dict] = []
        self.desk: list[dict] = []
        self.cards: list[str] = []
        self.reports: list[str] = []
        self.desks: list = []

    def url(self, k):
        return f"https://space.24haowan.com/p/{k}"

    def publish_card(self, page_html, note):
        self.cards.append(page_html)
        return {"status": "published"}

    def publish_report(self, md, note):
        self.reports.append(md)
        return {"status": "published"}

    domestic: list = []

    def publish_domestic(self, page_html, note):
        self.domestic.append(page_html)
        return {"status": "published"}

    def read_actions(self):
        out, self.actions = self.actions, []
        return out

    def read_domestic_actions(self):
        out, self.dom_actions = self.dom_actions, []
        return out

    def read_desk(self):
        out, self.desk = self.desk, []
        return out

    inbox: list = []

    def read_inbox(self):
        out, self.inbox = self.inbox, []
        return out

    def publish_desk(self, notices, drafts, note, quiet=False):
        self.desks.append((notices, drafts, quiet))
        return {"status": "published"}

    pages: dict = {}
    page_acts: dict = {}

    def publish_draft(self, page_id, page_html, name, note, quiet=False):
        page_id = page_id or f"p{len(self.pages) + 1}"
        self.pages.setdefault(page_id, []).append({"html": page_html, "name": name, "quiet": quiet})
        return {"page_id": page_id, "url": f"https://space.24haowan.com/p/{page_id}", "status": "published"}

    def read_draft_actions(self, page_id):
        return self.page_acts.pop(page_id, [])

    def forget_draft(self, page_id):
        pass


@pytest.fixture()
def env(tmp_path, monkeypatch):
    db.init_schema(DSN)
    c = db.connect(DSN)
    for t in ("kv", "materials", "collect_stats", "topics", "drafts", "draft_versions", "notices", "job_runs", "monitor_logs"):
        c.execute(f"TRUNCATE {t} RESTART IDENTITY")
    monkeypatch.setattr(config, "ASSETS_DIR", tmp_path)

    def fake_fetch(url, client=None):
        return Article(url=url, title="Introducing GPT-6", author="OpenAI", published_at=AT - timedelta(hours=2),
                       text_md="GPT-6 正文。\n\n![](https://openai.com/img.png)", html="<p>GPT-6</p>", site="OpenAI")
    monkeypatch.setattr(jobs, "fetch_article", fake_fetch)

    class FakeHN:
        def get(self, url, params=None):
            class R:
                def json(self):
                    return {"hits": [{"url": "https://mp.weixin.qq.com/s/AbCdEf123", "points": 120, "num_comments": 30}]}
            return R()
    monkeypatch.setattr(jobs, "http", lambda timeout=10: FakeHN())
    llm, sp, bd = FakeLLM(), FakeSpace(), FakeBoard()
    bd.pages, bd.page_acts, bd.domestic, bd.dom_actions = {}, {}, [], []

    def ctx(at=AT):
        x = jobs.Ctx(c, at)
        x._llm, x._board, x._space = llm, bd, sp
        return x
    yield c, ctx, llm, sp, bd
    c.close()


def _mat(c, mid, url, author, source_id, layer, title, stype="官方"):
    c.execute("""INSERT INTO materials(id,stage,source_id,source_type,layer,url,url_norm,platform,author,published_at,
                 title,summary,session) VALUES(%s,'staged',%s,%s,%s,%s,%s,'web',%s,%s,%s,'摘要',%s)""",
              (mid, source_id, stype, layer, url, url, author, AT - timedelta(hours=3), title, "2026-10-29-早场"))


def test_full_flow(env):
    c, ctx, llm, sp, bd = env
    _mat(c, "S20261029-001", "https://openai.com/index/gpt-6", "OpenAI", "openai", "L1", "Introducing GPT-6")
    _mat(c, "S20261029-002", "https://www.qbitai.com/gpt6", "量子位", "qbitai", "L3", "OpenAI 发布 GPT-6", "媒体")
    _mat(c, "S20261029-003", "https://example.com/vuln", "某媒体", "x", "L3", "某系统漏洞", "媒体")

    # WF-03 选题加工
    s = jobs.job_process(ctx())
    assert s["passed"] == 2 and s["dropped"] == 1 and len(s["topics"]) == 1
    tid = s["topics"][0]
    t = c.execute("SELECT * FROM topics WHERE id=%s", (tid,)).fetchone()
    assert t["title"] == "OpenAI 发布 GPT-6" and t["status"] == "待推荐"
    assert t["official"]["dir"].startswith("assets/official/" + tid)
    assert (config.ASSETS_DIR / "official").exists()
    assert c.execute("SELECT count(*) n FROM materials WHERE topic_id=%s", (tid,)).fetchone()["n"] == 2

    # WF-04 选题卡：三区，按钮里藏着选题ID，采集情况单独一张
    c.execute("""INSERT INTO collect_stats(session,grp,source_id,source_name,method,status,items,new_items,stored,reason)
                 VALUES('2026-10-29-早场','G1','a','源A','rss','成功',5,3,3,NULL),
                       ('2026-10-29-早场','G1','b','源B','rss','失败',0,0,0,'403 被拒')""")
    r = jobs.job_card(ctx(AT.replace(hour=8, minute=0)))
    assert r["picked"]["热点"] == [tid] and f'value="{tid}"' in bd.cards[-1]
    assert "推荐1" in bd.cards[-1] and "确认生文" in bd.cards[-1] and "移入待选" in bd.cards[-1]
    assert "本场采集" not in bd.cards[-1] and "源B" in bd.reports[-1] and "403 被拒" in bd.reports[-1]

    # 「移入待选」→ 状态待选，晚场选题卡的「待选题」区再推荐
    bd.actions = [{"tid": tid, "act": "待选", "types": [], "style": "官方资讯", "opinion": ""}]
    g = jobs.job_generate(ctx())
    assert g["held"] == [tid] and c.execute("SELECT status FROM topics WHERE id=%s", (tid,)).fetchone()["status"] == "已推荐"
    r = jobs.job_card(ctx(AT.replace(hour=18, minute=0)))
    assert r["picked"]["待选"] == [tid] and "已在待选" in bd.cards[-1]

    # WF-05：观点金句没写观点 → 不出稿
    bd.actions = [{"tid": tid, "act": "生文", "types": ["长文"], "style": "观点金句", "opinion": ""}]
    g = jobs.job_generate(ctx())
    assert g["drafts"] == [] and "缺观点" in g["skipped"][0]
    # 补上观点 → 出稿
    bd.actions = [{"tid": tid, "act": "生文", "types": ["长文", "快讯"], "style": "观点金句", "opinion": "我觉得很重要"}]
    g = jobs.job_generate(ctx())
    assert sorted(g["drafts"]) == sorted([f"{tid}-快讯", f"{tid}-长文"])
    d = c.execute("SELECT * FROM drafts WHERE id=%s", (f"{tid}-长文",)).fetchone()
    assert d["status"] == "待确认" and d["version_label"] == "v0.1" and d["page_id"] and not d["final_url"]
    pg = bd.pages[d["page_id"]][-1]
    assert pg["name"].startswith("v0.1｜长文｜") and not pg["quiet"] and "<h2>修改建议</h2>" in pg["html"]
    assert 'name="act" value="定稿"' in pg["html"] and 'value="腾讯文档" checked' in pg["html"]
    assert c.execute("SELECT status FROM topics WHERE id=%s", (tid,)).fetchone()["status"] == "已出稿"
    # 重复确认不会重复出稿
    bd.actions = [{"tid": tid, "act": "生文", "types": ["长文"], "style": "观点金句", "opinion": "x"}]
    assert jobs.job_generate(ctx())["drafts"] == []

    # WF-06 草稿页写修改建议 → 大模型改写 → v0.2，刷新草稿页并推送
    bd.page_acts[d["page_id"]] = [{"act": "改写", "note": "第二段口语一点", "targets": [], "ver": 1}]
    out = jobs.job_revise(ctx())
    assert out[d["id"]] == "v0.2"
    d = c.execute("SELECT * FROM drafts WHERE id=%s", (d["id"],)).fetchone()
    pg = bd.pages[d["page_id"]][-1]
    assert d["version_label"] == "v0.2" and pg["name"].startswith("v0.2｜") and "改得更口语了" in pg["html"]
    assert "本版改动" in pg["html"] and not pg["quiet"]

    # 定稿（勾腾讯文档）→ V1.0，「发稿箱」归档（带附录），「定稿转存」出干净正文，草稿页刷新显示推送结果
    bd.page_acts[d["page_id"]] = [{"act": "定稿", "note": "", "targets": ["腾讯文档"], "ver": 2}]
    out = jobs.job_revise(ctx())
    assert out[d["id"]] == "已定稿"
    d = c.execute("SELECT * FROM drafts WHERE id=%s", (d["id"],)).fetchone()
    assert d["status"] == "已定稿" and d["version_label"] == "V1.0" and d["final_url"]
    assert d["pushes"][0]["target"] == "腾讯文档" and d["pushes"][0]["status"] == "已推送"
    pushed = [x for x in sp.docs if x[0] == "定稿转存"][-1]
    assert d["pushes"][0]["url"].startswith("https://docs.qq.com/") and "改得更口语了" in pushed[2]
    assert "附录（系统生成）" not in pushed[2] and any(x[0] == "发稿箱" for x in sp.docs)
    pg = bd.pages[d["page_id"]][-1]
    assert pg["name"].startswith("V1.0｜") and "已推送" in pg["html"] and "<h2>修改建议</h2>" not in pg["html"]
    # 定稿后再点改写：不处理
    bd.page_acts[d["page_id"]] = [{"act": "改写", "note": "再改", "targets": [], "ver": 2}]
    assert d["id"] not in jobs.job_revise(ctx())

    # 放弃快讯
    q = c.execute("SELECT * FROM drafts WHERE id=%s", (f"{tid}-快讯",)).fetchone()
    bd.page_acts[q["page_id"]] = [{"act": "放弃", "note": "", "targets": [], "ver": 1}]
    assert jobs.job_revise(ctx())[f"{tid}-快讯"] == "已放弃"
    assert bd.pages[q["page_id"]][-1]["quiet"]

    # 草稿类提醒：草稿页自己推过了，改稿台只静默更新
    n = notify.flush(c, bd)
    assert n >= 4 and bd.desks and bd.desks[-1][2] is False  # 有一条「已放弃」提示，改稿台会推
    assert c.execute("SELECT count(*) n FROM notices WHERE sent_at IS NULL").fetchone()["n"] == 0

    # WF-07 清理不报错
    assert "versions_deleted" in jobs.job_cleanup(ctx())


def test_inbox_from_wechat(env):
    c, ctx, llm, sp, bd = env
    _mat(c, "S20261029-050", "https://mp.weixin.qq.com/s/dropped1", "量子位", "qbitai", "L3", "被过滤掉的文章", "媒体")
    c.execute("UPDATE materials SET stage='dropped', density=5 WHERE id='S20261029-050'")
    bd.inbox = [
        {"urls": ["https://mp.weixin.qq.com/s/AbCdEf123"], "rest": "好文", "text": "", "ref": False, "key": True},
        {"urls": ["https://mp.weixin.qq.com/s/dropped1"], "rest": "", "text": "", "ref": False, "key": False},
        {"urls": [], "rest": "", "text": "群里看到：某公司明天发布新模型。", "ref": False, "key": False},
    ]
    out = jobs.job_inbox(ctx())
    assert len(out["done"]) == 3 and not out["failed"] and out["held"] == []
    m = c.execute("SELECT * FROM materials WHERE url_norm='https://mp.weixin.qq.com/s/AbCdEf123'").fetchone()
    assert m["stage"] == "library" and m["is_key"] and m["note"] == "好文" and m["source_type"] == "手工录入"
    assert m["local_dir"] and m["engagement"].startswith("HN 120 分 · 30 评论") and m["heat"] is not None
    assert c.execute("SELECT stage FROM materials WHERE id='S20261029-050'").fetchone()["stage"] == "library"
    assert c.execute("SELECT count(*) n FROM materials WHERE source_type='手工录入'").fetchone()["n"] == 3
    # 没勾「选题参考」：只入库，选题加工不拿它出题
    assert jobs.job_process(ctx())["manual_topics"] == 0
    assert c.execute("SELECT count(*) n FROM topics").fetchone()["n"] == 0
    # 同一个链接再交一次、这回勾「选题参考」：不重复入库，出选题直接进待选 → 下一张卡第三区
    bd.inbox = [{"urls": ["https://mp.weixin.qq.com/s/AbCdEf123"], "rest": "", "text": "", "ref": True, "key": False}]
    out = jobs.job_inbox(ctx())
    assert out["done"] == [] and len(out["held"]) == 1
    t = c.execute("SELECT * FROM topics WHERE id=%s", (out["held"][0],)).fetchone()
    assert t["origin"] == "手工" and t["status"] == "已推荐" and t["held_at"]
    assert c.execute("SELECT count(*) n FROM notices WHERE title LIKE '已在素材库里%已进待选题'").fetchone()["n"] == 1
    r = jobs.job_card(ctx(AT.replace(hour=8, minute=0)))
    assert r["picked"]["待选"] == [t["id"]] and r["picked"]["热点"] == []
    # 新链接直接勾「选题参考」
    bd.inbox = [{"urls": ["https://openai.com/index/new"], "rest": "", "text": "", "ref": True, "key": False}]
    out = jobs.job_inbox(ctx())
    assert len(out["done"]) == 1 and len(out["held"]) == 1


def _draft(c, version=1, opinion=None, remark=None):
    c.execute("""INSERT INTO topics(id,title,status,material_ids) VALUES('T20261029-07','测试','已出稿','[]')""")
    c.execute("""INSERT INTO drafts(id,topic_id,dtype,style,title,version,version_label,status,page_id,page_url,
                 opinion,topic_remark)
                 VALUES('T20261029-07-快讯','T20261029-07','快讯','官方资讯','标题',%s,%s,'待确认','p9','u',%s,%s)""",
              (version, jobs.draft_page.version_label(version), opinion, remark))
    c.execute("""INSERT INTO draft_versions(draft_id,version,label,md,appendix_md,fact_base) VALUES
                 ('T20261029-07-快讯',%s,%s,'# 标题\n\n第一段。\n\n【配图1｜一把钥匙｜1200×675】\n\n第二段：原文。','','底稿')""",
              (version, jobs.draft_page.version_label(version)))
    return "T20261029-07-快讯"


def test_push_to_tdocs_plain_slots(env):
    """定稿推腾讯文档：配图位写成一行文字，不带附录。"""
    c, ctx, llm, sp, bd = env
    did = _draft(c)
    bd.page_acts["p9"] = [{"act": "定稿", "note": "", "targets": ["腾讯文档"], "ver": 1}]
    assert jobs.job_revise(ctx())[did] == "已定稿"
    d = c.execute("SELECT * FROM drafts WHERE id=%s", (did,)).fetchone()
    assert d["version_label"] == "V1.0" and d["pushes"][0]["status"] == "已推送"
    folder, _, md = [x for x in sp.docs if x[0] == "定稿转存"][-1]
    assert "【此行插入配图1：一把钥匙（1200×675）】" in md
    assert jobs.job_revise(ctx()) == {}


def test_revise_failure_keeps_suggestion_and_retries(env):
    """改稿 JSON 两次都解析失败：建议留在 revise_note，下次拉取自动重试，不用重新提交。"""
    c, ctx, llm, sp, bd = env
    did = _draft(c, opinion="科技平权", remark="从 OpenAI 讲起")
    llm.revise_fail = 2
    bd.page_acts["p9"] = [{"act": "改写", "note": "第二段口语一点", "targets": [], "ver": 1}]
    assert jobs.job_revise(ctx())[did].startswith("失败")
    d = c.execute("SELECT * FROM drafts WHERE id=%s", (did,)).fetchone()
    assert d["status"] == "待确认" and d["revise_note"] == "第二段口语一点" and d["version"] == 1
    assert jobs.job_revise(ctx())[did] == "v0.2"  # 没有新按钮，靠留着的建议重试
    d = c.execute("SELECT * FROM drafts WHERE id=%s", (did,)).fetchone()
    assert d["revise_note"] is None and jobs.job_revise(ctx()) == {}
    # 改稿模型拿到了当初的观点/备注和这轮建议
    log = c.execute("SELECT change_log FROM draft_versions WHERE draft_id=%s AND version=2", (did,)).fetchone()
    assert any(x.get("full") == "第二段口语一点" for x in log["change_log"])
    assert "作者观点：科技平权" in jobs.revise_context(c, d) and "第 1 轮建议：第二段口语一点" in jobs.revise_context(c, d)


def test_revise_supplements_missing_facts(env, monkeypatch):
    """建议里要的案例底稿里没有：先检索补料，补到的事实追加进底稿，素材挂到选题上。"""
    c, ctx, llm, sp, bd = env
    did = _draft(c)
    llm.need = {"need": True, "queries": ["残疾人 AI 短剧 就业"]}
    seen = {}

    def fake_search(queries, sources=("gnews", "bing"), max_items=8, window_hours=72, timeout=60):
        seen.update(queries=queries, window=window_hours)
        return [collect.Item(url="https://example.com/ai-drama", title="残疾人用 AI 做短剧", author="某媒体",
                             published_at=AT - timedelta(days=30))]
    monkeypatch.setattr(jobs, "web_search", fake_search)
    bd.page_acts["p9"] = [{"act": "改写", "note": "第二段补一个残疾人用 AI 做短剧就业的案例", "targets": [], "ver": 1}]
    assert jobs.job_revise(ctx())[did] == "v0.2"
    assert seen == {"queries": ["残疾人 AI 短剧 就业"], "window": None}
    v = c.execute("SELECT * FROM draft_versions WHERE draft_id=%s AND version=2", (did,)).fetchone()
    assert "## 补充事实（检索）" in v["fact_base"] and v["change_log"][0]["status"] == "补料"
    m = c.execute("SELECT * FROM materials WHERE url_norm='https://example.com/ai-drama'").fetchone()
    assert m["stage"] == "library" and m["source_type"] == "检索补料" and m["topic_id"] == "T20261029-07"
    assert c.execute("SELECT material_ids FROM topics WHERE id='T20261029-07'").fetchone()["material_ids"] == [m["id"]]


def test_hook_generate_materials_and_errors(env):
    c, ctx, llm, sp, bd = env
    for i, url in enumerate(("https://openai.com/index/a", "https://www.qbitai.com/b"), 1):
        _mat(c, f"S20261029-10{i}", url, "OpenAI" if i == 1 else "量子位", "openai" if i == 1 else "qbitai",
             "L1" if i == 1 else "L3", f"素材{i}")
    c.execute("UPDATE materials SET stage='library', density=8, facts='事实', in_scope=TRUE")
    out = hooks.hook_generate(ctx(), mode="materials", material_ids=["S20261029-101", "S20261029-102"],
                              title="从两篇文章看 Agent", types=["长文"])
    assert out["topic_id"] and [d["dtype"] for d in out["drafts"]] == ["长文"] and out["drafts"][0]["version"] == "v0.1"
    t = c.execute("SELECT * FROM topics WHERE id=%s", (out["topic_id"],)).fetchone()
    assert t["origin"] == "手工" and t["status"] == "已出稿" and t["title"] == "从两篇文章看 Agent"
    with pytest.raises(hooks.HookError) as e:  # 已出稿的选题不能再生文
        hooks.hook_generate(ctx(), mode="topic", topic_id=out["topic_id"])
    assert e.value.code == "TOPIC_NOT_OPEN" and e.value.http == 409
    with pytest.raises(hooks.HookError) as e:
        hooks.hook_generate(ctx(), mode="materials", material_ids=["S404"])
    assert e.value.code == "MATERIAL_NOT_FOUND"
    with pytest.raises(hooks.HookError) as e:
        hooks.hook_generate(ctx(), mode="materials", material_ids=["S20261029-101"], style="观点金句")
    assert e.value.code == "MISSING_OPINION"


def test_hook_revise_inserts_image(env):
    c, ctx, llm, sp, bd = env
    did = _draft(c)
    out = hooks.hook_revise(ctx(), draft_id=did, images=[{"slot": 1, "url": "https://example.com/k.svg"}])
    assert out["images"] == "v0.2" and out["draft"]["version"] == "v0.2"
    md = c.execute("SELECT md FROM draft_versions WHERE draft_id=%s AND version=2", (did,)).fetchone()["md"]
    assert "![一把钥匙](https://example.com/k.svg)" in md and "【配图1" not in md
    assert c.execute("SELECT image_slots FROM drafts WHERE id=%s", (did,)).fetchone()["image_slots"] == 0
    with pytest.raises(hooks.HookError) as e:
        hooks.hook_revise(ctx(), draft_id=did, images=[{"slot": 1, "url": "https://example.com/k.svg"}])
    assert e.value.code == "SLOT_NOT_FOUND"


def test_x_digest_and_domestic_card(env):
    c, ctx, llm, sp, bd = env
    skey = "2026-10-29-早场"
    c.execute("""INSERT INTO collect_stats(session,grp,source_id,source_name,method,status,items,new_items,stored,reason)
                 VALUES(%s,'G2','x_openai','OpenAI','x_api','成功',3,1,1,NULL),
                       (%s,'G2','x_sama','Sam','x_api','失败',0,0,0,'X 接口拒绝（HTTP 403）')""", (skey, skey))
    c.execute("""INSERT INTO materials(id,stage,source_id,source_type,layer,url,url_norm,platform,author,published_at,
                 title,session) VALUES('S20261029-201','staged','x_openai','X','L2','https://x.com/OpenAI/status/1',
                 'https://x.com/OpenAI/status/1','X','@OpenAI',%s,'GPT-6 is here',%s)""", (AT, skey))
    monkeypatch_srcs = [{"id": "x_openai", "handle": "OpenAI", "method": "x_api", "group": "G2"},
                        {"id": "x_sama", "handle": "sama", "method": "x_api", "group": "G2"},
                        {"id": "x_quiet", "handle": "quiet", "method": "x_api", "group": "G2"}]
    real = collect.load_sources
    collect.load_sources = lambda: {"sources": monkeypatch_srcs, "groups": {}}
    try:
        xd = jobs.x_digest(c, skey)
    finally:
        collect.load_sources = real
    assert (xd["total"], xd["updated"], xd["failed"]) == (3, 1, 1)
    assert [a["state"] for a in xd["accounts"]] == ["有更新", "采集失败：X 接口拒绝（HTTP 403）", "未采集"]
    html = jobs.card_html(AT, [("热点", [])], 0, None, xd)
    assert "X 订阅推送清单" in html and "GPT-6 is here" in html and "本场无更新：@quiet" in html

    # 16:00 国内卡：近 72 小时国内源，按主题词出现次数聚簇
    rows = [("S20261029-301", "qbitai", "豆包", "字节|豆包 1.6 发布"), ("S20261029-302", "geekpark", "豆包", "字节|豆包新版"),
            ("S20261029-303", "jiqizhixin", "Kimi", "月之暗面|Kimi K3"), ("S20261029-304", "openai", "豆包", "x|y")]
    for mid, sid, theme, ek in rows:
        c.execute("""INSERT INTO materials(id,stage,source_id,source_type,layer,url,url_norm,platform,author,published_at,
                     title,density,theme,brand,event_key) VALUES(%s,'library',%s,'媒体','L3',%s,%s,'web',%s,%s,%s,8,%s,'',%s)""",
                  (mid, sid, f"https://e.com/{mid}", f"https://e.com/{mid}", sid, AT - timedelta(hours=5), theme, theme, ek))
    r = jobs.job_card_domestic(ctx(AT.replace(hour=16)))
    assert r["clusters"][0]["term"] == "豆包" and r["clusters"][0]["count"] == 2 and r["clusters"][0]["bloggers"] == 2
    assert "S20261029-304" not in r["clusters"][0]["material_ids"]  # openai 不是国内源
    html = bd.domestic[-1]
    assert 'class="gact' in html and "确认生文" in html and 'data-term="豆包"' in html
    assert 'name="mids"' in html and 'name="remark"' in html and "gen_act" in html  # 每个热点下方有输入框


def test_domestic_card_input_triggers_generate(env):
    """国内卡点「确认生文」（带补充/要求）→ 发 /pull → 建选题出稿，补充进选题备注。"""
    c, ctx, llm, sp, bd = env
    ids = ["S20261029-401", "S20261029-402"]
    for mid in ids:
        c.execute("""INSERT INTO materials(id,stage,source_id,source_type,layer,url,url_norm,platform,author,
                     published_at,title,density,theme,brand,event_key)
                     VALUES(%s,'library','qbitai','媒体','L3',%s,%s,'web','量子位',%s,'豆包 1.6 发布',8,'豆包','豆包','字节|豆包')""",
                  (mid, f"https://e.com/{mid}", f"https://e.com/{mid}", AT - timedelta(hours=3)))
    bd.dom_actions = [{"term": "豆包", "material_ids": ids, "types": ["长文"], "remark": "从国内开发者视角切入"}]
    res = jobs.job_generate(ctx())
    assert res["drafts"], res["skipped"]
    did = res["drafts"][0]
    d = c.execute("SELECT topic_id, topic_remark FROM drafts WHERE id=%s", (did,)).fetchone()
    assert d["topic_remark"] == "从国内开发者视角切入"
    t = c.execute("SELECT origin, material_ids FROM topics WHERE id=%s", (d["topic_id"],)).fetchone()
    assert t["origin"] == "国内卡" and set(t["material_ids"]) == set(ids)


def test_version_cap_and_rewrite(env, monkeypatch):
    c, ctx, llm, sp, bd = env
    did = _draft(c, version=17)
    bd.page_acts["p9"] = [{"act": "改写", "note": "第二段口语一点", "targets": [], "ver": 17}]
    assert jobs.job_revise(ctx())[did] == "v0.99"
    assert "重写一篇" in bd.pages["p9"][-1]["html"] and "提交修改建议" not in bd.pages["p9"][-1]["html"]
    bd.page_acts["p9"] = [{"act": "改写", "note": "再改", "targets": [], "ver": 18}]
    assert jobs.job_revise(ctx())[did] == "已到上限"
    monkeypatch.setattr(jobs, "make_draft", lambda ctx, t, dtype, style, opinion, remark: "T20261029-07-快讯-2")
    bd.page_acts["p9"] = [{"act": "重写", "note": "", "targets": [], "ver": 18}]
    assert jobs.job_revise(ctx())[did] == "已重写：T20261029-07-快讯-2"
    assert c.execute("SELECT status FROM drafts WHERE id=%s", (did,)).fetchone()["status"] == "已放弃"


def test_cleanup_keeps_material_link_until_remote_delete(env):
    c, ctx, *_ = env
    c.execute("""INSERT INTO materials(id,stage,status,title,sheet_record_id,created_at)
                 VALUES('SOLD-1','dropped','丢弃','旧素材','remote-1',now() - interval '8 days')""")
    out = jobs.job_cleanup(ctx())
    assert out["staged_deleted"] == 0
    assert c.execute("SELECT 1 FROM materials WHERE id='SOLD-1'").fetchone()


def test_cleanup_keeps_revision_logs_for_weekly_review(env):
    c, ctx, *_ = env
    did = _draft(c)
    c.execute("""INSERT INTO draft_versions(draft_id,version,label,md,change_log,created_at) VALUES
                 (%s,0,'v0.0','# old',%s,now() - interval '72 hours'),
                 (%s,-1,'v0.0','# older',NULL,now() - interval '72 hours')""",
              (did, db.J([{"what": "保留一周", "status": "已改"}]), did))
    jobs.job_cleanup(ctx())
    rows = c.execute("SELECT change_log FROM draft_versions WHERE draft_id=%s AND version<=0 ORDER BY version", (did,)).fetchall()
    assert len(rows) == 1 and rows[0]["change_log"][0]["what"] == "保留一周"
