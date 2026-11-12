"""WF-03 选题加工：打分、聚类、去重、选题分与等级；WF-04 选题卡正文。"""
from __future__ import annotations

import math
import re
from datetime import datetime
from statistics import median

from rapidfuzz import fuzz

from .util import fmt_time, short

GRADE_A, GRADE_B = 0.8, 0.6


def density_score(d: dict | None) -> float:
    if not d:
        return 0.0
    total = 0.0
    for k in ("subject", "numbers", "conditions", "traceable"):
        try:
            total += max(0.0, min(2.5, float(d.get(k, 0))))
        except (TypeError, ValueError):
            pass
    return round(total, 2)


def heat_norm(raw: float | None) -> float | None:
    """真实互动数 → 0–100（对数刻度：10≈21，100≈40，1万≈80，10万封顶）。没有就返回 None，不估算。"""
    if raw is None:
        return None
    return round(min(100.0, 20 * math.log10(1 + max(0.0, raw))), 1)


def timeliness(published: datetime | None, at: datetime) -> float:
    if not published:
        return 0.0
    hours = max(0.0, (at - published).total_seconds() / 3600)
    return max(0.0, 1 - hours / 24)


def fill_heat(heats: list[float | None]) -> tuple[list[float | None], str]:
    """本批全部没有热度 → mode=none；部分没有 → 用同批中位数补。"""
    present = [h for h in heats if h is not None]
    if not present:
        return heats, "none"
    med = median(present)
    return [h if h is not None else med for h in heats], "filled" if len(present) < len(heats) else "all"


def topic_score(density: float, heat: float | None, t: float, mode: str) -> float:
    if mode == "none" or heat is None:
        return round((0.5 * density / 10 + 0.2 * t) / 0.7, 3)
    return round(0.5 * density / 10 + 0.3 * heat / 100 + 0.2 * t, 3)


def grade(score: float) -> str:
    return "A" if score >= GRADE_A else "B" if score >= GRADE_B else "C"


def norm_key(s: str | None) -> str:
    return re.sub(r"[\s·・,，。:：\-—_|｜]+", "", (s or "").lower())


def cluster(items: list[dict], threshold: int = 70) -> list[list[dict]]:
    """按「品牌 + 核心事件」聚类：event_key 相同，或同品牌且标题相似。"""
    groups: list[list[dict]] = []
    for it in items:
        key = norm_key(it.get("event_key"))
        brand = set(filter(None, re.split(r"[、,，/]", it.get("brand") or "")))
        placed = False
        for g in groups:
            head = g[0]
            hkey = norm_key(head.get("event_key"))
            hbrand = set(filter(None, re.split(r"[、,，/]", head.get("brand") or "")))
            same_event = key and key == hkey
            similar = (brand & hbrand) and fuzz.token_set_ratio(it.get("title") or "", head.get("title") or "") >= threshold
            if same_event or similar:
                g.append(it)
                placed = True
                break
        if not placed:
            groups.append([it])
    return groups


def duplicate_of(title: str, cluster_key: str, recent: list[dict], threshold: int = 75) -> dict | None:
    ck = norm_key(cluster_key)
    for r in recent:
        if ck and ck == norm_key(r.get("cluster_key")):
            return r
        if fuzz.token_set_ratio(title or "", r.get("title") or "") >= threshold:
            return r
    return None


def is_duplicate_topic(title: str, cluster_key: str, recent: list[dict], threshold: int = 75) -> bool:
    return duplicate_of(title, cluster_key, recent, threshold) is not None


SECTIONS = (("热点", "热点选题"), ("日历", "日历选题"), ("待选", "待选题"))


def topic_tag(t: dict) -> str:
    """〔A｜热点·媒体信源〕里的那段。"""
    tag = t.get("origin") or "热点"
    if tag == "日历" and t.get("event_date"):
        tag = f"日历·{t['event_date']}"
    if t.get("held_at"):
        tag += "·待选"
    if (t.get("official") or {}).get("media_only"):
        tag += "·媒体信源"
    return f"{t.get('grade') or 'B'}｜{tag}"


