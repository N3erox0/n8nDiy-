"""手动入口（不定时）：POST /hooks/generate 生文、POST /hooks/revise 改稿 / 插图 / 拉草稿页按钮。

活页按钮写不到 worker（表单只能 POST 到活页站内），所以活页的「确认生文」「改稿」按钮只是记下来，
在 OpenClaw 发 /pull（mode=card_pull / pull）才处理；不拉就不跑。契约见 TRIGGER_CONTRACT.md。
"""
from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from . import db, draft_page, jobs
from .jobs import OPEN, Ctx, new_topic

DTYPES = ("快讯", "长文", "图文")
SEARCH_SOURCES = {"gnews", "bing", "hn", "x", "rsshub", "official"}   # rsshub / official 没有通用关键词检索，收下但跳过


class HookError(Exception):
    """调用方能看懂的错误：code 见 TRIGGER_CONTRACT.md §5。"""

    def __init__(self, code: str, message: str, http: int = 400):
        super().__init__(f"{code}: {message}")
        self.code, self.message, self.http = code, message, http


class CollectOpts(BaseModel):
    query: str | None = Field(None, max_length=200)
    max_items: int = Field(8, ge=1, le=20)
    sources: list[str] = Field(default_factory=lambda: ["gnews", "bing"])
    window_hours: int = Field(72, ge=1, le=72)
    with_images: bool = True

    @field_validator("sources")
    @classmethod
    def _sources(cls, v: list[str]) -> list[str]:
        bad = [s for s in v if s not in SEARCH_SOURCES]
        if bad:
            raise ValueError(f"不支持的检索源：{bad}，可选 {sorted(SEARCH_SOURCES)}")
        return list(dict.fromkeys(v))


class GenerateRequest(BaseModel):
    request_id: str | None = Field(None, max_length=80)
    source: Literal["openclaw", "livepage", "api"] = "api"
    mode: Literal["topic", "materials", "title", "card_pull"]
    topic_id: str | None = None
    material_ids: list[str] = Field(default_factory=list, max_length=20)
    title: str | None = Field(None, max_length=120)
    types: list[Literal["快讯", "长文", "图文"]] = Field(default_factory=lambda: ["长文"], min_length=1, max_length=3)
    style: Literal["官方资讯", "观点金句"] = "官方资讯"
    opinion: str = Field("", max_length=1000)
    remark: str = Field("", max_length=1000)
    collect: CollectOpts = Field(default_factory=CollectOpts)
    dry_run: bool = False

    @model_validator(mode="after")
    def _need(self) -> "GenerateRequest":
        if self.mode == "topic" and not self.topic_id:
            raise ValueError("mode=topic 要填 topic_id")
        if self.mode == "materials" and not self.material_ids:
            raise ValueError("mode=materials 要填 material_ids")
        if self.mode == "title" and not (self.title or "").strip():
            raise ValueError("mode=title 要填 title")
        self.types = list(dict.fromkeys(self.types))
        return self


class ImageSlot(BaseModel):
    slot: int = Field(ge=1, le=20)
    url: str = Field(max_length=1000)
    caption: str = Field("", max_length=60)

    @field_validator("url")
    @classmethod
    def _url(cls, v: str) -> str:
        if not re.match(r"^https?://\S+$", v):
            raise ValueError("图片链接要是 http(s) 地址")
        return v


class ReviseRequest(BaseModel):
    request_id: str | None = Field(None, max_length=80)
    source: Literal["openclaw", "livepage", "api"] = "api"
    mode: Literal["pull", "draft"] | None = None      # 不填：有 draft_id 就是 draft，没有就是 pull
    draft_id: str | None = Field(None, max_length=60)
    suggestion: str = Field("", max_length=2000)
    images: list[ImageSlot] = Field(default_factory=list, max_length=9)

    @model_validator(mode="after")
    def _need(self) -> "ReviseRequest":
        self.mode = self.mode or ("draft" if self.draft_id else "pull")
        if self.mode == "draft":
            if not self.draft_id:
                raise ValueError("mode=draft 要填 draft_id")
            if not self.suggestion.strip() and not self.images:
                raise ValueError("suggestion 和 images 至少填一个")
        return self


# ---------------------------------------------------------------------- 生文

