"""各任务的编排（n8n 只负责定时触发，逻辑都在这里）。

定时（n8n）：
  collect        WF-01 分组采集            06:30/06:45/07:00、16:30/16:45/17:00
  manual         WF-02 收素材 / 手工补全    每 10 分钟
  process        WF-03 选题加工            07:30 / 17:30
  card           WF-04 海外选题卡（活页）    08:00（含 X 订阅推送清单）
  card_domestic  WF-09 国内热点卡（活页）    16:00（近 72 小时国内源主题词聚簇）
  cleanup        WF-07 清理                每天 00:30
  writing_review WF-08 写作回顾             每周一 09:00
手动（/hooks/generate、/hooks/revise，见 hooks.py；不定时）：
  generate  读活页选题卡的「确认生文」出草稿      revise  读草稿页按钮改稿 / 定稿 / 放弃 / 重写
  setup     初始化腾讯文档空间和活页页面（部署时跑一次，可重复跑）
"""
from __future__ import annotations

import json
import logging
import re
import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote, urlsplit

from rapidfuzz import fuzz

from . import collect, config, db, draft_page, generate, monitor, notify, prompts, revise, topics
from .board import Board, card_html, domestic_card_html, report_markdown
from .clients.deepseek import LLM, LLMError
from .extract import fetch_article, save_assets
from .space import Space, first, safe
from .util import fmt_time, http, normalize_url, now, platform_of, session_of, short, ymd

log = logging.getLogger("jobs")

PASS_DENSITY = 7.0
SECTION_SIZE = 3          # 选题卡每区最多 3 个：热点 / 日历 / 待选，合计 3–9 个
BUCKETS = ("hot", "review", "tech", "biz", "opinion", "funding")
MANUAL_TYPES = ("链接入表", "手工转存")   # 素材收集表里填「待补全」的手工素材：自动出「手工」选题
INBOX_TYPE = "手工录入"                   # 活页「收素材」交的：勾了「选题参考」才出选题（直接进待选）
VIDEO_RE = re.compile(r"https?://(?:www\.)?(?:youtube\.com/watch\?v=[\w-]+|youtu\.be/[\w-]+|"
                      r"bilibili\.com/video/[\w]+|player\.vimeo\.com/video/\d+|[^\s\"'<>]+\.mp4)")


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


def _sources() -> dict[str, dict]:
    return {s["id"]: s for s in collect.load_sources()["sources"]}


def is_x(m: dict) -> bool:
    """X 帖子：x.com 要登录，抓不到原文，只用采集时拿到的推文文本。"""
    return m.get("source_type") == "X" or m.get("platform") == "X" or "//x.com/" in (m.get("url") or "")


def _official_hosts(srcs: dict[str, dict]) -> set[str]:
    hosts = set()
    for s in srcs.values():
        if s.get("official") and s.get("url"):
            h = urlsplit(s["url"]).netloc.lower().removeprefix("www.")
            if h and h not in ("hnrss.org",):
                hosts.add(h)
    return hosts


def _official_handles(srcs: dict[str, dict]) -> set[str]:
    return {("@" + s["handle"]).lower() for s in srcs.values() if s.get("official") and s.get("handle")}


def is_first_hand(m: dict, srcs: dict[str, dict], hosts: set[str], handles: set[str]) -> bool:
    if m.get("source_type") == "手工转存":
        return False
    src = srcs.get(m.get("source_id") or "")
    if src and src.get("official"):
        return True
    host = urlsplit(m.get("url") or "").netloc.lower().removeprefix("www.")
    if host in hosts or any(host.endswith("." + h) for h in hosts):
        return True
    return (m.get("author") or "").lower() in handles


# ====================================================================== WF-01 采集

def job_collect(ctx: Ctx, group: str = "G1") -> dict:
    summary = collect.collect_group(group, ctx.at)
    rows = ctx.c.execute("SELECT * FROM collect_stats WHERE session=%s AND grp=%s AND status='失败' ORDER BY id",
                         (summary["session"], group)).fetchall()
    for r in rows:
        monitor.record(ctx.c, "订阅采集", r["method"] or "采集", r["reason"] or "未知采集错误",
                       session=r["session"], object_name=r["source_name"], retries=0, space=ctx.space)
    return summary


# ====================================================================== 素材打分与入库

def _title_with_original(orig: str, zh: str) -> str:
    orig, zh = (orig or "").strip(), (zh or "").strip()
    return zh or orig


def score_batch(llm: LLM, items: list[dict]) -> dict[str, dict]:
    payload = [{"id": m["id"], "title": m.get("title") or "", "author": m.get("author") or "",
                "platform": m.get("platform") or "", "published_at": fmt_time(m.get("published_at")),
                "summary": (m.get("summary") or "")[:500], "content": (m.get("content_md") or "")[:1500]}
               for m in items]
    res = llm.chat_json(prompts.load("score"), json.dumps(payload, ensure_ascii=False), temperature=0.1,
                        max_tokens=8000)
    out = {}
    for it in (res.get("items") if isinstance(res, dict) else res) or []:
        if isinstance(it, dict) and it.get("id"):
            out[str(it["id"])] = it
    return out


def apply_score(c, m: dict, s: dict) -> dict:
    dens = topics.density_score(s.get("density"))
    upd = {
        "in_scope": bool(s.get("in_scope", True)), "density": dens,
        "brand": (s.get("brand") or "")[:60], "theme": (s.get("theme") or "")[:30],
        "event_key": (s.get("event_key") or "")[:80], "facts": s.get("facts") or "",
        "quotes": s.get("quotes") or "", "title": _title_with_original(m.get("title"), s.get("title_zh")),
        "summary": (s.get("summary") or m.get("summary") or "")[:300],
    }
    upd["is_key"] = bool(upd["quotes"]) or bool(m.get("is_key"))
    sets = ", ".join(f"{k}=%s" for k in upd)
    c.execute(f"UPDATE materials SET {sets}, updated_at=now() WHERE id=%s", (*upd.values(), m["id"]))
    m.update(upd)
    return m


def material_doc_title(m: dict) -> str:
    """素材文档的文件名：只用标题，不带编号（腾讯文档文件名最多 36 字）。
    外文素材的标题是「中文（原文）」，文件名只取中文那一半；完整标题写在文档第一行。"""
    t = (m.get("title") or "").strip()
    if (mm := re.fullmatch(r"(.*[\u4e00-\u9fff].*?)（([^（）]+)）", t)) and not re.search(r"[\u4e00-\u9fff]", mm.group(2)):
        t = mm.group(1).strip()
    return short(t or m.get("id") or "未命名素材", 36)


def material_md(m: dict) -> str:
    lines = [f"标题：{m.get('title') or '—'}", "",
             f"原文链接：{m.get('url') or '（手工转存，无链接）'}",
             f"发布人：{m.get('author') or '—'}｜平台：{m.get('platform') or '—'}｜"
             f"发布时间：{fmt_time(m.get('published_at'), bool(m.get('date_only')))}", ""]
    tags = [f"{k}：{m[f]}" for k, f in (("品牌", "brand"), ("关键词", "keywords"), ("热度", "engagement")) if m.get(f)]
    if tags:
        lines += ["｜".join(tags), ""]
    if m.get("facts"):
        lines += ["事实：" + m["facts"], ""]
    if m.get("quotes"):
        lines += ["观点/金句：" + m["quotes"], ""]
    lines += ["---", "", m.get("content_md") or m.get("summary") or ""]
    return "\n".join(lines)


def material_row(m: dict) -> dict:
    return {"来源类型": m.get("source_type") or "媒体",
            "原文链接": m.get("url") or None, "平台": m.get("platform") or "", "发布人": m.get("author") or "",
            "发布时间": fmt_time(m.get("published_at"), bool(m.get("date_only"))), "标题": m.get("title") or "",
            "摘要": m.get("summary") or "", "事实": m.get("facts") or "", "观点/金句": m.get("quotes") or "",
            "品牌": m.get("brand") or "", "主题": m.get("theme") or "", "事实密度分": m.get("density") or 0,
            "热度": m.get("engagement") or ("—" if m.get("heat") is None else str(m["heat"])),
            "素材文档": (m.get("doc_url"), m.get("doc_url")) if m.get("doc_url") else None,
            "状态": m.get("status") or "丢弃", "备注": m.get("note") or ""}


def _backup(m: dict) -> tuple[str, dict]:
    """抓全文并备份到 assets/<素材ID>/（连图带文）。在线程里跑，不碰数据库。"""
    out: dict[str, Any] = {}
    try:
        art = fetch_article(m["url"])
        d = save_assets(m["id"], art)
        out = {"local_dir": str(d.relative_to(config.ASSETS_DIR.parent)) if d.is_relative_to(config.ASSETS_DIR.parent)
               else str(d), "content_md": art.text_md or m.get("content_md")}
    except Exception as e:  # noqa: BLE001
        out = {"error": f"{type(e).__name__}: {str(e)[:80]}"}
    return m["id"], out


