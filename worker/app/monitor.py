# 失败监控：数据库兜底、腾讯文档只记失败、活页统一提醒。
from __future__ import annotations

import logging
from collections import defaultdict

from . import notify
from .space import Space
from .util import fmt_time

log = logging.getLogger("monitor")
TABLES = {"订阅采集", "AIHOT拉取", "活页推送", "草稿生成", "定稿转存"}


def _values(r: dict) -> dict:
    return {
        "发生时间": fmt_time(r["created_at"]),
        "环节": r["category"],
        "场次/任务ID": r.get("session") or "",
        "对象名称": r.get("object_name") or "",
        "对象链接": (r["object_url"], r["object_url"]) if r.get("object_url") else None,
        "操作": r["operation"],
        "错误类型": r["error_type"],
        "失败原因": r["error"],
        "重试次数": r.get("retries") or 0,
        "活页提醒状态": "已排队" if r.get("notice_id") else "待推送",
        "记录时间": fmt_time(r["created_at"]),
    }


def _write(c, r: dict, space: Space) -> None:
    rid = space.add_record(r["category"], _values(r))
    if rid:
        c.execute("UPDATE monitor_logs SET sheet_record_id=%s WHERE id=%s", (rid, r["id"]))


def record(c, category: str, operation: str, error: Exception | str, *, session: str = "",
           object_name: str = "", object_url: str = "", retries: int = 0, space: Space | None = None) -> int:
    if category not in TABLES:
        raise ValueError(f"未知监控类别：{category}")
    error_type = type(error).__name__ if isinstance(error, Exception) else "任务失败"
    text = str(error)[:1500]
    r = c.execute(
        "INSERT INTO monitor_logs(category,operation,session,object_name,object_url,error_type,error,retries) VALUES(%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id,created_at",
        (category, operation, session, object_name, object_url, error_type, text, retries),
    ).fetchone()
    notice = c.execute(
        "INSERT INTO notices(kind,title,body,url) VALUES(%s,%s,%s,%s) RETURNING id",
        ("错误", f"{category}失败：{operation}"[:60], f"{object_name}\n{text}"[:4000], object_url or None),
    ).fetchone()
    c.execute("UPDATE monitor_logs SET notice_id=%s WHERE id=%s", (notice["id"], r["id"]))
    row = {**r, "category": category, "operation": operation, "session": session,
           "object_name": object_name, "object_url": object_url, "error_type": error_type,
           "error": text, "retries": retries, "notice_id": notice["id"]}
    try:
        sp = space or Space(c)
        if sp.sheets_ok:
            _write(c, row, sp)
    except Exception as e:
        log.warning("失败监控写腾讯文档失败，已留数据库：%s", e)
    return r["id"]


def flush(c, space: Space) -> int:
    if not space.sheets_ok:
        return 0
    rows = c.execute("SELECT * FROM monitor_logs WHERE sheet_record_id IS NULL ORDER BY id LIMIT 50").fetchall()
    done = 0
    for r in rows:
        try:
            _write(c, r, space)
            done += 1
        except Exception as e:
            log.warning("补写失败监控暂停：%s", e)
            break
    return done


def cleanup(c, space: Space) -> int:
    rows = c.execute("SELECT * FROM monitor_logs WHERE created_at < now() - make_interval(days => 30)").fetchall()
    grouped = defaultdict(list)
    deleted = []
    for r in rows:
        if r.get("sheet_record_id"):
            grouped[r["category"]].append(r)
        else:
            deleted.append(r["id"])
    if not space.sheets_ok:
        grouped.clear()
    for table, items in grouped.items():
        try:
            space.delete_records(table, [r["sheet_record_id"] for r in items])
            deleted += [r["id"] for r in items]
        except Exception as e:
            log.warning("清理%s监控失败，保留下次重试：%s", table, e)
    if deleted:
        c.execute("DELETE FROM monitor_logs WHERE id = ANY(%s)", (deleted,))
    return len(deleted)
