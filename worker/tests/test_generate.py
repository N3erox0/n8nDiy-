from app import generate


def test_trim_incomplete_tail():
    md = "# 标题\n\n第一段完整。\n\n第二段写完了。补丁在这一步\n"
    out = generate.trim_incomplete_tail(md)
    assert out.strip() == "# 标题\n\n第一段完整。\n\n第二段写完了。"
    assert generate.trim_incomplete_tail("# 标题\n\n完整结尾。\n").strip().endswith("。")
    # 最后一行是配图位时不误删
    md2 = "# 标题\n\n正文完整。\n\n【配图1｜一只猫｜1200×675】\n"
    assert "【配图1" in generate.trim_incomplete_tail(md2)


def test_short_lint_and_repair_checks():
    good = "# OpenAI 发布 GPT-6\n\n上下文涨到 200 万 token，价格没变。对企业用户来说，长文档一次塞进去的成本明显降了。接下来要盯的是长上下文会不会拖慢响应。\n"
    assert "标题" not in " ".join(generate.short_lint(good, ""))
    bad = "# 标题\n\n我觉得你该看看。据该公司称，在其所知范围内，相关数字均出自内部评估。\n\n补丁在这一步"
    issues = generate.short_lint(bad, "")
    assert any("人称" in x for x in issues)
    assert any("禁用" in x for x in issues)
    assert any("结尾" in x for x in issues)
    # remark 明确要第一人称时豁免人称检查
    assert not any("人称" in x for x in generate.short_lint(bad, "请用第一人称写观点"))
