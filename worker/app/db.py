"""Postgres 访问与表结构（业务库 cf）。"""
from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from typing import Any, Iterator

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (
  key TEXT PRIMARY KEY,
  value JSONB,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS materials (
  id TEXT PRIMARY KEY,                 -- S20261028-001
  stage TEXT NOT NULL DEFAULT 'staged',-- staged=暂存 / library=已入库 / dropped=未过线
  source_id TEXT,                      -- sources.yaml 里的 id，手工为 manual
  source_type TEXT,                    -- 官方/媒体/公众号/X/关键词/链接入表/手工转存
  layer TEXT,                          -- L1..L6 / KW / MANUAL
  url TEXT,
  url_norm TEXT,
  platform TEXT,
  author TEXT,
  published_at TIMESTAMPTZ,
  date_only BOOLEAN DEFAULT FALSE,
  title TEXT,
  summary TEXT,
  content_md TEXT,
  facts TEXT,
  quotes TEXT,
  is_key BOOLEAN DEFAULT FALSE,
  in_scope BOOLEAN,
  brand TEXT,
  theme TEXT,
  event_key TEXT,
  density REAL,
  heat REAL,
  local_dir TEXT,
  doc_id TEXT,
  doc_url TEXT,
  status TEXT NOT NULL DEFAULT '候选',  -- 待补全/候选/已用/失效
  topic_id TEXT,
  note TEXT,
  session TEXT,                         -- 2026-10-28-早场
  sheet_record_id TEXT,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
ALTER TABLE materials ADD COLUMN IF NOT EXISTS engagement TEXT;   -- 原始互动数，如「HN 356 分 · 248 评论」
ALTER TABLE materials ADD COLUMN IF NOT EXISTS keywords TEXT;     -- 关键词，「、」分隔
CREATE UNIQUE INDEX IF NOT EXISTS ux_materials_url ON materials(url_norm) WHERE url_norm IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_materials_stage ON materials(stage, created_at);

CREATE TABLE IF NOT EXISTS collect_stats (
  id BIGSERIAL PRIMARY KEY,
  session TEXT, grp TEXT, source_id TEXT, source_name TEXT, method TEXT,
  status TEXT, items INT, new_items INT, stored INT, reason TEXT, secs REAL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_stats_session ON collect_stats(session);

CREATE TABLE IF NOT EXISTS topics (
  id TEXT PRIMARY KEY,                 -- T20261028-01
  session TEXT,                        -- 早场/晚场/指定
  origin TEXT,                         -- 热点/日历/手工/指定
  title TEXT,
  reasons JSONB DEFAULT '[]',
  material_ids JSONB DEFAULT '[]',
  links JSONB DEFAULT '[]',             -- [{author,platform,title,time,url}] 第一条为主素材
  cluster_key TEXT,
  score REAL,
  grade TEXT,
  on_card BOOLEAN DEFAULT FALSE,
  confirmed BOOLEAN DEFAULT FALSE,
  types JSONB DEFAULT '[]',
  style TEXT,
  opinion TEXT,
  official JSONB DEFAULT '{}',          -- {dir, docs:[], videos:[]}
  status TEXT NOT NULL DEFAULT '待推荐', -- 待推荐/已推荐/写稿/已出稿/作废
  pushed_at TIMESTAMPTZ,
  note TEXT,
  event_date DATE,
  sheet_record_id TEXT,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
ALTER TABLE topics ADD COLUMN IF NOT EXISTS card_count INT NOT NULL DEFAULT 0;  -- 上过几次选题卡
ALTER TABLE topics ADD COLUMN IF NOT EXISTS held_at TIMESTAMPTZ;                -- 移入待选的时间

ALTER TABLE topics ADD COLUMN IF NOT EXISTS low_score_since TIMESTAMPTZ;
ALTER TABLE topics ADD COLUMN IF NOT EXISTS region TEXT;   -- overseas / domestic（只在库里，不进腾讯文档）
ALTER TABLE topics ADD COLUMN IF NOT EXISTS bucket TEXT;   -- hot/review/tech/biz/opinion/funding
ALTER TABLE topics ADD COLUMN IF NOT EXISTS tier TEXT;     -- P1..P4，早 8 卡热点区先按它排
ALTER TABLE topics ALTER COLUMN status SET DEFAULT '待推荐';
UPDATE topics SET held_at=coalesce(held_at,updated_at) WHERE status='待选';
UPDATE topics SET status=CASE status WHEN '推荐' THEN '待推荐' WHEN '待选' THEN '已推荐'
  WHEN '生成中' THEN '写稿' WHEN '已作废' THEN '作废' WHEN '失败' THEN '已推荐' ELSE status END;

CREATE TABLE IF NOT EXISTS drafts (
  id TEXT PRIMARY KEY,                 -- T20261028-01-长文
  topic_id TEXT NOT NULL,
  dtype TEXT NOT NULL,                 -- 快讯/长文/图文
  style TEXT,
  title TEXT,
  version INT NOT NULL DEFAULT 1,      -- 1→v0.1 … 9→v0.9，10→v0.91 … 18→v0.99
  version_label TEXT NOT NULL DEFAULT 'v0.1',   -- 定稿后 V1.0
  status TEXT NOT NULL DEFAULT '待确认',  -- 待确认/修改中/已定稿/已放弃
  revise_note TEXT,                    -- 改稿中的建议；改稿失败时保留，下次拉取自动重试
  words INT, image_slots INT,
  check_result TEXT,
  final_doc_id TEXT, final_url TEXT,
  note TEXT,
  sheet_record_id TEXT,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  expires_at TIMESTAMPTZ
);
ALTER TABLE drafts ADD COLUMN IF NOT EXISTS page_id TEXT;      -- 活页草稿页
ALTER TABLE drafts ADD COLUMN IF NOT EXISTS page_url TEXT;
ALTER TABLE drafts ADD COLUMN IF NOT EXISTS pushes JSONB NOT NULL DEFAULT '[]';  -- [{target,status,url,error,at}]

ALTER TABLE drafts ADD COLUMN IF NOT EXISTS opinion TEXT;
ALTER TABLE drafts ADD COLUMN IF NOT EXISTS topic_remark TEXT;
ALTER TABLE drafts ADD COLUMN IF NOT EXISTS finalized_at TIMESTAMPTZ;
ALTER TABLE drafts ADD COLUMN IF NOT EXISTS publish_status TEXT NOT NULL DEFAULT '未发布';

CREATE TABLE IF NOT EXISTS draft_versions (
  id BIGSERIAL PRIMARY KEY,
  draft_id TEXT NOT NULL,
  version INT NOT NULL,
  label TEXT,
  md TEXT,                             -- 正文 Markdown（不含附录）
  appendix_md TEXT,
  fact_base TEXT,
  check_json JSONB,
  change_log JSONB,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_dv_draft ON draft_versions(draft_id, version);

CREATE TABLE IF NOT EXISTS leads (
  id TEXT PRIMARY KEY,                 -- T20261217-01，同时作为选题ID
  material_id TEXT,                    -- 对应的 materials.id（内部保存原文，不写旧素材表）
  aihot_url TEXT,                      -- AIHOT 条目页
  url TEXT,                            -- 原文直链（一手链接）
  url_norm TEXT,
  title TEXT,
  source TEXT,                         -- 来源（官方博客/账号/媒体）
  category TEXT,                       -- 模型发布/更新 等 6 类
  direction TEXT,                      -- 金融/医疗/教育/…（无则空）
  summary TEXT,
  content_md TEXT,
  key_facts TEXT,                      -- 关键事实：带数字或时间点的摘录
  lanes TEXT,                          -- 来源：精选/日报/热点（多个用、连接）
  reason TEXT,                         -- AIHOT 推荐理由
  hot_rank INT,                        -- 热点榜名次（0 = 不在榜）
  published_at TIMESTAMPTZ,
  seq INT NOT NULL DEFAULT 0,          -- 同一批里的事件排序
  card_no INT,                         -- 选题卡上的显示编号（评论里「第几条」对应它）
  remark TEXT,                         -- 评论区写的生成要求
  status TEXT NOT NULL DEFAULT '候选',  -- 候选/已勾选/已生成
  sheet_record_id TEXT,                -- 腾讯文档「自动工作流-选题卡」里的一行
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
ALTER TABLE leads ADD COLUMN IF NOT EXISTS card_no INT;
ALTER TABLE leads ADD COLUMN IF NOT EXISTS remark TEXT;
ALTER TABLE leads ADD COLUMN IF NOT EXISTS lanes TEXT;
ALTER TABLE leads ADD COLUMN IF NOT EXISTS reason TEXT;
ALTER TABLE leads ADD COLUMN IF NOT EXISTS hot_rank INT;
CREATE INDEX IF NOT EXISTS ix_leads_status ON leads(status, created_at);
CREATE INDEX IF NOT EXISTS ix_leads_url ON leads(url_norm);

CREATE TABLE IF NOT EXISTS notices (
  id BIGSERIAL PRIMARY KEY,
  kind TEXT, title TEXT, body TEXT, url TEXT,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  sent_at TIMESTAMPTZ,
  channel TEXT
);

CREATE TABLE IF NOT EXISTS job_runs (
  id BIGSERIAL PRIMARY KEY,
  job TEXT, params JSONB, ok BOOLEAN, summary JSONB, error TEXT,
  started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  finished_at TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS monitor_logs (
  id BIGSERIAL PRIMARY KEY,
  category TEXT NOT NULL,
  operation TEXT NOT NULL,
  session TEXT,
  object_name TEXT,
  object_url TEXT,
  error_type TEXT,
  error TEXT NOT NULL,
  retries INT NOT NULL DEFAULT 0,
  notice_id BIGINT,
  sheet_record_id TEXT,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_monitor_pending ON monitor_logs(sheet_record_id,created_at);
"""


def connect(url: str | None = None) -> psycopg.Connection:
    return psycopg.connect(url or config.database_url(), row_factory=dict_row, autocommit=True)


@contextmanager
def conn(url: str | None = None) -> Iterator[psycopg.Connection]:
    c = connect(url)
    try:
        yield c
    finally:
        c.close()


def init_schema(url: str | None = None) -> None:
    with conn(url) as c:
        c.execute(SCHEMA)


def J(v: Any) -> Jsonb:
    return Jsonb(v)


def kv_get(c: psycopg.Connection, key: str, default: Any = None) -> Any:
    row = c.execute("SELECT value FROM kv WHERE key=%s", (key,)).fetchone()
    return row["value"] if row else default


def kv_set(c: psycopg.Connection, key: str, value: Any) -> None:
    c.execute(
        "INSERT INTO kv(key,value,updated_at) VALUES(%s,%s,now()) "
        "ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value, updated_at=now()",
        (key, J(value)),
    )


def try_lock(c: psycopg.Connection, name: str) -> bool:
    key = int(hashlib.md5(name.encode()).hexdigest()[:15], 16)
    return bool(c.execute("SELECT pg_try_advisory_lock(%s) AS ok", (key,)).fetchone()["ok"])


def unlock(c: psycopg.Connection, name: str) -> None:
    key = int(hashlib.md5(name.encode()).hexdigest()[:15], 16)
    c.execute("SELECT pg_advisory_unlock(%s)", (key,))


def next_id(c: psycopg.Connection, prefix: str, width: int, table: str) -> str:
    """生成 S20261028-001 / T20261028-01 这样的递增编号。"""
    row = c.execute(
        f"SELECT id FROM {table} WHERE id LIKE %s ORDER BY id DESC LIMIT 1", (prefix + "-%",)
    ).fetchone()
    n = 0
    if row:
        try:
            n = int(row["id"].split("-")[1][:width])
        except (IndexError, ValueError):
            n = 0
    return f"{prefix}-{n + 1:0{width}d}"


def dumps(v: Any) -> str:
    return json.dumps(v, ensure_ascii=False)