def store_library(ctx: Ctx, mats: list[dict], folder: str = "素材文件夹/订阅", backup: bool = True) -> None:
    """入库：本地备份 → 腾讯文档素材文档 → 素材收集表。X 帖子不抓原文；已备份过的不重抓。"""
    c = ctx.c
    need = [m for m in mats if backup and m.get("url") and not m.get("local_dir") and not is_x(m)]
    with ThreadPoolExecutor(max_workers=6) as ex:
        for mid, res in ex.map(_backup, need):
            m = next(x for x in mats if x["id"] == mid)
            if res.get("local_dir"):
                m["local_dir"] = res["local_dir"]
                if res.get("content_md") and len(res["content_md"]) > len(m.get("content_md") or ""):
                    m["content_md"] = res["content_md"]
                c.execute("UPDATE materials SET local_dir=%s, content_md=%s WHERE id=%s",
                          (m["local_dir"], m.get("content_md"), mid))
    for m in mats:
        if ctx.space.ready and not m.get("doc_id") and not is_x(m):
            r = safe(ctx.space.create_doc, folder, material_doc_title(m), material_md(m))
            if r and r[0]:
                m["doc_id"], m["doc_url"] = r
                c.execute("UPDATE materials SET doc_id=%s, doc_url=%s WHERE id=%s", (r[0], r[1], m["id"]))
        if not m.get("sheet_record_id"):
            rid = ctx.sheet_add("素材收集", material_row(m))
            if rid:
                m["sheet_record_id"] = rid
                c.execute("UPDATE materials SET sheet_record_id=%s WHERE id=%s", (rid, m["id"]))


# ====================================================================== WF-03 选题加工

def job_process(ctx: Ctx) -> dict:
    c, at = ctx.c, ctx.at
    _, skey = session_of(at)
    srcs = _sources()
    hosts, handles = _official_hosts(srcs), _official_handles(srcs)
    summary: dict[str, Any] = {"session": skey}

    # 1. 打分（本场暂存里还没打过分的）
    staged = c.execute("SELECT * FROM materials WHERE stage='staged' AND session=%s AND density IS NULL "
                       "ORDER BY published_at DESC", (skey,)).fetchall()
    scored = 0
    for i in range(0, len(staged), 12):
        batch = staged[i:i + 12]
        try:
            res = score_batch(ctx.llm, batch)
        except LLMError as e:
            log.warning("打分失败：%s", e)
            continue
        for m in batch:
            if m["id"] in res:
                apply_score(c, m, res[m["id"]])
                scored += 1
    summary["scored"] = scored

    # 2. 全部登记：过线素材保留全文；未过线素材标丢弃，7 天后清理。
    rows = c.execute("SELECT * FROM materials WHERE stage='staged' AND session=%s AND density IS NOT NULL",
                     (skey,)).fetchall()
    passed = [m for m in rows if m["in_scope"] and (m["density"] or 0) >= PASS_DENSITY and (m["facts"] or "").strip()]
    dropped_rows = [dict(m, status="丢弃") for m in rows if m not in passed]
    dropped = [m["id"] for m in dropped_rows]
    if dropped:
        c.execute("UPDATE materials SET stage='dropped',status='丢弃' WHERE id = ANY(%s)", (dropped,))
        for m in dropped_rows:
            rid = ctx.sheet_add("素材收集", material_row(m))
            if rid:
                c.execute("UPDATE materials SET sheet_record_id=%s WHERE id=%s", (rid, m["id"]))
    if passed:
        c.execute("UPDATE materials SET stage='library',status='丢弃' WHERE id = ANY(%s)",
                  ([m["id"] for m in passed],))
        passed = [dict(m, status="丢弃") for m in passed]
        store_library(ctx, passed)
    summary.update(passed=len(passed), dropped=len(dropped), registered=len(rows))

    # 3. 聚类出题：订阅素材（本场入库、还没归到选题的）→ 热点；你在活页/表格交的手工素材（7 天内）→ 手工（进「待选题」区）
    lib = c.execute("SELECT * FROM materials WHERE stage='library' AND session=%s AND topic_id IS NULL "
                    "AND source_type <> ALL(%s::text[])", (skey, [*MANUAL_TYPES, INBOX_TYPE])).fetchall()
    manual = c.execute("SELECT * FROM materials WHERE stage='library' AND topic_id IS NULL "
                       "AND source_type = ANY(%s::text[]) AND created_at > now() - interval '7 days' ORDER BY created_at",
                       (list(MANUAL_TYPES),)).fetchall()
    recent = c.execute("SELECT id, title, cluster_key FROM topics WHERE created_at > now() - interval '7 days'").fetchall()
    new_topics, clues = make_topics(ctx, topics.cluster(lib), "热点", recent, srcs, hosts, handles)
    man_topics, man_clues = make_topics(ctx, topics.cluster(manual), "手工", recent, srcs, hosts, handles)
    summary["media_only_topics"] = clues + man_clues
    summary["manual_topics"] = len(man_topics)

    # 4. 指定选题 + 日历选题
    designated = sync_designated(ctx)
    cal = calendar_topics(ctx, recent)

    # 5. 写库 + 官方原件 + 选题登记表
    created = [save_topic(ctx, t, skey) for t in sorted(new_topics, key=lambda x: -x["score"]) + man_topics + cal]
    summary.update(topics=created, designated=designated, calendar=len(cal))
    return summary


def set_material_topic(ctx: Ctx, tid: str, material_ids: list[str]) -> None:
    if not material_ids:
        return
    ctx.c.execute("UPDATE materials SET topic_id=%s,status='候选' WHERE id = ANY(%s) AND topic_id IS NULL",
                  (tid, material_ids))
    rows = ctx.c.execute("SELECT id,sheet_record_id,status FROM materials WHERE id = ANY(%s)", (material_ids,)).fetchall()
    for m in rows:
        ctx.sheet_update("素材收集", m["sheet_record_id"], {"状态": m["status"]})


