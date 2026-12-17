"""活页草稿页：每篇草稿一个页面（文件夹「内容工厂 · 草稿」）。

页面上：标题、正文（配图位写成一行「此行插入配图N：…」）、附录（素材链接、核对结果、配图 prompt）、
修改建议框（提交后大模型按建议改写，出下一版并推送）、定稿（勾推送方式）、放弃。
版本号：v0.1 … v0.9 → v0.91 … v0.99；到 v0.99 不再改写，建议重写一篇。定稿后改成 V1.0 才推送出去。
按钮写进页面数据表 act（POST ./_data/act），在 OpenClaw 发 /pull（/hooks/revise mode=pull）时读取处理。
"""
from __future__ import annotations

import html
import re
from typing import Any

from markdown_it import MarkdownIt

from .clients.livepage import as_list

MAX_VERSION = 18           # v0.99
FINAL_LABEL = "V1.0"
ACT_TABLE = "act"
ACT_COLUMNS = ["act", "note", "targets", "ver"]
ACTS = ("改写", "定稿", "放弃", "重写", "扩写长文")
SLOT_RE = re.compile(r"【配图(\d+)｜([^｜】]*)｜([^】]*)】")
OFFICIAL_TOKEN = "【官方图】"

_md = MarkdownIt("commonmark", {"html": False, "linkify": False})


def version_label(n: int) -> str:
    """1→v0.1 … 9→v0.9，10→v0.91 … 18→v0.99。"""
    if n <= 9:
        return f"v0.{max(n, 1)}"
    return f"v0.9{min(n, MAX_VERSION) - 9}"


def version_no(label: str) -> int | None:
    m = re.fullmatch(r"v0\.(\d)(\d)?", (label or "").strip())
    if not m:
        return None
    return int(m.group(1)) if not m.group(2) else 9 + int(m.group(2))


def slot_line(m: re.Match) -> str:
    size = m.group(3).strip()
    return f"此行插入配图{m.group(1)}：{m.group(2).strip()}" + (f"（{size}）" if size else "")


def plain_slots(md: str, official_url: str | None = None) -> str:
    """推送和归档用：配图位换成一行文字「【此行插入配图N：…】」；官方图有原图链接就换成图片，没有就删掉。"""
    md = SLOT_RE.sub(lambda m: f"【{slot_line(m)}】", md or "")
    if OFFICIAL_TOKEN in md:
        md = md.replace(OFFICIAL_TOKEN, f"![官方图]({official_url})" if official_url else "")
        md = re.sub(r"\n{3,}", "\n\n", md)
    return md


def body_of(md: str) -> tuple[str, str]:
    """版本 md（首行 # 标题）→（标题, 正文）。"""
    lines = (md or "").strip().split("\n")
    if lines and lines[0].startswith("# "):
        return lines[0][2:].strip(), "\n".join(lines[1:]).strip()
    return "", (md or "").strip()


def render_md(md: str, official_url: str | None = None) -> str:
    out = _md.render(md or "")
    out = re.sub(r"<p>(【配图\d+｜[^】]*】)</p>",
                 lambda m: f'<p class="slot">{SLOT_RE.sub(slot_line, m.group(1))}</p>', out)
    off = (f'此行插入官方图（原图：<a href="{_e(official_url)}" target="_blank" rel="noopener">打开</a>）'
           if official_url else "此行插入官方图")
    out = out.replace(f"<p>{OFFICIAL_TOKEN}</p>", f'<p class="slot">{off}</p>')
    return out


def parse_action(values: dict) -> dict | None:
    act = str(values.get("act") or "").strip()
    if act not in ACTS:
        return None
    note = str(values.get("note") or "").strip()
    if act == "改写" and not note:
        return None
    try:
        ver = int(values.get("ver") or 0) or None
    except (TypeError, ValueError):
        ver = None
    return {"act": act, "note": note[:1000], "ver": ver}


def _e(s: Any) -> str:
    return html.escape(str(s if s is not None else ""), quote=True)


