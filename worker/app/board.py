"""活页上的固定页面（都在活页文件夹「内容工厂」里，私有，只有你能打开）：

  「内容工厂 · 选题卡」 每次 AIHOT 拉取后发一个新版本并推到服务号：
                        HTML 页面列出通过三门槛的候选线索，每条一个「勾选这个选题」按钮，
                        点了写进页面数据表 lead_act（选题ID藏在按钮里），发 /pull 才处理（写腾讯文档+出短讯）
  「内容工厂 · 改稿台」 索引页：最新提醒 + 进行中的草稿（链到各自的草稿页）

另有文件夹「内容工厂 · 草稿」：每篇草稿一个页面（draft_page），每出一版推送一次。
同一版本每人只推一次（活页自动去重）。布局和读取游标存在 kv['lp_layout']。
"""
from __future__ import annotations

import html
import logging
import re
from datetime import datetime
from typing import Any

from . import db
from .aihot import CATEGORY_ORDER
from .clients.livepage import LivePage, as_list, row_id, row_ok, row_values
from . import draft_page
from .draft_page import ACT_COLUMNS as DRAFT_ACT_COLUMNS
from .draft_page import ACT_TABLE as DRAFT_ACT_TABLE
from .draft_page import parse_action as parse_draft_action
from .util import fmt_time, now, short

log = logging.getLogger("board")

FOLDER = "内容工厂"
DRAFT_FOLDER = "内容工厂 · 草稿"
CARD_TITLE = "内容工厂 · 选题卡"
DESK_TITLE = "内容工厂 · 改稿台"
TID_RE = re.compile(r"[TA]\d{8}-\d{2,3}")
DID_RE = re.compile(r"[TA]\d{8}-\d{2,3}-(?:短讯|快讯|长文|图文)(?:-\d+)?")
ACTIONS = ["待修改", "确认", "放弃"]

LEAD_ACT_TABLE = "lead_act"
LEAD_ACT_COLUMNS = ["tid", "act"]


def parse_lead_action(values: dict) -> dict | None:
    """选题卡「勾选」按钮的一行提交：{tid, act: 勾选 | 勾选长文}。"""
    m = TID_RE.search(str(values.get("tid") or ""))
    act = str(values.get("act") or "").strip()
    if not m or act not in ("勾选", "勾选长文"):
        return None
    return {"tid": m.group(0), "act": act}


# ---------------------------------------------------------------- 选题卡 HTML

CARD_CSS = """
:root{--bg:#F6F7F5;--card:#fff;--ink:#1D2320;--dim:#5A635E;--faint:#8B948F;--rule:#E1E5E2;--hi:#2F5D8A;
--hi-bg:#E8EFF7;--ok:#2E7D4F;--warn:#9A6B1C;--bad:#A8432E}
@media (prefers-color-scheme:dark){:root{--bg:#131615;--card:#1B1F1D;--ink:#E5EAE7;--dim:#9DA7A1;--faint:#6F7A74;
--rule:#2B322F;--hi:#8DB3DC;--hi-bg:#22303D;--ok:#7CC79A;--warn:#E0B870;--bad:#EC9A86}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.6 -apple-system,BlinkMacSystemFont,"PingFang SC",
"Microsoft YaHei",sans-serif;-webkit-text-size-adjust:100%}
main{max-width:760px;margin:0 auto;padding:18px 14px 40px}
h1{font-size:22px;margin:4px 0 2px}.sub{color:var(--dim);font-size:14px;margin:0 0 14px}
.banner{background:var(--hi-bg);color:var(--hi);border-radius:10px;padding:10px 12px;font-size:14px;margin:0 0 12px}
.grp-h{font-size:15px;color:var(--dim);font-weight:600;margin:22px 2px 8px;letter-spacing:.5px}
.topic{background:var(--card);border:1px solid var(--rule);border-radius:14px;padding:14px 14px 12px;margin:0 0 12px}
.topic h3{font-size:17px;line-height:1.45;margin:0 0 6px}
.no{display:inline-block;background:var(--hi);color:#fff;border-radius:6px;font-size:13px;padding:0 7px;margin-right:6px;
vertical-align:2px}
.tags{font-size:12px;color:var(--faint);margin:0 0 8px}
.tags b{color:var(--warn);font-weight:600}
.sum{margin:0 0 8px;font-size:15px;color:var(--ink)}
.kf{margin:0 0 10px;font-size:14px;color:var(--dim)}
.links{margin:0 0 10px;padding:0;list-style:none;font-size:14px}.links li{margin:3px 0;word-break:break-all}
.links a{color:var(--hi);text-decoration:none}.links span{color:var(--faint);margin-right:4px}
.btn{display:inline-block;font:inherit;font-size:15px;min-height:40px;padding:0 16px;border-radius:10px;cursor:pointer;
border:1px solid var(--hi);background:var(--hi);color:#fff;line-height:38px}
.btn[disabled]{opacity:.45;cursor:default;background:transparent;color:var(--hi)}
.msg{font-size:14px;margin:8px 0 0;min-height:0}.msg.ok{color:var(--ok)}.msg.warn{color:var(--warn)}.msg.bad{color:var(--bad)}
.hint{color:var(--faint);font-size:13px;margin:6px 2px}
"""

