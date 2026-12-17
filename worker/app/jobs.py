"""各任务的编排（n8n 只负责定时触发，逻辑都在这里）。

定时（n8n）：
  leads          WF-01 AIHOT 线索：拉 latest + daily → 三门槛 → 发活页选题卡等你勾选
  cleanup        WF-07 清理
  writing_review WF-08 写作回顾
手动（/hooks/generate、/hooks/revise，见 hooks.py；不定时）：
  generate  读活页选题卡里勾选的线索 → 写腾讯文档「自动工作流-选题卡」→ 生成约 140 字短讯草稿
  revise    读草稿页按钮改稿 / 定稿 / 放弃 / 重写；定稿存入腾讯文档「草稿箱」
  setup     初始化腾讯文档空间和活页页面（部署时跑一次，可重复跑）
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote, urlsplit

from . import aihot, collect, config, db, draft_page, generate, monitor, notify, prompts, revise, topics
from .board import Board, leads_html, ordered_leads
from .clients.deepseek import LLM, LLMError
from .extract import fetch_article, save_assets
from .space import Space, first, safe
from .util import fmt_time, http, normalize_url, now, platform_of, session_of, short, ymd

log = logging.getLogger("jobs")


# ====================================================================== 上下文

class Ctx:
    def __init__(self, c, at: datetime | None = None):
        self.c = c
        self.at = at or now()
        self._llm: LLM | None = None
        self._space: Space | None = None
        self._board: Board | None = None

    @property
    def llm(self) -> LLM:
        if self._llm is None:
            self._llm = LLM()
            if not self._llm.ready:
                raise LLMError("DEEPSEEK_API_KEY 未填写")
        return self._llm

    @property
    def space(self) -> Space:
        if self._space is None:
            self._space = Space(self.c)
        return self._space

    @property
    def board(self) -> Board:
        if self._board is None:
            self._board = Board(self.c)
        return self._board

    def sheet_add(self, table: str, values: dict) -> str | None:
        if not self.space.sheets_ok:
            return None
        return safe(self.space.add_record, table, values)

    def sheet_update(self, table: str, rid: str | None, values: dict) -> None:
        if rid and self.space.sheets_ok:
            safe(self.space.update_record, table, rid, values)

    def fork(self) -> "Ctx":
        """给并行改稿用：独立数据库连接，共享 LLM；真实 Space/Board 各用新连接重建。"""
        url = os.environ.get("DATABASE_URL") or os.environ.get("TEST_DATABASE_URL")
        c2 = db.connect(url)
        x = Ctx(c2, self.at)
        x._llm = self._llm
        x._space = self._space if (self._space is not None and not isinstance(self._space, Space)) else None
        x._board = self._board if (self._board is not None and not isinstance(self._board, Board)) else None
        return x


# ====================================================================== WF-01 AIHOT 线索

def card_snapshot(c) -> tuple[list[dict], list[dict]]:
    """选题卡要显示的两块：候选（含已勾选）+ 下方已生成（带草稿链接）。"""
    active = c.execute("""SELECT * FROM leads WHERE status IN ('候选','已勾选')
                          AND created_at > now() - interval '3 days'
                          ORDER BY created_at DESC, seq ASC LIMIT 150""").fetchall()
    gen_rows = c.execute("""SELECT * FROM leads WHERE status='已生成'
                            AND created_at > now() - interval '7 days'
                            ORDER BY coalesce(card_no,9999), created_at DESC LIMIT 90""").fetchall()
    generated: list[dict] = []
    for row in gen_rows:
        g = dict(row)
        d = c.execute("""SELECT title,page_url,status,version_label FROM drafts WHERE topic_id=%s
                         ORDER BY created_at DESC LIMIT 1""", (g["id"],)).fetchone()
        if d:
            g.update(draft_title=d.get("title"), draft_url=d.get("page_url"),
                     draft_status=d.get("status"), draft_version=d.get("version_label"))
        generated.append(g)
    return active, generated


def refresh_card(ctx: Ctx, note: str = "更新") -> None:
    """状态变化后立刻刷新选题卡（已生成移到下方）。"""
    if not ctx.board.ready:
        return
    active, generated = card_snapshot(ctx.c)
    max_no = ctx.c.execute("SELECT coalesce(max(card_no),0) AS m FROM leads").fetchone()["m"]
    for row in ordered_leads(active):
        if not row.get("card_no"):
            max_no += 1
            ctx.c.execute("UPDATE leads SET card_no=%s, updated_at=now() WHERE id=%s", (max_no, row["id"]))
            row["card_no"] = max_no
    try:
        ctx.board.publish_leads(leads_html(ctx.at, active, generated), note, quiet=True)
    except Exception as e:  # noqa: BLE001
        log.info("刷新选题卡失败：%s", e)


def job_leads(ctx: Ctx, **_) -> dict:
    """拉 AIHOT latest + daily → 三门槛过滤 → 按事件大小排序 → 发活页选题卡等用户勾选。"""
    c, at = ctx.c, ctx.at
    items = aihot.fetch_candidates(at)
    try:
        llm = ctx.llm
    except Exception:  # noqa: BLE001
        llm = None
    assessments = aihot.assess(llm, items)
    chosen = aihot.select(items, assessments)
    saved: list[str] = []
    for i, it in enumerate(chosen):
        url = it["original_url"]
        url_norm = normalize_url(url) or url
        ex = c.execute("SELECT id FROM leads WHERE url_norm=%s AND created_at > now() - interval '7 days' LIMIT 1",
                       (url_norm,)).fetchone()
        if ex:
            continue
        lid = db.next_id(c, "A" + ymd(at), 2, "leads")
        host = urlsplit(url).netloc.lower().removeprefix("www.") or platform_of(url)
        summary = it.get("summary") or ""
        content = it.get("content_md") or summary
        exm = c.execute("SELECT id FROM materials WHERE url_norm=%s", (url_norm,)).fetchone()
        if exm:
            mid = exm["id"]
            c.execute("""UPDATE materials SET stage='library',source_id='aihot',source_type='AIHOT',layer='AIHOT',
                         platform=%s,author=%s,published_at=%s,title=%s,summary=%s,content_md=%s,facts=%s,
                         status='候选',session=%s,updated_at=now() WHERE id=%s""",
                      (host, it.get("source") or "", it.get("published_at"), it["title"], summary, content,
                       it.get("key_facts") or "", session_of(at)[1], mid))
        else:
            mid = db.next_id(c, "S" + ymd(at), 3, "materials")
            c.execute("""INSERT INTO materials(id,stage,source_id,source_type,layer,url,url_norm,platform,author,
                         published_at,title,summary,content_md,facts,status,session)
                         VALUES(%s,'library','aihot','AIHOT','AIHOT',%s,%s,%s,%s,%s,%s,%s,%s,%s,'候选',%s)""",
                      (mid, url, url_norm, host, it.get("source") or "", it.get("published_at"), it["title"],
                       summary, content, it.get("key_facts") or "", session_of(at)[1]))
        lanes = "、".join(it.get("lanes") or [])
        c.execute("""INSERT INTO leads(id,material_id,aihot_url,url,url_norm,title,source,category,direction,
                     summary,content_md,key_facts,lanes,reason,hot_rank,published_at,seq,status)
                     VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'候选')""",
                  (lid, mid, it.get("aihot_url"), url, url_norm, it["title"], it.get("source") or "",
                   it["category"], it.get("direction") or "", summary, content, it.get("key_facts") or "",
                   lanes, it.get("reason") or "", it.get("hot_rank") or 0, it.get("published_at"), i))
        saved.append(lid)
    active, generated = card_snapshot(c)
    max_no = c.execute("SELECT coalesce(max(card_no),0) AS m FROM leads").fetchone()["m"]
    for row in ordered_leads(active):
        if not row.get("card_no"):
            max_no += 1
            c.execute("UPDATE leads SET card_no=%s, updated_at=now() WHERE id=%s", (max_no, row["id"]))
            row["card_no"] = max_no
    pub = None
    if ctx.board.ready:
        pub = safe(ctx.board.publish_leads, leads_html(at, active, generated), f"{len(active)} 个候选线索")
    return {"fetched": len(items), "passed": len(chosen), "saved": saved, "on_card": len(active),
            "generated_on_card": len(generated), "publish_status": (pub or {}).get("status")}


# ====================================================================== 勾选 → 写表 → 短讯

def ensure_lead_sheet(ctx: Ctx, lead: dict) -> str | None:
    """勾选过的选题先写进腾讯文档「自动工作流-选题卡」（6 列）。"""
    if lead.get("sheet_record_id"):
        return lead["sheet_record_id"]
    rid = ctx.sheet_add("选题卡", {
        "选题ID": lead["id"], "标题": lead["title"], "一手链接": lead["url"],
        "关键事实": lead.get("key_facts") or "", "短讯正文": "", "状态": "待发布",
    })
    if rid:
        ctx.c.execute("UPDATE leads SET sheet_record_id=%s, updated_at=now() WHERE id=%s", (rid, lead["id"]))
        lead["sheet_record_id"] = rid
    return rid


def _lead_topic(ctx: Ctx, lead: dict) -> dict:
    """为勾选的线索补一行 topics（沿用 drafts 的选题关联），已存在就直接返回。"""
    c = ctx.c
    t = c.execute("SELECT * FROM topics WHERE id=%s", (lead["id"],)).fetchone()
    if t and t.get("origin") == "AIHOT":
        return t
    if t:
        # 理论上不会走到：新线索用 A 前缀，和旧 T 前缀选题分开
        raise RuntimeError(f"选题 {lead['id']} 已被旧流程占用")
    tag = lead.get("category") or ""
    if lead.get("direction"):
        tag = f"{tag}·{lead['direction']}"
    links = [{"author": lead.get("source") or "—", "platform": urlsplit(lead["url"]).netloc,
              "title": short(lead.get("title") or "", 40), "time": fmt_time(lead.get("published_at")),
              "url": lead.get("url") or ""}]
    c.execute("""INSERT INTO topics(id,session,origin,title,reasons,material_ids,links,cluster_key,status)
                 VALUES(%s,%s,'AIHOT',%s,%s,%s,%s,%s,'写稿')""",
              (lead["id"], session_of(ctx.at)[1], lead["title"], db.J([tag]),
               db.J([lead["material_id"]] if lead.get("material_id") else []), db.J(links),
               "aihot:" + (lead.get("url_norm") or lead["id"])))
    return c.execute("SELECT * FROM topics WHERE id=%s", (lead["id"],)).fetchone()


def make_long(ctx: Ctx, lead: dict) -> str:
    """用勾选的 AIHOT 线索生成一篇长文（dtype=长文）。"""
    t = _lead_topic(ctx, lead)
    did = make_draft(ctx, t, "长文", "官方资讯", "", lead.get("remark") or "", lookup=False)
    ctx.c.execute("UPDATE leads SET status='已生成', updated_at=now() WHERE id=%s", (lead["id"],))
    ctx.c.execute("UPDATE topics SET status='已出稿', updated_at=now() WHERE id=%s", (lead["id"],))
    if lead.get("sheet_record_id"):
        ctx.sheet_update("选题卡", lead["sheet_record_id"], {"状态": "扩写中"})
    return did


def make_short(ctx: Ctx, lead: dict) -> str:
    """用勾选的 AIHOT 线索生成约 140 字短讯（dtype=短讯）。"""
    t = _lead_topic(ctx, lead)
    did = make_draft(ctx, t, "短讯", "官方资讯", "", lead.get("remark") or "", lookup=False)
    ctx.c.execute("UPDATE leads SET status='已生成', updated_at=now() WHERE id=%s", (lead["id"],))
    ctx.c.execute("UPDATE topics SET status='已出稿', updated_at=now() WHERE id=%s", (lead["id"],))
    sync_lead_sheet(ctx, did)
    return did


def sync_lead_sheet(ctx: Ctx, did: str) -> None:
    """草稿页改稿/定稿后，把「自动工作流-选题卡」里的标题和短讯正文同步过去。"""
    c = ctx.c
    d = c.execute("""SELECT d.id,d.topic_id,d.dtype,d.status,l.sheet_record_id
                     FROM drafts d JOIN leads l ON l.id=d.topic_id WHERE d.id=%s""", (did,)).fetchone()
    if not d or d["dtype"] != "短讯" or not d["sheet_record_id"]:
        return
    v = _page_version(c, d)
    title, body = draft_page.body_of(v.get("md") or "")
    vals: dict[str, Any] = {"短讯正文": body.strip()}
    if title:
        vals["标题"] = title
    ctx.sheet_update("选题卡", d["sheet_record_id"], vals)


def job_generate(ctx: Ctx, **_) -> dict:
    """活页拉取（/hooks/generate mode=card_pull，或 cf run generate / cf pull）：
    读选题卡里勾选的线索 → 写新选题卡表 → 自动生成短讯草稿。"""
    c = ctx.c
    acts = ctx.board.read_lead_actions() if ctx.board.ready else []
    # 评论区指令选的选题会先标成「已勾选」，这里一并处理
    got_ids = {a["tid"] for a in acts if a.get("act") == "勾选"}
    for row in c.execute("SELECT id FROM leads WHERE status='已勾选' ORDER BY id").fetchall():
        if row["id"] not in got_ids:
            acts.append({"tid": row["id"], "act": "勾选"})
    done: list[str] = []
    skipped: list[str] = []
    seen: set[str] = set()
    for a in acts:
        act = a.get("act")
        if act not in ("勾选", "勾选长文"):
            continue
        lid = a["tid"]
        if lid in seen:
            continue
        seen.add(lid)
        lead = c.execute("SELECT * FROM leads WHERE id=%s", (lid,)).fetchone()
        if not lead:
            skipped.append(f"{lid}：找不到线索")
            continue
        if lead["status"] not in ("候选", "已勾选"):
            skipped.append(f"{lid}：{lead['status']}，跳过")
            continue
        got = c.execute("""UPDATE leads SET status='已勾选', updated_at=now()
                           WHERE id=%s AND status IN ('候选','已勾选') RETURNING id""", (lid,)).fetchone()
        if not got:
            continue
        try:
            ensure_lead_sheet(ctx, lead)
            did = make_long(ctx, lead) if act == "勾选长文" else make_short(ctx, lead)
            done.append(did)
        except Exception as e:  # noqa: BLE001
            log.exception("短讯生成失败")
            c.execute("UPDATE leads SET status='候选', updated_at=now() WHERE id=%s AND status='已勾选'", (lid,))
            monitor.record(c, "草稿生成", "短讯生成", e, session=session_of(ctx.at)[0],
                           object_name=lead["title"], space=ctx.space)
            skipped.append(f"{lid}：生成失败")
    if done:
        refresh_card(ctx, "勾选已生成，移到下方")
    return {"drafts": done, "skipped": skipped}


# ---------------------------------------------------------------------- 全网检索（改稿补料）

SEARCH_TYPE = "检索补料"


def web_search(queries: list[str], sources: list[str] | tuple[str, ...] = ("gnews", "bing"), max_items: int = 8,
               window_hours: int | None = 72, timeout: int = 60) -> list[collect.Item]:
    """只检索、不入库。按链接去重；有发布时间且在窗口外的丢掉。"""
    deadline = time.monotonic() + timeout
    cutoff = now() - timedelta(hours=window_hours) if window_hours else None
    when = f"{max(1, -(-window_hours // 24))}d" if window_hours else ""
    out: list[collect.Item] = []
    seen: set[str] = set()
    client = http(20)
    try:
        for q in queries:
            for s in sources:
                if time.monotonic() > deadline or len(out) >= max_items:
                    break
                try:
                    if s == "gnews":
                        items = collect._gnews(client, q, deadline, max_items, when=when)
                    elif s == "bing":
                        items = collect._bing(client, q)
                    elif s == "hn":
                        items = collect._hn(collect._get(client, "https://hnrss.org/newest?q=" + quote(q)))
                    elif s == "x":
                        items = collect.x_search(client, q)
                    else:
                        continue
                except Exception as e:  # noqa: BLE001
                    log.info("检索 %s「%s」失败：%s", s, q, e)
                    continue
                for it in items:
                    u = normalize_url(it.url)
                    if not u or u in seen or (cutoff and it.published_at and it.published_at < cutoff):
                        continue
                    seen.add(u)
                    it.url = u
                    out.append(it)
    finally:
        client.close()
    return out[:max_items]


def _fetch_for(it: collect.Item) -> tuple[collect.Item, Any]:
    if "//x.com/" in it.url:
        return it, None
    try:
        return it, fetch_article(it.url)
    except Exception as e:  # noqa: BLE001
        log.info("抓正文失败 %s：%s", it.url, e)
        return it, None


def web_collect(ctx: Ctx, queries: list[str], sources: list[str] | tuple[str, ...] = ("gnews", "bing"),
                max_items: int = 8, window_hours: int | None = 72, with_images: bool = True) -> list[dict]:
    """全网检索 → 抓正文 → 入素材库（只存本地库，不打分、不写旧素材表）。"""
    c = ctx.c
    items = web_search(queries, sources, max_items, window_hours)
    cutoff = now() - timedelta(hours=window_hours) if window_hours else None
    out: list[dict] = []
    with ThreadPoolExecutor(max_workers=6) as ex:
        fetched = list(ex.map(_fetch_for, items))
    for it, art in fetched:
        ex_row = c.execute("SELECT * FROM materials WHERE url_norm=%s", (it.url,)).fetchone()
        if ex_row:
            if ex_row["stage"] != "library":
                c.execute("UPDATE materials SET stage='library' WHERE id=%s", (ex_row["id"],))
            out.append(ex_row)
            continue
        pub = it.published_at or (art.published_at if art else None)
        if not pub or (cutoff and pub < cutoff):
            continue
        text = (art.text_md if art and art.text_md else "") or it.content_md or it.summary
        title = it.title or (art.title if art else "") or short(text, 40)
        author = it.author or (art and (art.author or art.site)) or platform_of(it.url)
        mid = db.next_id(c, "S" + ymd(ctx.at), 3, "materials")
        row = c.execute(
            """INSERT INTO materials(id,stage,source_id,source_type,layer,url,url_norm,platform,author,published_at,
               date_only,title,summary,content_md,status,session,heat,engagement)
               VALUES(%s,'library','web',%s,'KW',%s,%s,%s,%s,%s,%s,%s,%s,%s,'候选',%s,%s,%s)
               ON CONFLICT DO NOTHING RETURNING *""",
            (mid, "X" if it.platform == "X" else SEARCH_TYPE, it.url, it.url, it.platform or platform_of(it.url),
             author, pub, bool(art and art.date_only), title, (it.summary or text)[:300], text or None,
             session_of(ctx.at)[1], it.heat, it.engagement or None)).fetchone()
        if not row:
            continue
        if art and with_images:
            try:
                d = save_assets(mid, art)
                base = config.ASSETS_DIR.parent
                row["local_dir"] = str(d.relative_to(base)) if d.is_relative_to(base) else str(d)
                c.execute("UPDATE materials SET local_dir=%s WHERE id=%s", (row["local_dir"], mid))
            except Exception as e:  # noqa: BLE001
                log.info("存图失败 %s：%s", mid, e)
        out.append(row)
    ids = [m["id"] for m in out]
    return c.execute("SELECT * FROM materials WHERE id = ANY(%s)", (ids,)).fetchall() if ids else []


def usable(m: dict) -> bool:
    return m.get("in_scope") is not False and bool((m.get("facts") or m.get("content_md") or "").strip())


def set_material_topic(ctx: Ctx, tid: str, material_ids: list[str]) -> None:
    if not material_ids:
        return
    ctx.c.execute("UPDATE materials SET topic_id=%s,status='候选' WHERE id = ANY(%s) AND topic_id IS NULL",
                  (tid, material_ids))


def supplement(ctx: Ctx, t: dict, known: str, ask: str) -> tuple[list[dict], list[str]]:
    """作者的观点/备注/修改建议要的内容现有事实里没有 → 全网检索补料，挂到选题上。"""
    queries = generate.need_more(ctx.llm, t["title"], known, ask)
    if not queries:
        return [], []
    try:
        mats = web_collect(ctx, queries, ("gnews", "bing"), max_items=6, window_hours=None)
    except Exception as e:  # noqa: BLE001
        log.warning("补料检索失败：%s", e)
        return [], queries
    have = set(t.get("material_ids") or [])
    new = [m for m in mats if usable(m) and m["id"] not in have][:6]
    if new:
        ids = list(t.get("material_ids") or []) + [m["id"] for m in new]
        ctx.c.execute("UPDATE topics SET material_ids=%s, updated_at=now() WHERE id=%s", (db.J(ids), t["id"]))
        t["material_ids"] = ids
        set_material_topic(ctx, t["id"], [m["id"] for m in new])
    return new, queries


# ====================================================================== 生文 / 草稿页

def make_draft(ctx: Ctx, t: dict, dtype: str, style: str, opinion: str, remark: str = "", lookup: bool = True) -> str:
    """生成一篇草稿 v0.1：（按需补料）→ 写库 + 发文登记 + 活页草稿页（推送）。"""
    c = ctx.c
    mats = c.execute("SELECT * FROM materials WHERE id = ANY(%s) ORDER BY density DESC NULLS LAST",
                     (t["material_ids"] or [],)).fetchall()
    ask = "\n".join(x for x in (f"观点：{opinion}" if opinion else "", f"备注：{remark}" if remark else "") if x)
    if ask and lookup:
        known = "\n".join(f"- {m.get('title')}：{m.get('facts') or m.get('summary') or ''}" for m in mats)
        extra, _ = supplement(ctx, t, known, ask)
        mats = list(mats) + [m for m in extra if m["id"] not in {x["id"] for x in mats}]
    off = t["official"] or {}
    official_md = None
    if off.get("dir"):
        p = config.ASSETS_DIR / "official" / Path(off["dir"]).name / "content.md"
        if p.exists():
            official_md = p.read_text(encoding="utf-8")
    quotes = _quotes_for(c, t) if style == "观点金句" else ""
    has_img = bool(off.get("first_hand") and off.get("images")) and dtype == "快讯"
    res = generate.run_pipeline(ctx.llm, t, dtype, style, mats, official_md, opinion, quotes, has_img, remark)
    body = res.body_md if has_img else res.body_md.replace(draft_page.OFFICIAL_TOKEN, "")
    body = re.sub(r"\n{3,}", "\n\n", body)
    full_body = f"# {res.title}\n\n{body.strip()}\n"
    did = f"{t['id']}-{dtype}"
    if c.execute("SELECT 1 FROM drafts WHERE id=%s", (did,)).fetchone():
        n = c.execute("SELECT count(*) n FROM drafts WHERE id LIKE %s", (did + "%",)).fetchone()["n"]
        did = f"{did}-{n + 1}"
    label = draft_page.version_label(1)
    c.execute("""INSERT INTO drafts(id,topic_id,dtype,style,title,version,version_label,status,
                 words,image_slots,check_result,opinion,topic_remark) VALUES(%s,%s,%s,%s,%s,1,%s,'待确认',%s,%s,%s,%s,%s)""",
              (did, t["id"], dtype, style, res.title, label, res.words, res.image_slots, res.check["line"], opinion, remark))
    c.execute("""INSERT INTO draft_versions(draft_id,version,label,md,appendix_md,fact_base,check_json)
                 VALUES(%s,1,%s,%s,%s,%s,%s)""",
              (did, label, full_body, res.appendix_md, res.fact_base, db.J(res.check)))
    rid = ctx.sheet_add("发文登记", draft_row(c, did))
    if rid:
        c.execute("UPDATE drafts SET sheet_record_id=%s WHERE id=%s", (rid, did))
    url = publish_page(ctx, did, f"{label} 新草稿")
    notify.add(c, "新草稿", f"新草稿 {label}·{dtype}：{short(res.title, 22)}", url)
    return did


def _quotes_for(c, topic: dict) -> str:
    rows = c.execute("""SELECT quotes FROM materials WHERE is_key AND coalesce(quotes,'')<>''
                        AND created_at > now() - interval '14 days' ORDER BY created_at DESC LIMIT 20""").fetchall()
    return "\n".join(r["quotes"] for r in rows[:5])


def draft_row(c, did: str) -> dict:
    d = c.execute("SELECT * FROM drafts WHERE id=%s", (did,)).fetchone()
    pushed = [p for p in (d["pushes"] or []) if p.get("status") == "已推送"]
    visible_status = "已发布" if d.get("publish_status") == "已发布" else (
        "已定稿" if d["status"] == "已定稿" else "未发布")
    return {"稿ID": ("打开定稿", d["final_url"]) if d.get("final_url") else None,
            "选题ID": d["topic_id"], "标题": d["title"] or "", "类型": d["dtype"],
            "字数": d["words"] or 0, "状态": visible_status,
            "定稿时间": fmt_time(d["finalized_at"]) if d.get("finalized_at") else "",
            "定稿链接": (d["final_url"], d["final_url"]) if d.get("final_url") else None,
            "推送渠道": "、".join(dict.fromkeys(p["target"] for p in pushed)),
            "推送链接": "\n".join(p["url"] for p in pushed if p.get("url"))}


def _official_url(t: dict | None) -> str | None:
    off = (t or {}).get("official") or {}
    srcs = off.get("image_srcs") or []
    return srcs[0] if off.get("first_hand") and srcs else None


def _page_version(c, d: dict) -> dict:
    """草稿页上显示的那一版：定稿后是 V1.0 那一行，否则是最新一版。"""
    if d["status"] == "已定稿":
        v = c.execute("SELECT * FROM draft_versions WHERE draft_id=%s AND label=%s ORDER BY id DESC LIMIT 1",
                      (d["id"], draft_page.FINAL_LABEL)).fetchone()
        if v:
            return v
    return _latest_version(c, d["id"])


def publish_page(ctx: Ctx, did: str, note: str, quiet: bool = False) -> str | None:
    """把草稿当前状态发成草稿页的一个新版本（quiet=False 推到服务号）。返回页面链接。"""
    c = ctx.c
    d = c.execute("SELECT * FROM drafts WHERE id=%s", (did,)).fetchone()
    if not ctx.board.ready:
        return d["page_url"]
    v = _page_version(c, d)
    t = c.execute("SELECT official FROM topics WHERE id=%s", (d["topic_id"],)).fetchone()
    title = draft_page.body_of(v.get("md") or "")[0] or d["title"] or ""
    log_items = v.get("change_log") if v.get("label") != draft_page.FINAL_LABEL else None
    desk_url = ctx.board.url("desk") if ctx.board.ready else ""
    nxt = None
    if desk_url:
        rows = c.execute("""SELECT d.id,d.page_url,l.card_no FROM drafts d JOIN leads l ON l.id=d.topic_id
                            WHERE d.status NOT IN ('已放弃','已定稿') AND coalesce(d.page_url,'') <> ''
                            ORDER BY coalesce(l.card_no,9999), d.created_at DESC""").fetchall()
        ids = [r["id"] for r in rows]
        if did in ids and len(rows) > 1:
            nxt = rows[(ids.index(did) + 1) % len(rows)]
        elif rows:
            nxt = rows[0]
    next_url = (nxt.get("page_url") if nxt and nxt["id"] != did else "") or desk_url
    page = draft_page.page_html(d, v.get("md") or "", v.get("appendix_md") or "", official_url=_official_url(t),
                                changelog=log_items or None, desk_url=desk_url, next_url=next_url)
    try:
        r = ctx.board.publish_draft(d["page_id"], page, draft_page.page_name(d, title), note, quiet)
    except Exception as e:
        monitor.record(c, "活页推送", "草稿页发布", e, object_name=title, object_url=d["page_url"] or "", space=ctx.space)
        return d["page_url"]
    if r and (r.get("page_id") != d["page_id"] or (r.get("url") and r["url"] != d["page_url"])):
        c.execute("UPDATE drafts SET page_id=%s, page_url=%s WHERE id=%s",
                  (r.get("page_id") or d["page_id"], r.get("url") or d["page_url"], did))
        return r.get("url") or d["page_url"]
    return d["page_url"]


def refresh_desk(ctx: Ctx, note: str) -> None:
    """立即刷新改稿台列表（状态变化时也要立即可见）。"""
    if not ctx.board.ready:
        return
    if not db.try_lock(ctx.c, "desk:publish"):
        return
    try:
        ctx.board.publish_desk([], notify.active_drafts(ctx.c), note=note, quiet=True)
    except Exception as e:  # noqa: BLE001
        log.info("刷新改稿台失败：%s", e)
    finally:
        db.unlock(ctx.c, "desk:publish")


# ====================================================================== 改稿、定稿

def collect_signals(ctx: Ctx) -> list[tuple[str, dict]]:
    """草稿页驱动改稿；发文登记只回读发布状态，不再触发生文或改稿。"""
    c = ctx.c
    sig: list[tuple[str, dict]] = []
    if ctx.space.sheets_ok:
        for r in safe(ctx.space.list_records, "发文登记") or []:
            visible = first(r["values"].get("状态"))
            if visible not in ("未发布", "已发布"):
                continue
            d = c.execute("SELECT id,publish_status FROM drafts WHERE sheet_record_id=%s", (r["record_id"],)).fetchone()
            if d and d["publish_status"] != visible:
                _set_draft(ctx, d["id"], publish_status=visible)
    if ctx.board.ready:
        old = {"待修改": "改写", "确认": "定稿", "放弃": "放弃"}
        for s in safe(ctx.board.read_desk) or []:
            sig.append((s["draft_id"], {"act": old[s["action"]], "note": s["note"], "via": "活页"}))
        rows = c.execute("""SELECT id,page_id FROM drafts WHERE page_id IS NOT NULL AND
                            (status IN ('待确认','修改中') OR (status='已定稿' AND updated_at > now() - interval '7 days'))
                            ORDER BY created_at""").fetchall()
        for d in rows:
            for a in safe(ctx.board.read_draft_actions, d["page_id"]) or []:
                sig.append((d["id"], {**a, "via": "活页"}))
    return sig


def job_revise(ctx: Ctx, **_) -> dict:
    """拉一次草稿页按钮（/hooks/revise mode=pull）。上次改稿失败、建议还留着的稿先重试。
    多篇稿子同时有动作时并行处理，互不串状态/不排队。"""
    c = ctx.c
    tasks: list[tuple[str, dict, bool]] = []
    seen: set[str] = set()
    for d in c.execute("""SELECT * FROM drafts WHERE revise_note IS NOT NULL AND status IN ('待确认','修改中')
                          ORDER BY updated_at""").fetchall():
        tasks.append((d["id"], {"act": "改写", "note": d["revise_note"]}, True))
        seen.add(d["id"])
    for did, s in collect_signals(ctx):
        d = c.execute("SELECT * FROM drafts WHERE id=%s", (did,)).fetchone()
        if d and did not in seen:
            tasks.append((did, s, False))
            seen.add(did)
    if not tasks:
        return {}

    def one(task: tuple[str, dict, bool]) -> tuple[str, str]:
        did, s, retry = task
        sub = ctx.fork()
        try:
            d = sub.c.execute("SELECT * FROM drafts WHERE id=%s", (did,)).fetchone()
            if not d:
                return did, ""
            return did, handle_signal(sub, d, s, retry=retry)
        finally:
            sub.c.close()

    out: dict[str, str] = {}
    if len(tasks) == 1:
        k, v = one(tasks[0])
        out[k] = v
    else:
        with ThreadPoolExecutor(max_workers=min(3, len(tasks))) as ex:
            for k, v in ex.map(one, tasks):
                out[k] = v
    return {k: v for k, v in out.items() if v}


def handle_signal(ctx: Ctx, d: dict, s: dict, retry: bool = False) -> str:
    c = ctx.c
    act = s.get("act")
    if d["status"] != "待确认" and not (retry and d["status"] == "修改中"):
        return ""  # 已定稿/已放弃/正在改：重复点击不处理
    try:
        if act == "改写":
            return do_revise(ctx, d, s.get("note") or "")
        if act == "定稿":
            return do_finalize(ctx, d, s.get("ver"))
        if act == "放弃":
            return do_abandon(ctx, d)
        if act == "重写":
            return do_rewrite(ctx, d)
        if act == "扩写长文":
            return do_expand_long(ctx, d)
    except Exception as e:  # noqa: BLE001
        log.exception("改稿失败")
        kept = act == "改写" and bool(s.get("note"))
        _set_draft(ctx, d["id"], status="待确认", note=f"处理失败：{e}"[:200],
                   **({"revise_note": s.get("note")} if kept else {}))
        monitor.record(c, "定稿转存", act or "改稿", e, object_name=d["title"] or d["id"],
                       object_url=d["page_url"] or "", space=ctx.space)
        if kept:
            notify.add(c, "提示", f"{short(d['title'], 20)}：这次改稿失败，建议已保留，发 /pull 会自动重试", d["page_url"])
        return f"失败：{type(e).__name__}"
    return ""


def _set_draft(ctx: Ctx, did: str, **kw) -> None:
    sets = ", ".join(f"{k}=%s" for k in kw)
    vals = [db.J(v) if isinstance(v, (list, dict)) else v for v in kw.values()]
    ctx.c.execute(f"UPDATE drafts SET {sets}, updated_at=now() WHERE id=%s", (*vals, did))
    d = ctx.c.execute("SELECT sheet_record_id,dtype FROM drafts WHERE id=%s", (did,)).fetchone()
    row = draft_row(ctx.c, did)
    ctx.sheet_update("发文登记", d["sheet_record_id"], row)
    if d["dtype"] == "短讯":
        sync_lead_sheet(ctx, did)


def _latest_version(c, did: str) -> dict:
    return c.execute("SELECT * FROM draft_versions WHERE draft_id=%s AND label <> %s "
                     "ORDER BY version DESC, id DESC LIMIT 1", (did, draft_page.FINAL_LABEL)).fetchone() or {}


def record_revision(ctx: Ctx, d: dict, label: str, suggestion: str, log_items: list[dict]) -> None:
    changes = "\n".join(f"- {x.get('what') or '未说明位置'}（{x.get('status') or '已改'}）" for x in log_items)
    md = (f"# 修改记录｜{d['title']}\n\n时间：{fmt_time(now())}\n稿件：{d['id']}\n版本：{label}\n\n"
          f"## 修改意见\n\n{suggestion}\n\n## 修改位置与内容\n\n{changes or '- 未生成位置说明'}\n")
    try:
        ctx.space.create_doc("规则备忘/修改记录", f"修改记录｜{ymd(now())}｜{short(d['title'], 18)}", md)
    except Exception as e:
        monitor.record(ctx.c, "定稿转存", "修改记录归档", e, object_name=d["title"], space=ctx.space)


def revise_context(c, d: dict) -> str:
    """改稿模型要知道的背景：当初的生文观点/备注 + 前几轮修改建议。"""
    lines = []
    if d.get("opinion"):
        lines.append(f"作者观点：{d['opinion']}")
    if d.get("topic_remark"):
        lines.append(f"选题备注：{d['topic_remark']}")
    past = [x.get("full") or x.get("what") for v in c.execute(
        "SELECT change_log FROM draft_versions WHERE draft_id=%s AND change_log IS NOT NULL ORDER BY version, id",
        (d["id"],)).fetchall() for x in (v["change_log"] or []) if isinstance(x, dict) and x.get("status") == "建议"]
    lines += [f"第 {i} 轮建议：{s}" for i, s in enumerate(past, 1) if s]
    return "\n".join(lines)


def _revise_plan(ctx: Ctx, fact_base: str, bs: list[str], suggestion: str, context: str, dtype: str = "长文") -> dict:
    """长 JSON 偶尔解析失败：重试一次，还不行就抛出去（建议留在 revise_note 里等下次重试）。"""
    for attempt in (1, 2):
        try:
            return generate.revise_with_llm(ctx.llm, fact_base, revise.numbered(bs), [], [], suggestion, context,
                                            dtype=dtype)
        except LLMError:
            if attempt == 2:
                raise
            log.info("改稿结果解析失败，重试一次")
    return {}


def do_revise(ctx: Ctx, d: dict, suggestion: str) -> str:
    """按修改建议调大模型改写，出下一版（v0.1→v0.2…v0.9→v0.91…v0.99），刷新草稿页并推送。
    建议里要的内容事实底稿里没有：先全网检索补料，补到的事实追加进底稿（随新版本保存）。"""
    c = ctx.c
    if not suggestion:
        notify.add(c, "提示", f"{short(d['title'], 20)}：修改建议是空的，没改", d["page_url"])
        _set_draft(ctx, d["id"], status="待确认", revise_note=None)
        return "建议为空"
    if d["version"] >= draft_page.MAX_VERSION:
        notify.add(c, "提示", f"{short(d['title'], 20)} 已改到 {draft_page.version_label(d['version'])}，"
                              "建议在草稿页点「重写一篇」", d["page_url"])
        _set_draft(ctx, d["id"], status="待确认", revise_note=None)
        return "已到上限"
    _set_draft(ctx, d["id"], status="修改中", revise_note=suggestion)
    publish_page(ctx, d["id"], "生成中", quiet=True)
    refresh_desk(ctx, f"生成中：{short(d['title'], 16)}")
    prev = _latest_version(c, d["id"])
    fact_base = prev.get("fact_base") or ""
    extra_log: list[dict] = []
    t = c.execute("SELECT * FROM topics WHERE id=%s", (d["topic_id"],)).fetchone()
    if t:
        extra, queries = supplement(ctx, t, fact_base, suggestion)
        if extra:
            add = generate.fact_base_of(ctx.llm, t, extra)
            fact_base = f"{fact_base.rstrip()}\n\n## 补充事实（检索）\n\n{add.strip()}\n"
            extra_log.append({"status": "补料", "what": f"检索「{'、'.join(queries)}」补到 {len(extra)} 条素材"})
        elif queries:
            extra_log.append({"status": "未改", "what": f"检索「{'、'.join(queries)}」没找到可用素材，相关要求没补"})
    bs = revise.blocks(prev.get("md") or "")
    plan = _revise_plan(ctx, fact_base, bs, suggestion, revise_context(c, d), d["dtype"])
    new_blocks, changed = revise.apply_plan(bs, plan, None)
    for i in changed:
        if i < len(new_blocks) and not new_blocks[i].startswith("#") and not draft_page.SLOT_RE.fullmatch(new_blocks[i]):
            try:
                chk = generate.check_blocks(ctx.llm, fact_base, new_blocks[i])
                if (txt := (chk.get("text") or "").strip()):
                    new_blocks[i] = txt
            except LLMError:
                pass
    if not changed:
        _set_draft(ctx, d["id"], status="待确认", revise_note=None)
        why = "；".join(x["what"] for x in extra_log) or "这条建议没改动任何内容"
        notify.add(c, "提示", f"{short(d['title'], 20)}：{short(why, 40)}，版本不变", d["page_url"])
        return "未改动"
    log_items = extra_log + [x for x in (plan.get("log") or []) if isinstance(x, dict)]
    ver = d["version"] + 1
    label = draft_page.version_label(ver)
    md = revise.join_blocks(new_blocks)
    # 改稿后同样过一遍去 AI 味 + 事实核对，避免改稿把 AI 腔带回来
    md = generate.de_ai_rewrite(ctx.llm, md, d["dtype"])
    try:
        chk = generate.check_blocks(ctx.llm, fact_base, md)
        md = chk.get("text") or md
    except LLMError:
        pass
    if d["dtype"] == "短讯":
        md = generate.dedupe_short(md)
    md = generate.trim_incomplete_tail(md)
    if d["dtype"] == "短讯":
        remark = d.get("topic_remark") or ""
        issues = generate.short_lint(md, remark)
        if issues:
            md = generate.repair_short(ctx.llm, md, issues, remark)
            md = generate.trim_incomplete_tail(generate.dedupe_short(md))
            issues = generate.short_lint(md, remark)
            log_items.append({"status": "检查", "what": "按短讯规则修复：" + ("；".join(issues) if issues else "已修复")})
    title = draft_page.body_of(md)[0] or d["title"]
    body = draft_page.body_of(md)[1]
    c.execute("""INSERT INTO draft_versions(draft_id,version,label,md,appendix_md,fact_base,check_json,change_log)
                 VALUES(%s,%s,%s,%s,%s,%s,%s,%s)""",
              (d["id"], ver, label, md, prev.get("appendix_md"), fact_base,
               db.J(prev.get("check_json") or {}),
               db.J(log_items + [{"status": "建议", "what": short(suggestion, 60), "full": suggestion}])))
    _set_draft(ctx, d["id"], version=ver, version_label=label, status="待确认", revise_note=None, note=None,
               title=title, words=generate.count_words(body), image_slots=len(draft_page.SLOT_RE.findall(body)))
    record_revision(ctx, d, label, suggestion, log_items)
    url = publish_page(ctx, d["id"], f"{label} 已改写")
    notify.add(c, "改稿", f"{label} 已更新：{short(title, 22)}", url)
    return label


def do_finalize(ctx: Ctx, d: dict, ver: int | None = None) -> str:
    """定稿：标题改 V1.0 → 存入腾讯文档「草稿箱」→ 刷新草稿页并推送。不写微信公众号草稿、不发布公众号。"""
    c = ctx.c
    v = (c.execute("SELECT * FROM draft_versions WHERE draft_id=%s AND version=%s AND label <> %s "
                   "ORDER BY id DESC LIMIT 1", (d["id"], ver, draft_page.FINAL_LABEL)).fetchone() if ver else None
         ) or _latest_version(c, d["id"])
    title, body = draft_page.body_of(v.get("md") or "")
    title = title or d["title"]
    t = c.execute("SELECT title, official FROM topics WHERE id=%s", (d["topic_id"],)).fetchone() or {"title": title}
    archive = draft_page.plain_slots(body, _official_url(t))
    if (v.get("appendix_md") or "").strip():
        archive += f"\n\n---\n\n{revise.APPENDIX_H}\n\n{v['appendix_md'].strip()}\n"
    if not ctx.space.ready:
        raise RuntimeError("腾讯文档未初始化，不能定稿")
    name = f"{ymd(d['created_at'])}-{topics.short_name(t['title'])}-{d['dtype']}-{draft_page.FINAL_LABEL}"
    doc = ctx.space.create_doc("草稿箱", name, archive)
    if not doc or not doc[0]:
        raise RuntimeError("腾讯文档草稿箱创建失败，稿件保持待定稿")
    c.execute("""INSERT INTO draft_versions(draft_id,version,label,md,appendix_md,fact_base,check_json)
                 VALUES(%s,%s,%s,%s,%s,%s,%s)""",
              (d["id"], v.get("version") or d["version"], draft_page.FINAL_LABEL, v.get("md"), v.get("appendix_md"),
               v.get("fact_base"), db.J(v.get("check_json") or {})))
    _set_draft(ctx, d["id"], status="已定稿", version_label=draft_page.FINAL_LABEL, title=title,
               final_doc_id=doc[0], final_url=doc[1], finalized_at=ctx.at, publish_status="未发布", expires_at=None,
               words=generate.count_words(body), image_slots=len(draft_page.SLOT_RE.findall(body)))
    url = publish_page(ctx, d["id"], f"{draft_page.FINAL_LABEL} 定稿进草稿箱")
    notify.add(c, "定稿", f"{draft_page.FINAL_LABEL} 已定稿进草稿箱：{short(title, 20)}", url)
    return "已定稿"


def do_abandon(ctx: Ctx, d: dict) -> str:
    _set_draft(ctx, d["id"], status="已放弃", note="你点了放弃")
    publish_page(ctx, d["id"], "已放弃", quiet=True)
    if d["page_id"] and ctx.board.ready:
        safe(ctx.board.forget_draft, d["page_id"])
    notify.add(ctx.c, "提示", f"已放弃：{short(d['title'], 24)}", d["page_url"])
    return "已放弃"


def do_expand_long(ctx: Ctx, d: dict) -> str:
    """短讯草稿页点「扩写长文」：同一选题另起一篇长文草稿。"""
    c = ctx.c
    ex = c.execute("SELECT id FROM drafts WHERE topic_id=%s AND dtype='长文' AND status <> '已放弃' LIMIT 1",
                   (d["topic_id"],)).fetchone()
    if ex:
        return f"长文已存在：{ex['id']}"
    t = c.execute("SELECT * FROM topics WHERE id=%s", (d["topic_id"],)).fetchone()
    new = make_draft(ctx, t, "长文", "官方资讯", d.get("opinion") or "", d.get("topic_remark") or "", lookup=False)
    lead = c.execute("SELECT sheet_record_id FROM leads WHERE id=%s", (d["topic_id"],)).fetchone()
    if lead and lead.get("sheet_record_id"):
        ctx.sheet_update("选题卡", lead["sheet_record_id"], {"状态": "扩写中"})
    return f"已生成长文：{new}"


def do_rewrite(ctx: Ctx, d: dict) -> str:
    """重写一篇：同一选题、同一文类和文风重新生成，从 v0.1 开始；这篇标成已放弃。"""
    c = ctx.c
    t = c.execute("SELECT * FROM topics WHERE id=%s", (d["topic_id"],)).fetchone()
    new = make_draft(ctx, t, d["dtype"], d["style"] or "官方资讯", d.get("opinion") or "", d.get("topic_remark") or "")
    _set_draft(ctx, d["id"], status="已放弃", note=f"已重写为 {new}")
    publish_page(ctx, d["id"], "已重写", quiet=True)
    if d["page_id"] and ctx.board.ready:
        safe(ctx.board.forget_draft, d["page_id"])
    return f"已重写：{new}"


# ====================================================================== WF-07 清理 / WF-08 写作回顾

def job_cleanup(ctx: Ctx, **_) -> dict:
    c = ctx.c
    out: dict[str, Any] = {}
    out["versions_deleted"] = c.execute(
        """DELETE FROM draft_versions v WHERE v.created_at < now() - interval '72 hours'
           AND v.label NOT IN ('定稿','V1.0')
           AND (v.change_log IS NULL OR v.created_at < now() - interval '8 days')
           AND v.id <> (SELECT id FROM draft_versions x WHERE x.draft_id=v.draft_id AND x.label <> 'V1.0'
                        ORDER BY version DESC,id DESC LIMIT 1)""").rowcount
    stale = c.execute("""DELETE FROM leads WHERE status='候选'
                         AND created_at < now() - interval '14 days' RETURNING id""").fetchall()
    out["leads_expired"] = len(stale)
    out["monitor_deleted"] = monitor.cleanup(c, ctx.space)
    c.execute("DELETE FROM notices WHERE created_at < now() - interval '30 days'")
    c.execute("DELETE FROM job_runs WHERE started_at < now() - interval '30 days'")
    c.execute("DELETE FROM collect_stats WHERE created_at < now() - interval '60 days'")
    keep = {r["id"] for r in c.execute("SELECT id FROM materials WHERE stage='library'").fetchall()}
    removed = 0
    cutoff = time.time() - 30 * 86400
    if config.ASSETS_DIR.exists():
        for d in config.ASSETS_DIR.iterdir():
            if d.is_dir() and d.name.startswith("S") and d.name not in keep and d.stat().st_mtime < cutoff:
                shutil.rmtree(d, ignore_errors=True)
                removed += 1
    out["assets_removed"] = removed
    return out


def job_writing_review(ctx: Ctx, **_) -> dict:
    """每周汇总真实改稿记录，形成供写作模型复盘使用的腾讯文档。"""
    rows = ctx.c.execute("""SELECT d.id,d.title,v.label,v.change_log,v.created_at FROM draft_versions v
                           JOIN drafts d ON d.id=v.draft_id WHERE v.change_log IS NOT NULL
                           AND v.created_at > now() - interval '7 days' ORDER BY v.created_at""").fetchall()
    if not rows:
        return {"reviewed": 0}
    lines = [f"# 写作修改周回顾｜{ctx.at.date()}", ""]
    for r in rows:
        lines += [f"## {r['title']}｜{r['label']}", "", f"稿件：{r['id']}｜时间：{fmt_time(r['created_at'])}", ""]
        for x in r["change_log"] or []:
            lines.append(f"- {x.get('status') or '记录'}：{x.get('what') or '未说明'}")
        lines.append("")
    doc = ctx.space.create_doc("规则备忘/写作回顾", f"写作回顾｜{ctx.at.date()}", "\n".join(lines))
    notify.add(ctx.c, "写作回顾", f"本周修改记录已汇总 {len(rows)} 版", doc[1] if doc else None)
    return {"reviewed": len(rows), "url": doc[1] if doc else None}


# ====================================================================== 初始化与自检

def job_setup(ctx: Ctx, **_) -> dict:
    out: dict[str, Any] = {}
    try:
        out["tdocs"] = ctx.space.setup()
    except Exception as e:  # noqa: BLE001
        out["tdocs_error"] = str(e)[:300]
    try:
        out["livepage"] = ctx.board.setup()
    except Exception as e:  # noqa: BLE001
        out["livepage_error"] = str(e)[:300]
    return out


def job_selftest(ctx: Ctx, **_) -> dict:
    """连通性自检。"""
    out: dict[str, Any] = {"secrets": config.secrets_status()}
    try:
        out["deepseek_model"] = LLM().model()
    except Exception as e:  # noqa: BLE001
        out["deepseek_error"] = str(e)[:200]
    out["tdocs_ready"] = ctx.space.ready
    out["sheets_ok"] = ctx.space.sheets_ok
    out["livepage_ready"] = ctx.board.ready
    return out


def job_test_push(ctx: Ctx, **_) -> dict:
    notify.add(ctx.c, "测试", "测试提醒：内容工厂已接通服务号", ctx.board.url("desk"))
    return {"queued": True}


def job_pull(ctx: Ctx, **_) -> dict:
    """自动拉取：处理选题卡勾选 + 草稿页按钮（定时每分钟跑）。"""
    out: dict[str, Any] = {}
    if db.try_lock(ctx.c, "job:generate"):
        try:
            out["generate"] = job_generate(ctx)
        finally:
            db.unlock(ctx.c, "job:generate")
    else:
        out["generate"] = {"busy": True}
    if db.try_lock(ctx.c, "job:revise"):
        try:
            out["revise"] = job_revise(ctx)
        finally:
            db.unlock(ctx.c, "job:revise")
    else:
        out["revise"] = {"busy": True}
    return out


JOBS: dict[str, Callable[..., dict]] = {
    "leads": job_leads, "pull": job_pull, "generate": job_generate, "revise": job_revise,
    "cleanup": job_cleanup, "setup": job_setup, "selftest": job_selftest, "test_push": job_test_push,
    "writing_review": job_writing_review,
}
