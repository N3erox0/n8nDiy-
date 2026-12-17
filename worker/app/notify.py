"""提醒：先记进 notices 表，任务结束时统一刷到活页「改稿台」发一个新版本 → 服务号推送。

只发标题和链接，不发正文。同一任务里的多条提醒合并成一次推送。
草稿类提醒（新草稿、改稿、定稿）草稿页自己会推送，改稿台只静默更新，不再推第二遍。
"""
from __future__ import annotations

import logging

from .board import Board
from .util import short

log = logging.getLogger("notify")

ACTIVE = ("待确认", "待修改", "修改中", "确认", "放弃")
QUIET_KINDS = ("新草稿", "改稿", "定稿")


def add(c, kind: str, title: str, url: str | None = None, body: str = "") -> None:
    c.execute("INSERT INTO notices(kind,title,body,url) VALUES(%s,%s,%s,%s)", (kind, short(title, 60), body, url))


def active_drafts(c) -> list[dict]:
    """改稿台只显示新链路（AIHOT 线索）的短讯草稿。"""
    return c.execute(
        """SELECT d.id,d.title,d.dtype,d.version_label,d.status,d.page_url,d.topic_id,
                  l.title AS lead_title,l.card_no,l.key_facts,l.url AS lead_url,
                  coalesce((SELECT dv.md FROM draft_versions dv WHERE dv.draft_id=d.id
                            ORDER BY dv.version DESC,dv.id DESC LIMIT 1),'') AS body_md
           FROM drafts d JOIN leads l ON l.id=d.topic_id
           WHERE d.status = ANY(%s)
           ORDER BY coalesce(l.card_no,9999), d.created_at DESC LIMIT 30""", (list(ACTIVE),)).fetchall()


def flush(c, board: Board | None = None) -> int:
    """把没发出去的提醒刷到改稿台。返回本次发出的条数。"""
    pending = c.execute("SELECT id,kind,title,url FROM notices WHERE sent_at IS NULL ORDER BY id").fetchall()
    if not pending:
        return 0
    board = board or Board(c)
    if not board.ready:
        log.warning("活页未初始化，%d 条提醒暂存", len(pending))
        return 0
    recent = c.execute("SELECT kind,title,url,created_at FROM notices ORDER BY id DESC LIMIT 10").fetchall()
    note = pending[-1]["title"] if len(pending) == 1 else f"{len(pending)} 条新提醒"
    quiet = all(p["kind"] in QUIET_KINDS for p in pending)
    board.publish_desk(recent, active_drafts(c), note=short(note, 20), quiet=quiet)
    c.execute("UPDATE notices SET sent_at=now(), channel='livepage' WHERE id = ANY(%s)",
              ([p["id"] for p in pending],))
    return len(pending)