CARD_JS = r"""
(function(){
  var T='./_data/lead_act';
  function all(s,r){return (r||document).querySelectorAll(s);}
  function each(l,f){for(var i=0;i<l.length;i++)f(l[i]);}
  function say(a,cls,t){var m=a.querySelector('.msg');m.className='msg '+cls;m.textContent=t;}
  function lock(a){each(all('button',a),function(x){x.disabled=true;});}
  function done(a){
    lock(a);
    say(a,'ok','已收到，几秒内写进腾讯文档「自动工作流-选题卡」并生成短讯或长文。');
  }
  function explain(e){
    var c=(e&&e.code)||'';
    if(c==='append_rate_limited')return '点得太快了，稍等一会儿再点。';
    if(c==='forbidden'||(e&&e.status===403))return '需要用你自己的活页账号打开（服务号推送的链接）。';
    if(c==='table_not_found'||c==='append_closed')return '按钮还没开通，联系系统管理员跑一次 setup。';
    if(c==='moderation_unavailable')return '审核服务暂时不可用，过几分钟再点。';
    return (e&&e.message)||'没提交成功，再点一次。';
  }
  each(all('form.act'),function(f){
    f.addEventListener('submit',function(ev){
      if(!window.fetch)return;
      ev.preventDefault();
      var a=f.closest?f.closest('.topic'):f.parentNode.parentNode,row={};
      new FormData(f).forEach(function(v,n){row[n]=String(v).trim();});
      var b=f.querySelector('button[type="submit"]');if(b)b.disabled=true;
      say(a,'warn','提交中…');
      fetch(f.getAttribute('action'),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(row)})
        .then(function(r){return r.json().catch(function(){return {};}).then(function(x){return {ok:r.ok,status:r.status,b:x};});})
        .then(function(x){
          if(!x.ok){var e=new Error((x.b&&x.b.error&&x.b.error.message)||'');e.status=x.status;
            e.code=x.b&&x.b.error&&x.b.error.code;throw e;}
          done(a);
        })['catch'](function(e){if(b)b.disabled=false;say(a,'bad','没提交上：'+explain(e));});
    });
  });
  if(/[?&]space_submitted=lead_act/.test(location.search)){
    var bn=document.getElementById('banner');bn.textContent='已收到，几秒内自动处理。';bn.style.display='block';
  }
  if(window.fetch)fetch(T+'.json',{cache:'no-store'}).then(function(r){return r.ok?r.json():null;}).then(function(d){
    var rows=(d&&d.rows)||[];
    each(rows,function(r){
      if(!r._mine||r._status==='rejected')return;
      var a=document.querySelector('.topic[data-tid="'+r.tid+'"]');
      if(a)done(a);
    });
  })['catch'](function(){});
})();
"""


