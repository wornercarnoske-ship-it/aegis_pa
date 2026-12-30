"""产品知识 md 的解析、启动校验和检索打分；用临时知识目录，不依赖真实知识内容。"""
import pytest

from aegis_pa.qa.capabilities.halliday import product_knowledge as pk


IDENTITY = """---
category: identity
description: 助手身份
---

## 身份 {#who}
我是助手。
"""

WEARING = """---
category: wearing
description: 佩戴与显示
---

## 画面显示不完整 {#display_partial}
别名：只能看到一半

先调整鼻托，使眼镜上沿与双眼保持水平。不能把这些方向用于眼镜下滑。

## 眼镜下滑 {#fit_slipping}
别名：老往下掉、戴不稳、滑落

鼻托仅能建议轻轻调整。

## 模糊或重影 {#blur}
核对镜片处方。
"""

BATTERY = """---
category: battery
description: 续航与充电
---

## 充电时间 {#battery_time}
别名：多久充满

0%至80%充电约20分钟。
"""


def _write(tmp_path, files):
    for name, text in files.items():
        (tmp_path / f"{name}.md").write_text(text, encoding="utf-8")
    return tmp_path


def _kb(tmp_path, **extra):
    files = {"identity": IDENTITY, "wearing": WEARING, "battery": BATTERY, **extra}
    return pk.KnowledgeBase(pk.load_categories(_write(tmp_path, files)))


def test_切片规则():
    assert pk.tokenize("充电 80% 时间") == ["80%", "充电", "时间"]
    assert pk.tokenize("眼镜下滑") == ["眼镜", "镜下", "下滑"]
    assert pk.tokenize("IP54 2.4GHz") == ["ip54", "2.4", "ghz"]


def test_类别内按分数取章节且标题别名优先(tmp_path):
    kb = _kb(tmp_path)
    ids = [s.id for s in kb.retrieve(["wearing"], ["眼镜下滑 鼻托", "滑落"])]
    # 标题和别名命中的下滑章节得分最高；半屏章节只有正文沾边，分数低于第一名的 30%，不取。
    assert ids == ["fit_slipping"]


def test_多组检索词轮流取章节不被一个问点占满(tmp_path, monkeypatch):
    kb = _kb(tmp_path)
    monkeypatch.setattr(pk, "MAX_SECTIONS", 2)
    # 名额只有 2 个时，两个问点各拿到自己的第一名。
    ids = [s.id for s in kb.retrieve(["wearing", "battery"], ["眼镜下滑 鼻托 调整", "充电 80% 时间"])]
    assert ids == ["fit_slipping", "battery_time"]


def test_类别内无命中时整类交出且不去全库(tmp_path, monkeypatch):
    kb = _kb(tmp_path)
    # 检索词在 wearing 类一章都不中（外语检索词就是这样），即使全库别处能命中也不去搜。
    assert [s.id for s in kb.retrieve(["wearing"], ["充电 80%"])] == ["display_partial", "fit_slipping", "blur"]
    # 整类交出时不受章节数限制，只受字数上限限制。
    monkeypatch.setattr(pk, "MAX_SECTIONS", 1)
    assert len(kb.retrieve(["wearing"], ["aparat"])) == 3


def test_低于第一名比例的章节不要(tmp_path):
    kb = _kb(tmp_path)
    # “下滑”只在 fit_slipping 标题里、在 display_partial 正文里；正文命中分数远低于标题命中，被门槛去掉。
    assert [s.id for s in kb.retrieve(["wearing"], ["下滑"])] == ["fit_slipping"]


def test_没有检索词时整类读取(tmp_path):
    kb = _kb(tmp_path)
    assert [s.id for s in kb.retrieve(["identity"], [])] == ["who"]


def test_补读目录排除已给章节(tmp_path):
    kb = _kb(tmp_path)
    assert [s.id for s in kb.catalog(["wearing"], {"fit_slipping"})] == ["display_partial", "blur"]


def test_章节数与字数上限(tmp_path, monkeypatch):
    kb = _kb(tmp_path)
    # 章节数上限只管按检索词排出来的结果。
    monkeypatch.setattr(pk, "MAX_SECTIONS", 1)
    assert len(kb.retrieve(["wearing"], ["鼻托"])) == 1
    monkeypatch.setattr(pk, "MAX_SECTIONS", 5)
    first, second, third = kb.categories["wearing"].sections
    # 字数只够第一章加第三章：第二章装不下就跳过，后面更短的照常装入。
    monkeypatch.setattr(pk, "MAX_EVIDENCE_CHARS", len(first.content) + len(third.content))
    assert len(second.content) > len(third.content)
    assert [s.id for s in kb.retrieve(["wearing"], [])] == [first.id, third.id]
    # 第一章本身超过上限时仍保留，保证至少有一章证据。
    monkeypatch.setattr(pk, "MAX_EVIDENCE_CHARS", 1)
    assert [s.id for s in kb.retrieve(["wearing"], [])] == [first.id]


def test_分类表由文件头生成(tmp_path):
    assert _kb(tmp_path).category_prompt() == (
        "- battery：续航与充电\n- identity：助手身份\n- wearing：佩戴与显示"
    )


@pytest.mark.parametrize("files,message", [
    ({"battery": "## 充电 {#a}\n正文"}, "文件头"),
    ({"battery": "---\ncategory: battery\n---\n## 充电 {#a}\n正文"}, "category、description"),
    ({"battery": "---\ncategory: power\ndescription: x\n---\n## 充电 {#a}\n正文"}, "文件名一致"),
    ({"battery": "---\ncategory: battery\ndescription: x\n---\n游离文字\n## 充电 {#a}\n正文"}, "第一个章节之前"),
    ({"battery": "---\ncategory: battery\ndescription: x\n---\n## 充电\n正文"}, "章节标题"),
    ({"battery": "---\ncategory: battery\ndescription: x\n---\n## 充电 {#a}\n别名：x\n"}, "正文为空"),
    ({"battery": "---\ncategory: battery\ndescription: x\n---\n## 充电 {#who}\n正文"}, "重复"),
])
def test_非法知识文件启动失败(tmp_path, files, message):
    with pytest.raises(ValueError, match=message):
        pk.load_categories(_write(tmp_path, {"identity": IDENTITY, **files}))


def test_缺少身份类别或类别过多启动失败(tmp_path, monkeypatch):
    with pytest.raises(ValueError, match="identity"):
        pk.load_categories(_write(tmp_path, {"battery": BATTERY}))
    monkeypatch.setattr(pk, "MAX_CATEGORIES", 2)
    with pytest.raises(ValueError, match="超过上限"):
        _kb(tmp_path)


def test_真实知识目录可加载():
    """真实 md 能通过全部启动校验；不检查具体知识内容。"""
    categories = pk.load_categories()
    assert pk.IDENTITY_CATEGORY in categories
    assert len(categories) <= pk.MAX_CATEGORIES
