"""检索源工具：只保留改稿补料用到的关键词检索（Google News / Bing / HN / X）。订阅采集已删除。"""
from __future__ import annotations

import json
import re
import time
from calendar import timegm
from dataclasses import dataclass
from datetime import datetime, timedelta
from urllib.parse import quote, urljoin, urlsplit

import feedparser
import httpx

from . import config
from .config import TZ
from .util import snowflake_time


@dataclass
class Item:
    url: str
    title: str = ""
    summary: str = ""
    author: str = ""
    published_at: datetime | None = None
    date_only: bool = False
    platform: str = ""
    content_md: str = ""
    heat: float | None = None      # 0–100，topics.heat_norm 换算后的
    engagement: str = ""           # 原始互动数，给选题理由用，例如「HN 356 分 · 248 评论」


def _entry_time(e) -> tuple[datetime | None, bool]:
    for k in ("published_parsed", "updated_parsed", "created_parsed"):
        v = e.get(k)
        if v:
            return datetime.fromtimestamp(timegm(v), TZ), False
    return None, False


def _clean(html: str | None) -> str:
    if not html:
        return ""
    return BeautifulSoup(html, "lxml").get_text(" ", strip=True)[:600]


def parse_feed(text: str, default_author: str = "") -> list[Item]:
    f = feedparser.parse(text)
    out = []
    for e in f.entries:
        link = e.get("link") or ""
        t, d_only = _entry_time(e)
        author = e.get("author") or default_author or (f.feed.get("title") if f.get("feed") else "") or ""
        out.append(Item(url=link, title=(e.get("title") or "").strip(), summary=_clean(e.get("summary")),
                        author=author.strip(), published_at=t, date_only=d_only))
    return out


def _get(client: httpx.Client, url: str) -> str:
    r = client.get(url)
    if r.status_code == 403:
        raise PermissionError("403 被拒")
    r.raise_for_status()
    return r.text


HN_POINTS = re.compile(r"Points:\s*(\d+)")
HN_COMMENTS = re.compile(r"#\s*Comments:\s*(\d+)")


def _hn(text: str) -> list[Item]:
    """hnrss 的描述里带 Points / # Comments（10-30 实测），记成热度。"""
    items = parse_feed(text)
    for it in items:
        p, cm = HN_POINTS.search(it.summary or ""), HN_COMMENTS.search(it.summary or "")
        if p:
            pts, n = int(p.group(1)), int(cm.group(1)) if cm else 0
            it.heat = None  # 打分已取消，保留字段占位
            it.engagement = f"HN {pts} 分" + (f" · {n} 评论" if cm else "")
    return items


def _bing_rss(client: httpx.Client, q: str) -> list[Item]:
    # 10-29 实测：本机默认市场下 Bing 会忽略查询词；带 mkt=en-US 才返回相关结果和 pubDate
    url = "https://www.bing.com/search?format=rss&mkt=en-US&cc=US&q=" + quote(q)
    return parse_feed(_get(client, url))


X_API = "https://api.twitterapi.io/twitter"


def _x_get(client: httpx.Client, path: str, params: dict) -> dict:
    key = config.secret("X_API_KEY")
    if not key:
        raise PermissionError("未配置 X_API_KEY")
    r = client.get(f"{X_API}/{path}", params=params, headers={"X-API-Key": key})
    if r.status_code in (401, 403):
        raise PermissionError(f"X 接口拒绝（HTTP {r.status_code}）")
    r.raise_for_status()
    body = r.json()
    if body.get("status") == "error":
        raise RuntimeError(f"X 接口报错：{str(body.get('msg') or body.get('message'))[:60]}")
    return body