def save_topic(ctx: Ctx, t: dict, skey: str, status: str = "待推荐") -> str:
    c = ctx.c
    held = status == "待选"
    status = "已推荐" if held else "待推荐"
    tid = db.next_id(c, "T" + ymd(ctx.at), 2, "topics")
    c.execute("""INSERT INTO topics(id,session,origin,title,reasons,material_ids,links,cluster_key,score,grade,
                 status,event_date,held_at,low_score_since,region,bucket,tier)
                 VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
              (tid, skey, t["origin"], t["title"], db.J(t["reasons"]), db.J(t["material_ids"]),
               db.J(t["links"]), t["cluster_key"], t["score"], t["grade"], status, t.get("event_date"),
               ctx.at if held else None, ctx.at if t["score"] < topics.GRADE_B else None,
               t.get("region"), t.get("bucket"), t.get("tier")))
    set_material_topic(ctx, tid, t["material_ids"])
    t["id"] = tid
    if t.get("media_only"):
        c.execute("UPDATE topics SET official=%s, note=%s WHERE id=%s",
                  (db.J({"media_only": True}), "媒体信源，无官方一手来源", tid))
    else:
        save_official(ctx, t)
    rid = ctx.sheet_add("选题登记", topic_row(c, tid))
    if rid:
        c.execute("UPDATE topics SET sheet_record_id=%s WHERE id=%s", (rid, tid))
    return tid


def hold_material(ctx: Ctx, m: dict) -> tuple[str | None, str]:
    """收素材勾了「选题参考」：这条素材出一个「手工」选题，直接进待选（下一张选题卡第三区）。
    跟已有选题撞了就用那个选题（还在推荐的移入待选）。返回（选题ID, 说明）。"""
    c = ctx.c
    m = c.execute("SELECT * FROM materials WHERE id=%s", (m["id"],)).fetchone()
    if not m["topic_id"]:
        srcs = _sources()
        recent = c.execute("SELECT id, title, cluster_key FROM topics WHERE created_at > now() - interval '7 days'"
                           ).fetchall()
        made, _ = make_topics(ctx, [[m]], "手工", recent, srcs, _official_hosts(srcs), _official_handles(srcs))
        if made:
            return save_topic(ctx, made[0], session_of(ctx.at)[1], status="待选"), "已进待选题"
        m = c.execute("SELECT * FROM materials WHERE id=%s", (m["id"],)).fetchone()
        if not m["topic_id"]:
            return None, "没出成选题"
    t = c.execute("SELECT id,status,held_at FROM topics WHERE id=%s", (m["topic_id"],)).fetchone()
    if t["held_at"] and t["status"] in ("待推荐", "已推荐"):
        return t["id"], "已在待选题"
    if t["status"] in ("待推荐", "已推荐"):
        move_to_hold(ctx, t["id"])
        return t["id"], "已进待选题"
    return t["id"], f"同一件事的选题 {t['id']} 已是「{t['status']}」，没再进待选"


def manual_heat(ctx: Ctx, m: dict) -> None:
    """手工素材的热度：HN 上这个链接的分数和评论（有就算热度分），加近 7 天素材库里同一件事的其他报道数。"""
    c = ctx.c
    parts: list[str] = []
    heat = None
    if m.get("url"):
        try:
            r = http(10).get("https://hn.algolia.com/api/v1/search",
                             params={"query": m["url"], "restrictSearchableAttributes": "url", "hitsPerPage": 5})
            hit = next((h for h in r.json().get("hits") or []
                        if normalize_url(h.get("url") or "") == m.get("url_norm")), None)
            if hit:
                pts, n = int(hit.get("points") or 0), int(hit.get("num_comments") or 0)
                heat = topics.heat_norm(pts + n)
                parts.append(f"HN {pts} 分 · {n} 评论")
        except Exception as e:  # noqa: BLE001
            log.info("HN 热度查询失败：%s", e)
    keys = {topics.norm_key(m.get("event_key"))} - {""}
    brands = topics._brands(m)
    lib = c.execute("""SELECT id, title, brand, event_key, platform, author FROM materials
                       WHERE created_at > now() - interval '7 days' AND id <> %s""", (m["id"],)).fetchall()
    voices = {(x.get("platform") or x.get("author") or "").lower() for x in lib
              if topics.is_related(m.get("title") or "", keys, brands, x)} - {"", (m.get("platform") or "").lower()}
    if voices:
        parts.append(f"近 7 天另有 {len(voices)} 家报道")
    c.execute("UPDATE materials SET heat=%s, engagement=%s WHERE id=%s",
              (heat, "；".join(parts) or None, m["id"]))
    m.update(heat=heat, engagement="；".join(parts) or None)


def make_topics(ctx: Ctx, groups: list[list[dict]], origin: str, recent: list[dict], srcs: dict[str, dict],
                hosts: set[str], handles: set[str]) -> tuple[list[dict], int]:
    """每组素材出一个选题（标题≈30 字关键词 + 按信源写的推荐理由）。返回（选题列表, 媒体信源选题数）。

    手工素材跟已有选题撞了：素材挂到那个选题上，下次不再重复出题。
    """
    c, at = ctx.c, ctx.at
    domestic = set(collect.domestic_source_ids())
    heats = [max([m["heat"] for m in g if m["heat"] is not None], default=None) for g in groups]
    heats, mode = topics.fill_heat(heats)
    out: list[dict] = []
    clues = 0
    for g, heat in zip(groups, heats):
        # 有一手信源（官网/官方账号）的以它为主素材；没有的也出题，但标「媒体信源」、最高 B 级、不存官方原件
        fh = [m for m in g if is_first_hand(m, srcs, hosts, handles)]
        media_only = not fh
        primary = max(fh or g, key=lambda m: (m["density"] or 0))
        others = sorted([m for m in g if m is not primary], key=lambda m: -(m["density"] or 0))
        ck = primary.get("event_key") or primary.get("title") or ""
        if origin == "手工" and (dup := topics.duplicate_of(primary.get("title") or "", ck, recent)) and dup.get("id"):
            set_material_topic(ctx, dup["id"], [m["id"] for m in g])
            continue
        try:
            tt = ctx.llm.chat_json(prompts.load("topic"), topics.topic_input([primary] + others[:5]),
                                   temperature=0.3, max_tokens=1500)
        except LLMError:
            tt = {}
        title = short((tt.get("title") or primary.get("title") or "").strip(), 34)
        if (dup := topics.duplicate_of(title, ck, recent)):
            if origin == "手工" and dup.get("id"):
                set_material_topic(ctx, dup["id"], [m["id"] for m in g])
            continue
        if media_only:
            clues += 1
        latest = max((m["published_at"] for m in g if m["published_at"]), default=None)
        dens = max(m["density"] or 0 for m in g)
        sc = topics.topic_score(dens, heat, topics.timeliness(latest, at), mode)
        grade = topics.grade(sc)
        if media_only and grade == "A":
            grade = "B"
        bucket = tt.get("bucket") if tt.get("bucket") in BUCKETS else None
        tier = tt.get("tier") if tt.get("tier") in ("P1", "P2", "P3", "P4") else None
        out.append({"title": title, "reasons": [short(r, 60) for r in (tt.get("reasons") or []) if r][:3],
                    "material_ids": [m["id"] for m in [primary] + others], "cluster_key": ck,
                    "links": [topics.link_entry(m) for m in sorted(g, key=lambda x: -(x["heat"] or -1))[:3]], "score": sc,
                    "grade": grade, "origin": origin, "primary": None if media_only else primary,
                    "media_only": media_only, "bucket": bucket, "tier": tier,
                    "region": "domestic" if all(m.get("source_id") in domestic for m in g) else "overseas"})
        recent.append({"title": title, "cluster_key": ck})
    return out, clues


def topic_row(c, tid: str) -> dict:
    t = c.execute("SELECT * FROM topics WHERE id=%s", (tid,)).fetchone()
    links = "\n".join(f"{ln.get('author')}｜{ln.get('time')}｜{ln.get('url')}" for ln in t["links"] or [])
    off = t["official"] or {}
    main = c.execute("SELECT brand,theme FROM materials WHERE id = ANY(%s) ORDER BY density DESC NULLS LAST LIMIT 1",
                     (t["material_ids"] or [],)).fetchone() or {}
    return {"场次": t["session"] or "", "选题来源": t["origin"], "选题标题": t["title"],
            "理由": "；".join(t["reasons"] or []), "素材链接": links, "选题分": t["score"] or 0,
            "等级": t["grade"] or "", "是否上卡": bool(t["on_card"]),
            "主题": main.get("theme") or "", "品牌": main.get("brand") or "", "状态": t["status"],
            "官方原件": (off.get("doc_title") or "官方原件", off["doc_url"]) if off.get("doc_url") else None,
            "备注": t["note"] or ""}


def save_official(ctx: Ctx, t: dict) -> None:
    """命中选题的官方原文和图片：服务器 assets/official/<选题ID-短名>/ + 腾讯文档 官方原件/<选题ID-短名>/。视频只登记链接。"""
    c = ctx.c
    m = t.get("primary")
    url = (m or {}).get("url") or t.get("official_url")
    if not url or is_x(m or {"url": url}):  # X 帖子不抓原文
        return
    name = f"{t['id']}-{topics.short_name(t['title'])}"
    try:
        art = fetch_article(url)
    except Exception as e:  # noqa: BLE001
        c.execute("UPDATE topics SET note=coalesce(note,'') || %s WHERE id=%s", (f"官方原文抓取失败：{type(e).__name__}；", t["id"]))
        return
    d = save_assets(f"official/{name}", art)
    meta = json.loads((d / "meta.json").read_text(encoding="utf-8"))
    videos = sorted(set(VIDEO_RE.findall(art.html or "")))[:10]
    src_name = (m or {}).get("author") or art.site or platform_of(url)
    off: dict[str, Any] = {"dir": f"assets/official/{name}", "source_url": url, "title": art.title,
                           "images": [i["file"] for i in meta.get("images", [])],
                           "image_srcs": [i["src"] for i in meta.get("images", [])], "videos": videos,
                           "first_hand": bool(m) and m.get("layer") in ("L1", "L2")}
    if ctx.space.ready:
        doc_title = f"原文｜{short(src_name, 8)}｜{short(art.title, 20)}"
        md = (f"原文链接：{url}\n\n抓取时间：{fmt_time(now())}\n\n"
              + (("官方视频：\n\n" + "\n\n".join(videos) + "\n\n") if videos else "") + "---\n\n" + (art.text_md or ""))
        r = safe(ctx.space.create_doc, f"素材文件夹/官方素材/{name}", doc_title, md)
        if r and r[0]:
            off.update(doc_id=r[0], doc_url=r[1], doc_title=doc_title)
    c.execute("UPDATE topics SET official=%s WHERE id=%s", (db.J(off), t["id"]))
    t["official"] = off


def sync_designated(ctx: Ctx) -> list[str]:
    """读取表格新增的指定选题；用记录 ID 关联，不在表格展示内部选题 ID。"""
    if not ctx.space.sheets_ok:
        return []
    c = ctx.c
    out = []
    existing = {r["sheet_record_id"] for r in c.execute(
        "SELECT sheet_record_id FROM topics WHERE sheet_record_id IS NOT NULL").fetchall()}
    for r in safe(ctx.space.list_records, "选题登记") or []:
        v = r["values"]
        if first(v.get("选题来源")) != "指定" or r["record_id"] in existing or not (v.get("选题标题") or "").strip():
            continue
        title = v["选题标题"].strip()
        lib = c.execute("SELECT * FROM materials WHERE stage='library' AND created_at > now() - interval '7 days'").fetchall()
        hits = sorted([m for m in lib if fuzz.token_set_ratio(title, m.get("title") or "") >= 60],
                      key=lambda m: -(m["density"] or 0))[:4]
        reasons = [x for x in re.split(r"[；;\n]", v.get("理由") or "") if x.strip()][:2]
        if not reasons and hits:
            try:
                tt = ctx.llm.chat_json(prompts.load("topic"), "\n\n".join(
                    f"[{m['id']}] {m.get('title')}\n事实：{m.get('facts')}" for m in hits), temperature=0.3, max_tokens=1500)
                reasons = [short(x, 40) for x in tt.get("reasons") or []][:2]
            except LLMError:
                pass
        tid = db.next_id(c, "T" + ymd(ctx.at), 2, "topics")
        c.execute("""INSERT INTO topics(id,session,origin,title,reasons,material_ids,links,cluster_key,score,grade,
                     status,sheet_record_id) VALUES(%s,'指定','指定',%s,%s,%s,%s,%s,1,'A','待推荐',%s)""",
                  (tid, title, db.J(reasons), db.J([m["id"] for m in hits]),
                   db.J([topics.link_entry(m) for m in hits[:3]]), "指定:" + title, r["record_id"]))
        set_material_topic(ctx, tid, [m["id"] for m in hits])
        t = {"id": tid, "title": title, "primary": hits[0] if hits else None}
        if hits:
            save_official(ctx, t)
        ctx.sheet_update("选题登记", r["record_id"], {"场次": "指定", "理由": "；".join(reasons),
                                                    "素材链接": "\n".join(m["url"] for m in hits if m.get("url")),
                                                    "状态": "待推荐"})
        existing.add(r["record_id"])
        out.append(tid)
    return out


def calendar_topics(ctx: Ctx, recent: list[dict]) -> list[dict]:
    if not ctx.space.sheets_ok:
        return []
    today = ctx.at.date()
    out = []
    for r in safe(ctx.space.list_records, "选题日历") or []:
        v = r["values"]
        raw = (v.get("事件日期") or "").strip().replace("/", "-").replace(".", "-")
        try:
            d = datetime.strptime(raw[:10], "%Y-%m-%d").date()
        except ValueError:
            continue
        if d != today or not v.get("事件"):
            continue
        ck = f"日历:{d}:{v['事件']}"
        if any(x.get("cluster_key") == ck for x in recent):
            continue
        event_time = (v.get("事件时间") or "").strip()
        shown_time = str(d) + (f" {event_time}" if event_time else "")
        out.append({"title": short(v["事件"], 30),
                    "reasons": [x for x in [v.get("品牌·产品"), event_time, v.get("备注")] if x][:3],
                    "material_ids": [], "cluster_key": ck, "links": [{"author": v.get("品牌·产品") or "—",
                                                                      "time": shown_time, "url": v.get("官方链接") or ""}],
                    "score": 0.7, "grade": "B", "origin": "日历", "event_date": d,
                    "official_url": v.get("官方链接") or None})
        if len(out) >= SECTION_SIZE:
            break
    return out


# ====================================================================== WF-04 选题卡

def _wait_lock(c, name: str, minutes: int = 25) -> None:
    deadline = time.monotonic() + minutes * 60
    while time.monotonic() < deadline:
        if db.try_lock(c, name):
            db.unlock(c, name)
            return
        time.sleep(20)


def failing_sources(c) -> list[str]:
    rows = c.execute("""SELECT source_name, count(*) n, bool_and(status='失败') all_fail FROM collect_stats
                        WHERE created_at > now() - interval '7 days' GROUP BY source_name""").fetchall()
    return sorted(r["source_name"] for r in rows if r["all_fail"] and r["n"] >= 7)


def pool_candidates(c, at: datetime) -> list[dict]:
    cands = c.execute("""SELECT * FROM topics WHERE status IN ('待推荐','已推荐')
                         AND (held_at IS NOT NULL OR (origin IN ('手工','指定') AND created_at > %s))""",
                      (at - timedelta(days=topics.POOL_DAYS),)).fetchall()
    if not cands:
        return []
    ids = sorted({mid for t in cands for mid in (t["material_ids"] or [])})
    mats = {m["id"]: m for m in c.execute("SELECT * FROM materials WHERE id = ANY(%s)", (ids,)).fetchall()}
    own = {t["id"]: [mats[i] for i in (t["material_ids"] or []) if i in mats] for t in cands}
    library = c.execute("""SELECT id,title,brand,event_key,platform,author,published_at,created_at
                           FROM materials WHERE created_at > %s""", (at - timedelta(days=topics.POOL_DAYS),)).fetchall()
    return topics.pool_rank(cands, own, library, at)


def refresh_topic_scores(ctx: Ctx, at: datetime) -> None:
    """每次推荐前按最新素材密度、热度和时效重算；低分连续 14 天由清理任务作废。"""
    rows = ctx.c.execute("SELECT * FROM topics WHERE status IN ('待推荐','已推荐')").fetchall()
    for t in rows:
        mats = ctx.c.execute("SELECT * FROM materials WHERE id = ANY(%s)", (t["material_ids"] or [],)).fetchall()
        if not mats:
            continue
        density = max(m["density"] or 0 for m in mats)
        latest = max((m["published_at"] for m in mats if m["published_at"]), default=None)
        heats, mode = topics.fill_heat([max([m["heat"] for m in mats if m["heat"] is not None], default=None)])
        score = topics.topic_score(density, heats[0], topics.timeliness(latest, at), mode)
        grade = topics.grade(score)
        if (t.get("official") or {}).get("media_only") and grade == "A":
            grade = "B"
        low = (t.get("low_score_since") or at) if score < topics.GRADE_B else None
        ctx.c.execute("UPDATE topics SET score=%s,grade=%s,low_score_since=%s,updated_at=now() WHERE id=%s",
                      (score, grade, low, t["id"]))
        t.update(score=score, grade=grade, low_score_since=low)
        ctx.sheet_update("选题登记", t["sheet_record_id"], {"选题分": score, "等级": grade})


CARD_TOTAL = 9            # 早 8 海外卡目标 9 个（热点区按 bucket 配额填，日历、待选各 ≤3）
BUCKET_QUOTA = {"hot": 2, "tech": 3, "biz": 2, "exp": 1, "other": 1}
BUCKET_GROUP = {"review": "exp", "opinion": "exp", None: "other", "": "other"}


def pick_by_quota(ranked: list[dict], n: int) -> list[dict]:
    """先按配额每类取（融资不占配额），不足按原排序递补，融资放最后；返回保持原排序。"""
    used: dict[str, int] = {}
    out: list[dict] = []
    for t in ranked:
        g = BUCKET_GROUP.get(t.get("bucket"), t.get("bucket") or "other")
        if len(out) < n and used.get(g, 0) < BUCKET_QUOTA.get(g, 0):
            out.append(t)
            used[g] = used.get(g, 0) + 1
    for t in sorted(ranked, key=lambda x: x.get("bucket") == "funding"):
        if len(out) >= n:
            break
        if t not in out:
            out.append(t)
    return sorted(out, key=ranked.index)


def pick_card(c, at: datetime, skey: str) -> list[tuple[str, list[dict]]]:
    n = SECTION_SIZE
    cal = c.execute("""SELECT * FROM topics WHERE origin='日历' AND status='待推荐' AND NOT on_card AND event_date=%s
                       ORDER BY id LIMIT %s""", (at.date(), n)).fetchall()
    held = topics.pick_pool(pool_candidates(c, at), n)
    # 热点区只放海外（国内的进 16:00 国内卡）；先按优先级 P1→P4，再按选题分
    ranked = c.execute("""SELECT * FROM topics WHERE origin='热点' AND status='待推荐' AND NOT on_card AND session=%s
                          AND coalesce(grade,'B')<>'C' AND coalesce(region,'overseas')<>'domestic'
                          ORDER BY coalesce(tier,'P3'), score DESC NULLS LAST, id LIMIT 40""", (skey,)).fetchall()
    hot = pick_by_quota(ranked, max(n, CARD_TOTAL - len(cal) - len(held)))
    return [("热点", hot), ("日历", cal), ("待选", held)]


def x_digest(c, skey: str) -> dict:
    """早 8 卡顶部的「X 订阅推送清单」：每个 X 账号本场推了什么（只用元数据，不抓原文）。"""
    srcs = [s for s in collect.load_sources()["sources"] if s.get("method") == "x_api"]
    if not srcs:
        return {}
    stats = {r["source_id"]: r for r in c.execute(
        "SELECT source_id,status,reason FROM collect_stats WHERE session=%s AND method='x_api'", (skey,)).fetchall()}
    rows = c.execute("""SELECT source_id,author,title,url,published_at FROM materials
                        WHERE session=%s AND source_type='X' ORDER BY source_id, published_at DESC""", (skey,)).fetchall()
    by: dict[str, list[dict]] = {}
    for r in rows:
        by.setdefault(r["source_id"], []).append(r)
    accounts = []
    for s in srcs:
        items = by.get(s["id"], [])
        st = stats.get(s["id"])
        if items:
            state = "有更新"
        elif st and st["status"] == "失败":
            state = f"采集失败：{st['reason'] or '未知'}"
        else:
            state = "无更新" if st else "未采集"
        accounts.append({"handle": "@" + s["handle"], "name": s.get("name") or s["handle"], "state": state,
                         "items": [{"time": fmt_time(r["published_at"])[11:16], "title": r["title"] or "", "url": r["url"]}
                                   for r in items[:5]], "more": max(0, len(items) - 5)})
    return {"total": len(srcs), "updated": sum(1 for a in accounts if a["items"]),
            "failed": sum(1 for a in accounts if a["state"].startswith("采集失败")), "accounts": accounts}


def job_card(ctx: Ctx) -> dict:
    c, at = ctx.c, ctx.at
    _wait_lock(c, "job:process")
    _, skey = session_of(at)
    refresh_topic_scores(ctx, at)
    sections = pick_card(c, at, skey)
    picked = [t for _, items in sections for t in items]
    ids = [t["id"] for t in picked]
    # others：当天聚合出来、还是「推荐」状态、这张卡上没放的
    others = c.execute("SELECT count(*) n FROM topics WHERE status IN ('待推荐','已推荐') AND session LIKE %s AND id <> ALL(%s::text[])",
                       (f"{at.date().isoformat()}-%", ids)).fetchone()["n"]
    when = at.replace(minute=0 if at.minute < 30 else 30, second=0, microsecond=0)
    # 优先用显式配置的「选题登记」子表直达链接；没配才回退到 setup 时写入的空间页 URL
    sheet_url = config.secret("TDOC_TOPIC_SHEET_URL") or ctx.space.sheet_url("选题登记")
    xd = x_digest(c, skey)
    md = topics.card_markdown(when, sections, others, sheet_url, xd)
    title = f"选题卡｜{at.strftime('%Y/%m/%d %H:%M')}"
    archive = None
    if ctx.space.ready:
        archive = safe(ctx.space.create_doc, "选题卡", title, md)
    pub = None
    if ctx.board.ready:
        pub = ctx.board.publish_card(card_html(when, sections, others, sheet_url, xd), note=f"{len(picked)} 个选题")
    if picked:
        c.execute("""UPDATE topics SET on_card=TRUE,pushed_at=%s,card_count=card_count+1,status='已推荐'
                     WHERE id = ANY(%s) AND status IN ('待推荐','已推荐')""", (at, ids))
        for t in picked:
            ctx.sheet_update("选题登记", t["sheet_record_id"], {"是否上卡": True, "状态": "已推荐"})
    # 订阅成功/失败情况单独一张卡片
    report = None
    if ctx.board.ready:
        rows = c.execute("SELECT * FROM collect_stats WHERE session=%s ORDER BY grp, source_name", (skey,)).fetchall()
        bad = sum(1 for r in rows if r["status"] == "失败")
        report = safe(ctx.board.publish_report, report_markdown(when, skey, rows, failing_sources(c)),
                      f"{len(rows)} 个源，失败 {bad}")
    return {"session": skey, "picked": {k: [t["id"] for t in items] for k, items in sections}, "others": others,
            "archive": archive and archive[1], "card_url": ctx.board.url("card") if ctx.board.ready else None,
            "x_accounts": xd.get("total", 0), "x_updated": xd.get("updated", 0),
            "publish_status": (pub or {}).get("status"), "report_status": (report or {}).get("status")}


DOMESTIC_HOURS = 72
DOMESTIC_MAX = 5


def _terms(m: dict) -> list[str]:
    """一条素材的候选主题词：theme + brand（按「、」拆）+ event_key 的事件部分。打分模型已经给了，不再分词。"""
    out = [m.get("theme") or ""] + re.split(r"[、,，/]", m.get("brand") or "")
    ek = m.get("event_key") or ""
    out.append(ek.split("|", 1)[1] if "|" in ek else ek)
    return [x.strip() for x in out if len(x.strip()) >= 2]


def domestic_clusters(c, at: datetime, n: int = DOMESTIC_MAX) -> list[dict]:
    """近 72 小时国内源素材按主题词聚簇：词频 → 覆盖博主数 → 最近发布，取前 3–5 个。"""
    ids = collect.domestic_source_ids()
    if not ids:
        return []
    rows = c.execute("""SELECT id,source_id,author,title,url,url_norm,published_at,brand,theme,event_key,density,heat
                        FROM materials WHERE published_at >= %s AND source_id = ANY(%s) AND density IS NOT NULL
                        AND coalesce(status,'') <> '失效'""", (at - timedelta(hours=DOMESTIC_HOURS), ids)).fetchall()
    clusters: list[dict] = []
    for m in rows:
        for term in _terms(m):
            key = topics.norm_key(term)
            hit = next((k for k in clusters if k["key"] == key or fuzz.token_set_ratio(k["key"], key) >= 80), None)
            if not hit:
                hit = {"term": term, "key": key, "rows": {}}
                clusters.append(hit)
            hit["rows"].setdefault(m["url_norm"] or m["id"], m)
    for k in clusters:
        ms = list(k["rows"].values())
        k.update(count=len(ms), bloggers=len({m["source_id"] for m in ms}),
                 latest=max(m["published_at"] for m in ms), earliest=min(m["published_at"] for m in ms))
    clusters.sort(key=lambda k: (-k["count"], -k["bloggers"], -k["latest"].timestamp()))
    out: list[dict] = []
    for k in clusters:
        mine = set(k["rows"])
        if any(len(mine & set(o["rows"])) >= 0.8 * len(mine) for o in out):
            continue  # 跟已选的簇基本是同一批文章（品牌词和主题词撞了）
        if k["count"] < 2 and len(out) >= 3:
            break
        reps = sorted(k["rows"].values(), key=lambda m: (-(m["density"] or 0), -(m["heat"] or 0),
                                                        -m["published_at"].timestamp()))[:3]
        out.append({**{x: k[x] for x in ("term", "count", "bloggers", "latest", "earliest")},
                    "rows": k["rows"], "reps": reps, "material_ids": [m["id"] for m in reps]})
        if len(out) >= n:
            break
    return out


def domestic_markdown(when: datetime, clusters: list[dict]) -> str:
    lines = [f"# 国内热点卡｜{when.strftime('%Y/%m/%d %H:%M')}", "",
             f"近 {DOMESTIC_HOURS} 小时国内源，按主题词出现次数排序。", ""]
    for i, k in enumerate(clusters, 1):
        lines += [f"## {i}. {k['term']}", "",
                  f"出现 {k['count']} 次 · 覆盖 {k['bloggers']} 个博主 · {fmt_time(k['earliest'])[5:]} – {fmt_time(k['latest'])[5:]}", ""]
        lines += [f"- [{m['author'] or '—'}｜{short(m['title'] or '', 30)}]({m['url']})" for m in k["reps"]]
        cmd = json.dumps({"mode": "materials", "material_ids": k["material_ids"], "title": k["term"], "types": ["长文"]},
                         ensure_ascii=False)
        lines += ["", f"生文：`/generate {cmd}`", ""]
    if not clusters:
        lines += ["近 72 小时国内源没有可聚合的素材。", ""]
    return "\n".join(lines)


def job_card_domestic(ctx: Ctx) -> dict:
    """16:00 国内热点卡：直接读素材库，不写选题、不写选题登记。生文用卡上的 /generate 命令（materials 模式）。"""
    at = ctx.at
    when = at.replace(minute=0, second=0, microsecond=0)
    clusters = domestic_clusters(ctx.c, at)
    archive = safe(ctx.space.create_doc, "选题卡", f"国内热点卡｜{at.strftime('%Y/%m/%d %H:%M')}",
                   domestic_markdown(when, clusters)) if ctx.space.ready else None
    pub = None
    if ctx.board.ready:
        pub = safe(ctx.board.publish_domestic, domestic_card_html(when, clusters, DOMESTIC_HOURS),
                   f"{len(clusters)} 个热点")
    return {"clusters": [{"term": k["term"], "count": k["count"], "bloggers": k["bloggers"],
                          "material_ids": k["material_ids"]} for k in clusters],
            "archive": archive and archive[1], "url": ctx.board.url("domestic") if ctx.board.ready else None,
            "publish_status": (pub or {}).get("status")}


# ====================================================================== 生文（手动触发：/hooks/generate）

OPEN = ("待推荐", "已推荐")   # 还能确认生文的选题状态


def move_to_hold(ctx: Ctx, tid: str) -> bool:
    row = ctx.c.execute("""UPDATE topics SET status='已推荐',held_at=%s,updated_at=now()
                           WHERE id=%s AND status IN ('待推荐','已推荐') RETURNING sheet_record_id""",
                        (ctx.at, tid)).fetchone()
    if row:
        ctx.sheet_update("选题登记", row["sheet_record_id"], {"状态": "已推荐"})
    return bool(row)


def collect_confirms(ctx: Ctx) -> tuple[list[dict], list[str]]:
    """生文参数只在选题卡确认环节采集，并随稿件保存。"""
    out: list[dict] = []
    held: list[str] = []
    if ctx.board.ready:
        for a in safe(ctx.board.read_actions) or []:
            if a["act"] == "待选":
                if move_to_hold(ctx, a["tid"]):
                    held.append(a["tid"])
            else:
                out.append({k: a.get(k, "") for k in ("tid", "types", "style", "opinion", "remark")})
    return out, held


def new_topic(ctx: Ctx, title: str, mats: list[dict], origin: str = "手工") -> str:
    """手动 / 国内卡生文用的选题：给定标题 + 素材，不走聚类和去重（你点名要写的）。"""
    srcs = _sources()
    hosts, handles = _official_hosts(srcs), _official_handles(srcs)
    fh = [m for m in mats if is_first_hand(m, srcs, hosts, handles)]
    heats, mode = topics.fill_heat([max([m["heat"] for m in mats if m.get("heat") is not None], default=None)])
    latest = max((m["published_at"] for m in mats if m.get("published_at")), default=None)
    dens = max((m.get("density") or 0) for m in mats)
    sc = topics.topic_score(dens, heats[0], topics.timeliness(latest, ctx.at), mode)
    grade = topics.grade(sc)
    t = {"title": short(title.strip(), 60), "reasons": [origin] + [short(m.get("title") or "", 40) for m in mats[:2]],
         "material_ids": [m["id"] for m in mats], "cluster_key": "手动:" + topics.norm_key(title),
         "links": [topics.link_entry(m) for m in mats[:3]], "score": sc,
         "grade": "B" if not fh and grade == "A" else grade, "origin": origin,
         "primary": max(fh, key=lambda m: m.get("density") or 0) if fh else None, "media_only": not fh}
    return save_topic(ctx, t, session_of(ctx.at)[1])


def _domestic_confirms(ctx: Ctx) -> list[dict]:
    """国内热点卡上点「确认生文」的热点：按选中素材建选题（materials 式），和海外卡一起出稿。补充/要求作上下文。"""
    c = ctx.c
    out: list[dict] = []
    if not ctx.board.ready:
        return out
    for a in safe(ctx.board.read_domestic_actions) or []:
        ids = a.get("material_ids") or []
        mats = c.execute("SELECT * FROM materials WHERE id = ANY(%s) ORDER BY density DESC NULLS LAST", (ids,)).fetchall()
        if not mats:
            continue
        tid = new_topic(ctx, a.get("term") or mats[0].get("title") or ids[0], mats, origin="国内卡")
        out.append({"tid": tid, "types": a.get("types") or ["长文"], "style": "官方资讯",
                    "opinion": "", "remark": a.get("remark") or "", "record_id": ""})
    return out


def _quotes_for(c, topic: dict) -> str:
    rows = c.execute("""SELECT quotes, brand, theme FROM materials WHERE is_key AND coalesce(quotes,'')<>''
                        AND created_at > now() - interval '14 days' ORDER BY created_at DESC LIMIT 60""").fetchall()
    mats = c.execute("SELECT brand, theme FROM materials WHERE id = ANY(%s)", (topic["material_ids"] or [],)).fetchall()
    keys = {x for m in mats for x in re.split(r"[、,，]", (m["brand"] or "") + "、" + (m["theme"] or "")) if x}
    hit = [r["quotes"] for r in rows if keys & set(re.split(r"[、,，]", (r["brand"] or "") + "、" + (r["theme"] or "")))]
    return "\n".join((hit or [r["quotes"] for r in rows])[:5])


def job_generate(ctx: Ctx) -> dict:
    """活页拉取（/hooks/generate mode=card_pull，或 cf run generate）：读选题卡「确认生文」「移入待选」+ 国内热点卡「确认生文」。"""
    confirms, held = collect_confirms(ctx)
    confirms += _domestic_confirms(ctx)
    return {**run_confirms(ctx, confirms), "held": held}


def run_confirms(ctx: Ctx, confirms: list[dict]) -> dict:
    """按确认参数出稿。confirms 每项：tid/types/style/opinion/remark，via=活页 时重复提交只发提醒。"""
    c = ctx.c
    done: list[str] = []
    skipped: list[str] = []
    for cf in confirms:
        t = c.execute("SELECT * FROM topics WHERE id=%s", (cf["tid"],)).fetchone()
        if not t:
            skipped.append(f"{cf['tid']}：找不到选题")
            continue
        if t["status"] not in OPEN:
            if cf.get("record_id") is None:  # 活页按钮重复提交
                notify.add(c, "提示", f"{short(t['title'], 20)} 已是「{t['status']}」，这次确认没有重复出稿")
            continue
        types = cf["types"]
        style = cf["style"] if cf["style"] in ("官方资讯", "观点金句") else "官方资讯"
        if not types:
            ctx.sheet_update("选题登记", cf.get("record_id") or t["sheet_record_id"], {"备注": "缺生文类型"})
            if cf.get("record_id") is None:
                notify.add(c, "提示", f"{short(t['title'], 20)}：没勾生文链路，未出稿")
            skipped.append(f"{t['id']}：缺生文类型")
            continue
        if style == "观点金句" and not cf["opinion"] and any(x != "快讯" for x in types):
            c.execute("UPDATE topics SET note='缺观点' WHERE id=%s", (t["id"],))
            ctx.sheet_update("选题登记", cf.get("record_id") or t["sheet_record_id"], {"备注": "缺观点", "状态": t["status"]})
            notify.add(c, "提示", f"{short(t['title'], 20)}：选了观点金句但没写观点，未出稿")
            skipped.append(f"{t['id']}：缺观点")
            continue
        # 抢占：先改成生成中，防止重复出稿
        got = c.execute("""UPDATE topics SET status='写稿',confirmed=TRUE,updated_at=now()
                           WHERE id=%s AND status = ANY(%s) RETURNING id""",
                        (t["id"], list(OPEN))).fetchone()
        if not got:
            continue
        rid = cf.get("record_id") or t["sheet_record_id"]
        ctx.sheet_update("选题登记", rid, {"状态": "写稿"})
        t = c.execute("SELECT * FROM topics WHERE id=%s", (t["id"],)).fetchone()
        ok = 0
        for i, dtype in enumerate(x for x in ("快讯", "长文", "图文") if x in types):
            try:  # 补料只在第一篇做一次，后面几篇直接用挂上来的素材
                did = make_draft(ctx, t, dtype, "官方资讯" if dtype == "快讯" else style, cf["opinion"],
                                 cf.get("remark") or "", lookup=i == 0)
                done.append(did)
                ok += 1
            except Exception as e:
                log.exception("生成失败")
                monitor.record(c, "草稿生成", dtype, e, session=t["session"] or "", object_name=t["title"], space=ctx.space)
        status = "已出稿" if ok else "已推荐"
        c.execute("UPDATE topics SET status=%s, updated_at=now() WHERE id=%s", (status, t["id"]))
        ctx.sheet_update("选题登记", rid, {"状态": status})
        if ok:
            c.execute("UPDATE materials SET status='已用' WHERE id = ANY(%s)", (t["material_ids"] or [],))
            for m in c.execute("SELECT id,sheet_record_id FROM materials WHERE id = ANY(%s)",
                               (t["material_ids"] or [],)).fetchall():
                ctx.sheet_update("素材收集", m["sheet_record_id"], {"状态": "已用"})
    return {"drafts": done, "skipped": skipped}


# ---------------------------------------------------------------------- 全网检索（title 模式、补料共用）

WEB_SOURCES = ("gnews", "bing", "hn", "x")
SEARCH_TYPE = "检索补料"


def web_search(queries: list[str], sources: list[str] | tuple[str, ...] = ("gnews", "bing"), max_items: int = 8,
               window_hours: int | None = 72, timeout: int = 60) -> list[collect.Item]:
    """只检索、不入库（dry_run 也用它）。按链接去重；有发布时间且在窗口外的丢掉，没时间的留给抓正文补。"""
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
    """X 帖子只用接口文本；其他抓正文补时间和全文。在线程里跑，不碰数据库。"""
    if "//x.com/" in it.url:
        return it, None
    try:
        return it, fetch_article(it.url)
    except Exception as e:  # noqa: BLE001
        log.info("抓正文失败 %s：%s", it.url, e)
        return it, None


def web_collect(ctx: Ctx, queries: list[str], sources: list[str] | tuple[str, ...] = ("gnews", "bing"),
                max_items: int = 8, window_hours: int | None = 72, with_images: bool = True) -> list[dict]:
    """全网检索 → 抓正文 → 入素材库（url_norm 唯一，已有的直接复用）→ 打分 → 存腾讯文档 + 素材收集表。"""
    c = ctx.c
    items = web_search(queries, sources, max_items, window_hours)
    cutoff = now() - timedelta(hours=window_hours) if window_hours else None
    out: list[dict] = []
    fresh: list[dict] = []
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
        fresh.append(row)
    for i in range(0, len(fresh), 12):
        batch = fresh[i:i + 12]
        try:
            res = score_batch(ctx.llm, batch)
        except LLMError as e:
            log.warning("检索素材打分失败：%s", e)
            continue
        for m in batch:
            if m["id"] in res:
                apply_score(c, m, res[m["id"]])
    if fresh:
        store_library(ctx, fresh, "素材文件夹/检索", backup=False)  # 正文和图上面已经抓过
    ids = [m["id"] for m in out]
    return c.execute("SELECT * FROM materials WHERE id = ANY(%s) ORDER BY density DESC NULLS LAST", (ids,)).fetchall()


def usable(m: dict) -> bool:
    return m.get("in_scope") is not False and bool((m.get("facts") or m.get("content_md") or "").strip())


def supplement(ctx: Ctx, t: dict, known: str, ask: str) -> tuple[list[dict], list[str]]:
    """作者的观点/备注/修改建议要的内容现有事实里没有 → 全网检索补料，挂到选题上。返回（新素材, 检索词）。"""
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
    page = draft_page.page_html(d, v.get("md") or "", v.get("appendix_md") or "", official_url=_official_url(t),
                                changelog=log_items or None)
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


# ====================================================================== 改稿、定稿、推送（手动触发：/hooks/revise）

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
            sig.append((s["draft_id"], {"act": old[s["action"]], "note": s["note"],
                                        "targets": list(draft_page.DEFAULT_TARGETS), "via": "活页"}))
        rows = c.execute("""SELECT id,page_id FROM drafts WHERE page_id IS NOT NULL AND
                            (status IN ('待确认','修改中') OR (status='已定稿' AND updated_at > now() - interval '7 days'))
                            ORDER BY created_at""").fetchall()
        for d in rows:
            for a in safe(ctx.board.read_draft_actions, d["page_id"]) or []:
                sig.append((d["id"], {**a, "via": "活页"}))
    return sig


def job_revise(ctx: Ctx) -> dict:
    """拉一次草稿页按钮（/hooks/revise mode=pull）。上次改稿失败、建议还留着的稿先重试。"""
    c = ctx.c
    out: dict[str, str] = {}
    for d in c.execute("""SELECT * FROM drafts WHERE revise_note IS NOT NULL AND status IN ('待确认','修改中')
                          ORDER BY updated_at""").fetchall():
        out[d["id"]] = handle_signal(ctx, d, {"act": "改写", "note": d["revise_note"]}, retry=True)
    for did, s in collect_signals(ctx):
        d = c.execute("SELECT * FROM drafts WHERE id=%s", (did,)).fetchone()
        if d:
            out[did] = handle_signal(ctx, d, s)
    return {k: v for k, v in out.items() if v}


def handle_signal(ctx: Ctx, d: dict, s: dict, retry: bool = False) -> str:
    c = ctx.c
    act = s.get("act")
    if act == "推送":
        if d["status"] == "已定稿" and s.get("targets"):
            res = do_push(ctx, d["id"], s["targets"])
            url = publish_page(ctx, d["id"], "推送")
            state = "，".join(f"{r['target']}{r['status']}" for r in res)
            notify.add(c, "定稿", f"{short(d['title'], 24)}：{state}", url)
            return state
        return ""
    if d["status"] != "待确认" and not (retry and d["status"] == "修改中"):
        return ""  # 已定稿/已放弃/正在改：重复点击不处理
    try:
        if act == "改写":
            return do_revise(ctx, d, s.get("note") or "")
        if act == "定稿":
            return do_finalize(ctx, d, s.get("targets") or [], s.get("ver"))
        if act == "放弃":
            return do_abandon(ctx, d)
        if act == "重写":
            return do_rewrite(ctx, d)
    except Exception as e:  # noqa: BLE001
        log.exception("改稿失败")
        kept = act == "改写" and bool(s.get("note"))
        # 改写失败：建议留在 revise_note，下次拉取（/pull）自动重试，不用重新提交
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
    d = ctx.c.execute("SELECT sheet_record_id FROM drafts WHERE id=%s", (did,)).fetchone()
    row = draft_row(ctx.c, did)
    ctx.sheet_update("发文登记", d["sheet_record_id"], row)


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


def _revise_plan(ctx: Ctx, fact_base: str, bs: list[str], suggestion: str, context: str) -> dict:
    """长 JSON 偶尔解析失败：重试一次，还不行就抛出去（建议留在 revise_note 里等下次重试）。"""
    for attempt in (1, 2):
        try:
            return generate.revise_with_llm(ctx.llm, fact_base, revise.numbered(bs), [], [], suggestion, context)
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
    plan = _revise_plan(ctx, fact_base, bs, suggestion, revise_context(c, d))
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


def do_finalize(ctx: Ctx, d: dict, targets: list[str], ver: int | None = None) -> str:
    """定稿：标题改 V1.0 → 腾讯文档「发稿箱」归档 → 推送到勾选的地方 → 刷新草稿页并推送。"""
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
    doc = ctx.space.create_doc("发稿箱", name, archive)
    if not doc or not doc[0]:
        raise RuntimeError("腾讯文档成稿创建失败，稿件保持待定稿")
    c.execute("""INSERT INTO draft_versions(draft_id,version,label,md,appendix_md,fact_base,check_json)
                 VALUES(%s,%s,%s,%s,%s,%s,%s)""",
              (d["id"], v.get("version") or d["version"], draft_page.FINAL_LABEL, v.get("md"), v.get("appendix_md"),
               v.get("fact_base"), db.J(v.get("check_json") or {})))
    _set_draft(ctx, d["id"], status="已定稿", version_label=draft_page.FINAL_LABEL, title=title,
               final_doc_id=doc[0], final_url=doc[1], finalized_at=ctx.at, publish_status="未发布", expires_at=None,
               words=generate.count_words(body), image_slots=len(draft_page.SLOT_RE.findall(body)))
    res = do_push(ctx, d["id"], targets) if targets else []
    url = publish_page(ctx, d["id"], f"{draft_page.FINAL_LABEL} 定稿")
    state = "，".join(f"{r['target']}{r['status']}" for r in res) or "未推送"
    notify.add(c, "定稿", f"{draft_page.FINAL_LABEL} 已定稿：{short(title, 20)}（{state}）", url)
    return "已定稿"


def push_tdocs(ctx: Ctx, d: dict) -> str:
    """推送方式「腾讯文档」：干净正文（不带附录）写进「定稿转存」，返回文档链接。再推一次就再出一篇。"""
    c = ctx.c
    if not ctx.space.ready:
        raise RuntimeError("腾讯文档未初始化")
    v = _page_version(c, d)
    title, body = draft_page.body_of(v.get("md") or "")
    t = c.execute("SELECT title, official FROM topics WHERE id=%s", (d["topic_id"],)).fetchone()
    md = f"# {title or d['title']}\n\n{draft_page.plain_slots(body, _official_url(t)).strip()}\n"
    name = f"{ymd(d['created_at'])}-{topics.short_name((t or {}).get('title') or title or '')}-{d['dtype']}"
    doc = ctx.space.create_doc("定稿转存", name, md)
    if not doc or not doc[1]:
        raise RuntimeError("腾讯文档创建失败")
    return doc[1]


# 推送方式：名字 → 实现（返回推送后的链接）。接入新方式：这里加一项，draft_page.PUSH_TARGETS 加上名字。
PUSHERS: dict[str, Callable[[Ctx, dict], str]] = {"腾讯文档": push_tdocs}


def do_push(ctx: Ctx, did: str, targets: list[str]) -> list[dict]:
    """推送到各个地方，结果记在 drafts.pushes。"""
    c = ctx.c
    out = []
    for tgt in targets:
        fn = PUSHERS.get(tgt)
        d = c.execute("SELECT * FROM drafts WHERE id=%s", (did,)).fetchone()
        rec: dict[str, Any] = {"target": tgt, "at": fmt_time(now())}
        if not fn:
            rec.update(status="失败", error="还没接入")
        else:
            try:
                rec.update(status="已推送", url=fn(ctx, d))
            except Exception as e:  # noqa: BLE001
                log.exception("推送失败")
                rec.update(status="失败", error=f"{type(e).__name__}: {str(e)[:60]}")
        pushes = [p for p in (d["pushes"] or []) if p.get("target") != tgt] + [rec]
        _set_draft(ctx, did, pushes=pushes)
        if rec["status"] == "失败":
            monitor.record(c, "定稿转存", f"推送{tgt}", rec.get("error") or "推送失败",
                           object_name=d["title"] or did, object_url=d["final_url"] or "", space=ctx.space)
        out.append(rec)
    return out


def do_abandon(ctx: Ctx, d: dict) -> str:
    _set_draft(ctx, d["id"], status="已放弃", note="你点了放弃")
    publish_page(ctx, d["id"], "已放弃", quiet=True)
    if d["page_id"] and ctx.board.ready:
        safe(ctx.board.forget_draft, d["page_id"])
    notify.add(ctx.c, "提示", f"已放弃：{short(d['title'], 24)}", d["page_url"])
    return "已放弃"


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


# ====================================================================== WF-02 手工补全

REF_MARK = "【选题参考】"


def job_inbox(ctx: Ctx) -> dict:
    """活页「收素材」的提交（来源类型「手工录入」）：
    每个链接一条素材，原文全文存「素材文件夹/手工」，AI 分析（关键词、品牌、事实、观点）+ 热度，登记素材收集表；
    没有链接的整段文字也存成一条。勾了「选题参考」的出一个选题直接进待选（下一张选题卡第三区）。结果推到改稿台。"""
    if not ctx.board.ready:
        return {}
    c = ctx.c
    done, failed, held = [], [], []
    for s in safe(ctx.board.read_inbox) or []:
        items = [(u, s["rest"]) for u in s["urls"]] or [("", s["text"])]
        for url, text in items:
            v = {"原文链接": url, "发布人": "", "备注": text, "标题": ""}
            label = short(url or text, 30)
            ex = None
            if url and (u := normalize_url(url)):
                ex = c.execute("SELECT * FROM materials WHERE url_norm=%s", (u,)).fetchone()
            if ex and ex["stage"] == "library":
                msg = f"已在素材库里：{short(ex['title'], 24)}（{ex['id']}）"
                if s["ref"]:
                    tid, how = hold_material(ctx, ex)
                    msg += f"，{how}"
                    if tid and how.startswith("已"):
                        held.append(tid)
                notify.add(c, "素材", msg, ex.get("doc_url") or ex["url"])
                continue
            try:
                if ex:  # 订阅采到过但没过线：你点名要的，直接入库
                    c.execute("UPDATE materials SET stage='library', source_type=%s WHERE id=%s", (INBOX_TYPE, ex["id"]))
                    m = c.execute("SELECT * FROM materials WHERE id=%s", (ex["id"],)).fetchone()
                    if m["density"] is None and (res := score_batch(ctx.llm, [m])).get(m["id"]):
                        apply_score(c, m, res[m["id"]])
                else:
                    mid = db.next_id(c, "S" + ymd(ctx.at), 3, "materials")
                    m = (_manual_link(ctx, mid, v, INBOX_TYPE) if url else _manual_text(ctx, mid, v, INBOX_TYPE))
            except Exception as e:
                monitor.record(c, "订阅采集", "活页收素材", e, object_name=label, object_url=url, space=ctx.space)
                m = f"抓取失败：{type(e).__name__}"
            if isinstance(m, str):
                failed.append(label)
                if m.startswith("缺发布时间") and ctx.space.sheets_ok:
                    ctx.sheet_add("素材收集", {"原文链接": url, "来源类型": INBOX_TYPE, "状态": "待补全",
                                             "重点素材": s["key"],
                                             "备注": (REF_MARK if s["ref"] else "") + "抓不到发布时间：填上「发布时间」"
                                                     "（YYYY-MM-DD HH:MM），状态改回「待补全」"})
                    m = "抓不到发布时间，已放进素材收集表，补上时间即可"
                notify.add(c, "提示", f"素材没存上：{m[:34]}｜{label}", ctx.space.sheet_url("素材收集") or url or None)
                continue
            c.execute("UPDATE materials SET is_key=%s, note=%s WHERE id=%s",
                      (s["key"] or bool(m.get("quotes")), (text if url else "") or None, m["id"]))
            m = _finish_manual(ctx, m["id"])
            done.append(m["id"])
            msg = f"已入素材库：{short(m['title'], 24)}（密度 {m['density'] or 0:g}）"
            if s["ref"]:
                tid, how = hold_material(ctx, m)
                msg += f"，{how}"
                if tid and how.startswith("已"):
                    held.append(tid)
            notify.add(c, "素材", msg, m.get("doc_url") or m.get("url"))
    return {"done": done, "failed": failed, "held": held}


def _finish_manual(ctx: Ctx, mid: str, folder: str = "素材文件夹/手工") -> dict:
    """手工素材入库的后半段：热度 → 全文存腾讯文档 + 本地备份 → 素材收集表。"""
    c = ctx.c
    m = c.execute("SELECT * FROM materials WHERE id=%s", (mid,)).fetchone()
    safe(manual_heat, ctx, m)
    m = c.execute("SELECT * FROM materials WHERE id=%s", (mid,)).fetchone()
    store_library(ctx, [m], folder)
    return c.execute("SELECT * FROM materials WHERE id=%s", (mid,)).fetchone()


def job_manual(ctx: Ctx) -> dict:
    c = ctx.c
    done, failed = [], []
    inbox = job_inbox(ctx)
    if not ctx.space.sheets_ok:
        return {"inbox": inbox, "skipped": "素材收集表未初始化"}
    for r in safe(ctx.space.list_records, "素材收集") or []:
        v = r["values"]
        if first(v.get("状态")) != "待补全":
            continue
        kind = first(v.get("来源类型")) or ("链接入表" if v.get("原文链接") else "手工转存")
        ref = REF_MARK in (v.get("备注") or "")
        mid = db.next_id(c, "S" + ymd(ctx.at), 3, "materials")
        try:
            if kind == "链接入表" or (kind == INBOX_TYPE and v.get("原文链接")):
                m = _manual_link(ctx, mid, v, kind)
            else:
                m = _manual_text(ctx, mid, v, kind if kind == INBOX_TYPE else "手工转存")
        except Exception as e:
            ctx.sheet_update("素材收集", r["record_id"], {"状态": "失效", "备注": v.get("备注") or ""})
            monitor.record(c, "订阅采集", "手工链接入库", e, object_name=v.get("标题") or v.get("原文链接") or "",
                           object_url=v.get("原文链接") or "", space=ctx.space)
            failed.append(r["record_id"])
            continue
        if isinstance(m, str):
            ctx.sheet_update("素材收集", r["record_id"], {"状态": "失效", "备注": v.get("备注") or ""})
            monitor.record(c, "订阅采集", "手工素材入库", m, object_name=v.get("标题") or v.get("原文链接") or "",
                           object_url=v.get("原文链接") or "", space=ctx.space)
            failed.append(r["record_id"])
            continue
        c.execute("UPDATE materials SET sheet_record_id=%s WHERE id=%s", (r["record_id"], m["id"]))
        m = _finish_manual(ctx, m["id"])
        if ref:
            hold_material(ctx, m)
            m = c.execute("SELECT * FROM materials WHERE id=%s", (m["id"],)).fetchone()
        row = material_row(m)
        row["来源类型"] = kind
        ctx.sheet_update("素材收集", r["record_id"], row)
        done.append(m["id"])
    return {"inbox": inbox, "done": done, "failed": len(failed)}


def _manual_link(ctx: Ctx, mid: str, v: dict, kind: str = "链接入表") -> dict | str:
    c = ctx.c
    url = normalize_url(v.get("原文链接") or "")
    if not url:
        return "链接无效（短链或跳转链接请换成原文链接）"
    if (ex := c.execute("SELECT id FROM materials WHERE url_norm=%s", (url,)).fetchone()):
        return f"重复：已有 {ex['id']}"
    art = fetch_article(url)
    pub = art.published_at
    if not pub and (v.get("发布时间") or "").strip():
        try:
            pub = datetime.strptime(v["发布时间"].strip()[:16], "%Y-%m-%d %H:%M").replace(tzinfo=config.TZ)
        except ValueError:
            pass
    if not pub:
        return "缺发布时间：请在「发布时间」填 YYYY-MM-DD HH:MM，再把状态改回待补全"
    author = art.author or (v.get("发布人") or "").strip() or art.site or platform_of(url)
    c.execute("""INSERT INTO materials(id,stage,source_id,source_type,layer,url,url_norm,platform,author,published_at,
                 date_only,title,summary,content_md,status,session,is_key)
                 VALUES(%s,'library','manual',%s,'MANUAL',%s,%s,%s,%s,%s,%s,%s,%s,%s,'候选',%s,TRUE)""",
              (mid, kind, url, url, platform_of(url), author, pub, art.date_only, art.title, (art.text_md or "")[:300],
               art.text_md, session_of(ctx.at)[1]))
    m = c.execute("SELECT * FROM materials WHERE id=%s", (mid,)).fetchone()
    res = score_batch(ctx.llm, [m])
    if mid in res:
        apply_score(c, m, res[mid])
    return m


def _manual_text(ctx: Ctx, mid: str, v: dict, kind: str = "手工转存") -> dict | str:
    c = ctx.c
    text = (v.get("备注") or "").replace(REF_MARK, "").strip()
    if not text:
        return "手工转存需要把内容贴在「备注」里"
    c.execute("""INSERT INTO materials(id,stage,source_id,source_type,layer,platform,author,published_at,title,summary,
                 content_md,status,session,is_key) VALUES(%s,'library','manual',%s,'MANUAL','手工',%s,%s,%s,%s,%s,
                 '候选',%s,TRUE)""",
              (mid, kind, (v.get("发布人") or "我").strip(), now(), short(v.get("标题") or text.split("\n")[0], 40),
               text[:300], text, session_of(ctx.at)[1]))
    m = c.execute("SELECT * FROM materials WHERE id=%s", (mid,)).fetchone()
    res = score_batch(ctx.llm, [m])
    if mid in res:
        apply_score(c, m, res[mid])
    return m


# ====================================================================== WF-07 清理

def job_cleanup(ctx: Ctx) -> dict:
    c = ctx.c
    out: dict[str, Any] = {}
    out["versions_deleted"] = c.execute(
        """DELETE FROM draft_versions v WHERE v.created_at < now() - interval '72 hours'
           AND v.label NOT IN ('定稿','V1.0')
           AND (v.change_log IS NULL OR v.created_at < now() - interval '8 days')
           AND v.id <> (SELECT id FROM draft_versions x WHERE x.draft_id=v.draft_id AND x.label <> 'V1.0'
                        ORDER BY version DESC,id DESC LIMIT 1)""").rowcount
    stale = c.execute("""UPDATE topics SET status='作废',updated_at=now()
                         WHERE status IN ('待推荐','已推荐') AND low_score_since < now() - interval '14 days'
                         RETURNING id,sheet_record_id""").fetchall()
    for t in stale:
        c.execute("UPDATE materials SET topic_id=NULL,status='丢弃' WHERE topic_id=%s", (t["id"],))
        ctx.sheet_update("选题登记", t["sheet_record_id"], {"状态": "作废"})
    out["topics_expired"] = len(stale)
    old = c.execute("""SELECT id,sheet_record_id FROM materials WHERE created_at < now() - interval '7 days'
                       AND (stage IN ('staged','dropped') OR (status='丢弃' AND topic_id IS NULL))""").fetchall()
    deletable = [m["id"] for m in old if not m["sheet_record_id"]]
    remote = [m for m in old if m["sheet_record_id"]]
    if remote and ctx.space.sheets_ok:
        try:
            ctx.space.delete_records("素材收集", [m["sheet_record_id"] for m in remote])
            deletable += [m["id"] for m in remote]
        except Exception as e:
            monitor.record(c, "订阅采集", "清理丢弃素材", e, session="7天清理", space=ctx.space)
    if deletable:
        c.execute("DELETE FROM materials WHERE id = ANY(%s)", (deletable,))
    out["staged_deleted"] = len(deletable)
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


def job_writing_review(ctx: Ctx) -> dict:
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

def job_setup(ctx: Ctx) -> dict:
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


def job_selftest(ctx: Ctx) -> dict:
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


def job_test_push(ctx: Ctx) -> dict:
    notify.add(ctx.c, "测试", "测试提醒：内容工厂已接通服务号", ctx.board.url("desk"))
    return {"queued": True}


JOBS: dict[str, Callable[..., dict]] = {
    "collect": job_collect, "process": job_process, "card": job_card, "card_domestic": job_card_domestic,
    "manual": job_manual, "generate": job_generate, "revise": job_revise, "cleanup": job_cleanup, "setup": job_setup,
    "selftest": job_selftest, "test_push": job_test_push, "writing_review": job_writing_review,
}