CSS = """
:root{--bg:#F6F7F5;--card:#fff;--ink:#1D2320;--dim:#5A635E;--faint:#8B948F;--rule:#E1E5E2;--hi:#2F5D8A;
--hi-bg:#E8EFF7;--ok:#2E7D4F;--warn:#9A6B1C;--warn-bg:#FBF3E4;--bad:#A8432E}
@media (prefers-color-scheme:dark){:root{--bg:#131615;--card:#1B1F1D;--ink:#E5EAE7;--dim:#9DA7A1;--faint:#6F7A74;
--rule:#2B322F;--hi:#8DB3DC;--hi-bg:#22303D;--ok:#7CC79A;--warn:#E0B870;--warn-bg:#2E2718;--bad:#EC9A86}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:17px/1.75 -apple-system,BlinkMacSystemFont,"PingFang SC",
"Microsoft YaHei",sans-serif;-webkit-text-size-adjust:100%}
main{max-width:720px;margin:0 auto;padding:18px 16px 48px}
.meta{font-size:13px;color:var(--faint);margin:0 0 6px}
.ver{display:inline-block;font-weight:700;color:#fff;background:var(--hi);border-radius:6px;padding:0 8px;margin-right:6px}
.ver.final{background:var(--ok)}
h1{font-size:24px;line-height:1.4;margin:4px 0 16px}
article{background:var(--card);border:1px solid var(--rule);border-radius:14px;padding:6px 18px}
article h2{font-size:19px;margin:22px 0 8px}article h3{font-size:17px;margin:18px 0 6px}
article p{margin:12px 0}article a{color:var(--hi)}
article img{max-width:100%;height:auto;border-radius:8px}
.slot{background:var(--warn-bg);color:var(--warn);border-left:3px solid var(--warn);border-radius:4px;
padding:6px 10px;font-size:15px}
details.apx{margin:14px 2px 0;font-size:14px;color:var(--dim)}details.apx summary{cursor:pointer}
details.apx pre{white-space:pre-wrap;word-break:break-all;font:13px/1.6 ui-monospace,Menlo,monospace;
background:var(--card);border:1px solid var(--rule);border-radius:10px;padding:10px}
.box{background:var(--card);border:1px solid var(--rule);border-radius:14px;padding:14px;margin:16px 0 0}
.box h2{font-size:16px;margin:0 0 8px}
.box p.tip{font-size:13px;color:var(--dim);margin:0 0 8px}
textarea{width:100%;min-height:110px;font:inherit;font-size:16px;color:var(--ink);background:transparent;
border:1px solid var(--rule);border-radius:10px;padding:10px 12px;resize:vertical}
.chk{display:inline-flex;align-items:center;gap:6px;margin:0 14px 6px 0;font-size:15px}
.chk input{width:18px;height:18px;accent-color:var(--hi)}
.row{display:flex;flex-wrap:wrap;gap:8px;margin-top:10px}
.btn{font:inherit;font-size:16px;font-weight:600;min-height:50px;padding:0 22px;border-radius:12px;cursor:pointer;
border:2px solid var(--hi);background:transparent;color:var(--hi);line-height:46px}
a.btn{text-decoration:none;display:inline-block;text-align:center}
.btn.primary{background:var(--hi);color:#fff}.btn.ok{background:var(--ok);border-color:var(--ok);color:#fff}
.btn.bad{border-color:var(--bad);color:var(--bad)}.btn[disabled]{opacity:.45;cursor:default}
.msg{font-size:14px;margin:8px 0 0;min-height:1.4em}.msg.ok{color:var(--ok)}.msg.warn{color:var(--warn)}
.msg.bad{color:var(--bad)}
.notice{background:var(--hi-bg);color:var(--hi);border-radius:10px;padding:10px 12px;font-size:14px;margin:0 0 12px}
.notice.ok{background:#E8F5EC;color:var(--ok);font-weight:600}
.notice.warn{background:var(--warn-bg);color:var(--warn);font-weight:600}
.navlink{font-size:14px;margin:0 0 10px}.navlink a{color:var(--hi);text-decoration:none}
ul.push{margin:6px 0 0;padding-left:18px;font-size:15px}ul.push a{color:var(--hi)}
"""