def _e(s: Any) -> str:
    return html.escape(str(s or ""), quote=True)


def _lead_block(n: int, t: dict) -> str:
    tid = _e(t["id"])
    cat = t.get("category") or ""
    direction = t.get("direction") or ""
    tag = f"{cat}·{direction}" if direction else cat
    summary = f'<p class="sum">{_e(t.get("summary") or "")}</p>' if t.get("summary") else ""
    kf = f'<p class="kf">关键事实：{_e(t.get("key_facts") or "")}</p>' if t.get("key_facts") else ""
    lanes = t.get("lanes") or ""
    hot = f"热点#{t.get('hot_rank')}" if t.get("hot_rank") else ""
    lane_txt = " / ".join(x for x in (lanes, hot) if x)
    lane_p = f'<div class="tags">来源：{_e(lane_txt)}</div>' if lane_txt else ""
    reason = f'<p class="kf">推荐理由：{_e(t.get("reason") or "")}</p>' if t.get("reason") else ""
    url = t.get("url") or ""
    link = (f'<li><span>一手链接</span><a href="{_e(url)}" target="_blank" rel="noopener">'
            f'{_e(t.get("source") or url)}</a></li>' if url.startswith("http") else "")
    h1 = f'<input type="hidden" name="tid" value="{tid}"><input type="hidden" name="act" value="勾选">'
    h2 = f'<input type="hidden" name="tid" value="{tid}"><input type="hidden" name="act" value="勾选长文">'
    form = (f'<form class="act" action="./_data/{LEAD_ACT_TABLE}" method="post" style="display:inline-block;margin-right:8px">{h1}'
            f'<button type="submit" class="btn">勾选 · 出短讯</button></form>'
            f'<form class="act" action="./_data/{LEAD_ACT_TABLE}" method="post" style="display:inline-block">{h2}'
            f'<button type="submit" class="btn">勾选 · 出长文</button></form>')
    return (f'<article class="topic" data-tid="{tid}">'
            f'<h3><span class="no">{n}</span>{_e(t.get("title"))}</h3>'
            f'<div class="tags"><b>{_e(tag)}</b>｜{_e(t.get("source") or "")}｜{_e(fmt_time(t.get("published_at")))}</div>'
            f'{lane_p}{summary}{reason}{kf}<ul class="links">{link}</ul>'
            f'<div class="ops">{form}</div><p class="msg" role="status"></p></article>')


def ordered_leads(leads: list[dict]) -> list[dict]:
    """选题卡上的显示顺序（也是评论里「第几条」的编号顺序）。"""
    groups: dict[str, list[dict]] = {}
    for t in leads:
        groups.setdefault(t.get("category") or "其他", []).append(t)
    out: list[dict] = []
    for cat in sorted(groups, key=lambda c: CATEGORY_ORDER.get(c, 99)):
        out.extend(groups[cat])
    return out


def _done_block(t: dict) -> str:
    """已生成的选题：留在选题卡下方，可点回改稿台/草稿页，不再显示勾选按钮。"""
    tid = _e(t["id"])
    cat = t.get("category") or ""
    direction = t.get("direction") or ""
    tag = f"{cat}·{direction}" if direction else cat
    url = t.get("url") or ""
    link = (f'<li><span>一手链接</span><a href="{_e(url)}" target="_blank" rel="noopener">'
            f'{_e(t.get("source") or url)}</a></li>' if url.startswith("http") else "")
    dlink = ""
    if t.get("draft_url"):
        dlink = (f'<p class="kf">草稿：<a href="{_e(t["draft_url"])}" target="_blank" rel="noopener">'
                 f'{_e(t.get("draft_title") or "去改稿 / 定稿")}</a>（{_e(t.get("draft_version") or "")} '
                 f'{_e(t.get("draft_status") or "")}）</p>')
    no = f'<span class="no">{_e(t.get("card_no") or "")}</span>' if t.get("card_no") else ""
    return (f'<article class="topic done" data-tid="{tid}">'
            f'<h3>{no}{_e(t.get("title"))}</h3>'
            f'<div class="tags"><b>已生成</b>｜{_e(tag)}｜{_e(t.get("source") or "")}｜{_e(fmt_time(t.get("published_at")))}</div>'
            f'{dlink}<ul class="links">{link}</ul></article>')