def link_text(ln: dict) -> str:
    """link 的显示文字：平台·发布人｜标题（老数据没有标题就用时间）。"""
    who = " · ".join(x for x in (ln.get("platform"), ln.get("author")) if x and x != "—") or "原文"
    tail = short(ln.get("title") or "", 28) or (ln.get("time") or "")
    return f"{who}｜{tail}" if tail else who


def x_digest_lines(xd: dict | None) -> list[str]:
    """早 8 卡顶部「X 订阅推送清单」的 Markdown 行（没配 x_api 源时为空）。"""
    if not xd or not xd.get("accounts"):
        return []
    lines = [f"## X 订阅推送清单 · {xd['total']} 个账号 / 有更新 {xd['updated']} / 失败 {xd['failed']}", ""]
    quiet = []
    for a in xd["accounts"]:
        if a["items"]:
            lines.append(f"- {a['handle']}　{len(a['items']) + a['more']} 条")
            lines += [f"  - {x['time']}　[{short(x['title'], 40)}]({x['url']})" for x in a["items"]]
            if a["more"]:
                lines.append(f"  - 另有 {a['more']} 条")
        elif a["state"].startswith("采集失败"):
            lines.append(f"- {a['handle']}　{a['state']}")
        else:
            quiet.append(a["handle"])
    if quiet:
        lines.append(f"- 本场无更新：{'、'.join(quiet)}")
    return lines + [""]


def card_markdown(when: datetime, sections: list[tuple[str, list[dict]]], others: int,
                  sheet_url: str | None = None, xd: dict | None = None) -> str:
    """选题卡的 Markdown 版（存进腾讯文档「选题卡」文件夹归档用；活页上发的是 board.card_html）。"""
    lines = [f"# 选题卡｜{when.strftime('%Y/%m/%d %H:%M')}", ""] + x_digest_lines(xd)
    n = 0
    for label, items in sections:
        if not items:
            continue
        lines += [f"## {label}", ""]
        for t in items:
            n += 1
            lines += [f"### 推荐{n}　{t['title']}　〔{topic_tag(t)}〕", "",
                      f"选题分 {float(t.get('score') or 0):.2f} · {t.get('grade') or 'B'} 级", ""]
            if t.get("pool_note"):
                lines += [f"入选：{t['pool_note']}（综合分 {t.get('pool_score')}，{t.get('pool_parts')}）", ""]
            for r in t.get("reasons") or []:
                lines.append(f"- {r}")
            for j, ln in enumerate((t.get("links") or [])[:3], 1):
                lines.append(f"- link{j}　[{link_text(ln)}]({ln.get('url') or ''})" if ln.get("url")
                             else f"- link{j}　{link_text(ln)}")
            off = t.get("official") or {}
            if off.get("doc_url"):
                lines.append(f"- 官方原件：[{off.get('doc_title') or '打开'}]({off['doc_url']})")
            lines.append("")
    if not n:
        lines += ["本场没有达到上卡标准的选题。", ""]
    sheet = f"[选题登记表]({sheet_url})" if sheet_url else "选题登记表"
    lines += ["---", "", f"others：本场另有 {others} 个候选 >> {sheet}", ""]
    return "\n".join(lines)


def topic_input(mats: list[dict]) -> str:
    """给 topic 提示词的输入：每条素材的平台、发布人、时间、热度、事实、观点。"""
    platforms = {(m.get("platform") or m.get("author") or "") for m in mats}
    head = f"共 {len(mats)} 条素材，来自 {len(platforms)} 个平台/媒体。"
    parts = [head]
    for m in mats:
        heat = m.get("engagement") or ("热度 %g/100" % m["heat"] if m.get("heat") is not None else "无热度数据")
        parts.append(
            f"[{m['id']}] 平台：{m.get('platform') or '—'}｜发布人：{m.get('author') or '—'}｜"
            f"时间：{fmt_time(m.get('published_at'), bool(m.get('date_only')))}｜{heat}\n"
            f"标题：{m.get('title')}\n事实：{m.get('facts') or '—'}\n观点：{m.get('quotes') or '—'}\n"
            f"摘要：{m.get('summary') or '—'}")
    return "\n\n".join(parts)