JS = r"""
(function(){
  var VER=document.body.getAttribute('data-ver')||'0';
  var PKEY='cf_draft_pending:'+location.pathname;
  function each(l,f){for(var i=0;i<l.length;i++)f(l[i]);}
  function say(f,c,t){var m=f.querySelector('.msg');if(m){m.className='msg '+c;m.textContent=t;}}
  function curLabel(){var e=document.querySelector('.ver');return e?e.textContent:'新版';}
  function bustReload(){var u=location.href.replace(/&?t=\d+/g,'');u=u.split('#')[0];u+=(u.indexOf('?')>=0?'&':'?')+'t='+Date.now();location.href=u;}
  function state(t,cls){var n=document.getElementById('state');n.textContent=t;n.className='notice'+(cls?' '+cls:'');
    n.style.display='block';try{n.scrollIntoView({behavior:'smooth',block:'center'});}catch(e){}}
  function lockAll(t){each(document.querySelectorAll('form.act'),function(f){
    each(f.querySelectorAll('button,textarea,input'),function(x){x.disabled=true;});});
    state(t);}
  function getPending(){try{return JSON.parse(sessionStorage.getItem(PKEY)||'null');}catch(e){return null;}}
  function setPending(p){try{sessionStorage.setItem(PKEY,JSON.stringify(p));}catch(e){}}
  function clearPending(){try{sessionStorage.removeItem(PKEY);}catch(e){}}
  var DONE={'改写':'修改建议已收到，正在改写，出下一版后本页会自动刷新。',
    '定稿':'已收到定稿，正在存入腾讯文档「草稿箱」，本页稍后自动刷新。',
    '放弃':'已收到，正在标成已放弃…','重写':'已收到，正在重写一篇新的 v0.1…',
    '扩写长文':'已收到，正在按同一选题生成长文，稍后会出现在改稿台。'};
  function showAfter(){var a=document.getElementById('after');if(a){a.style.display='block';}}
  if(document.body.getAttribute('data-status')==='修改中'){
    setTimeout(bustReload,6000);
    return;
  }
  (function(){
    var p=getPending(); if(!p)return;
    if(Number(VER)>Number(p.ver||0)){
      clearPending();
      state(p.act==='改写'?('新版 '+curLabel()+' 已生成，请查看下方内容。'):'处理完成。','ok');
      showAfter();
      return;
    }
    var waited=Math.floor((Date.now()-(p.at||Date.now()))/1000);
    if(waited>420){clearPending();return;}
    lockAll('已提交，正在改写…（已等待 '+waited+' 秒）本页会自动刷新成下一版，不用重复提交。');
    showAfter();
    setTimeout(bustReload,6000);
  })();
  each(document.querySelectorAll('form.act'),function(f){
    f.addEventListener('submit',function(ev){
      if(!window.fetch)return;
      ev.preventDefault();
      var row={ver:VER};
      new FormData(f).forEach(function(v,n){row[n]=String(v).trim();});
      if(row.act==='改写'&&!row.note){say(f,'bad','先写修改建议。');return;}
      if(row.act==='放弃'&&!confirm('确定放弃这篇草稿？'))return;
      var b=f.querySelector('button[type="submit"]');if(b)b.disabled=true;
      say(f,'warn','提交中…');
      fetch(f.getAttribute('action'),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(row)})
        .then(function(r){return r.json().catch(function(){return {};}).then(function(x){return {ok:r.ok,status:r.status,b:x};});})
        .then(function(x){
          if(!x.ok){var c=x.b&&x.b.error&&x.b.error.code;var e=new Error(c==='append_rate_limited'?'点得太快了，稍等再点。':
            (x.status===403?'需要用你自己的活页账号打开（服务号里的链接）。':'没提交上，再点一次。'));throw e;}
          if(row.act==='扩写长文'){
            lockAll(DONE[row.act]);showAfter();return;
          }
          setPending({ver:VER,act:row.act,at:Date.now()});
          lockAll(DONE[row.act]||'已收到。');
          showAfter();
          setTimeout(bustReload,6000);
        })['catch'](function(e){if(b)b.disabled=false;say(f,'bad',e.message);});
    });
  });
  if(window.fetch)fetch('./_data/act.json',{cache:'no-store'}).then(function(r){return r.ok?r.json():null;}).then(function(d){
    each((d&&d.rows)||[],function(r){
      if(r._mine&&r._status!=='rejected'&&String(r.ver)===VER&&DONE[r.act]&&!getPending())lockAll(DONE[r.act]+'（处理中）');
    });
  })['catch'](function(){});
})();
"""