def leads_html(when: datetime, leads: list[dict], generated: list[dict] | None = None) -> str:
    """AIHOT 候选线索的勾选页：按 6 类选题口径分组，每组内保持事件大小顺序；已生成放下方。"""
    ordered = ordered_leads(leads)
    groups: dict[str, list[dict]] = {}
    for t in ordered:
        groups.setdefault(t.get("category") or "其他", []).append(t)
    body: list[str] = []
    n = 0
    for cat in sorted(groups, key=lambda c: CATEGORY_ORDER.get(c, 99)):
        body.append(f'<h2 class="grp-h">{_e(cat)}<small>{len(groups[cat])} 条候选</small></h2>')
        for t in groups[cat]:
            n += 1
            body.append(_lead_block(t.get("card_no") or n, t))
    if not n:
        body.append('<p class="hint">这一批没有通过三门槛（原文直链 / 一手信源 / 具体数字或时间点）的线索。</p>')
    gen = generated or []
    if gen:
        body.append(f'<h2 class="grp-h">已生成<small>{len(gen)} 条，点草稿链接去改稿 / 定稿</small></h2>')
        for t in gen:
            body.append(_done_block(t))
    stamp = when.strftime("%Y/%m/%d %H:%M")
    return ("<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1,viewport-fit=cover\">"
            f"<title>选题卡｜{stamp}</title><style>{CARD_CSS}</style></head><body><main>"
            f"<h1>选题卡</h1><p class=\"sub\">{stamp} · AIHOT 线索 {len(leads)} 条</p>"
            "<p class=\"banner\" id=\"banner\" style=\"display:none\"></p>"
            + "".join(body)
            + "<p class=\"hint\">只把勾选过的选题写进腾讯文档「自动工作流-选题卡」，并自动生成约 140 字短讯；"
              "勾完几秒内自动处理，无需手动 /pull。</p>"
            f"</main><script>{CARD_JS}</script></body></html>\n")


# ---------------------------------------------------------------- 改稿台

def parse_desk(values: dict) -> dict | None:
    m = DID_RE.search(str(values.get("draft") or ""))
    action = str(values.get("action") or "").strip()
    if not m or action not in ACTIONS:
        return None
    return {"draft_id": m.group(0), "action": action, "note": str(values.get("note") or "").strip()}


def _cell(s: Any) -> str:
    return str(s if s is not None else "").replace("|", "／").replace("\n", " ")


def desk_markdown(notices: list[dict], drafts: list[dict], at: datetime) -> str:
    """改稿台：只列本轮勾选的选题和生成的短讯，供确认/改稿/定稿。"""
    lines = ["# 改稿台", "", f"更新于 {at.strftime('%Y/%m/%d %H:%M')}", "", "## 本轮选题 · 短讯确认", ""]
    if not drafts:
        lines.append("这一轮还没有勾选生成短讯。去选题卡勾选，几秒后会出现在这里。")
    for d in drafts:
        no = f"{d.get('card_no')}. " if d.get("card_no") else ""
        lines += [f"### {no}{d.get('lead_title') or d.get('title') or ''}", ""]
        md = d.get("body_md") or ""
        title, body = draft_page.body_of(md)
        if title:
            lines.append(f"**{title}**")
            lines.append("")
        body = body.strip()
        if body:
            lines.append(body)
            lines.append("")
        link = f"[去改稿 / 定稿]({d['page_url']})" if d.get("page_url") else "—"
        st = "生成中" if d.get("status") == "修改中" else d.get("status")
        lines.append(f"{d.get('version_label')} · {st} · {link}")
        lines.append("")
    return "\n".join(lines) + "\n"


