"""worker HTTP 入口。

定时：n8n 调 POST /jobs/<name>，任务在后台线程跑，立即返回。
手动：POST /hooks/generate、/hooks/revise（活页 / OpenClaw / cf 命令），默认等结果返回；request_id 幂等。

鉴权：请求头 X-Worker-Token 必须等于环境变量 WORKER_TOKEN。
同名任务不并发（Postgres advisory lock）；重复触发时返回 busy。
"""
from __future__ import annotations

import logging
import os
import threading
import time
import traceback
import uuid
from datetime import datetime
from typing import Any, Callable

from fastapi import Body, Depends, FastAPI, Header, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ValidationError

from . import config, db, monitor, notify
from .clients.deepseek import LLMError
from .hooks import GenerateRequest, HookError, ReviseRequest, hook_generate, hook_revise
from .jobs import JOBS, Ctx
from .util import now

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("worker")
app = FastAPI(title="cf-worker", version="1.0")

QUIET_ERRORS = {"collect"}  # 采集里个别源失败不算任务失败，汇总进选题卡统计行


def auth(x_worker_token: str | None = Header(default=None)) -> None:
    want = os.environ.get("WORKER_TOKEN", "")
    if not want:
        raise HTTPException(503, "WORKER_TOKEN 未配置，拒绝所有请求")
    if x_worker_token != want:
        raise HTTPException(401, "bad token")


@app.on_event("startup")
def _startup() -> None:
    db.init_schema()


def _parse_at(at: str | None) -> datetime | None:
    if not at:
        return None
    t = datetime.fromisoformat(at)
    return t if t.tzinfo else t.replace(tzinfo=config.TZ)


def run_job(name: str, params: dict[str, Any], at: datetime | None = None,
            fn: Callable[..., dict] | None = None) -> dict:
    """在当前线程跑一个任务（拿锁 → 记 job_runs → 跑 → 刷提醒 → 放锁）。fn 不传就用 JOBS[name]。"""
    lock = db.connect()
    c = db.connect()
    lock_name = f"job:{name}" + (f":{params['group']}" if params.get("group") else "")
    try:
        if not db.try_lock(lock, lock_name):
            return {"busy": True, "job": name}
        rid = c.execute("INSERT INTO job_runs(job, params) VALUES(%s,%s) RETURNING id",
                        (name, db.J({**params, "at": at.isoformat() if at else None}))).fetchone()["id"]
        ctx = Ctx(c, at)
        try:
            summary = (fn or JOBS[name])(ctx, **params)
            c.execute("UPDATE job_runs SET ok=TRUE, summary=%s, finished_at=now() WHERE id=%s",
                      (db.J(summary), rid))
            result = {"ok": True, "run_id": rid, "summary": summary}
        except HookError as e:  # 调用方的问题（参数、状态），不进失败监控
            c.execute("UPDATE job_runs SET ok=FALSE, error=%s, finished_at=now() WHERE id=%s", (str(e)[:500], rid))
            result = {"ok": False, "run_id": rid, "error": e.message, "code": e.code, "http": e.http}
        except Exception as e:  # noqa: BLE001
            log.exception("任务 %s 失败", name)
            err = f"{type(e).__name__}: {e}"[:500]
            c.execute("UPDATE job_runs SET ok=FALSE, error=%s, finished_at=now() WHERE id=%s",
                      (err + "\n" + traceback.format_exc()[-1500:], rid))
            prev = c.execute("SELECT error FROM job_runs WHERE job=%s AND id<%s ORDER BY id DESC LIMIT 1",
                             (name, rid)).fetchone()
            if not (prev and (prev["error"] or "").startswith(err[:80])):
                category = {"collect": "订阅采集", "card": "活页推送", "card_domestic": "活页推送",
                            "test_push": "活页推送", "revise": "定稿转存"}.get(name, "草稿生成")
                monitor.record(c, category, f"任务 {name}", err, session=str(at or ""), space=ctx.space)
            result = {"ok": False, "run_id": rid, "error": err, "http": 500,
                      "code": "LLM_FAILED" if isinstance(e, LLMError) else "INTERNAL"}
        try:
            monitor.flush(c, ctx.space)
        except Exception as e:
            log.warning("失败监控补写失败：%s", e)
        try:
            notify.flush(c, ctx.board if ctx._board else None)
        except Exception as e:  # noqa: BLE001
            log.warning("提醒推送失败：%s", e)
        return result
    finally:
        try:
            db.unlock(lock, lock_name)
        finally:
            lock.close()
            c.close()


@app.get("/health")
def health() -> dict:
    return {"ok": True, "time": now().isoformat()}


