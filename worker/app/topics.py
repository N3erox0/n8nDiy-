"""小工具：选题标题短名（文件名用）。"""
from __future__ import annotations

import re

from .util import short


def short_name(title: str) -> str:
    t = re.sub(r"[\s《》<>“”\"'：:，,。.!！?？|｜/\\]+", "", title or "")
    return short(t, 12).rstrip("…")