CONFIRM_RE = re.compile(r"【\s*确认\s*[｜|]\s*([^｜|】]+?)\s*(?:[｜|]\s*(官方资讯|观点金句)\s*)?"
                        r"(?:[｜|]\s*我的观点\s*[:：]\s*([^】]*))?】")
TID_RE = re.compile(r"T\d{8}-\d{2,3}")
TYPES = ("快讯", "长文", "图文")


def parse_card_confirmations(md: str) -> dict[str, dict]:
    """从选题卡笔记里读出你写的【确认｜…】，按所在选题归类。"""
    out: dict[str, dict] = {}
    cur: str | None = None
    for ln in (md or "").split("\n"):
        if ln.strip().startswith("怎么确认"):
            break
        if (m := TID_RE.search(ln)) and "【确认" not in ln:
            cur = m.group(0)
        for m in CONFIRM_RE.finditer(ln):
            tid = (TID_RE.search(ln).group(0) if TID_RE.search(ln) else cur)
            if not tid:
                continue
            types = [t for t in TYPES if t in m.group(1)]
            if not types:
                continue
            opinion = (m.group(3) or "").strip()
            if opinion in ("……", "…", "..."):
                opinion = ""
            out[tid] = {"types": types, "style": m.group(2) or "官方资讯", "opinion": opinion}
    return out


def link_entry(m: dict) -> dict:
    return {"author": m.get("author") or "—", "platform": m.get("platform") or "",
            "title": short(m.get("title") or "", 40),
            "time": fmt_time(m.get("published_at"), bool(m.get("date_only"))), "url": m.get("url") or ""}


def short_name(title: str) -> str:
    t = re.sub(r"[\s《》<>“”\"'：:，,。.!！?？|｜/\\]+", "", title or "")
    return short(t, 12).rstrip("…")


# ====================================================================== 选题卡第三区「待选题」的推荐链路
#
# 候选池：手工素材出的选题（7 天内）+ 表格「指定」的选题（推荐状态）+ 所有「待选」状态的选题。
# 综合分 = 0.35×来源 + 0.25×时效 + 0.20×印证 + 0.20×质量 + 新增加分 − 曝光扣分
#   来源  指定 1.0；手工 0.9（勾了重点素材 1.0）；其余移入待选的 0.5
#   时效  锚点到现在，7 天线性衰减到 0。手工按你提交的时间；待选按「自己的素材 + 后来的相关报道」里最新的发布时间
#   印证  近 7 天全部采集素材（入库的、没过线的都算）里有几个平台/媒体在说同一件事：1 个 0 分，4 个及以上满分
#   质量  出题时的选题分（事实密度 + 热度 + 时效）
#   新增  上次上卡之后又冒出相关报道：+0.10（值得再看一眼）
#   曝光  每上过一次卡 −0.12，最多 −0.36；上一张卡刚推过的（11 小时内）排到最后，候选不够才用
# 选位：手工素材先占，最多 2 个；剩下的位置在剩余手工和待选里按综合分挑。
POOL_W = {"source": 0.35, "fresh": 0.25, "support": 0.20, "quality": 0.20}
POOL_DAYS = 7
NEW_BONUS = 0.10
SHOW_PENALTY, SHOW_PENALTY_MAX = 0.12, 0.36
RECENT_HOURS = 11
MANUAL_SLOTS = 2


def _brands(m: dict) -> set[str]:
    return {x.strip().lower() for x in re.split(r"[、,，/]", m.get("brand") or "") if x.strip()}