def _tweet_item(tw: dict) -> Item | None:
    """twitterapi.io 的一条推文 → Item。只用接口返回的文本，不抓原文（x.com 要登录）。"""
    tid, user = str(tw.get("id") or ""), ((tw.get("author") or {}).get("userName") or "")
    if not tid.isdigit() or not user or tw.get("retweeted_tweet"):
        return None
    text = (tw.get("text") or "").strip()
    try:
        pub = datetime.strptime(tw.get("createdAt") or "", "%a %b %d %H:%M:%S %z %Y").astimezone(TZ)
    except ValueError:
        pub = snowflake_time(tid)
    likes, rts, reps = (int(tw.get(k) or 0) for k in ("likeCount", "retweetCount", "replyCount"))
    first = text.split("\n", 1)[0]
    return Item(url=f"https://x.com/{user}/status/{tid}", title=first[:80] + ("…" if len(first) > 80 else ""),
                summary=text[:600], author="@" + user, published_at=pub, platform="X", content_md=text,
                heat=None, engagement=f"X 赞 {likes} · 转 {rts} · 评 {reps}")


def x_user_tweets(client: httpx.Client, handle: str) -> list[Item]:
    body = _x_get(client, "user/last_tweets", {"userName": handle, "includeReplies": "false"})
    tweets = (body.get("data") or {}).get("tweets") or body.get("tweets") or []
    return [it for it in map(_tweet_item, tweets) if it]


def x_search(client: httpx.Client, q: str) -> list[Item]:
    body = _x_get(client, "tweet/advanced_search", {"query": q, "queryType": "Top"})
    tweets = body.get("tweets") or (body.get("data") or {}).get("tweets") or []
    return [it for it in map(_tweet_item, tweets) if it]


def _bing(client: httpx.Client, q: str) -> list[Item]:
    out = []
    for it in _bing_rss(client, q):
        if not it.url:
            continue
        host = urlsplit(it.url).netloc.lower().removeprefix("www.")
        it.author = host  # 搜索结果没有作者，用站点域名
        out.append(it)
    return out


def _gnews_decode(client: httpx.Client, link: str) -> str | None:
    """Google News 跳转链接 → 原文链接（10-29 实测可用：页面签名 + batchexecute）。"""
    try:
        aid = link.split("/articles/")[1].split("?")[0]
        html = client.get(f"https://news.google.com/rss/articles/{aid}").text
        sig = re.search(r'data-n-a-sg="([^"]+)"', html)
        ts = re.search(r'data-n-a-ts="([^"]+)"', html)
        if not (sig and ts):
            return None
        inner = ["garturlreq", [["X", "X", ["X", "X"], None, None, 1, 1, "US:en", None, 1, None, None, None, None,
                                None, 0, 1], "X", "X", 1, [1, 1, 1], 1, 1, None, 0, 0, None, 0],
                 aid, int(ts.group(1)), sig.group(1)]
        r = client.post("https://news.google.com/_/DotsSplashUi/data/batchexecute",
                        data={"f.req": json.dumps([[["Fbv4je", json.dumps(inner), None, "generic"]]])},
                        headers={"Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"})
        body = r.text.split("\n\n", 1)[1] if "\n\n" in r.text else r.text
        url = json.loads(json.loads(body)[0][2])[1]
        return url if isinstance(url, str) and url.startswith("http") else None
    except Exception:  # noqa: BLE001
        return None


def _gnews(client: httpx.Client, q: str, deadline: float, max_items: int = 12, when: str = "1d") -> list[Item]:
    loc = ("hl=zh-CN&gl=CN&ceid=CN:zh-Hans" if re.search(r"[\u4e00-\u9fff]", q) else "hl=en-US&gl=US&ceid=US:en")
    url = "https://news.google.com/rss/search?q=" + quote(q) + (f"+when:{when}" if when else "") + "&" + loc
    f = feedparser.parse(_get(client, url))
    out = []
    for e in f.entries[:max_items]:
        if time.monotonic() > deadline:
            break
        real = _gnews_decode(client, e.get("link") or "")
        if not real:
            continue
        t, _ = _entry_time(e)
        src = e.get("source") or {}
        title = re.sub(r"\s+-\s+[^-]+$", "", (e.get("title") or "").strip())  # 去掉标题末尾的「 - 媒体名」
        out.append(Item(url=real, title=title, summary=_clean(e.get("summary")),
                        author=(src.get("title") or urlsplit(real).netloc).strip(), published_at=t))
    return out
