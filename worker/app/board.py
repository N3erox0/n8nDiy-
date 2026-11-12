"""活页上的固定页面（都在活页文件夹「内容工厂」里，私有，只有你能打开）：

  「内容工厂 · 选题卡」 每天 08:00 发一个新版本（海外）→ 自动推到服务号；顶部是 X 订阅推送清单
                        HTML 页面：每个推荐选题下面两个按钮「确认生文」（快讯/长文/图文）「移入待选」，
                        点了写进页面数据表 topic_act（选题ID藏在按钮里），发 /pull 才生文
  「内容工厂 · 国内热点」 每天 16:00：近 72 小时国内源主题词簇，每簇给一行 /generate 命令
  「内容工厂 · 采集报告」 跟选题卡同时发：本场各源订阅成功/失败情况
  「内容工厂 · 改稿台」 索引页：最新提醒 + 进行中的草稿（链到各自的草稿页）。出错、素材入库等提醒时推送
  「内容工厂 · 收素材」 固定页面，不推送。在微信里看到好文章，粘贴链接提交 → 10 分钟内入素材库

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
from .clients.livepage import LivePage, as_list, row_id, row_ok, row_values
from .draft_page import ACT_COLUMNS as DRAFT_ACT_COLUMNS
from .draft_page import ACT_TABLE as DRAFT_ACT_TABLE
from .draft_page import parse_action as parse_draft_action
from .topics import SECTIONS, link_text, topic_tag
from .util import fmt_time, now, short

log = logging.getLogger("board")

FOLDER = "内容工厂"
DRAFT_FOLDER = "内容工厂 · 草稿"
CARD_TITLE = "内容工厂 · 选题卡"
REPORT_TITLE = "内容工厂 · 采集报告"
DESK_TITLE = "内容工厂 · 改稿台"
INBOX_TITLE = "内容工厂 · 收素材"
DOMESTIC_TITLE = "内容工厂 · 国内热点"
TID_RE = re.compile(r"T\d{8}-\d{2,3}")
DID_RE = re.compile(r"T\d{8}-\d{2,3}-(?:快讯|长文|图文)(?:-\d+)?")
ACTIONS = ["待修改", "确认", "放弃"]
URL_RE = re.compile(r"https?://[^\s<>\"'，。、）)】]+")
ACT_TABLE = "topic_act"
ACT_COLUMNS = ["tid", "act", "types", "style", "opinion", "remark"]
TOPIC_ACTS = ("生文", "待选")
DTYPES = ("快讯", "长文", "图文")

DOMESTIC_ACT_TABLE = "gen_act"
DOMESTIC_ACT_COLUMNS = ["term", "mids", "types", "remark"]

INBOX_TABLE = "clip"
INBOX_COLUMNS = ["text", "ref", "key"]
INBOX_VER = "2026-10-30"   # 改了收素材页面就改这个，setup 时重新发布


def parse_inbox(values: dict) -> dict | None:
    """收素材的一次提交：输入框里的链接（可多条）+ 其余文字 + 勾选项。"""
    raw = " ".join(str(values.get(k) or "").strip() for k in ("link", "text")).strip()  # link 是旧表单的列
    urls: list[str] = []
    for u in URL_RE.findall(raw):
        u = u.rstrip(".,;:!?…")
        if u not in urls:
            urls.append(u)
    rest = URL_RE.sub(" ", raw)
    rest = re.sub(r"[ \t]+", " ", rest).strip()
    if not urls and not raw:
        return None
    yes = ("1", "true", "on", "yes", "是")
    return {"urls": urls[:10], "rest": rest[:500], "text": raw, "ref": str(values.get("ref") or "").lower() in yes,
            "key": str(values.get("key") or "").lower() in yes}


INBOX_JS = r"""
(function(){
  var f=document.getElementById('clip'),m=document.getElementById('msg'),b=f.querySelector('button');
  function say(c,t){m.className='msg '+c;m.textContent=t;}
  if(/[?&]space_submitted=clip/.test(location.search))say('ok','收到了，10 分钟内存好，结果推到「改稿台」。');
  f.addEventListener('submit',function(ev){
    if(!window.fetch)return;
    ev.preventDefault();
    var t=f.elements.text.value.trim();
    if(!t){say('bad','先贴个链接或一段文字。');return;}
    var row={text:t,ref:f.elements.ref.checked?'1':'',key:f.elements.key.checked?'1':''};
    b.disabled=true;say('warn','提交中…');
    fetch(f.getAttribute('action'),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(row)})
      .then(function(r){return r.json().catch(function(){return {};}).then(function(x){return {ok:r.ok,status:r.status,b:x};});})
      .then(function(x){
        b.disabled=false;
        if(!x.ok){var c=x.b&&x.b.error&&x.b.error.code;
          say('bad',c==='append_rate_limited'?'提交太快了，稍等一会儿再交。':(x.status===403?'需要用你自己的活页账号打开（服务号里的链接）。':'没提交上，再点一次。'));return;}
        f.reset();
        say('ok','收到了'+(row.ref?'，会进下一张选题卡的「待选题」':'')+'。10 分钟内存好，结果推到「改稿台」。');
      })['catch'](function(){b.disabled=false;say('bad','网络不稳，没提交上，再点一次。');});
  });
})();
"""

INBOX_CSS = """
:root{--bg:#F6F7F5;--card:#fff;--ink:#1D2320;--dim:#5A635E;--faint:#8B948F;--rule:#E1E5E2;--hi:#2F5D8A;
--ok:#2E7D4F;--warn:#9A6B1C;--bad:#A8432E}
@media (prefers-color-scheme:dark){:root{--bg:#131615;--card:#1B1F1D;--ink:#E5EAE7;--dim:#9DA7A1;--faint:#6F7A74;
--rule:#2B322F;--hi:#8DB3DC;--ok:#7CC79A;--warn:#E0B870;--bad:#EC9A86}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.6 -apple-system,BlinkMacSystemFont,"PingFang SC",
"Microsoft YaHei",sans-serif;-webkit-text-size-adjust:100%}
main{max-width:640px;margin:0 auto;padding:22px 14px 40px}
h1{font-size:21px;line-height:1.45;margin:4px 0 14px}
form{background:var(--card);border:1px solid var(--rule);border-radius:14px;padding:14px}
textarea{width:100%;min-height:150px;font:inherit;font-size:16px;color:var(--ink);background:transparent;
border:1px solid var(--rule);border-radius:10px;padding:10px 12px;resize:vertical}
textarea:focus{outline:2px solid var(--hi);outline-offset:1px;border-color:transparent}
.opt{display:flex;gap:10px;align-items:flex-start;margin:12px 0 0;cursor:pointer}
.opt input{width:20px;height:20px;margin:2px 0 0;flex:none;accent-color:var(--hi)}
.opt b{font-weight:600}.opt small{display:block;color:var(--dim);font-size:13px;line-height:1.5}
button{margin-top:16px;width:100%;min-height:46px;font:inherit;font-size:16px;font-weight:600;border:0;border-radius:10px;
background:var(--hi);color:#fff;cursor:pointer}button[disabled]{opacity:.5;cursor:default}
.msg{font-size:14px;margin:10px 2px 0;min-height:1.6em}.msg.ok{color:var(--ok)}.msg.warn{color:var(--warn)}
.msg.bad{color:var(--bad)}
.hint{color:var(--faint);font-size:13px;margin:16px 2px 0}.hint li{margin:3px 0}
"""


def inbox_html() -> str:
    return ("<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1,viewport-fit=cover\">"
            f"<title>收素材</title><style>{INBOX_CSS}</style></head><body><main>"
            "<h1>看到喜欢的文章顺手贴在这里吧。</h1>"
            f'<form id="clip" action="./_data/{INBOX_TABLE}" method="post">'
            '<textarea name="text" maxlength="2000" placeholder="粘贴文章链接（可以多条），或者直接贴一段文字" '
            'aria-label="链接或文字" required></textarea>'
            '<label class="opt"><input type="checkbox" name="ref" value="1"><span><b>选题参考</b>'
            "<small>进入待选题，下一张选题卡的第三区「待选题」里推荐</small></span></label>"
            '<label class="opt"><input type="checkbox" name="key" value="1"><span><b>重点素材</b>'
            "<small>写观点金句稿时优先引用</small></span></label>"
            '<button type="submit">提交</button><p class="msg" id="msg" role="status"></p></form>'
            '<ul class="hint">'
            "<li>链接的文章原文全文存进腾讯文档「素材文件夹/手工」，AI 分析关键词、品牌、事实、观点和热度，"
            "登记到素材收集表，来源类型「手工录入」。</li>"
            "<li>没有链接的文字原样存一条。链接前后的文字记作备注。</li>"
            "<li>短链（t.cn、b23.tv 这类）请先点开，复制打开后的地址。</li>"
            "<li>10 分钟内处理完，结果推到「改稿台」。</li></ul>"
            f"</main><script>{INBOX_JS}</script></body></html>\n")


def clean_options(options: list[str]) -> list[str]:
    """活页选项：不能含「、」（多选分隔符，10-29 实测报 field_option_invalid），≤40 字，去重，≤50 个。"""
    out: list[str] = []
    for o in options:
        o = re.sub(r"\s+", " ", str(o).replace("、", "，")).strip()[:40]
        if o and o not in out:
            out.append(o)
    return out[:50]


def parse_action(values: dict) -> dict | None:
    """选题卡按钮的一行提交：{tid, act: 生文/待选, types, style, opinion}。"""
    m = TID_RE.search(str(values.get("tid") or ""))
    act = str(values.get("act") or "").strip()
    if not m or act not in TOPIC_ACTS:
        return None
    types = [t for t in DTYPES if t in as_list(values.get("types"))]
    style = str(values.get("style") or "官方资讯").strip()
    style = style if style in ("官方资讯", "观点金句") else "官方资讯"
    return {"tid": m.group(0), "act": act, "types": types, "style": style,
            "opinion": str(values.get("opinion") or "").strip(),
            "remark": str(values.get("remark") or "").strip()}


def parse_domestic(values: dict) -> dict | None:
    """国内热点卡「确认生文」的一行提交：{term, material_ids, types, remark}。"""
    mids = [x for x in re.split(r"[,\s]+", str(values.get("mids") or "")) if x]
    if not mids:
        return None
    types = [t for t in DTYPES if t in as_list(values.get("types"))] or ["长文"]
    return {"term": str(values.get("term") or "").strip(), "material_ids": mids[:20], "types": types,
            "remark": str(values.get("remark") or "").strip()}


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
.grp-h small{font-weight:400;color:var(--faint);margin-left:6px}
.topic{background:var(--card);border:1px solid var(--rule);border-radius:14px;padding:14px 14px 12px;margin:0 0 12px}
.topic h3{font-size:17px;line-height:1.45;margin:0 0 6px}
.no{display:inline-block;background:var(--hi);color:#fff;border-radius:6px;font-size:13px;padding:0 7px;margin-right:6px;
vertical-align:2px}
.tags{font-size:12px;color:var(--faint);margin:0 0 8px}
.tags b{color:var(--warn);font-weight:600}
.pool{font-size:13px;color:var(--hi);background:var(--hi-bg);border-radius:6px;padding:2px 8px;margin:-4px 0 8px;
display:inline-block}
.why{margin:0 0 8px;padding-left:18px;font-size:15px}.why li{margin:2px 0}
.links{margin:0 0 10px;padding:0;list-style:none;font-size:14px}.links li{margin:3px 0;word-break:break-all}
.links a{color:var(--hi);text-decoration:none}.links span{color:var(--faint);margin-right:4px}
.ops{display:flex;flex-wrap:wrap;gap:8px;align-items:flex-start}
.btn{display:inline-block;font:inherit;font-size:15px;min-height:40px;padding:0 16px;border-radius:10px;cursor:pointer;
border:1px solid var(--hi);background:transparent;color:var(--hi);list-style:none;line-height:38px}
.btn.primary{background:var(--hi);color:#fff}.btn[disabled]{opacity:.45;cursor:default}
details.gen{flex:1 1 100%}details.gen>summary{display:inline-block}details.gen>summary::-webkit-details-marker{display:none}
details.gen[open]>summary{opacity:.6}
.panel{border:1px dashed var(--rule);border-radius:10px;padding:10px 12px;margin-top:8px}
.panel .row{margin:0 0 10px}.panel .lab{display:block;font-size:13px;color:var(--dim);margin:0 0 4px}
.chk{display:inline-flex;align-items:center;gap:4px;margin:0 14px 4px 0;font-size:15px}
.chk input{width:18px;height:18px}
select,textarea{width:100%;font:inherit;font-size:15px;color:var(--ink);background:transparent;border:1px solid var(--rule);
border-radius:10px;padding:8px 10px}
textarea{min-height:70px}
.msg{font-size:14px;margin:8px 0 0;min-height:0}.msg.ok{color:var(--ok)}.msg.warn{color:var(--warn)}.msg.bad{color:var(--bad)}
.others{margin:22px 2px 6px;font-size:15px}.others a{color:var(--hi)}
.hint{color:var(--faint);font-size:13px;margin:6px 2px}
.xd{background:var(--card);border:1px solid var(--rule);border-radius:14px;padding:12px 14px;margin:0 0 12px;font-size:14px}
.xd summary{cursor:pointer;font-weight:600;color:var(--dim)}.xd ul{margin:6px 0 0;padding-left:18px}.xd li{margin:3px 0;word-break:break-all}
.xd a{color:var(--hi);text-decoration:none}.xd .t{color:var(--faint);margin-right:6px}.xd .bad{color:var(--bad)}
.cmd{display:block;font:12px/1.5 ui-monospace,Menlo,monospace;background:var(--bg);border:1px solid var(--rule);border-radius:8px;
padding:8px 10px;margin:8px 0 0;word-break:break-all;white-space:pre-wrap;user-select:all;-webkit-user-select:all}
"""

CARD_JS = r"""
(function(){
  var T='./_data/topic_act';
  function all(s,r){return (r||document).querySelectorAll(s);}
  function each(l,f){for(var i=0;i<l.length;i++)f(l[i]);}
  function say(a,cls,t){var m=a.querySelector('.msg');m.className='msg '+cls;m.textContent=t;}
  function lock(a){each(all('button,input,select,textarea',a),function(x){x.disabled=true;});
    var d=a.querySelector('details');if(d)d.open=false;}
  function done(a,row){
    lock(a);
    say(a,'ok',row.act==='待选'?'已移入待选，之后的选题卡会在「待选题」里再推荐。'
      :'已确认生文（'+row.types+'），在 OpenClaw 发 /pull 出草稿，链接推到改稿台。');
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
      var a=f.closest?f.closest('.topic'):f.parentNode.parentNode,row={},types=[];
      new FormData(f).forEach(function(v,n){if(n==='types')types.push(String(v));else row[n]=String(v).trim();});
      row.types=types.join('、');
      if(row.act==='生文'){
        if(!types.length){say(a,'bad','先勾生文链路：快讯 / 长文 / 图文（可多选）。');return;}
        if(row.style==='观点金句'&&!row.opinion&&(types.length>1||types[0]!=='快讯')){
          say(a,'bad','选了观点金句，要写上你的观点。');return;}
      }
      var b=f.querySelector('button[type="submit"]');if(b)b.disabled=true;
      say(a,'warn','提交中…');
      fetch(f.getAttribute('action'),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(row)})
        .then(function(r){return r.json().catch(function(){return {};}).then(function(x){return {ok:r.ok,status:r.status,b:x};});})
        .then(function(x){
          if(!x.ok){var e=new Error((x.b&&x.b.error&&x.b.error.message)||'');e.status=x.status;
            e.code=x.b&&x.b.error&&x.b.error.code;throw e;}
          done(a,row);
        })['catch'](function(e){if(b)b.disabled=false;say(a,'bad','没提交上：'+explain(e));});
    });
  });
  if(/[?&]space_submitted=topic_act/.test(location.search)){
    var bn=document.getElementById('banner');bn.textContent='已收到，发 /pull 后处理。';bn.style.display='block';
  }
  if(window.fetch)fetch(T+'.json',{cache:'no-store'}).then(function(r){return r.ok?r.json():null;}).then(function(d){
    var rows=(d&&d.rows)||[];
    each(rows,function(r){
      if(!r._mine||r._status==='rejected')return;
      var a=document.querySelector('.topic[data-tid="'+r.tid+'"]');
      if(a&&!a.getAttribute('data-keep'))done(a,r);
    });
  })['catch'](function(){});
})();
"""

DOMESTIC_JS = r"""
(function(){
  function each(l,f){for(var i=0;i<l.length;i++)f(l[i]);}
  function say(a,c,t){var m=a.querySelector('.msg');if(m){m.className='msg '+c;m.textContent=t;}}
  function lock(a){each(a.querySelectorAll('button,input,select,textarea'),function(x){x.disabled=true;});
    var d=a.querySelector('details');if(d)d.open=false;}
  function topicOf(f){return f.closest?f.closest('.topic'):f.parentNode;}
  each(document.querySelectorAll('form.gact'),function(f){
    f.addEventListener('submit',function(ev){
      if(!window.fetch)return;
      ev.preventDefault();
      var a=topicOf(f),row={},types=[];
      new FormData(f).forEach(function(v,n){if(n==='types')types.push(String(v));else row[n]=String(v).trim();});
      row.types=types.join('、');
      if(!types.length){say(a,'bad','先勾生文链路：快讯 / 长文 / 图文（可多选）。');return;}
      var b=f.querySelector('button[type="submit"]');if(b)b.disabled=true;
      say(a,'warn','提交中…');
      fetch(f.getAttribute('action'),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(row)})
        .then(function(r){return r.json().catch(function(){return {};}).then(function(x){return {ok:r.ok,status:r.status,b:x};});})
        .then(function(x){
          if(!x.ok){var c=x.b&&x.b.error&&x.b.error.code;var e=new Error(c==='append_rate_limited'?'点得太快了，稍等再点。':
            (x.status===403?'需要用你自己的活页账号打开（服务号里的链接）。':'没提交上，再点一次。'));throw e;}
          lock(a);say(a,'ok','已确认生文（'+row.types+'），在 OpenClaw 发 /pull 出草稿，链接推到改稿台。');
        })['catch'](function(e){if(b)b.disabled=false;say(a,'bad',e.message);});
    });
  });
  if(/[?&]space_submitted=gen_act/.test(location.search)){
    var bn=document.getElementById('banner');if(bn){bn.textContent='已收到，发 /pull 后处理。';bn.style.display='block';}
  }
  if(window.fetch)fetch('./_data/gen_act.json',{cache:'no-store'}).then(function(r){return r.ok?r.json():null;}).then(function(d){
    each((d&&d.rows)||[],function(r){
      if(!r._mine||r._status==='rejected')return;
      var a=document.querySelector('.topic[data-term="'+String(r.term||'').replace(/"/g,'')+'"]');
      if(a)lock(a);
    });
  })['catch'](function(){});
})();
"""


def _e(s: Any) -> str:
    return html.escape(str(s or ""), quote=True)


def _topic_block(n: int, t: dict) -> str:
    tid = _e(t["id"])
    tag = topic_tag(t)
    grade, _, rest = tag.partition("｜")
    rest = _e(rest).replace("媒体信源", "<b>媒体信源</b>")
    score = f"选题分 {float(t.get('score') or 0):.2f} · {grade} 级"
    reasons = [score] + list(t.get("reasons") or [])
    why = "".join(f"<li>{_e(r)}</li>" for r in reasons)
    links = []
    for j, ln in enumerate((t.get("links") or [])[:3], 1):
        txt = _e(link_text(ln))
        url = ln.get("url") or ""
        links.append(f'<li><span>link{j}</span><a href="{_e(url)}" target="_blank" rel="noopener">{txt}</a></li>'
                     if url.startswith("http") else f"<li><span>link{j}</span>{txt}</li>")
    off = t.get("official") or {}
    if off.get("doc_url"):
        links.append(f'<li><span>官方原件</span><a href="{_e(off["doc_url"])}" target="_blank" rel="noopener">'
                     f'{_e(off.get("doc_title") or "打开")}</a></li>')
    chks = "".join(f'<label class="chk"><input type="checkbox" name="types" value="{d}">{i} {d}</label>'
                   for i, d in enumerate(DTYPES, 1))
    hidden = f'<input type="hidden" name="tid" value="{tid}">'
    gen = (f'<details class="gen"><summary class="btn primary">确认生文</summary>'
           f'<form class="act panel" action="./_data/{ACT_TABLE}" method="post">{hidden}'
           f'<input type="hidden" name="act" value="生文">'
           f'<div class="row"><span class="lab">生文链路（可多选）</span>{chks}</div>'
           f'<div class="row"><span class="lab">文风</span><select name="style">'
           f'<option value="官方资讯">官方资讯</option><option value="观点金句">观点金句</option></select></div>'
           f'<div class="row"><span class="lab">我的观点（选观点金句必填）</span>'
           f'<textarea name="opinion" maxlength="500"></textarea></div>'
           f'<div class="row"><span class="lab">补充/要求（角度、侧重或其他参考，可不填）</span>'
           f'<textarea name="remark" maxlength="500" placeholder="例：从普通开发者视角切入；重点讲成本变化；别写成新闻通稿"></textarea></div>'
           f'<button type="submit" class="btn primary">提交生文</button></form></details>')
    if bool(t.get("held_at")):
        hold = '<button type="button" class="btn" disabled>已在待选</button>'
    else:
        hold = (f'<form class="act" action="./_data/{ACT_TABLE}" method="post">{hidden}'
                f'<input type="hidden" name="act" value="待选">'
                f'<button type="submit" class="btn">移入待选</button></form>')
    keep = ' data-keep="1"' if bool(t.get("held_at")) else ""
    pool = f'<div class="pool">入选：{_e(t["pool_note"])}</div>' if t.get("pool_note") else ""
    return (f'<article class="topic" data-tid="{tid}"{keep}>'
            f'<h3><span class="no">推荐{n}</span>{_e(t["title"])}</h3>'
            f'<div class="tags">{rest}</div>{pool}'
            f'<ul class="why">{why}</ul><ul class="links">{"".join(links)}</ul>'
            f'<div class="ops">{hold}{gen}</div><p class="msg" role="status"></p></article>')


def x_digest_html(xd: dict | None) -> str:
    """早 8 卡顶部「X 订阅推送清单」（默认收起）。"""
    if not xd or not xd.get("accounts"):
        return ""
    rows, quiet = [], []
    for a in xd["accounts"]:
        if a["items"]:
            sub = "".join(f'<li><span class="t">{_e(x["time"])}</span><a href="{_e(x["url"])}" target="_blank" '
                          f'rel="noopener">{_e(short(x["title"], 50))}</a></li>' for x in a["items"])
            more = f'<li class="t">另有 {a["more"]} 条</li>' if a["more"] else ""
            rows.append(f'<li><b>{_e(a["handle"])}</b> {len(a["items"]) + a["more"]} 条<ul>{sub}{more}</ul></li>')
        elif a["state"].startswith("采集失败"):
            rows.append(f'<li><b>{_e(a["handle"])}</b> <span class="bad">{_e(a["state"])}</span></li>')
        else:
            quiet.append(a["handle"])
    if quiet:
        rows.append(f'<li class="t">本场无更新：{_e("、".join(quiet))}</li>')
    return (f'<details class="xd"><summary>X 订阅推送清单 · {xd["total"]} 个账号 / 有更新 {xd["updated"]} / '
            f'失败 {xd["failed"]}</summary><ul>{"".join(rows)}</ul></details>')


def card_html(when: datetime, sections: list[tuple[str, list[dict]]], others: int, sheet_url: str | None,
              xd: dict | None = None) -> str:
    total = sum(len(x) for _, x in sections)
    body: list[str] = []
    n = 0
    notes = {"热点": "最新订阅资讯聚合", "日历": "选题日历里的今天", "待选": "手工素材优先 · 结合全部素材和待选综合排序"}
    labels = dict(SECTIONS)
    for key, items in sections:
        if not items:
            continue
        body.append(f'<h2 class="grp-h">{_e(labels.get(key, key))}<small>{_e(notes.get(key, ""))}</small></h2>')
        for t in items:
            n += 1
            body.append(_topic_block(n, t))
    if not n:
        body.append('<p class="hint">本场没有达到上卡标准的选题。</p>')
    sheet = (f'<a href="{_e(sheet_url)}" target="_blank" rel="noopener">选题登记表</a>' if sheet_url else "选题登记表")
    stamp = when.strftime("%Y/%m/%d %H:%M")
    return ("<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1,viewport-fit=cover\">"
            f"<title>选题卡｜{stamp}</title><style>{CARD_CSS}</style></head><body><main>"
            f"<h1>选题卡</h1><p class=\"sub\">{stamp} · 推荐 {total} 个</p>"
            "<p class=\"banner\" id=\"banner\" style=\"display:none\"></p>"
            + x_digest_html(xd)
            + "".join(body)
            + f'<p class="others">others：本场另有 {others} 个候选 &gt;&gt; {sheet}</p>'
            "<p class=\"hint\">「确认生文」勾链路后提交，再在 OpenClaw 发 /pull 出草稿（不拉不生文）；"
            "「移入待选」先放着，之后的选题卡在「待选题」里再推荐。"
            "观点和补充/要求不论文风都会带给模型；要的内容素材里没有，会先全网检索补料。</p>"
            f"</main><script>{CARD_JS}</script></body></html>\n")


def domestic_card_html(when: datetime, clusters: list[dict], hours: int = 72) -> str:
    """16:00 国内热点卡：近 72 小时国内源的主题词簇。每个热点下方「确认生文」（勾链路 + 补充/要求），发 /pull 出稿。"""
    stamp = when.strftime("%Y/%m/%d %H:%M")
    body = []
    for i, k in enumerate(clusters, 1):
        term = _e(k["term"])
        links = "".join(
            f'<li><span>link{j}</span><a href="{_e(m["url"])}" target="_blank" rel="noopener">'
            f'{_e(m.get("author") or "—")}｜{_e(short(m.get("title") or "", 30))}</a></li>'
            for j, m in enumerate(k["reps"], 1))
        chks = "".join(f'<label class="chk"><input type="checkbox" name="types" value="{d}"'
                       f'{" checked" if d == "长文" else ""}>{j} {d}</label>' for j, d in enumerate(DTYPES, 1))
        span = f'{fmt_time(k["earliest"])[5:]} – {fmt_time(k["latest"])[5:]}'
        gen = (f'<details class="gen"><summary class="btn primary">确认生文</summary>'
               f'<form class="gact panel" action="./_data/{DOMESTIC_ACT_TABLE}" method="post">'
               f'<input type="hidden" name="term" value="{term}">'
               f'<input type="hidden" name="mids" value="{_e(",".join(k["material_ids"]))}">'
               f'<div class="row"><span class="lab">生文链路（可多选）</span>{chks}</div>'
               f'<div class="row"><span class="lab">补充/要求（角度、侧重，可不填）</span>'
               f'<textarea name="remark" maxlength="500" placeholder="例：从国内开发者视角切入；重点讲和海外的差距"></textarea></div>'
               f'<button type="submit" class="btn primary">提交生文</button></form></details>')
        body.append(f'<article class="topic" data-term="{term}"><h3><span class="no">热点{i}</span>{term}</h3>'
                    f'<div class="tags">出现 {k["count"]} 次 · 覆盖 {k["bloggers"]} 个博主 · {_e(span)}</div>'
                    f'<ul class="links">{links}</ul>'
                    f'<div class="ops">{gen}</div><p class="msg" role="status"></p></article>')
    if not body:
        body.append(f'<p class="hint">近 {hours} 小时国内源没有可聚合的素材。</p>')
    return ("<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1,viewport-fit=cover\">"
            f"<title>国内热点｜{stamp}</title><style>{CARD_CSS}</style></head><body><main>"
            f"<h1>国内热点</h1><p class=\"sub\">{stamp} · 近 {hours} 小时 · {len(clusters)} 个主题，按出现次数排序</p>"
            "<p class=\"banner\" id=\"banner\" style=\"display:none\"></p>"
            + "".join(body)
            + "<p class=\"hint\">「确认生文」勾链路后提交，再在 OpenClaw 发 /pull 出草稿（不拉不生文）；"
            "补充/要求会带给模型作参考。</p>"
            f"</main><script>{DOMESTIC_JS}</script></body></html>\n")


def parse_desk(values: dict) -> dict | None:
    m = DID_RE.search(str(values.get("draft") or ""))
    action = str(values.get("action") or "").strip()
    if not m or action not in ACTIONS:
        return None
    return {"draft_id": m.group(0), "action": action, "note": str(values.get("note") or "").strip()}


def _cell(s: Any) -> str:
    return str(s if s is not None else "").replace("|", "／").replace("\n", " ")


def report_markdown(when: datetime, session: str, rows: list[dict], long_fail: list[str]) -> str:
    """采集报告：本场各源订阅成功/失败情况（rows 是 collect_stats 的行）。"""
    lines = [f"# 采集报告｜{when.strftime('%Y/%m/%d %H:%M')}", "", f"场次：{session}", ""]
    if not rows:
        return "\n".join(lines + ["本场没有采集记录（采集任务没跑或还没跑完）。", ""])
    ok = [r for r in rows if r["status"] == "成功"]
    idle = [r for r in rows if r["status"] == "无更新"]
    bad = [r for r in rows if r["status"] == "失败"]
    new = sum(r["new_items"] or 0 for r in rows)
    stored = sum(r["stored"] or 0 for r in rows)
    lines += [f"共 {len(rows)} 个源：有新内容 {len(ok)}，无更新 {len(idle)}，失败 {len(bad)}；"
              f"本窗口新条目 {new}，进暂存 {stored}。", "", "## 按组", "",
              "| 组 | 成功/总数 | 失败 | 新条目 | 进暂存 |", "|---|---|---|---|---|"]
    groups: dict[str, list[dict]] = {}
    for r in rows:
        groups.setdefault(r["grp"] or "—", []).append(r)
    for g, rs in sorted(groups.items()):
        nb = sum(1 for r in rs if r["status"] == "失败")
        lines.append(f"| {g} | {len(rs) - nb}/{len(rs)} | {nb} | {sum(r['new_items'] or 0 for r in rs)} | "
                     f"{sum(r['stored'] or 0 for r in rs)} |")
    if bad:
        reasons: dict[str, int] = {}
        for r in bad:
            k = (r["reason"] or "其他").split("：")[0]
            k = "HTTP 错误" if k.startswith("HTTP") else k
            reasons[k] = reasons.get(k, 0) + 1
        lines += ["", f"## 失败的源（{len(bad)}）", "",
                  "失败原因：" + "，".join(f"{k} {v}" for k, v in sorted(reasons.items(), key=lambda x: -x[1])), "",
                  "| 源 | 组 | 方式 | 原因 |", "|---|---|---|---|"]
        for r in sorted(bad, key=lambda r: (r["grp"] or "", r["source_name"] or "")):
            lines.append(f"| {_cell(r['source_name'])} | {r['grp']} | {_cell(r['method'])} | {_cell(r['reason'] or '—')} |")
    if ok:
        lines += ["", f"## 有新内容的源（{len(ok)}）", "", "| 源 | 新条目 | 进暂存 |", "|---|---|---|"]
        for r in sorted(ok, key=lambda r: -(r["new_items"] or 0)):
            lines.append(f"| {_cell(r['source_name'])} | {r['new_items'] or 0} | {r['stored'] or 0} |")
    if long_fail:
        lines += ["", f"## 连续 7 天都失败的源（{len(long_fail)}）", "", "，".join(long_fail)]
    lines += ["", "明细在腾讯文档「素材收集表 › 采集统计」。", ""]
    return "\n".join(lines)


def desk_markdown(notices: list[dict], drafts: list[dict], at: datetime) -> str:
    lines = [f"# 改稿台", "", f"更新于 {at.strftime('%Y/%m/%d %H:%M')}", "", "## 最新提醒", ""]
    if not notices:
        lines.append("暂无。")
    for n in notices:
        t = fmt_time(n.get("created_at"))
        link = f"　[打开]({n['url']})" if n.get("url") else ""
        lines.append(f"- {t[5:]}｜{n.get('title')}{link}")
    lines += ["", "## 进行中的稿件", ""]
    if not drafts:
        lines.append("暂无。")
    else:
        lines += ["| 稿件 | 版本 | 状态 | 草稿页 |", "|---|---|---|---|"]
        for d in drafts:
            pg = f"[打开]({d['page_url']})" if d.get("page_url") else "—"
            lines.append(f"| {short(d.get('title') or '', 22)}（{d.get('dtype') or ''}） | {d.get('version_label')} | "
                         f"{d.get('status')} | {pg} |")
    lines += ["", "## 怎么改稿", "",
              "每篇草稿有自己的页面（活页文件夹「内容工厂 · 草稿」），每出一版推送一次：",
              "",
              "1. 在草稿页底部写修改建议，提交后大模型按建议改写，出下一版（v0.1 → v0.2 … v0.9 → v0.91 … v0.99）。",
              "2. 满意了点「定稿」：标题改成 V1.0，存进腾讯文档「发稿箱」，再推送到勾选的地方（现在是腾讯文档「定稿转存」）。",
              "3. 不要了点「放弃」；改到 v0.99 还不满意，页面上会建议「重写一篇」。",
              "", "草稿页上点完按钮，在 OpenClaw 发 /pull 才会处理（不拉不改）；也可以直接发 /revise 带上稿件 ID 和建议。",
              "改稿失败时建议会保留，下次 /pull 自动重试。发文登记表只记录定稿与发布结果。"]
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
        pages = (("card", CARD_TITLE, "# 选题卡\n\n每天 08:00 自动更新（海外）。\n"),
                 ("report", REPORT_TITLE, "# 采集报告\n\n每场选题卡推送时一起更新。\n"),
                 ("desk", DESK_TITLE, desk_markdown([], [], now())),
                 ("inbox", INBOX_TITLE, "# 收素材\n"),
                 ("domestic", DOMESTIC_TITLE, "# 国内热点\n\n每天 16:00 自动更新。\n"))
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
        if self.lp.drop_table(card, "confirm"):  # 旧版「确认选题」下拉表单，换成每个选题下面的按钮
            log.info("已删除选题卡旧表单 confirm")
        self.lp.ensure_append_table(card, ACT_TABLE, ACT_COLUMNS)
        self._ensure_domestic_table()
        self._retire_desk_form()
        self._setup_inbox()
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
    def publish_card(self, page_html: str, note: str) -> dict:
        pid = self._pid("card")
        r = self.lp.publish(page_html, proposal_id=pid, note=note, quiet=False, filename="index.html")
        if r.get("url"):
            self.layout["card"]["url"] = r["url"]
            self.save()
        self._push(pid, r)
        return r

    def read_actions(self) -> list[dict]:
        return [x for x in (parse_action(v) for v in self._new_rows("card", ACT_TABLE)) if x]

    # ---------- 国内热点卡 ----------
    def _ensure_domestic_table(self) -> None:
        """国内热点卡页面上建「确认生文」数据表（gen_act），只建一次。"""
        dom = self.layout.get("domestic")
        if not dom or not dom.get("proposal_id") or dom.get("gen_act"):
            return
        self.lp.ensure_append_table(dom["proposal_id"], DOMESTIC_ACT_TABLE, DOMESTIC_ACT_COLUMNS)
        dom["gen_act"] = True
        self.save()

    def publish_domestic(self, page_html: str, note: str) -> dict:
        """没跑过新版 setup 也能发：第一次发布时建页面。"""
        if not self.layout.get("domestic"):
            fid = self.layout.get("folder_id") or self.lp.ensure_folder(FOLDER, "选题卡与改稿台（系统自动维护）")
            page = self.lp.find_page(DOMESTIC_TITLE)
            if page:
                self.layout["domestic"] = {"proposal_id": page["proposal_id"], "url": page.get("default_url")}
            else:
                r = self.lp.publish(page_html, title=DOMESTIC_TITLE, folder_id=fid, note=note, quiet=False,
                                    filename="index.html")
                pid = r.get("proposal_id") or (self.lp.find_page(DOMESTIC_TITLE) or {}).get("proposal_id")
                self.layout["domestic"] = {"proposal_id": pid, "url": r.get("url") or r.get("default_url")}
                self.save()
                self._ensure_domestic_table()
                self._push(pid, r)
                return r
        self._ensure_domestic_table()
        pid = self._pid("domestic")
        r = self.lp.publish(page_html, proposal_id=pid, note=note, quiet=False, filename="index.html")
        if r.get("url"):
            self.layout["domestic"]["url"] = r["url"]
        self.save()
        self._push(pid, r)
        return r

    def read_domestic_actions(self) -> list[dict]:
        if not self.layout.get("domestic"):
            return []
        return [x for x in (parse_domestic(v) for v in self._new_rows("domestic", DOMESTIC_ACT_TABLE)) if x]

    # ---------- 采集报告 ----------
    def publish_report(self, md: str, note: str) -> dict | None:
        if not self.layout.get("report"):
            log.info("活页「采集报告」页面还没建（跑一次 setup），这次不发")
            return None
        pid = self._pid("report")
        r = self.lp.publish(md, proposal_id=pid, note=note, quiet=False)
        if r.get("url"):
            self.layout["report"]["url"] = r["url"]
            self.save()
        self._push(pid, r)
        return r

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

    # ---------- 收素材 ----------
    def _retire_desk_form(self) -> None:
        """改稿改到每篇草稿自己的页面上：改稿台旧的「改稿」表单，没读完的提交先收进 backlog，再删表。"""
        pid = self._pid("desk")
        if "revise" not in self.lp.tables(pid):
            return
        backlog = self.layout.setdefault("desk_backlog", [])
        backlog += [x for x in (parse_desk(v) for v in self._new_rows("desk", "revise")) if x]
        self.save()
        self.lp.drop_table(pid, "revise")
        log.info("已删除改稿台旧表单 revise（未读 %d 条转入 backlog）", len(backlog))

    def _setup_inbox(self) -> None:
        """收素材页：自己画的 HTML（一个输入框 + 勾选项），提交写进数据表 clip。
        旧版平台表单 inbox：没读完的提交先收进 backlog，再删表（不然页面上会多一个表单按钮）。"""
        pid = self._pid("inbox")
        self.lp.ensure_append_table(pid, INBOX_TABLE, INBOX_COLUMNS)
        if "inbox" in self.lp.tables(pid):
            backlog = self.layout.setdefault("inbox_backlog", [])
            backlog += [x for x in (parse_inbox(v) for v in self._new_rows("inbox", "inbox")) if x]
            self.save()
            self.lp.drop_table(pid, "inbox")
            log.info("已删除收素材旧表单 inbox（未读 %d 条转入 backlog）", len(backlog))
        if self.layout["inbox"].get("ver") != INBOX_VER:
            r = self.lp.publish(inbox_html(), proposal_id=pid, note="收素材页面改版", quiet=True, filename="index.html")
            self.layout["inbox"]["ver"] = INBOX_VER
            if r.get("url"):
                self.layout["inbox"]["url"] = r["url"]

    def read_inbox(self) -> list[dict]:
        if not self.layout.get("inbox"):
            return []
        out = self.layout.pop("inbox_backlog", None) or []
        if out:
            self.save()
        return out + [x for x in (parse_inbox(v) for v in self._new_rows("inbox", INBOX_TABLE)) if x]

    # ---------- 内部 ----------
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