def page_html(d: dict, version_md: str, appendix_md: str, *, official_url: str | None = None,
              changelog: list[dict] | None = None, desk_url: str | None = None,
              next_url: str | None = None) -> str:
    """d：drafts 行（含 version、version_label、status、pushes、dtype、style、words、image_slots）。"""
    final = d.get("status") == "已定稿"
    gone = d.get("status") in ("已放弃",)
    label = FINAL_LABEL if final else d.get("version_label") or version_label(int(d.get("version") or 1))
    title, body = body_of(version_md)
    title = title or d.get("title") or ""
    ver = int(d.get("version") or 1)
    meta = (f'<span class="ver{" final" if final else ""}">{_e(label)}</span>'
            f'{_e(d.get("dtype"))} · {_e(d.get("style") or "")} · {int(d.get("words") or 0)} 字'
            + (f' · 配图位 {int(d.get("image_slots") or 0)}' if d.get("image_slots") else "")
            + f' · {_e(d.get("id"))}')
    parts = [f'<p class="meta">{meta}</p>', f"<h1>{_e(title)}</h1>"]
    if gone:
        parts.append(f'<p class="notice">这篇已放弃。{_e(d.get("note") or "")}</p>')
    elif d.get("status") == "修改中":
        parts.append('<p class="notice warn">生成中：正在按你的建议改写，出下一版后本页会自动刷新。</p>')
    if changelog:
        items = "；".join(f"{x.get('status') or '已改'}：{x.get('what') or ''}" for x in changelog[:6])
        parts.append(f'<p class="notice">本版改动：{_e(items)}</p>')
    parts.append(f"<article>{render_md(body, official_url)}</article>")
    if appendix_md.strip():
        parts.append(f'<details class="apx"><summary>附录：素材链接、核对结果、配图 prompt</summary>'
                     f"<pre>{_e(appendix_md.strip())}</pre></details>")
    # 提交/等待的醒目状态条放在正文下方、操作区上方
    parts.append('<p class="notice" id="state" style="display:none"></p>')
    hidden = '<input type="hidden" name="act" value="{}">'
    action = f"./_data/{ACT_TABLE}"
    desk_href = _e(desk_url or "#")
    next_href = _e(next_url or desk_url or "#")
    if final:
        link = (f'<li>腾讯文档草稿箱：<a href="{_e(d["final_url"])}" target="_blank" rel="noopener">打开</a></li>'
                if d.get("final_url") else "<li>已定稿，等待进草稿箱</li>")
        parts.append(f'<section class="box"><h2>已定稿 · 草稿箱</h2><ul class="push">{link}</ul>'
                     '<p class="tip">定稿存入腾讯文档「草稿箱」文件夹，不写微信公众号草稿、不发布公众号。</p>'
                     f'<div class="row"><a class="btn" href="{desk_href}">回到改稿台</a>'
                     f'<a class="btn" href="{next_href}">下一篇未完成草稿 →</a></div></section>')
    elif not gone:
        if d.get("status") == "修改中":
            parts.append('<section class="box"><h2>生成中</h2>'
                         '<p class="tip">这一版正在改写中，完成后本页会自动刷新成下一版，不用重复提交建议。</p></section>')
        elif ver >= MAX_VERSION:
            parts.append(f'<section class="box"><h2>已改到 {_e(version_label(MAX_VERSION))}</h2>'
                         '<p class="tip">改了很多轮还不满意，建议重写一篇：按原选题、原文类和文风重新生成，从 v0.1 开始；这篇标成已放弃。</p>'
                         f'<form class="act" action="{action}" method="post">{hidden.format("重写")}'
                         '<div class="row"><button type="submit" class="btn primary">重写一篇</button></div>'
                         '<p class="msg" role="status"></p></form></section>')
        else:
            parts.append(f'<section class="box"><h2>修改建议</h2>'
                         '<p class="tip">写下要怎么改（哪段、改成什么、语气、长短都行），提交后自动改写，出下一版。</p>'
                         f'<form class="act" action="{action}" method="post">{hidden.format("改写")}'
                         '<textarea name="note" maxlength="1000" placeholder="例：第二段太长，拆成两段；结尾写清影响谁"></textarea>'
                         f'<div class="row"><button type="submit" class="btn primary">提交修改建议，出 {_e(version_label(ver + 1))}</button></div>'
                         '<p class="msg" role="status"></p></form></section>')
        if d.get("status") != "修改中":
            # 操作区：在修改建议和定稿之间
            actions = ['<section class="box" id="after"><h2>下一步</h2><div class="row">',
                       f'<a class="btn" href="{desk_href}">回到改稿台</a>',
                       f'<a class="btn" href="{next_href}">继续改下一篇 →</a>',
                       '</div>']
            if d.get("dtype") == "短讯":
                actions.append(f'<form class="act" action="{action}" method="post" style="margin-top:12px">{hidden.format("扩写长文")}'
                               '<div class="row"><button type="submit" class="btn">扩写长文（3000–5000 字）</button></div>'
                               '<p class="msg" role="status"></p></form>')
            actions.append('<p class="tip">提交建议后本页会显示改写进度并自动刷新；也可以先回改稿台或改下一篇。</p></section>')
            parts.append("".join(actions))
            parts.append(f'<section class="box"><h2>定稿 / 放弃</h2>'
                         f'<p class="tip">定稿后标题改成 {FINAL_LABEL}，存入腾讯文档「草稿箱」；不写微信草稿、不发布公众号。</p>'
                         '<div class="row">'
                         f'<form class="act" action="{action}" method="post">{hidden.format("定稿")}'
                         f'<button type="submit" class="btn ok">定稿（{_e(label)} → {FINAL_LABEL}）</button>'
                         '<p class="msg" role="status"></p></form>'
                         f'<form class="act" action="{action}" method="post">{hidden.format("放弃")}'
                         '<button type="submit" class="btn bad">放弃这篇</button>'
                         '<p class="msg" role="status"></p></form>'
                         '</div></section>')
    else:
        parts.append(f'<section class="box"><div class="row"><a class="btn" href="{desk_href}">回到改稿台</a>'
                     f'<a class="btn" href="{next_href}">继续改下一篇 →</a></div></section>')
    page_title = f"{label}｜{title}"
    return ("<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1,viewport-fit=cover\">"
            f"<title>{_e(page_title)}</title><style>{CSS}</style></head>"
            f'<body data-ver="{ver}" data-status="{_e(d.get("status") or "")}"><main>{"".join(parts)}</main><script>{JS}</script></body></html>\n')


def page_name(d: dict, title: str) -> str:
    label = FINAL_LABEL if d.get("status") == "已定稿" else d.get("version_label") or version_label(int(d.get("version") or 1))
    tag = "（已放弃）" if d.get("status") == "已放弃" else ""
    return f"{label}｜{d.get('dtype')}｜{title}{tag}"[:120]
