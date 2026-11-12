---
description: 内容工厂项目背景、命令与约定
alwaysApply: true
---

# 内容工厂（AI 科技公众号自动化流水线）

- 仓库：`/data/cf-n8n`，docker compose 部署：Postgres 16（库 `cf`）、n8n、worker（Python FastAPI）、RSSHub + Redis。
- 流程：采集 → 打分 → 出题 → 活页选题卡 → 生文 → 草稿页改稿 → 定稿 V1.0 → 归档腾讯文档并推送。
- n8n 只做定时触发（WF-01…WF-07，由 `tools/build_workflows.py` 生成），业务逻辑全在 `worker/app/`，`jobs.py` 是编排入口。
- 动手前先看 `docs/todo.md`（待办）和 `docs/decisions.md`（已定决策）；结论有变化时同步更新这两份文件。

## 命令

- 测试：`sudo -n docker compose run --rm --no-deps -v "$PWD/worker:/app" worker sh -c 'TEST_DATABASE_URL=${DATABASE_URL%/cf}/cf_test python -m pytest -q'`
- 部署：`bash deploy.sh`（可重复跑）
- 状态和日志：`bash tools/cf.sh status`、`bash tools/cf.sh logs`、`bash tools/cf.sh run <任务>`
- 密钥在仓库外：`/data/cf-n8n-secrets/`，不要读取或打印密钥内容。

## 约定

- 宽表和对比表一律建腾讯文档在线表格（sheet），不要用智能文档（智能文档里的表不能横向拖动）。
- 腾讯文档文件名不超过 36 字；素材文档名不带编号（`material_doc_title`）。
- 墨问免费版 `note/create` 每天 10 次：只在定稿推送时建笔记；额度满时记「排队中」，由 WF-06 自动补推。
- 新增推送方式：在 `jobs.PUSHERS` 和 `draft_page.PUSH_TARGETS` 各加一项。
- 草稿版本号：v0.1…v0.9 → v0.91…v0.99（到 v0.99 建议重写），定稿后改为 V1.0。
- 活页页面刚发布时处于审核中，回执里没有 url，要从 `list_proposals` 的 `default_url` 取。
- 改代码后先跑测试再部署；只在我明确要求时才提交或推送 GitHub。

## 关键资源

- 在线表格《数据库字段对比》：file_id `MaulOUjCroBO`（在「规则备忘」文件夹）
- 活页文件夹「内容工厂 · 草稿」：`01M65Y3NS5BKJGY4V0GR0X5WYH`
- 腾讯文档空间「自动工作流」：素材文件夹、选题卡归档、发稿文件夹、素材收集表、选题登记表、发文登记表