@app.get("/status", dependencies=[Depends(auth)])
def status() -> dict:
    with db.conn() as c:
        runs = c.execute("SELECT DISTINCT ON (job) job, ok, error, started_at, finished_at, summary FROM job_runs "
                         "ORDER BY job, id DESC").fetchall()
        layout = db.kv_get(c, "tdocs_layout", {}) or {}
        lp = db.kv_get(c, "lp_layout", {}) or {}
    return {"secrets": config.secrets_status(),
            "tdocs": {"space_id": layout.get("space_id"), "sheets_ok": layout.get("sheets_ok"),
                      "sheets": {k: v.get("url") for k, v in (layout.get("sheets") or {}).items()}},
            "livepage": {k: (lp.get(k) or {}).get("url") for k in ("card", "domestic", "report", "desk", "inbox")},
            "last_runs": {r["job"]: {"ok": r["ok"], "at": r["started_at"].isoformat(),
                                     "error": (r["error"] or "")[:200] or None} for r in runs}}


@app.post("/jobs/{name}", dependencies=[Depends(auth)])
def start_job(name: str, group: str | None = Query(None), at: str | None = Query(None),
              wait: bool = Query(False)) -> dict:
    if name not in JOBS:
        raise HTTPException(404, f"unknown job {name}")
    params: dict[str, Any] = {}
    if name == "collect":
        params["group"] = group or "G1"
    t_at = _parse_at(at)
    if wait:
        return run_job(name, params, t_at)
    threading.Thread(target=run_job, args=(name, params, t_at), daemon=True, name=f"job-{name}").start()
    return {"started": True, "job": name, **params}


@app.get("/jobs/runs/{run_id}", dependencies=[Depends(auth)])
def job_run(run_id: int) -> dict:
    with db.conn() as c:
        r = c.execute("SELECT * FROM job_runs WHERE id=%s", (run_id,)).fetchone()
    if not r:
        raise HTTPException(404)
    return {k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in r.items()}


# ---------------------------------------------------------------------- 手动入口

def _fail(status: int, request_id: str | None, code: str, message: str, **extra: Any) -> JSONResponse:
    return JSONResponse(status_code=status, content={"ok": False, "request_id": request_id, **extra,
                                                     "error": {"code": code, "message": message}})


def _previous(job: str, request_id: str) -> dict | None:
    with db.conn() as c:
        return c.execute("""SELECT id, ok, summary, error, finished_at FROM job_runs
                            WHERE job=%s AND params->>'request_id'=%s ORDER BY id DESC LIMIT 1""",
                         (job, request_id)).fetchone()


def _hook(job: str, model: type[BaseModel], fn: Callable[..., dict], body: dict, wait: bool) -> Any:
    """校验 → 幂等（同一 request_id 成功过就回放）→ 跑（锁名跟 /jobs/<job> 共用，活页按钮不会被读两次）。"""
    rid = str(body.get("request_id") or "") or None
    try:
        req = model.model_validate(body)
    except ValidationError as e:
        msg = "；".join(f"{'.'.join(map(str, x['loc'])) or '请求'}：{x['msg']}" for x in e.errors()[:5])
        return _fail(400, rid, "BAD_REQUEST", msg)
    params = req.model_dump(mode="json")
    params["request_id"] = rid = req.request_id or f"auto-{uuid.uuid4().hex[:12]}"
    prev = _previous(job, rid)
    if prev and prev["ok"]:
        return {"ok": True, "request_id": rid, "run_id": prev["id"], "replayed": True, **(prev["summary"] or {})}
    if prev and prev["finished_at"] is None:
        return _fail(409, rid, "BUSY", "同一个 request_id 正在执行", run_id=prev["id"])
    if not wait:
        threading.Thread(target=run_job, args=(job, params, None, fn), daemon=True, name=f"hook-{job}").start()
        return {"ok": True, "started": True, "request_id": rid, "result_url": f"/hooks/requests/{rid}?job={job}"}
    t0 = time.monotonic()
    res = run_job(job, params, None, fn)
    if res.get("busy"):
        return _fail(409, rid, "BUSY", "同类任务正在执行，稍后再试")
    elapsed = int((time.monotonic() - t0) * 1000)
    if not res["ok"]:
        return _fail(res.get("http") or 500, rid, res.get("code") or "INTERNAL", res["error"], run_id=res["run_id"],
                     elapsed_ms=elapsed)
    return {"ok": True, "request_id": rid, "run_id": res["run_id"], **res["summary"], "elapsed_ms": elapsed}


@app.post("/hooks/generate", dependencies=[Depends(auth)])
def generate_hook(body: dict = Body(...), wait: bool = Query(True)) -> Any:
    return _hook("generate", GenerateRequest, hook_generate, body, wait)


@app.post("/hooks/revise", dependencies=[Depends(auth)])
def revise_hook(body: dict = Body(...), wait: bool = Query(True)) -> Any:
    return _hook("revise", ReviseRequest, hook_revise, body, wait)


@app.get("/hooks/requests/{request_id}", dependencies=[Depends(auth)])
def hook_result(request_id: str, job: str = Query("generate")) -> Any:
    r = _previous(job, request_id)
    if not r:
        raise HTTPException(404)
    if r["finished_at"] is None:
        return {"ok": None, "request_id": request_id, "run_id": r["id"], "running": True}
    if r["ok"]:
        return {"ok": True, "request_id": request_id, "run_id": r["id"], **(r["summary"] or {})}
    return {"ok": False, "request_id": request_id, "run_id": r["id"], "error": (r["error"] or "")[:500]}