class Board:
    def __init__(self, c, lp: LivePage | None = None):
        self.c = c
        self.lp = lp or LivePage()
        self.layout: dict[str, Any] = db.kv_get(c, "lp_layout", {}) or {}

    @property
    def ready(self) -> bool:
        return self.lp.ready and bool(self.layout.get("card") and self.layout.get("desk"))

    def save(self) -> None:
        db.kv_set(self.c, "lp_layout", self.layout)

    def setup(self) -> dict:
        fid = self.layout.get("folder_id") or self.lp.ensure_folder(FOLDER, "选题卡与改稿台（系统自动维护）")
        self.layout["folder_id"] = fid
        pages = (("card", CARD_TITLE, "# 选题卡\n\n每次 AIHOT 拉取后自动更新。\n"),
                 ("desk", DESK_TITLE, desk_markdown([], [], now())))
        for key, title, body in pages:
            if self.layout.get(key):
                continue
            page = self.lp.find_page(title)
            if not page:
                self.lp.publish(body, title=title, folder_id=fid, note="初始化", quiet=True)
                page = self.lp.find_page(title) or {}
            self.layout[key] = {"proposal_id": page["proposal_id"], "url": page.get("default_url")}
            self.save()
        for key, title, _ in pages:
            if not self.layout[key].get("url"):
                self.layout[key]["url"] = (self.lp.find_page(title) or {}).get("default_url")
        card = self.layout["card"]["proposal_id"]
        if self.lp.drop_table(card, "topic_act"):
            log.info("已删除旧选题卡表单 topic_act")
        self.lp.ensure_append_table(card, LEAD_ACT_TABLE, LEAD_ACT_COLUMNS)
        self._retire_desk_form()
        self.save()
        state = {}
        try:
            state = self.lp.notify_state()
        except Exception as e:  # noqa: BLE001
            log.warning("读推送开关失败：%s", e)
        return {k: self.layout[k].get("url") for k, _, _ in pages} | {"notify": state}

    def url(self, key: str) -> str | None:
        return (self.layout.get(key) or {}).get("url")

    def _pid(self, key: str) -> str:
        return self.layout[key]["proposal_id"]

    # ---------- 选题卡 ----------
    def publish_leads(self, page_html: str, note: str, quiet: bool = False) -> dict:
        pid = self._pid("card")
        r = self.lp.publish(page_html, proposal_id=pid, note=note, quiet=quiet, filename="index.html")
        if r.get("url"):
            self.layout["card"]["url"] = r["url"]
            self.save()
        self._push(pid, r)
        return r

    publish_card = publish_leads

    def read_lead_actions(self) -> list[dict]:
        return [x for x in (parse_lead_action(v) for v in self._new_rows("card", LEAD_ACT_TABLE)) if x]

    # ---------- 改稿台（索引页：提醒 + 进行中的草稿链接） ----------
    def publish_desk(self, notices: list[dict], drafts: list[dict], note: str, quiet: bool = False) -> dict:
        pid = self._pid("desk")
        r = self.lp.publish(desk_markdown(notices, drafts, now()), proposal_id=pid, note=note, quiet=quiet)
        if not quiet:
            self._push(pid, r)
        return r

    def read_desk(self) -> list[dict]:
        """旧版改稿台表单删表前没读完的提交（只在升级那次有）。"""
        out = self.layout.pop("desk_backlog", None) or []
        if out:
            self.save()
        return out

    # ---------- 草稿页（每篇一个页面） ----------
    def _draft_folder(self) -> str:
        if not self.layout.get("draft_folder"):
            self.layout["draft_folder"] = self.lp.ensure_folder(DRAFT_FOLDER, "每篇草稿一个页面（系统自动维护）")
            self.save()
        return self.layout["draft_folder"]

    def publish_draft(self, page_id: str | None, page_html: str, name: str, note: str,
                      quiet: bool = False) -> dict:
        """发布草稿页的一个新版本（没有 page_id 就新建页面），页面名跟着版本号改。返回 {page_id, url, status}。"""
        if page_id:
            r = self.lp.publish(page_html, proposal_id=page_id, note=note, quiet=quiet, filename="index.html")
            try:
                self.lp.call("rename_proposal", {"proposal_id": page_id, "title": name})
            except Exception as e:  # noqa: BLE001
                log.info("草稿页改名失败：%s", e)
        else:
            r = self.lp.publish(page_html, title=name, folder_id=self._draft_folder(), note=note, quiet=quiet,
                                filename="index.html")
            page_id = r.get("proposal_id")
            if page_id:
                self.lp.ensure_append_table(page_id, DRAFT_ACT_TABLE, DRAFT_ACT_COLUMNS)
        if not quiet and page_id:
            self._push(page_id, r)
        url = r.get("url") or r.get("default_url")
        if page_id and not url:  # 还在审核时回执里没有链接，去页面列表里取固定链接
            try:
                url = next((p.get("default_url") for p in self.lp.call("list_proposals", {"query": name[:40]})
                            .get("proposals") or [] if p.get("proposal_id") == page_id), None)
            except Exception as e:  # noqa: BLE001
                log.info("取草稿页链接失败：%s", e)
        return {"page_id": page_id, "url": url, "status": r.get("status")}

    def read_draft_actions(self, page_id: str) -> list[dict]:
        return [x for x in (parse_draft_action(v) for v in
                            self._new_rows(f"draft:{page_id}", DRAFT_ACT_TABLE, pid=page_id)) if x]

    def forget_draft(self, page_id: str) -> None:
        """稿件结束后不再读它的按钮：清掉游标。"""
        ck = f"draft:{page_id}:{DRAFT_ACT_TABLE}"
        self.layout.get("cursors", {}).pop(ck, None)
        self.layout.get("seen", {}).pop(ck, None)
        self.save()

    # ---------- 内部 ----------
    def _retire_desk_form(self) -> None:
        pid = self._pid("desk")
        if "revise" not in self.lp.tables(pid):
            return
        backlog = self.layout.setdefault("desk_backlog", [])
        backlog += [x for x in (parse_desk(v) for v in self._new_rows("desk", "revise")) if x]
        self.save()
        self.lp.drop_table(pid, "revise")
        log.info("已删除改稿台旧表单 revise（未读 %d 条转入 backlog）", len(backlog))

    def _push(self, pid: str, publish_reply: dict) -> None:
        if publish_reply.get("status") not in ("published", "live", None):
            return  # 还在审核，审核通过后按自动推送开关推送
        try:
            self.lp.push(pid)
        except Exception as e:  # noqa: BLE001
            log.info("push_to_wechat：%s", e)

    def _new_rows(self, key: str, table: str, pid: str | None = None) -> list[dict]:
        cursors = self.layout.setdefault("cursors", {})
        ck = f"{key}:{table}"
        since = cursors.get(ck)
        rows, nxt = self.lp.rows(pid or self._pid(key), table, since=since)
        seen = set(self.layout.setdefault("seen", {}).get(ck, []))
        out = []
        for r in rows:
            rid = row_id(r)
            if rid and rid in seen:
                continue
            if row_ok(r):
                out.append(row_values(r))
            if rid:
                seen.add(rid)
        if since is None and not rows:
            nxt = now().isoformat()
        cursors[ck] = nxt
        self.layout["seen"][ck] = list(seen)[-200:]
        self.save()
        return out
