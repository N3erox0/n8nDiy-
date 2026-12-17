from datetime import datetime

from app import watcher
from app.board import ordered_leads
from app.config import TZ


class FakeC:
    def __init__(self, leads):
        self.leads = leads
        self.sql = []

    def execute(self, sql, params=None):
        self.sql.append((sql, params))

        class R:
            def fetchall(inner):
                return [dict(x) for x in self.leads]
        return R()


def _leads():
    return [
        {"id": "T20261217-01", "title": "模型A", "category": "模型发布/更新", "direction": "",
         "created_at": datetime(2026, 12, 17, 9, tzinfo=TZ), "seq": 0, "status": "候选"},
        {"id": "T20261217-02", "title": "银行B", "category": "行业应用", "direction": "金融",
         "created_at": datetime(2026, 12, 17, 9, tzinfo=TZ), "seq": 1, "status": "候选"},
    ]


def test_resolve_selection_by_number_and_id():
    ls = _leads()
    # 页面上的显示顺序：模型发布/更新 在前，行业应用 在后
    assert [x["id"] for x in ordered_leads(ls)] == ["T20261217-01", "T20261217-02"]
    assert watcher.resolve_selection(FakeC(ls), "勾选 2、1") == ["T20261217-02", "T20261217-01"]
    assert watcher.resolve_selection(FakeC(ls), "勾选 T20261217-02") == ["T20261217-02"]
    assert watcher.resolve_selection(FakeC(ls), "随便说一句") == []
    assert watcher.resolve_selection(FakeC(ls), "我觉得这个要 10 分") == []
    assert watcher.resolve_selection(FakeC(ls), "对选题2生成一条140字的观点短评") == ["T20261217-02"]


def test_handle_comment_selects_and_replies():
    ls = _leads()
    c = FakeC(ls)
    calls = []

    class C2(FakeC):
        def execute(self, sql, params=None):
            self.sql.append((sql, params))
            if "UPDATE leads" in sql:
                return type("R", (), {"fetchone": lambda self: {"id": params[0]}})()
            rows = [dict(x) for x in self.leads]
            return type("R", (), {"fetchall": lambda self: rows})()

    def fake_run(job, params):
        calls.append(job)
        return {"ok": True, "summary": {"drafts": ["T20261217-01-短讯"]}}

    msg = watcher.handle_comment(C2(ls), "勾选 1", fake_run)
    assert calls == ["generate"] and "T20261217-01" in msg and "T20261217-01-短讯" in msg
    c2 = C2(ls)
    calls.clear()
    msg2 = watcher.handle_comment(c2, "处理", fake_run)
    assert calls == ["pull"] and "已触发" in msg2
