import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from langchain_core.documents import Document
from langchain_core.messages import SystemMessage

from app.services.rag.compound_answer_verifier import GeminiCompoundAnswerVerifier


async def test_verifier_receives_original_conditions_and_exact_generation_evidence():
    gemini = MagicMock()
    model = gemini.chat_model.with_structured_output.return_value
    model.ainvoke = AsyncMock(return_value={"issues": ["condition_drift", "condition_drift"]})
    result = await GeminiCompoundAnswerVerifier(gemini).verify(
        original_message="醫師開的暈眩藥讓我想睡", supported_questions=["用藥後能騎車嗎"],
        unresolved_questions=["午睡多久"], answer="暈車藥的作用 [1]。",
        docs=[Document(page_content="完整片段" * 1000,
                       metadata={"source_name": "查核平台", "original_title": "原始傳言與查核結論",
                                 "published_at": "2026-11-06", "url": "https://example.org"})],
    )
    assert not result.passed
    assert result.issues == ("condition_drift",)
    messages = model.ainvoke.await_args.args[0]
    assert isinstance(messages[0], SystemMessage)
    payload = json.loads(messages[1].content)
    assert payload["original_message"] == "醫師開的暈眩藥讓我想睡"
    assert payload["unresolved_questions"] == ["午睡多久"]
    assert payload["evidence"] == [{"index": 1, "content": "完整片段" * 1000,
                                   "source_name": "查核平台", "title": "原始傳言與查核結論",
                                   "published_at": "2026-11-06"}]


@pytest.mark.parametrize("response", [{}, {"issues": None}, {"issues": "ok"}, {"issues": [True]}, {"issues": ["unknown"]}])
async def test_malformed_verification_cannot_count_as_passed(response):
    gemini = MagicMock()
    gemini.chat_model.with_structured_output.return_value.ainvoke = AsyncMock(return_value=response)
    with pytest.raises(ValueError):
        await GeminiCompoundAnswerVerifier(gemini).verify(
            original_message="原文", supported_questions=["子題"], unresolved_questions=[], answer="答覆", docs=[],
        )
