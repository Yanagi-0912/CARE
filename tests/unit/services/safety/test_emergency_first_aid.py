"""紅卡之後的急救步驟：提示規則與輸出整理。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.services.safety.emergency_first_aid import (
    EmergencyFirstAidAdvisor,
    build_first_aid_prompt,
)


class FakeChat:
    def __init__(self, content):
        self.content = content
        self.prompts: list[str] = []

    async def ainvoke(self, messages):
        self.prompts.append(messages[0].content)
        return SimpleNamespace(content=self.content)


def _advisor(content):
    chat = FakeChat(content)
    return EmergencyFirstAidAdvisor(SimpleNamespace(chat_model=chat)), chat


def test_prompt_carries_the_safety_rules_and_the_users_words():
    prompt = build_first_aid_prompt("我阿公跌倒了，叫不醒", "跌倒後失去意識", "zh-TW")

    assert "我阿公跌倒了，叫不醒" in prompt
    assert "跌倒後失去意識" in prompt
    assert "不要建議服用任何藥物" in prompt
    assert "不要猜病因" in prompt
    assert "不要假設是說話的人本人" in prompt
    assert "繁體中文" in prompt


def test_prompt_asks_for_the_users_language():
    assert "English" in build_first_aid_prompt("my dad collapsed", None, "en")
    assert "Tiếng Việt" in build_first_aid_prompt("bố tôi ngất", None, "vi")


def test_prompt_without_a_verdict_label_still_builds():
    assert "（未提供）" in build_first_aid_prompt("救命", None, "zh-TW")


@pytest.mark.asyncio
async def test_steps_strip_markdown_that_line_would_show_verbatim():
    advisor, _ = _advisor("## 步驟\n\n1. **讓病人平躺**\n2. 注意呼吸\n")

    assert await advisor.steps("我爸倒下了", "意識不清", "zh-TW") == "步驟\n1. 讓病人平躺\n2. 注意呼吸"


@pytest.mark.asyncio
async def test_steps_flatten_list_of_parts_content():
    advisor, _ = _advisor([{"type": "text", "text": "1. 留在病人身邊\n"}, {"type": "text", "text": "2. 注意呼吸"}])

    assert await advisor.steps("我媽昏倒", None, "zh-TW") == "1. 留在病人身邊\n2. 注意呼吸"


def test_prompt_keeps_lay_cpr_compression_only_and_skips_mental_health_crises():
    prompt = build_first_aid_prompt("我不想活了", "你提到想結束生命", "zh-TW")

    assert "只壓胸、不用吹氣" in prompt
    assert "心理危機" in prompt and "NONE" in prompt


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", ["NONE", " NONE\n", "「NONE」", "none."])
async def test_model_saying_none_sends_no_steps(reply):
    advisor, _ = _advisor(reply)

    assert await advisor.steps("我不想活了", "你提到想結束生命", "zh-TW") is None


@pytest.mark.asyncio
async def test_empty_output_or_empty_input_gives_none():
    advisor, chat = _advisor("   \n")
    assert await advisor.steps("我爸倒下了", None, "zh-TW") is None

    advisor, chat = _advisor("1. 注意呼吸")
    assert await advisor.steps("   ", None, "zh-TW") is None
    assert chat.prompts == []  # 沒有內容就不呼叫模型