def _check_opinion(r: GenerateRequest) -> None:
    if r.style == "观点金句" and not r.opinion.strip() and any(x != "快讯" for x in r.types):
        raise HookError("MISSING_OPINION", "选了观点金句，长文/图文要写 opinion")


def _drafts_info(c, ids: list[str]) -> list[dict]:
    if not ids:
        return []
    rows = {d["id"]: d for d in c.execute("SELECT id,dtype,version_label,page_url,title FROM drafts WHERE id = ANY(%s)",
                                          (ids,)).fetchall()}
    return [{"id": i, "dtype": rows[i]["dtype"], "version": rows[i]["version_label"], "title": rows[i]["title"],
             "url": rows[i]["page_url"]} for i in ids if i in rows]


def _confirm(ctx: Ctx, tid: str, r: GenerateRequest) -> dict:
    res = jobs.run_confirms(ctx, [{"tid": tid, "types": r.types, "style": r.style, "opinion": r.opinion,
                                   "remark": r.remark, "record_id": ""}])
    if not res["drafts"]:
        raise HookError("LLM_FAILED", "；".join(res["skipped"]) or "生成失败，详见失败监控表", 500)
    return res


def hook_generate(ctx: Ctx, **req: Any) -> dict:
    r = GenerateRequest.model_validate({k: v for k, v in req.items() if k != "at"})
    c = ctx.c
    out: dict[str, Any] = {"mode": r.mode, "topic_id": None, "material_ids": [], "drafts": [], "skipped": []}
    if r.mode == "card_pull":
        if r.dry_run:
            return out | {"note": "dry_run 不读活页（读了游标就前移，按钮会被消费掉）"}
        res = jobs.job_generate(ctx)
        return out | {"drafts": _drafts_info(c, res["drafts"]), "skipped": res["skipped"], "held": res["held"]}
    _check_opinion(r)

    if r.mode == "topic":
        t = c.execute("SELECT * FROM topics WHERE id=%s", (r.topic_id,)).fetchone()
        if not t:
            raise HookError("TOPIC_NOT_FOUND", f"选题 {r.topic_id} 不存在", 404)
        if t["status"] not in OPEN:
            raise HookError("TOPIC_NOT_OPEN", f"选题 {t['id']} 已是「{t['status']}」，不能再生文", 409)
        out.update(topic_id=t["id"], material_ids=t["material_ids"] or [])
        if r.dry_run:
            return out | {"title": t["title"], "note": "dry_run：校验通过，未生文"}
        res = _confirm(ctx, t["id"], r)
        return out | {"drafts": _drafts_info(c, res["drafts"]), "skipped": res["skipped"]}

    if r.mode == "materials":
        ids = list(dict.fromkeys(r.material_ids))
        rows = {m["id"]: m for m in c.execute("SELECT * FROM materials WHERE id = ANY(%s)", (ids,)).fetchall()}
        missing = [i for i in ids if i not in rows]
        if missing:
            raise HookError("MATERIAL_NOT_FOUND", f"素材不存在：{', '.join(missing)}", 404)
        mats = [rows[i] for i in ids]
        title = (r.title or "").strip() or mats[0].get("title") or ids[0]
        out["material_ids"] = ids
        if r.dry_run:
            return out | {"title": title, "note": "dry_run：校验通过，未建选题、未生文"}
    else:  # title：全网检索 → 入库 → 建选题 → 生文
        q = (r.collect.query or r.title or "").strip()
        srcs = [s for s in r.collect.sources if s in jobs.WEB_SOURCES]
        ignored = [s for s in r.collect.sources if s not in jobs.WEB_SOURCES]
        if ignored:
            out["skipped"].append(f"检索源 {'、'.join(ignored)} 没有通用关键词检索，已跳过")
        if not srcs:
            raise HookError("BAD_REQUEST", "collect.sources 至少要有 gnews / bing / hn / x 之一")
        if r.dry_run:
            items = jobs.web_search([q], srcs, r.collect.max_items, r.collect.window_hours)
            if not items:
                raise HookError("COLLECT_EMPTY", f"「{q}」近 {r.collect.window_hours} 小时没检索到结果", 422)
            return out | {"query": q, "note": "dry_run：只检索，未入库、未生文",
                          "results": [{"title": it.title, "url": it.url, "author": it.author,
                                       "published_at": it.published_at.isoformat() if it.published_at else None}
                                      for it in items]}
        mats = [m for m in jobs.web_collect(ctx, [q], srcs, r.collect.max_items, r.collect.window_hours,
                                            r.collect.with_images) if jobs.usable(m)]
        if not mats:
            raise HookError("COLLECT_EMPTY", f"「{q}」近 {r.collect.window_hours} 小时没收集到可用素材", 422)
        title = r.title.strip()
        out.update(material_ids=[m["id"] for m in mats], query=q)
    tid = new_topic(ctx, title, mats)
    out["topic_id"] = tid
    res = _confirm(ctx, tid, r)
    return out | {"drafts": _drafts_info(c, res["drafts"]), "skipped": out["skipped"] + res["skipped"]}


