"""活页长轮询：监听选题卡的勾选行和评论留言，收到就立即处理并回复。

活页没有对外 webhook，只有 wait_for_feedback 长轮询（单次最长 300 秒）。
这个线程常驻在 worker 里，拿着游标不断等；有新行 → 立刻跑一次 generate；
有新的成员评论 → 解析评论里的「勾选 5 17 / 勾选 T20261217-03 / 处理」等指令，
处理完用 reply_feedback 在原评论下回复。
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from typing import Callable

from . import db, jobs
from .aihot import ITEM_URL_RE
from .board import ordered_leads, TID_RE
from .clients.livepage import LivePage

log = logging.getLogger("watcher")
SEEN_MAX = 500


def _kv(c, key, default=None):
    return db.kv_get(c, key, default)


def _card_pid(c) -> str | None:
    layout = db.kv_get(c, "lp_layout", {}) or {}
    return (layout.get("card") or {}).get("proposal_id")


def _active_leads(c) -> list[dict]:
    rows = c.execute("""SELECT * FROM leads WHERE status IN ('候选','已勾选')
                        AND created_at > now() - interval '3 days'
                        ORDER BY coalesce(card_no, 9999), created_at DESC, seq ASC LIMIT 90""").fetchall()
    if all(r.get("card_no") for r in rows):
        return sorted(rows, key=lambda r: r["card_no"])
    return ordered_leads(rows)


def _numbered_leads(c) -> list[dict]:
    """评论里的编号对应选题卡上的 card_no；老数据没有 card_no 时退回显示顺序。"""
    rows = c.execute("""SELECT * FROM leads WHERE created_at > now() - interval '7 days'
                        ORDER BY coalesce(card_no, 9999), created_at DESC, seq ASC LIMIT 200""").fetchall()
    if any(r.get("card_no") for r in rows):
        return sorted(rows, key=lambda r: (r.get("card_no") or 9999, r["id"]))
    return ordered_leads(rows)


def resolve_selection(c, text: str) -> list[str]:
    """从评论文字里解析选题：支持 T20261217-03；编号只认明确指令（勾选 5 17 / 选题 10 / 纯数字行）。"""
    text = text or ""
    ids = [x for x in TID_RE.findall(text)]
    rest = TID_RE.sub(" ", text)
    nums: list[int] = [int(x) for x in re.findall(r"选题\s*(\d{1,3})", rest)]
    if not nums:
        stripped = rest.strip()
        m = re.match(r"^(?:请|帮我)?\s*(?:勾选|选中|选|做)\s*第?\s*([\d\s,，、;；条个号]+)$", stripped)
        if m or re.fullmatch(r"[\d\s,，、;；]+", stripped or "x"):
            source = m.group(1) if m else stripped
            nums = [int(x) for x in re.findall(r"\d{1,3}", source)]
    leads = _numbered_leads(c)
    by_no = {r["card_no"]: r["id"] for r in leads if r.get("card_no")}
    for n in nums:
        lid = by_no.get(n) or (leads[n - 1]["id"] if 1 <= n <= len(leads) else None)
        if lid:
            ids.append(lid)
    return list(dict.fromkeys(ids))


def mark_selected(c, ids: list[str], remark: str | None = None) -> list[str]:
    out = []
    for lid in ids:
        r = c.execute("""UPDATE leads SET status='已勾选', remark=coalesce(%s, remark), updated_at=now()
                         WHERE id=%s AND status='候选' RETURNING id""", (remark, lid)).fetchone()
        if r:
            out.append(lid)
    return out


def handle_comment(c, text: str, run_jobs: Callable[..., dict]) -> str:
    """处理一条成员评论，返回要回复在原评论下的文字。"""
    ids = resolve_selection(c, text)
    if ids:
        ok = mark_selected(c, ids, remark=text.strip()[:1000])
        if not ok:
            return "这几条已经处理过了，或者不在当前选题卡里。"
        res = run_jobs("generate", {})
        drafts = (res.get("summary") or {}).get("drafts") if isinstance(res, dict) else None
        msg = f"已收到，勾选 {len(ok)} 条：{'、'.join(ok)}。正在写入腾讯文档「自动工作流-选题卡」并生成短讯。"
        if drafts:
            msg += f"\n已生成草稿：{'、'.join(drafts)}，去改稿台查看。"
        return msg
    if re.search(r"处理|拉取|pull|刷新|更新", text, re.I):
        run_jobs("pull", {})
        return "已触发一次处理，已勾选的选题和草稿页按钮都会处理。"
    return ("收到留言。要选题请写「勾选 5 17」或「勾选 T20261217-03」（数字是选题卡上的编号），"
            "点页面上的勾选按钮也会自动处理；已勾选的写「处理」立即拉一次。")


def _seen(c) -> list[str]:
    return list(db.kv_get(c, "feedback_seen", []) or [])


def _save_seen(c, ids: list[str]) -> None:
    db.kv_set(c, "feedback_seen", ids[-SEEN_MAX:])


def process_threads(c, lp: LivePage, pid: str, run_jobs: Callable[..., dict]) -> int:
    res = lp.call("list_feedback", {"proposal_id": pid})
    seen = set(_seen(c))
    changed = False
    handled = 0
    for item in res.get("threads") or []:
        th = item.get("thread") or {}
        tid = th.get("id")
        for ev in item.get("events") or []:
            eid = ev.get("id")
            if not eid or eid in seen:
                continue
            # 只处理工作区成员（作者本人/成员）的评论；外部访客留言不执行
            if ev.get("type") != "comment" or ev.get("authorKind") not in ("member", "owner"):
                seen.add(eid)
                changed = True
                continue
            seen.add(eid)
            changed = True
            text = ev.get("body") or ""
            try:
                reply = handle_comment(c, text, run_jobs)
                if tid and reply:
                    lp.call("reply_feedback", {"thread_id": tid, "text": reply[:4000]})
                handled += 1
            except Exception as e:  # noqa: BLE001
                log.exception("处理评论失败")
                try:
                    if tid:
                        lp.call("reply_feedback", {"thread_id": tid, "text": f"处理失败：{type(e).__name__}: {str(e)[:200]}"})
                except Exception:  # noqa: BLE001
                    pass
    if changed:
        _save_seen(c, list(seen))
    return handled


def _is_row_event(e: dict) -> bool:
    kind = str(e.get("kind") or e.get("type") or "")
    return "row" in kind.lower() or "table" in e or "row_id" in e or "rowId" in e


def _is_thread_event(e: dict) -> bool:
    kind = str(e.get("kind") or e.get("type") or "")
    return "thread" in kind.lower() or "comment" in kind.lower() or "threadId" in e or "thread_id" in e


def watch_loop(run_jobs: Callable[..., dict]) -> None:
    # 一个部署只允许一个监听线程（多副本时避免重复消费评论）
    lock = db.connect()
    if not db.try_lock(lock, "watcher:livepage-feedback"):
        lock.close()
        log.info("已有另一个活页监听线程在运行，本进程跳过")
        return
    lp = LivePage()
    c = db.connect()
    try:
        pid = None
        while True:
            try:
                pid = _card_pid(c) or pid
                if not pid:
                    time.sleep(5)
                    continue
                state = _kv(c, "feedback_state", {}) or {}
                cursor = state.get(pid)
                args: dict = {"proposal_id": pid, "kinds": ["row", "thread"], "timeout_s": 120}
                if cursor:
                    args["since"] = cursor
                else:
                    # 第一次启动只建立游标，不重放历史；同时把现有评论标记为已读
                    args["timeout_s"] = 1
                    try:
                        cur = lp.call("list_feedback", {"proposal_id": pid})
                        seen = set(_seen(c))
                        for item in cur.get("threads") or []:
                            for ev in item.get("events") or []:
                                if ev.get("id"):
                                    seen.add(ev["id"])
                        _save_seen(c, list(seen))
                    except Exception:  # noqa: BLE001
                        pass
                res = lp.call("wait_for_feedback", args)
                new_cursor = res.get("cursor")
                if new_cursor:
                    state[pid] = new_cursor
                    _kv_set(c, "feedback_state", state)
                events = res.get("events") or []
                if not events:
                    continue
                if any(_is_row_event(e) for e in events):
                    run_jobs("generate", {})
                if any(_is_thread_event(e) for e in events):
                    process_threads(c, lp, pid, run_jobs)
            except Exception as e:  # noqa: BLE001
                log.warning("活页监听异常：%s", e)
                time.sleep(5)
    finally:
        try:
            c.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            lock.close()
        except Exception:  # noqa: BLE001
            pass


def _kv_set(c, key, value):
    db.kv_set(c, key, value)


def start(run_jobs: Callable[..., dict]) -> None:
    threading.Thread(target=watch_loop, args=(run_jobs,), daemon=True, name="livepage-watcher").start()