def is_related(title: str, keys: set[str], brands: set[str], m: dict) -> bool:
    """素材 m 是不是在说这个选题：同一事件键；或同品牌且标题相近；或标题很像。"""
    if keys and norm_key(m.get("event_key")) in keys:
        return True
    sim = fuzz.token_set_ratio(title or "", m.get("title") or "")
    return (bool(brands & _brands(m)) and sim >= 55) or sim >= 70


def _hours(a: datetime | None, b: datetime) -> float:
    return max(0.0, (b - a).total_seconds() / 3600) if a else POOL_DAYS * 24.0


def pool_rank(cands: list[dict], own: dict[str, list[dict]], library: list[dict], at: datetime) -> list[dict]:
    """给候选池打分，按分从高到低返回（每个带 pool_score / pool_parts / pool_note / pool_recent）。

    own：选题ID → 它自己的素材；library：近 7 天全部采集素材（用来算印证和新增）。
    """
    out = []
    for t in cands:
        mats = own.get(t["id"]) or []
        mine = {m["id"] for m in mats}
        manual = t.get("origin") == "手工"
        keys = {k for k in (norm_key(m.get("event_key")) for m in mats) if k} | (
            {norm_key(t.get("cluster_key"))} if t.get("cluster_key") else set())
        brands = set().union(*(_brands(m) for m in mats)) if mats else set()
        rel = [m for m in library if m["id"] not in mine and is_related(t.get("title") or "", keys, brands, m)]

        source = 1.0 if t.get("origin") == "指定" else 0.9 if manual else 0.5
        if manual:
            anchor = max((m.get("created_at") for m in mats if m.get("created_at")), default=t.get("created_at"))
        else:
            anchor = max((m.get("published_at") for m in mats + rel if m.get("published_at")), default=t.get("created_at"))
        fresh = max(0.0, 1 - _hours(anchor, at) / (POOL_DAYS * 24))
        voices = {(m.get("platform") or m.get("author") or "").lower() for m in mats + rel} - {""}
        support = min(1.0, max(0, len(voices) - 1) / 3)
        quality = max(0.0, min(1.0, float(t.get("score") or 0.5)))
        since = t.get("pushed_at") or t.get("held_at") or t.get("created_at")
        new = [m for m in rel if since and m.get("created_at") and m["created_at"] > since]
        shown = int(t.get("card_count") or 0)
        score = (POOL_W["source"] * source + POOL_W["fresh"] * fresh + POOL_W["support"] * support
                 + POOL_W["quality"] * quality + (NEW_BONUS if new else 0)
                 - min(SHOW_PENALTY_MAX, SHOW_PENALTY * shown))
        recent = bool(t.get("pushed_at")) and _hours(t["pushed_at"], at) < RECENT_HOURS

        note = ["指定选题" if t.get("origin") == "指定" else "手工素材" if manual else "待选"]
        if manual and anchor:
            note[0] += f" {anchor.strftime('%m-%d')} 提交"
        elif t.get("held_at"):
            note[0] += f" {t['held_at'].strftime('%m-%d')} 移入"
        if len(voices) > 1:
            note.append(f"近 {POOL_DAYS} 天 {len(voices)} 个平台在说")
        if new:
            note.append(f"上次推荐后新增 {len(new)} 条相关报道")
        if shown:
            note.append(f"第 {shown + 1} 次推荐")
        out.append(dict(t, pool_score=round(score, 3), pool_recent=recent, pool_note=" · ".join(note),
                        pool_parts={"来源": source, "时效": round(fresh, 2), "印证": round(support, 2),
                                    "质量": round(quality, 2), "新增": len(new), "曝光": shown}))
    return sorted(out, key=lambda x: (x["pool_recent"], -x["pool_score"], x["id"]))


def pick_pool(ranked: list[dict], n: int = 3) -> list[dict]:
    """手工素材先占（最多 MANUAL_SLOTS 个），剩下的位置在剩余候选里按综合分挑。ranked 已排好序。"""
    manual = [t for t in ranked if t.get("origin") == "手工"][:min(MANUAL_SLOTS, n)]
    rest = [t for t in ranked if t not in manual]
    return (manual + rest)[:n]
