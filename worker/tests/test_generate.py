from app import generate


def test_trim_incomplete_tail():
    md = "# 标题\n\n第一段完整。\n\n第二段写完了。补丁在这一步\n"
    out = generate.trim_incomplete_tail(md)
    assert out.strip() == "# 标题\n\n第一段完整。\n\n第二段写完了。"
    assert generate.trim_incomplete_tail("# 标题\n\n完整结尾。\n").strip().endswith("。")
    # 最后一行是配图位时不误删
    md2 = "# 标题\n\n正文完整。\n\n【配图1｜一只猫｜1200×675】\n"
    assert "【配图1" in generate.trim_incomplete_tail(md2)
