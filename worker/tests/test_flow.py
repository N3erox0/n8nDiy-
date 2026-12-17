"""端到端流程测试：AIHOT 线索 → 三门槛 → 勾选 → 写新选题卡表 → 短讯 → 改稿 → 定稿进草稿箱。

LLM、腾讯文档、活页、AIHOT 拉取用假的；数据库用真的（cf_test 库）。没有 TEST_DATABASE_URL 时跳过。
在容器里跑：docker compose exec -e TEST_DATABASE_URL=postgresql://…/cf_test worker pytest -q
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta

import pytest

from app import db, hooks, jobs, notify, prompts
from app.clients.deepseek import LLMError
from app.config import TZ
from app.extract import Article

DSN = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DSN, reason="需要 TEST_DATABASE_URL")
AT = datetime(2026, 12, 17, 8, 10, tzinfo=TZ)


class FakeLLM:
    ready = True

    def __init__(self):
        self.calls: list[str] = []
        self.p = {n: prompts.load(n) for n in ("aihot", "flash", "fact_check", "revise", "image_prompts",
                                                "fact_base", "supplement", "de_ai")}
        self.need: dict | None = None
        self.revise_fail = 0

    def model(self):
        return "fake"

    def _kind(self, system: str) -> str:
        if system.startswith("你是中文编辑，给下面这篇稿件"):
            return "de_ai"
        if "去同质化重写" in system[:80]:
            return "de_same"
        if system.startswith("你是短讯编辑"):
            return "short_fix"
        for k, v in self.p.items():
            if system.startswith(v[:60]):
                return k
        return "write"

    def chat(self, system, user, **kw):
        k = self._kind(system)
        self.calls.append(k)
        if k == "fact_base":
            return "1. OpenAI 于 2026-12-17 发布 GPT-6。\n2. 上下文 200 万 token。"
        if k == "de_ai":
            return user
        if k in ("de_same", "short_fix"):
            return user.split("草稿：\n", 1)[-1].strip()
        return "# GPT-6 来了\n\n第一段：OpenAI 发布 GPT-6，上下文 200 万 token。\n\n第二段：这是判断。"

    def chat_json(self, system, user, **kw):
        k = self._kind(system)
        self.calls.append(k)
        if k == "aihot":
            items = json.loads(user)
            out = []
            for it in items:
                title = it.get("title") or ""
                if "银行" in title:
                    cat, dr = "行业应用", "金融"
                else:
                    cat, dr = "模型发布/更新", ""
                out.append({"id": it["id"], "category": cat, "direction": dr, "first_hand": True,
                            "key_facts": "上下文 200 万 token", "title": title})
            return {"items": out}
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
                nums += re.findall(r"^\[(\d+)\]\n第二段", user, re.M)
            return {"blocks": {n: "第二段：改得更口语了，上下文有 200 万 token。" for n in nums},
                    "log": [{"what": "第二段改口语", "status": "已改"}]}
        return {}


class FakeSpace:
    ready = True
    sheets_ok = True

    def __init__(self):
        self.docs: list[tuple[str, str, str]] = []
        self.records: dict[str, dict[str, dict]] = {}
        self.n = 0

    def create_doc(self, folder, title, markdown):
        self.docs.append((folder, title, markdown))
        return f"doc-{len(self.docs)}", f"https://docs.qq.com/aio/{len(self.docs)}"

    def add_record(self, table, values):
        self.n += 1
        rid = f"{table}-{self.n}"
        self.records.setdefault(table, {})[rid] = dict(values)
        return rid

    def update_record(self, table, rid, values):
        if rid:
            self.records.setdefault(table, {}).setdefault(rid, {}).update(values)

    def list_records(self, table, fields=None):
        return [{"record_id": rid, "values": dict(v)} for rid, v in (self.records.get(table) or {}).items()]

    def delete_records(self, table, rids):
        for r in rids:
            (self.records.get(table) or {}).pop(r, None)

    def sheet_url(self, table):
        return None


class FakeBoard:
    ready = True

    def __init__(self):
        self.lead_actions: list[dict] = []
        self.desk: list[dict] = []
        self.cards: list[str] = []
        self.desks: list = []
        self.pages: dict = {}
        self.page_acts: dict = {}

    def url(self, k):
        return f"https://space.24haowan.com/p/{k}"

    def publish_leads(self, page_html, note):
        self.cards.append(page_html)
        return {"status": "published"}

    publish_card = publish_leads

    def read_lead_actions(self):
        out, self.lead_actions = self.lead_actions, []
        return out

    def read_desk(self):
        out, self.desk = self.desk, []
        return out

    def publish_desk(self, notices, drafts, note, quiet=False):
        self.desks.append((notices, drafts, quiet))
        return {"status": "published"}

    def publish_draft(self, page_id, page_html, name, note, quiet=False):
        page_id = page_id or f"p{len(self.pages) + 1}"
        self.pages.setdefault(page_id, []).append({"html": page_html, "name": name, "quiet": quiet})
        return {"page_id": page_id, "url": f"https://space.24haowan.com/p/{page_id}", "status": "published"}

    def read_draft_actions(self, page_id):
        return self.page_acts.pop(page_id, [])

    def forget_draft(self, page_id):
        pass


def _aihot_item(**kw):
    base = {
        "id": "a1", "title": "OpenAI 发布 GPT-6", "summary": "OpenAI 发布 GPT-6，上下文 200 万 token，定价 20 美元/月。",
        "original_url": "https://openai.com/index/gpt-6", "source": "OpenAI", "published_at": AT - timedelta(hours=2),
        "section": "", "category_tag": "模型", "reports": 3, "headline": False, "order": 1,
        "aihot_url": "https://aihot.news/items/a1", "content_md": "GPT-6 发布正文。",
    }
    base.update(kw)
    return base


@pytest.fixture()
def env(tmp_path, monkeypatch):
    db.init_schema(DSN)
    c = db.connect(DSN)
    for t in ("kv", "materials", "collect_stats", "topics", "leads", "drafts", "draft_versions", "notices",
              "job_runs", "monitor_logs"):
        c.execute(f"TRUNCATE {t} RESTART IDENTITY")
    monkeypatch.setattr(jobs.config, "ASSETS_DIR", tmp_path)

    def fake_fetch(url, client=None):
        return Article(url=url, title="Introducing GPT-6", author="OpenAI", published_at=AT - timedelta(hours=2),
                       text_md="GPT-6 正文。", html="<p>GPT-6</p>", site="OpenAI")
    monkeypatch.setattr(jobs, "fetch_article", fake_fetch)
    llm, sp, bd = FakeLLM(), FakeSpace(), FakeBoard()

    def ctx(at=AT):
        x = jobs.Ctx(c, at)
        x._llm, x._board, x._space = llm, bd, sp
        return x
    yield c, ctx, llm, sp, bd
    c.close()


def test_full_aihot_flow(env, monkeypatch):
    c, ctx, llm, sp, bd = env
    items = [_aihot_item(),
             _aihot_item(id="a2", title="某媒体报道但没有数字", summary="发布了新版本。",
                         original_url="https://www.ithome.com/x", source="IT之家·人工智能"),
             _aihot_item(id="a3", title="某银行用大模型做风控", summary="覆盖 300 个网点，效率提升 40%。",
                         original_url="https://bank.example/news", source="官方博客")]
    monkeypatch.setattr(jobs.aihot, "fetch_candidates", lambda at=None: items)

    # WF-01 AIHOT：三门槛过滤后两位候选（a2 没有数字点，被门槛 3 丢掉）
    s = jobs.job_leads(ctx())
    assert s["fetched"] == 3 and s["passed"] == 2 and len(s["saved"]) == 2
    assert "OpenAI 发布 GPT-6" in bd.cards[-1] and "勾选 · 出短讯" in bd.cards[-1]
    assert "a2" not in " ".join(s["saved"])
    leads = {r["title"]: r for r in c.execute("SELECT * FROM leads ORDER BY id").fetchall()}
    assert set(leads) == {"OpenAI 发布 GPT-6", "某银行用大模型做风控"}
    lid = leads["OpenAI 发布 GPT-6"]["id"]
    # 未勾选前不写腾讯文档
    assert not sp.records.get("选题卡")

    # 勾选 → 写进腾讯文档「自动工作流-选题卡」6 列 → 自动生成约 140 字短讯
    bd.lead_actions = [{"tid": lid, "act": "勾选"}]
    g = jobs.job_generate(ctx())
    assert g["drafts"] == [f"{lid}-短讯"] and not g["skipped"]
    rows = sp.records["选题卡"]
    assert len(rows) == 1
    row = next(iter(rows.values()))
    assert row["选题ID"] == lid and row["标题"] == "GPT-6 来了" and row["一手链接"] == "https://openai.com/index/gpt-6"
    assert row["关键事实"] == "上下文 200 万 token" and row["状态"] == "待发布"
    assert "OpenAI 发布 GPT-6" in row["短讯正文"]
    d = c.execute("SELECT * FROM drafts WHERE id=%s", (f"{lid}-短讯",)).fetchone()
    assert d["dtype"] == "短讯" and d["status"] == "待确认" and d["version_label"] == "v0.1" and d["page_id"]
    assert c.execute("SELECT status FROM leads WHERE id=%s", (lid,)).fetchone()["status"] == "已生成"
    # 重复勾选不会重复出稿/重复写表
    bd.lead_actions = [{"tid": lid, "act": "勾选"}]
    g = jobs.job_generate(ctx())
    assert g["drafts"] == [] and len(sp.records["选题卡"]) == 1

    pg = bd.pages[d["page_id"]][-1]
    assert pg["name"].startswith("v0.1｜短讯｜") and not pg["quiet"]

    # 改稿 → v0.2，选题卡表里的短讯正文同步更新
    bd.page_acts[d["page_id"]] = [{"act": "改写", "note": "第二段口语一点", "ver": 1}]
    out = jobs.job_revise(ctx())
    assert out[d["id"]] == "v0.2"
    assert "改得更口语了" in next(iter(sp.records["选题卡"].values()))["短讯正文"]
    d = c.execute("SELECT * FROM drafts WHERE id=%s", (d["id"],)).fetchone()
    assert d["version_label"] == "v0.2"

    # 定稿 → V1.0 → 存入腾讯文档「草稿箱」（不是发稿箱/定稿转存，也不碰公众号）
    bd.page_acts[d["page_id"]] = [{"act": "定稿", "note": "", "ver": 2}]
    out = jobs.job_revise(ctx())
    assert out[d["id"]] == "已定稿"
    d = c.execute("SELECT * FROM drafts WHERE id=%s", (d["id"],)).fetchone()
    assert d["status"] == "已定稿" and d["version_label"] == "V1.0" and d["final_url"]
    assert sp.docs[-1][0] == "草稿箱" and "改得更口语了" in sp.docs[-1][2]
    assert not any(x[0] in ("发稿箱", "定稿转存") for x in sp.docs)
    pg = bd.pages[d["page_id"]][-1]
    assert pg["name"].startswith("V1.0｜") and "草稿箱" in pg["html"] and "<h2>修改建议</h2>" not in pg["html"]

    # 清理不报错
    assert "versions_deleted" in jobs.job_cleanup(ctx())


def _draft(c, version=1, opinion=None, remark=None, dtype="短讯"):
    c.execute("INSERT INTO topics(id,title,status,material_ids) VALUES('T20261217-07','测试','已出稿','[]')")
    did = f"T20261217-07-{dtype}"
    c.execute("""INSERT INTO drafts(id,topic_id,dtype,style,title,version,version_label,status,page_id,page_url,
                 opinion,topic_remark)
                 VALUES(%s,'T20261217-07',%s,'官方资讯','标题',%s,%s,'待确认','p9','u',%s,%s)""",
              (did, dtype, version, jobs.draft_page.version_label(version), opinion, remark))
    c.execute("""INSERT INTO draft_versions(draft_id,version,label,md,appendix_md,fact_base) VALUES
                 (%s,%s,%s,'# 标题\n\n第一段。\n\n第二段：原文。','','底稿')""",
              (did, version, jobs.draft_page.version_label(version)))
    return did


def test_revise_failure_keeps_suggestion_and_retries(env):
    c, ctx, llm, sp, bd = env
    did = _draft(c, opinion="科技平权", remark="从 OpenAI 讲起")
    llm.revise_fail = 2
    bd.page_acts["p9"] = [{"act": "改写", "note": "第二段口语一点", "ver": 1}]
    assert jobs.job_revise(ctx())[did].startswith("失败")
    d = c.execute("SELECT * FROM drafts WHERE id=%s", (did,)).fetchone()
    assert d["status"] == "待确认" and d["revise_note"] == "第二段口语一点" and d["version"] == 1
    assert jobs.job_revise(ctx())[did] == "v0.2"
    d = c.execute("SELECT * FROM drafts WHERE id=%s", (did,)).fetchone()
    assert d["revise_note"] is None and jobs.job_revise(ctx()) == {}
    log = c.execute("SELECT change_log FROM draft_versions WHERE draft_id=%s AND version=2", (did,)).fetchone()
    assert any(x.get("full") == "第二段口语一点" for x in log["change_log"])
    assert "作者观点：科技平权" in jobs.revise_context(c, d) and "第 1 轮建议：第二段口语一点" in jobs.revise_context(c, d)


def test_hook_generate_dry_run_and_hook_revise_image(env):
    c, ctx, llm, sp, bd = env
    dry = hooks.hook_generate(ctx(), mode="card_pull", dry_run=True)
    assert "dry_run" in dry["note"] and bd.cards == []
    did = _draft(c, dtype="长文")
    c.execute("UPDATE draft_versions SET md='# 标题\n\n第一段。\n\n【配图1｜一把钥匙｜1200×675】\n\n第二段。' "
              "WHERE draft_id=%s", (did,))
    out = hooks.hook_revise(ctx(), draft_id=did, images=[{"slot": 1, "url": "https://example.com/k.svg"}])
    assert out["images"] == "v0.2" and out["draft"]["version"] == "v0.2"
    md = c.execute("SELECT md FROM draft_versions WHERE draft_id=%s AND version=2", (did,)).fetchone()["md"]
    assert "![一把钥匙](https://example.com/k.svg)" in md


def test_version_cap_and_rewrite(env, monkeypatch):
    c, ctx, llm, sp, bd = env
    did = _draft(c, version=17)
    bd.page_acts["p9"] = [{"act": "改写", "note": "第二段口语一点", "ver": 17}]
    assert jobs.job_revise(ctx())[did] == "v0.99"
    assert "重写一篇" in bd.pages["p9"][-1]["html"] and "提交修改建议" not in bd.pages["p9"][-1]["html"]
    bd.page_acts["p9"] = [{"act": "改写", "note": "再改", "ver": 18}]
    assert jobs.job_revise(ctx())[did] == "已到上限"
    monkeypatch.setattr(jobs, "make_draft", lambda ctx, t, dtype, style, opinion, remark: "T20261217-07-短讯-2")
    bd.page_acts["p9"] = [{"act": "重写", "note": "", "ver": 18}]
    assert jobs.job_revise(ctx())[did] == "已重写：T20261217-07-短讯-2"
    assert c.execute("SELECT status FROM drafts WHERE id=%s", (did,)).fetchone()["status"] == "已放弃"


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