# ---------------------------------------------------------------------- 改稿 / 插图

def insert_images(ctx: Ctx, d: dict, images: list[ImageSlot]) -> str:
    """把配图位【配图N｜…】换成图片，出下一版（不调大模型）。"""
    c = ctx.c
    if d["version"] >= draft_page.MAX_VERSION:
        raise HookError("VERSION_LIMIT", f"已改到 {draft_page.version_label(d['version'])}，请重写一篇", 409)
    prev = jobs._latest_version(c, d["id"])
    md = prev.get("md") or ""
    want = {im.slot: im for im in images}
    done: list[int] = []

    def sub(m: re.Match) -> str:
        im = want.get(int(m.group(1)))
        if not im:
            return m.group(0)
        done.append(im.slot)
        return f"![{im.caption or m.group(2).strip() or '配图'}]({im.url})"

    md = draft_page.SLOT_RE.sub(sub, md)
    miss = sorted(set(want) - set(done))
    if not done:
        raise HookError("SLOT_NOT_FOUND", f"稿子里没有配图位 {miss}", 400)
    ver = d["version"] + 1
    label = draft_page.version_label(ver)
    log_items = [{"status": "插图", "what": f"配图{s} 已插入"} for s in sorted(done)]
    c.execute("""INSERT INTO draft_versions(draft_id,version,label,md,appendix_md,fact_base,check_json,change_log)
                 VALUES(%s,%s,%s,%s,%s,%s,%s,%s)""",
              (d["id"], ver, label, md, prev.get("appendix_md"), prev.get("fact_base"),
               db.J(prev.get("check_json") or {}), db.J(log_items)))
    body = draft_page.body_of(md)[1]
    jobs._set_draft(ctx, d["id"], version=ver, version_label=label,
                    image_slots=len(draft_page.SLOT_RE.findall(body)))
    jobs.publish_page(ctx, d["id"], f"{label} 已插图")
    return label + (f"（配图位 {miss} 没找到）" if miss else "")


def hook_revise(ctx: Ctx, **req: Any) -> dict:
    r = ReviseRequest.model_validate({k: v for k, v in req.items() if k != "at"})
    c = ctx.c
    if r.mode == "pull":
        return {"mode": "pull", "results": jobs.job_revise(ctx)}
    d = c.execute("SELECT * FROM drafts WHERE id=%s", (r.draft_id,)).fetchone()
    if not d:
        raise HookError("DRAFT_NOT_FOUND", f"稿件 {r.draft_id} 不存在", 404)
    if d["status"] != "待确认":
        raise HookError("DRAFT_NOT_OPEN", f"稿件 {d['id']} 是「{d['status']}」，不能改", 409)
    out: dict[str, Any] = {"mode": "draft", "draft_id": d["id"]}
    if r.images:
        out["images"] = insert_images(ctx, d, r.images)
        d = c.execute("SELECT * FROM drafts WHERE id=%s", (d["id"],)).fetchone()
    if r.suggestion.strip():
        res = jobs.handle_signal(ctx, d, {"act": "改写", "note": r.suggestion.strip()})
        if res.startswith("失败"):
            raise HookError("LLM_FAILED", f"改稿失败（{res}），建议已保留，发 /pull 会自动重试", 500)
        out["revise"] = res
    out["draft"] = (_drafts_info(c, [d["id"]]) or [None])[0]
    return out
