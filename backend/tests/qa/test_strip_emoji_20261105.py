# 2026-11-05 灰度眼镜：唱歌答案首尾带 🎵，眼镜字库没有该字形，显示成方块。出口统一去掉 emoji。
from aegis_pa.qa.capabilities.common.answer_text import strip_emoji, strip_markdown


def test_唱歌答案首尾音符整行去掉():
    text = "🎵\nTwinkle, twinkle, little star,\nHow I wonder what you are.\n🎵"
    assert strip_emoji(text) == "Twinkle, twinkle, little star,\nHow I wonder what you are."


def test_行内emoji去掉后不留双空格和标点前空格():
    assert strip_emoji("Great job 👍. See you 😀 tomorrow!") == "Great job. See you tomorrow!"
    assert strip_emoji("今天晴 ☀️，适合出门") == "今天晴，适合出门"


def test_组合emoji和键帽():
    assert strip_emoji("Family 👨‍👩‍👧 photo") == "Family photo"
    assert strip_emoji("Thumbs 👍🏽 up") == "Thumbs up"
    assert strip_emoji("1️⃣ First") == "1 First"


def test_其他区段的emoji和旗帜标签():
    assert strip_emoji("Great ⭐ job ⭕") == "Great job"
    assert strip_emoji("⏰ 7am ⌚ ⬆️ up") == "7am up"
    assert strip_emoji("ℹ️ note ▪️ item ◻️ 〰 ㊗️") == "note item"
    assert strip_emoji("Go 🏴\U000E0067\U000E0062\U000E0065\U000E006E\U000E0067\U000E007F team 🇨🇳") == "Go team"


def test_只删emoji前一个空格_法语标点空格保留():
    assert strip_emoji("Bonjour 😀 !") == "Bonjour !"
    assert strip_emoji("Hi 😀there") == "Hi there"
    assert strip_emoji("Pi is 3 😀.14") == "Pi is 3.14"
    assert strip_emoji("a 😀 😀 b") == "a b"


def test_只有emoji的答案删成空():
    assert strip_emoji("👍") == ""


def test_无emoji原样返回_编号符号生僻字不动():
    text = "1. 价格 ¥199，温度 -3°C → 5°C\n2. 𠀀 a*b © ®"
    assert strip_emoji(text) == text


def test_与markdown过滤叠加():
    assert strip_markdown(strip_emoji("**🎉 Done**\n- 🚀 item")) == "Done\nitem"
