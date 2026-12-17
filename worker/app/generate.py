"""生文链路：事实底稿 → 初稿 → 文风改写 → 事实核对 → 去 AI 味 → 再核对 → 配图 prompt。"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

import yaml

from rapidfuzz import fuzz

from . import config, prompts
from .clients.deepseek import LLM, LLMError

WORD_LIMITS = {"短讯": (125, 160), "快讯": (500, 800), "长文": (3000, 5000), "图文": (0, 140)}
SLOT_RE = re.compile(r"【配图\d+｜[^】]*】")


@dataclass
class DraftResult:
    title: str
    body_md: str
    appendix_md: str
    fact_base: str
    check: dict = field(default_factory=dict)
    words: int = 0
    image_slots: int = 0


def count_words(md: str) -> int:
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)|【[^】]*】|[#>*`=\[\]()]|https?://\S+", "", md or "")
    return len(re.sub(r"\s+", "", text))


def split_title(md: str, fallback: str) -> tuple[str, str]:
    lines = (md or "").strip().split("\n")
    if lines and lines[0].startswith("# "):
        return lines[0][2:].strip(), "\n".join(lines[1:]).strip()
    return fallback, (md or "").strip()


def materials_text(topic: dict, mats: list[dict], official_md: str | None) -> str:
    parts = [f"选题：{topic['title']}", "理由：" + "；".join(topic.get("reasons") or [])]
    if official_md:
        parts.append("=== 官方原文 ===\n" + official_md[:12000])
    for m in mats[:8]:
        parts.append(
            f"=== 素材 {m['id']}｜{m.get('author') or '—'}｜{m.get('published_at')}｜{m.get('url')} ===\n"
            f"标题：{m.get('title') or ''}\n事实：{m.get('facts') or ''}\n观点：{m.get('quotes') or ''}\n"
            f"正文：{(m.get('content_md') or m.get('summary') or '')[:4000]}")
    return "\n\n".join(parts)


def _system(*names: str, **kw: str) -> str:
    return "\n\n".join(prompts.fill(n, **kw) for n in names)


def _norm_text(s: str) -> str:
    return re.sub(r"[\s，。；：、！？\"“”‘’（）()·\-—,.!?;:]+", "", s or "")


END_PUNCT = "。！？!?…\"”’」』）)"


def trim_incomplete_tail(md: str) -> str:
    """去掉正文末尾没写完的半句/残句（如「补丁在这一步」），保留完整句子。"""
    text = (md or "").strip()
    if not text:
        return md or ""
    lines = text.split("\n")
    # 找最后一段非空内容（配图位/标题除外）
    idx = len(lines) - 1
    while idx >= 0:
        s = lines[idx].strip()
        if not s or s.startswith("#") or SLOT_RE.fullmatch(s) or s.startswith("!["):
            idx -= 1
            continue
        break
    if idx < 0:
        return text + "\n"
    tail = lines[idx].rstrip()
    if tail and tail[-1] not in END_PUNCT:
        pos = max(tail.rfind(ch) for ch in END_PUNCT)
        if pos > 0:
            lines[idx] = tail[:pos + 1].rstrip()
        else:
            lines[idx] = ""
    out = "\n".join(lines).strip()
    return out + "\n"


def dedupe_short(md: str) -> str:
    """短讯去重：同一句/同一段换个说法重复写两遍时只留第一遍。"""
    lines = (md or "").strip().split("\n")
    title = ""
    if lines and lines[0].startswith("# "):
        title = lines[0][2:].strip()
        rest = "\n".join(lines[1:])
    else:
        rest = md or ""
    paras = [p.strip() for p in re.split(r"\n\s*\n", rest) if p.strip()]
    seen_sents: list[str] = []
    out_paras: list[str] = []
    for p in paras:
        sents = [x.strip() for x in re.split(r"(?<=[。！？；!?;])", p) if x.strip()]
        keep: list[str] = []
        for sent in sents:
            ns = _norm_text(sent)
            if not ns:
                continue
            if any(fuzz.token_set_ratio(ns, prev) >= 82 for prev in seen_sents):
                continue
            keep.append(sent)
            seen_sents.append(ns)
        if keep:
            out_paras.append("".join(keep))
    body = "\n\n".join(out_paras)
    return (f"# {title}\n\n{body}\n" if title else f"{body}\n")


EXTRA_FORBIDDEN = ("据该公司称", "在其所知范围内", "他称这是", "相关数字均出自内部评估")


def _forbidden_phrases() -> list[str]:
    try:
        data = yaml.safe_load((config.CONFIG_DIR / "voice.yaml").read_text(encoding="utf-8")) or {}
        return [str(x) for x in (data.get("forbidden_phrases") or []) if x]
    except Exception:  # noqa: BLE001
        return []


def short_lint(md: str, remark: str = "") -> list[str]:
    """短讯硬规则检查，返回不通过的问题列表。"""
    issues: list[str] = []
    title, body = split_title(md, "")
    if not title:
        issues.append("缺少标题")
    else:
        title_len = len(re.sub(r"\s+", "", title))
        if title_len > 20:
            issues.append(f"标题超过 20 字（当前 {title_len} 字）")
    n = count_words(body)
    if not (120 <= n <= 170):
        issues.append(f"正文约 {n} 字，应在 125–160 字左右")
    allow_first = bool(re.search(r"第一人称|强观点|作者观点|我的观点|用我", remark or ""))
    if not allow_first:
        m = re.search(r"你(?:们)?|(?<!自)我(?:们)?|大家", body)
        if m:
            issues.append(f"出现人称「{m.group(0)}」，短讯默认不用你/我/我们/大家")
    text = f"{title} {body}"
    for phrase in list(_forbidden_phrases()) + list(EXTRA_FORBIDDEN):
        if len(phrase) >= 2 and phrase in text:
            issues.append(f"出现禁用表达「{phrase}」")
    if dedupe_short(md).strip() != md.strip():
        issues.append("有重复的句子或段落")
    b = body.strip()
    if b and b[-1] not in END_PUNCT:
        issues.append("结尾没有写完")
    if re.search(r"(之前的文章|上一篇文章|前文)", body) and not re.search(
            r"(之前的文章|上一篇文章|前文).{0,40}(讲的是|写的是|介绍的是|说的是|内容)", body):
        issues.append("提到之前的文章/前文，但没说清讲了什么")
    return issues


def repair_short(llm: LLM, md: str, issues: list[str], remark: str = "") -> str:
    sys = prompts.fill("short_fix", issues="；".join(issues) or "无", remark=remark or "（无）")
    try:
        out = llm.chat(sys, md, temperature=0.4)
        return out.strip() or md
    except LLMError:
        return md


def de_ai_rewrite(llm: LLM, draft: str, dtype: str) -> str:
    """去 AI 味改写：Humanizer-zh 为主，叠说人话 mini；长文再加 human-writing 全文规则。"""
    scope = "light" if dtype in ("图文", "短讯") else "structural"
    hw = ""
    if dtype == "长文":
        hw = "\n补充规则（human-writing 全文，MIT 协议）：\n" + prompts.load("third_party/human-writing")
    de_sys = prompts.fill("de_ai", scope=scope, shuorenhua=prompts.load("third_party/shuorenhua-mini"),
                          humanizer_zh=prompts.load("third_party/humanizer-zh"), human_writing=hw)
    return llm.chat(de_sys, draft, temperature=0.5)


def run_pipeline(llm: LLM, topic: dict, dtype: str, style: str, mats: list[dict], official_md: str | None,
                 opinion: str = "", quotes: str = "", has_official_image: bool = False, remark: str = "") -> DraftResult:
    src = materials_text(topic, mats, official_md)
    # ① 事实底稿
    fact_base = llm.chat(prompts.load("fact_base"), src, temperature=0.1, max_tokens=6000)
    # 个人 voice 主要用于长文；短讯用 flash + rules_short（客观冷静、去人称）
    voice_rules = prompts.load("voice") if dtype == "长文" else ""
    if dtype == "短讯":
        write_name, base_rules, style_txt = "flash", "rules_short", ""
        restyle_extra = prompts.load("flash")
    else:
        style_name = "style_官方资讯" if dtype == "快讯" else f"style_{style}"
        style_txt = prompts.fill(style_name, opinion=opinion or "（无）", quotes=quotes or "（无）")
        write_name, base_rules, restyle_extra = f"write_{dtype}", "rules_common", style_txt
    # ① 初稿（含 ② 配图位）
    user = f"事实底稿：\n{fact_base}\n\n选题：{topic['title']}\n理由：{'；'.join(topic.get('reasons') or [])}"
    if opinion:  # 不论文风都带上（官方资讯的文风提示词里没有观点位，之前会被丢掉）
        user += f"\n\n作者观点（可以写成评论段，不当作事实）：{opinion}"
    if remark:
        user += f"\n\n选题备注/角度（生文时参考，不当作新增事实）：{remark}"
    if dtype == "快讯" and not has_official_image:
        user += "\n\n（本篇没有官方图，不要写【官方图】）"
    # 生成期就调用 human-writing（活人感写作，生成期规则），从第一稿起压住翻案腔和模板腔
    gen_rules = "\n\n生成期文风规则（human-writing，MIT 协议）：\n" + prompts.load("third_party/human-writing-gen")
    draft = llm.chat(_system(write_name, base_rules)
                     + ("\n\n个人写作风格档案（voice）：\n" + voice_rules if voice_rules else "")
                     + gen_rules + ("\n\n" + style_txt if style_txt else ""), user, temperature=0.6)
    # ③ 文风改写（短讯保留四段结构，只调表达）
    keep = f"作者备注/角度：{remark}（改写时保持这个角度）\n\n" if remark else ""
    restyle_sys = ("你是责任编辑。按下面的文风和规范改写稿件，事实、数字、引语、配图位一律不动，"
                   "只调整表达和段落组织。只输出改写后的完整 Markdown。\n\n" + keep + restyle_extra + "\n\n"
                   + (voice_rules + "\n\n" if voice_rules else "") + prompts.load(base_rules))
    draft = llm.chat(restyle_sys, draft, temperature=0.5)
    if dtype == "短讯":
        # 去同质化：对比 AIHOT 摘要/原文重写表达，降低照搬来源句式
        t0, b0 = split_title(draft, topic["title"])
        try:
            b1 = llm.chat(prompts.load("de_same"), f"一手来源 / AIHOT 摘要：\n{src[:6000]}\n\n草稿：\n{b0}",
                          temperature=0.4).strip()
            if b1:
                draft = f"# {t0}\n\n{b1}\n"
        except LLMError:
            pass
    # ④ 事实核对
    chk1 = llm.chat_json(prompts.load("fact_check"), f"事实底稿：\n{fact_base}\n\n稿件：\n{draft}", temperature=0.1)
    draft = chk1.get("text") or draft
    # ⑤ 去 AI 味：终稿调用 Humanizer-zh（MIT 协议），保事实与作者声音地改表达；长文再叠一层 human-writing 全文规则
    draft = de_ai_rewrite(llm, draft, dtype)
    # ④ 再核对一次
    chk2 = llm.chat_json(prompts.load("fact_check"), f"事实底稿：\n{fact_base}\n\n稿件：\n{draft}", temperature=0.1)
    draft = chk2.get("text") or draft
    short_issues: list[str] = []
    if dtype == "短讯":
        draft = dedupe_short(draft)
    draft = trim_incomplete_tail(draft)
    if dtype == "短讯":
        short_issues = short_lint(draft, remark)
        if short_issues:
            draft = repair_short(llm, draft, short_issues, remark)
            draft = trim_incomplete_tail(dedupe_short(draft))
            short_issues = short_lint(draft, remark)
    title, body = split_title(draft, topic["title"])
    # 配图 prompt
    slots = SLOT_RE.findall(body)
    image_part = ""
    if slots:
        style_hint = "科技感" if "科技感" in (topic.get("note") or "") else "极简手绘"
        ip = llm.chat_json(prompts.load("image_prompts"),
                           f"文类：{dtype}\n作者指定风格：{style_hint}\n配图位：\n" + "\n".join(slots)
                           + f"\n\n文章：\n{body[:6000]}", temperature=0.4)
        rows = []
        for s in ip.get("slots") or []:
            rows.append(f"· {s.get('slot')}｜{s.get('style')}｜{s.get('size')}\n  主体：{s.get('subject')}\n"
                        f"  prompt：{s.get('prompt')}\n  negative：{s.get('negative')}")
        image_part = "配图清单与 prompt：\n\n" + "\n\n".join(rows)
    numbers_ok = int(chk2.get("numbers_ok") or 0)
    quotes_ok = int(chk2.get("quotes_ok") or 0)
    unverified = int(chk1.get("unverified") or 0) + int(chk2.get("unverified") or 0)
    check_line = f"数字 {numbers_ok} 处有出处；引语 {quotes_ok} 处与原文一致；未核实 {unverified}"
    links = [f"· {ln.get('author')}｜{ln.get('time')}｜{ln.get('url')}" for ln in topic.get("links") or []]
    appendix = "\n\n".join(filter(None, [
        "素材链接：\n" + "\n".join(links) if links else "",
        "核对结果：" + check_line,
        image_part,
    ]))
    if dtype == "短讯":
        check_line += "；短讯检查：" + ("通过" if not short_issues else "仍有问题：" + "；".join(short_issues))
    return DraftResult(title=title, body_md=body, appendix_md=appendix, fact_base=fact_base,
                       check={"line": check_line, "issues": (chk1.get("issues") or []) + (chk2.get("issues") or []),
                              "short_issues": short_issues,
                              "numbers_ok": numbers_ok, "quotes_ok": quotes_ok, "unverified": unverified},
                       words=count_words(body), image_slots=len(slots))


def revise_with_llm(llm: LLM, fact_base: str, numbered_body: str, instructions: list[dict],
                    user_edited: list[int], overall: str, context: str = "", dtype: str = "长文") -> dict:
    lines = [f"[{i['idx']}] {i['kind']}：{i['text'] or '（无补充说明）'}" for i in instructions]
    user = (f"事实底稿：\n{fact_base}\n\n稿件（按块编号）：\n{numbered_body}\n\n"
            f"指令清单：\n{chr(10).join(lines) or '（无）'}\n\n"
            f"作者已改（不要动）：{', '.join(map(str, user_edited)) or '（无）'}\n\n"
            + (f"背景（只作参考，本次以整体意见为准）：\n{context}\n\n" if context else "")
            + f"整体意见：{overall or '（无）'}")
    style_block = (prompts.load("flash") + "\n\n" + prompts.load("rules_short")) if dtype == "短讯" else (
        "\n\n个人写作风格档案（voice）：\n" + prompts.load("voice") if dtype == "长文" else "")
    sys = (prompts.load("revise") + ("\n\n" + style_block if style_block else "")
           + "\n\n生成期文风规则（human-writing，MIT 协议）：\n" + prompts.load("third_party/human-writing-gen"))
    return llm.chat_json(sys, user, temperature=0.3)


def check_blocks(llm: LLM, fact_base: str, text: str) -> dict:
    return llm.chat_json(prompts.load("fact_check"), f"事实底稿：\n{fact_base}\n\n稿件：\n{text}", temperature=0.1)


def need_more(llm: LLM, title: str, known: str, ask: str) -> list[str]:
    """作者的建议/观点/备注里要的内容，现有事实里没有 → 返回 ≤3 个检索词；不需要补料返回 []。"""
    if not (ask or "").strip():
        return []
    try:
        r = llm.chat_json(prompts.load("supplement"), f"选题：{title}\n\n已有事实：\n{(known or '（无）')[:6000]}\n\n"
                          f"作者的要求：\n{ask}", temperature=0.1, max_tokens=400)
    except LLMError:
        return []
    if not isinstance(r, dict) or not r.get("need"):
        return []
    return [q.strip()[:60] for q in r.get("queries") or [] if isinstance(q, str) and q.strip()][:3]


def fact_base_of(llm: LLM, topic: dict, mats: list[dict]) -> str:
    return llm.chat(prompts.load("fact_base"), materials_text(topic, mats, None), temperature=0.1, max_tokens=6000)
