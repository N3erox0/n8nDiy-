"""手动入口（不定时）：POST /hooks/generate 处理选题卡勾选、POST /hooks/revise 改稿 / 定稿 / 拉草稿页按钮。

活页按钮写不到 worker（表单只能 POST 到活页站内），所以活页的「勾选」「改稿」按钮只是记下来，
在 OpenClaw 发 /pull（mode=card_pull / pull）才处理；不拉就不跑。
"""
from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from . import db, draft_page, jobs
from .jobs import Ctx


class HookError(Exception):
    """调用方能看懂的错误。"""

    def __init__(self, code: str, message: str, http: int = 400):
        super().__init__(f"{code}: {message}")
        self.code, self.message, self.http = code, message, http


class GenerateRequest(BaseModel):
    request_id: str | None = Field(None, max_length=80)
    source: Literal["openclaw", "livepage", "api"] = "api"
    mode: Literal["card_pull"] = "card_pull"
    dry_run: bool = False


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


def _drafts_info(c, ids: list[str]) -> list[dict]:
    if not ids:
        return []
    rows = {d["id"]: d for d in c.execute("SELECT id,dtype,version_label,page_url,title FROM drafts WHERE id = ANY(%s)",
                                          (ids,)).fetchall()}
    return [{"id": i, "dtype": rows[i]["dtype"], "version": rows[i]["version_label"], "title": rows[i]["title"],
             "url": rows[i]["page_url"]} for i in ids if i in rows]


def hook_generate(ctx: Ctx, **req: Any) -> dict:
    r = GenerateRequest.model_validate({k: v for k, v in req.items() if k != "at"})
    c = ctx.c
    if r.dry_run:
        return {"mode": r.mode, "note": "dry_run 不读活页（读了游标就前移，按钮会被消费掉）"}
    res = jobs.job_generate(ctx)
    return {"mode": r.mode, "drafts": _drafts_info(c, res["drafts"]), "skipped": res["skipped"]}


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
