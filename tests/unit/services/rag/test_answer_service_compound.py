"""RagAnswerService 的複合問題拆題路徑（openspec: rag-compound-questions）。"""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from langchain_core.documents import Document
from langchain_core.messages import AIMessage

from app.core.user_language import reset_request_language, set_request_language
from app.core.rag_sources import (
    begin_request_rag_sources,
    get_request_rag_sources,
    reset_request_rag_sources,
)
from app.i18n.messages import t
from app.services.rag import RagAnswerService
from app.services.rag.cannot_answer import NO_ANSWER_SENTINEL
from app.services.rag.cohere_reranker import VectorScoreReranker
from app.services.rag.compound_answer_verifier import CompoundAnswerCheck
from app.services.rag.fail_messages import is_rag_fail
from app.services.rag.question_decomposer import SubQuestion
from app.services.rag.retrieval_grader import Grade

MESSAGE = "我三酸甘油脂偏高，魚油跟魚肝油有什麼差別？正在吃降血脂藥還要注意什麼？"
AGENT_QUERY = "魚油 魚肝油 差別 降血脂藥"
SUB_A = SubQuestion("魚油與魚肝油有什麼差別？", "魚油與魚肝油的差別")
SUB_B = SubQuestion("正在吃降血脂藥的人補充魚油要注意什麼？", "降血脂藥與魚油併用的注意事項")


def _doc(url: str, content: str, score: float = 0.9) -> Document:
    return Document(
        page_content=content,
        metadata={"source_name": "國健署", "url": url, "original_title": content[:8], "score": score},
    )


DOCS_A = [_doc("https://www.hpa.gov.tw/a1", "魚油含 EPA 與 DHA"), _doc("https://www.hpa.gov.tw/a2", "魚肝油含維生素 A 與 D", 0.8)]
DOCS_B = [_doc("https://www.fda.gov.tw/b1", "降血脂藥併用魚油可能增加出血風險")]
DOCS_ORIGINAL = [_doc("https://www.hpa.gov.tw/o1", "高血脂的飲食原則")]


class _Retriever:
    def __init__(self, by_query: dict[str, list[Document]]) -> None:
        self.by_query = by_query
        self.queries: list[str] = []

    async def ainvoke(self, query: str) -> list[Document]:
        self.queries.append(query)
        return list(self.by_query.get(query, []))


class _Grader:
    def __init__(self, by_question: dict[str, Grade]) -> None:
        self.by_question = by_question
        self.questions: list[str] = []

    async def grade(self, query: str, docs: list[Document]) -> Grade:
        self.questions.append(query)
        return self.by_question.get(query, Grade.INCORRECT)


class _BoomGrader:
    async def grade(self, query: str, docs: list[Document]) -> Grade:
        raise RuntimeError("grader down")


class _Decomposer:
    def __init__(self, result=None, error: Exception | None = None) -> None:
        self.result = result if result is not None else [SUB_A, SUB_B]
        self.error = error
        self.messages: list[str] = []

    async def decompose(self, message: str) -> list[SubQuestion]:
        self.messages.append(message)
        if self.error is not None:
            raise self.error
        return list(self.result)


def _service(*, decomposer, grader, answer="關於魚油：魚油含 EPA [1]。", retriever=None, **options):
    gemini = MagicMock()
    gemini.chat_model.ainvoke = AsyncMock(return_value=AIMessage(content=answer))
    retriever = retriever or _Retriever(
        {SUB_A.retrieval_query: DOCS_A, SUB_B.retrieval_query: DOCS_B,
         AGENT_QUERY: DOCS_ORIGINAL, MESSAGE: DOCS_ORIGINAL}
    )
    service = RagAnswerService(
        gemini_service=gemini,
        retriever=retriever,
        reranker=VectorScoreReranker(),
        grader=grader,
        crag_enabled=True,
        speculative_generate=False,
        web_fallback_enabled=False,
        decomposer=decomposer,
        **options,
    )
    return service, gemini, retriever


def _prompt_text(gemini) -> str:
    return "\n".join(m.content for m in gemini.chat_model.ainvoke.await_args.args[0])


async def test_without_original_message_does_not_decompose():
    decomposer = _Decomposer()
    service, _, retriever = _service(decomposer=decomposer, grader=_Grader({AGENT_QUERY: Grade.CORRECT}))

    await service.answer(AGENT_QUERY)

    assert decomposer.messages == []
    assert retriever.queries == [AGENT_QUERY]


async def test_single_question_mark_does_not_decompose():
    decomposer = _Decomposer()
    service, _, _ = _service(decomposer=decomposer, grader=_Grader({AGENT_QUERY: Grade.CORRECT}))

    await service.answer(AGENT_QUERY, original_message="魚油跟魚肝油有什麼差別？")

    assert decomposer.messages == []


async def test_non_zh_tw_request_does_not_decompose():
    decomposer = _Decomposer()
    service, _, _ = _service(decomposer=decomposer, grader=_Grader({AGENT_QUERY: Grade.CORRECT}))
    token = set_request_language("en")
    try:
        await service.answer(AGENT_QUERY, original_message="Fish oil vs cod liver oil? Any drug interactions?")
    finally:
        reset_request_language(token)

    assert decomposer.messages == []


async def test_decomposer_not_injected_keeps_current_path():
    service, _, retriever = _service(decomposer=None, grader=_Grader({AGENT_QUERY: Grade.CORRECT}))

    await service.answer(AGENT_QUERY, original_message=MESSAGE)

    assert retriever.queries == [AGENT_QUERY]


async def test_single_decomposition_falls_back_to_agent_query():
    decomposer = _Decomposer(result=[])
    service, _, retriever = _service(decomposer=decomposer, grader=_Grader({AGENT_QUERY: Grade.CORRECT}))

    await service.answer(AGENT_QUERY, original_message=MESSAGE)

    assert decomposer.messages == [MESSAGE]
    assert retriever.queries == [AGENT_QUERY]


async def test_all_supported_retrieves_per_sub_and_grades_with_question():
    grader = _Grader({SUB_A.question: Grade.CORRECT, SUB_B.question: Grade.CORRECT})
    service, gemini, retriever = _service(
        decomposer=_Decomposer(), grader=grader,
        answer="關於差別：魚油含 EPA [1]。\n\n關於用藥：可能增加出血風險 [2]。",
    )

    out = await service.answer(AGENT_QUERY, original_message=MESSAGE)

    # 子問題用各自的檢索寫法，不以原句或 agent query 檢索
    assert sorted(retriever.queries) == sorted([SUB_A.retrieval_query, SUB_B.retrieval_query])
    # 分級用回答用的問題
    assert sorted(grader.questions) == sorted([SUB_A.question, SUB_B.question])
    prompt = _prompt_text(gemini)
    assert SUB_A.question in prompt and SUB_B.question in prompt
    assert MESSAGE not in prompt
    assert not is_rag_fail(out)
    assert "參考資料來源" in out
    assert "目前知識庫沒有找到可靠資料" not in out


async def test_partially_supported_adds_uncited_note_for_unsupported_sub():
    grader = _Grader({SUB_A.question: Grade.CORRECT, SUB_B.question: Grade.AMBIGUOUS})
    service, gemini, _ = _service(decomposer=_Decomposer(), grader=grader)

    out = await service.answer(AGENT_QUERY, original_message=MESSAGE)

    prompt = _prompt_text(gemini)
    assert SUB_A.question in prompt
    assert SUB_B.question not in prompt
    note = t("rag.compound_unsupported", "zh-TW").format(question=SUB_B.question)
    assert note in out
    note_line = next(line for line in out.splitlines() if SUB_B.question in line)
    assert "[" not in note_line
    # 生成只看得到通過子問題的文件
    assert "出血風險" not in prompt


async def test_evidence_interleaves_supported_subs_within_top_n():
    many_a = [_doc(f"https://www.hpa.gov.tw/a{i}", f"魚油資料{i}", 0.9 - i * 0.01) for i in range(6)]
    many_b = [_doc(f"https://www.fda.gov.tw/b{i}", f"用藥資料{i}", 0.5 - i * 0.01) for i in range(6)]
    retriever = _Retriever({SUB_A.retrieval_query: many_a, SUB_B.retrieval_query: many_b})
    grader = _Grader({SUB_A.question: Grade.CORRECT, SUB_B.question: Grade.CORRECT})
    service, gemini, _ = _service(decomposer=_Decomposer(), grader=grader, retriever=retriever)

    await service.answer(AGENT_QUERY, original_message=MESSAGE)

    prompt = _prompt_text(gemini)
    # 分數較低的子問題 B 也分得到名額，不會被 A 的文件擠光
    assert "用藥資料0" in prompt
    assert sum(f"魚油資料{i}" in prompt for i in range(6)) + sum(f"用藥資料{i}" in prompt for i in range(6)) == service.rerank_top_n


async def test_none_supported_falls_back_to_agent_query():
    grader = _Grader({AGENT_QUERY: Grade.CORRECT})
    service, _, retriever = _service(decomposer=_Decomposer(), grader=grader)

    out = await service.answer(AGENT_QUERY, original_message=MESSAGE)

    assert retriever.queries[-1] == AGENT_QUERY
    assert not is_rag_fail(out)


async def test_decomposer_error_falls_back_to_agent_query():
    decomposer = _Decomposer(error=RuntimeError("quota"))
    service, _, retriever = _service(decomposer=decomposer, grader=_Grader({AGENT_QUERY: Grade.CORRECT}))

    out = await service.answer(AGENT_QUERY, original_message=MESSAGE)

    assert retriever.queries == [AGENT_QUERY]
    assert not is_rag_fail(out)


async def test_grader_error_falls_back_to_current_path():
    service, _, retriever = _service(decomposer=_Decomposer(), grader=_BoomGrader())

    await service.answer(AGENT_QUERY, original_message=MESSAGE)

    assert retriever.queries[-1] == AGENT_QUERY


async def test_sentinel_with_citations_is_stripped():
    grader = _Grader({SUB_A.question: Grade.CORRECT, SUB_B.question: Grade.CORRECT})
    service, _, _ = _service(
        decomposer=_Decomposer(), grader=grader,
        answer=f"{NO_ANSWER_SENTINEL}\n關於差別：魚油含 EPA [1]。",
    )

    out = await service.answer(AGENT_QUERY, original_message=MESSAGE)

    assert NO_ANSWER_SENTINEL not in out
    assert not is_rag_fail(out)
    assert "魚油含 EPA" in out


async def test_sentinel_only_falls_back_to_current_path():
    grader = _Grader({SUB_A.question: Grade.CORRECT, SUB_B.question: Grade.CORRECT, AGENT_QUERY: Grade.INCORRECT})
    service, _, retriever = _service(
        decomposer=_Decomposer(), grader=grader, answer=f"{NO_ANSWER_SENTINEL}\n找不到相關資料。",
    )

    out = await service.answer(AGENT_QUERY, original_message=MESSAGE)

    assert retriever.queries[-1] == AGENT_QUERY
    assert is_rag_fail(out)


async def test_compound_path_is_reported_in_timing_logs(caplog):
    grader = _Grader({SUB_A.question: Grade.CORRECT, SUB_B.question: Grade.CORRECT})
    service, _, _ = _service(decomposer=_Decomposer(), grader=grader)

    with caplog.at_level("INFO"):
        await service.answer(AGENT_QUERY, original_message=MESSAGE)

    text = caplog.text
    assert "path=kb_compound" in text
    assert "rag_compound subs=2 supported=2" in text
    # 日誌不含使用者原文
    assert MESSAGE not in text


WEB_DOCS = [_doc("https://www.fda.gov.tw/web", "網頁找到的併用注意事項")]


class _FollowupGrader(_Grader):
    async def grade(self, query: str, docs: list[Document]) -> Grade:
        self.questions.append(query)
        if query == SUB_A.question or docs == WEB_DOCS:
            return Grade.CORRECT
        return Grade.AMBIGUOUS


def _followup_service(*, enabled=True, docs=None, grader=None, answer=None):
    service, gemini, retriever = _service(
        decomposer=_Decomposer(),
        grader=grader or _FollowupGrader({}),
        answer=answer or "關於差別：知識庫內容 [1]。\n關於併用：網頁內容 [2]。",
    )
    web = MagicMock()
    web.retrieve = AsyncMock(return_value=WEB_DOCS if docs is None else docs)
    service.web_search = web
    service.web_fallback_enabled = True
    service.compound_web_followup_enabled = enabled
    return service, gemini, retriever, web


async def test_followup_only_searches_missing_sub_and_merges_sources(caplog):
    service, gemini, retriever, web = _followup_service()
    token = begin_request_rag_sources()
    try:
        with caplog.at_level("INFO"):
            out = await service.answer(AGENT_QUERY, original_message=MESSAGE)
        refs = get_request_rag_sources()
    finally:
        reset_request_rag_sources(token)

    web.retrieve.assert_awaited_once_with(SUB_B.question, search_queries=None)
    web.answer.assert_not_called()
    assert sorted(retriever.queries) == sorted([SUB_A.retrieval_query, SUB_B.retrieval_query])
    prompt = _prompt_text(gemini)
    assert SUB_A.question in prompt and SUB_B.question in prompt
    assert "網頁找到的併用注意事項" in prompt
    assert DOCS_B[0].page_content not in prompt
    assert len(refs) == 2
    assert [r.index for r in refs] == [1, 2]
    assert [r.url for r in refs] == [DOCS_A[0].metadata["url"], WEB_DOCS[0].metadata["url"]]
    assert out.count(t("agent.sources_heading")) == 1
    assert out.startswith(t("rag.web_answer_prefix"))
    assert "目前仍未取得足夠資料" not in out
    assert "path=kb_compound_web" in caplog.text
    assert "web_followup_attempted=1" in caplog.text
    assert MESSAGE not in caplog.text and SUB_B.question not in caplog.text


async def test_followup_disabled_keeps_legacy_partial_answer():
    service, _, _, web = _followup_service(enabled=False)
    out = await service.answer(AGENT_QUERY, original_message=MESSAGE)
    web.retrieve.assert_not_awaited()
    assert t("rag.compound_unsupported").format(question=SUB_B.question) in out


async def test_followup_does_not_search_when_all_kb_subs_supported():
    grader = _Grader({SUB_A.question: Grade.CORRECT, SUB_B.question: Grade.CORRECT})
    service, _, _, web = _followup_service(grader=grader)
    await service.answer(AGENT_QUERY, original_message=MESSAGE)
    web.retrieve.assert_not_awaited()


async def test_followup_respects_global_web_switch():
    service, _, _, web = _followup_service()
    service.web_fallback_enabled = False
    out = await service.answer(AGENT_QUERY, original_message=MESSAGE)
    web.retrieve.assert_not_awaited()
    assert t("rag.compound_unsupported").format(question=SUB_B.question) in out


@pytest.mark.parametrize("docs", [[], [_doc("https://www.fda.gov.tw/irrelevant", "不相關的網頁")]])
async def test_empty_or_unapproved_web_evidence_does_not_enter_generation(docs):
    service, gemini, _, _ = _followup_service(docs=docs, answer="魚油知識庫內容 [1]。")
    out = await service.answer(AGENT_QUERY, original_message=MESSAGE)
    prompt = _prompt_text(gemini)
    assert SUB_B.question not in prompt
    assert "不相關的網頁" not in prompt
    assert t("rag.compound_unresolved").format(question=SUB_B.question) in out
    assert "魚油知識庫內容" in out
    assert not out.startswith(t("rag.web_answer_prefix"))


async def test_followup_error_preserves_kb_answer():
    service, _, _, web = _followup_service(answer="知識庫內容 [1]。")
    web.retrieve.side_effect = RuntimeError("provider unavailable")
    out = await service.answer(AGENT_QUERY, original_message=MESSAGE)
    assert not is_rag_fail(out)
    assert "知識庫內容" in out
    assert t("rag.compound_unresolved").format(question=SUB_B.question) in out


async def test_followup_grader_error_does_not_admit_web_documents():
    class WebGraderDown(_FollowupGrader):
        async def grade(self, query, docs):
            if docs == WEB_DOCS:
                raise RuntimeError("grader unavailable")
            return await super().grade(query, docs)

    service, gemini, _, _ = _followup_service(
        grader=WebGraderDown({}), answer="知識庫內容 [1]。"
    )
    out = await service.answer(AGENT_QUERY, original_message=MESSAGE)
    assert WEB_DOCS[0].page_content not in _prompt_text(gemini)
    assert "知識庫內容" in out
    assert t("rag.compound_unresolved").format(question=SUB_B.question) in out


async def test_one_followup_failure_does_not_discard_another_followup():
    third = SubQuestion("第三個獨立需求？", "第三需求的檢索")
    service, gemini, _, web = _followup_service()
    service.decomposer = _Decomposer(result=[SUB_A, SUB_B, third])

    async def retrieve(query, **kwargs):
        if query == SUB_B.question:
            return WEB_DOCS
        raise RuntimeError("one search failed")

    web.retrieve.side_effect = retrieve
    out = await service.answer(AGENT_QUERY, original_message=MESSAGE)
    assert web.retrieve.await_count == 2
    prompt = _prompt_text(gemini)
    assert SUB_B.question in prompt
    assert third.question not in prompt
    assert t("rag.compound_unresolved").format(question=third.question) in out
    assert t("rag.compound_unresolved").format(question=SUB_B.question) not in out


async def test_followup_respects_shared_context_budget():
    service, gemini, _, _ = _followup_service(answer="知識庫內容 [1]。")
    service.rerank_top_n = 1
    out = await service.answer(AGENT_QUERY, original_message=MESSAGE)
    prompt = _prompt_text(gemini)
    assert SUB_B.question not in prompt
    assert WEB_DOCS[0].page_content not in prompt
    assert t("rag.compound_unresolved").format(question=SUB_B.question) in out
    assert not out.startswith(t("rag.web_answer_prefix"))


async def test_followup_timeout_cancels_lookup_and_preserves_kb_answer():
    cancelled = asyncio.Event()

    async def slow(*args, **kwargs):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    service, _, _, web = _followup_service(answer="知識庫內容 [1]。")
    service.compound_web_followup_timeout_seconds = 0.01
    web.retrieve.side_effect = slow
    out = await service.answer(AGENT_QUERY, original_message=MESSAGE)
    assert cancelled.is_set()
    assert not is_rag_fail(out)
    assert "知識庫內容" in out


async def test_request_cancellation_propagates_through_followup():
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def slow(*args, **kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    service, _, _, web = _followup_service()
    web.retrieve.side_effect = slow
    task = asyncio.create_task(service.answer(AGENT_QUERY, original_message=MESSAGE))
    await asyncio.wait_for(started.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cancelled.is_set()


async def test_total_timeout_still_clears_sources_during_followup():
    started = asyncio.Event()

    async def slow(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()

    service, _, _, web = _followup_service()
    service.total_timeout_seconds = 0.02
    web.retrieve.side_effect = slow
    token = begin_request_rag_sources()
    try:
        out = await service.answer(AGENT_QUERY, original_message=MESSAGE)
        assert "[RAG_ERR:TIMEOUT]" in out
        assert get_request_rag_sources() == ()
    finally:
        reset_request_rag_sources(token)
    assert started.is_set()


async def test_semantic_routing_reaches_decomposer_without_punctuation_gate():
    decomposer = _Decomposer(result=[])
    service, _, retriever = _service(
        decomposer=decomposer, grader=_Grader({AGENT_QUERY: Grade.CORRECT}),
        compound_semantic_routing_enabled=True,
    )
    message = "想比較魚油和魚肝油，還有吃藥時的注意事項"
    await service.answer(AGENT_QUERY, original_message=message)
    assert decomposer.messages == [message]
    # 語意判 single 時仍對完整查詢走原流程，沒有截掉需求。
    assert retriever.queries == [AGENT_QUERY]


@pytest.mark.parametrize("message", [None, "", "  "])
async def test_semantic_routing_does_not_analyze_missing_original_message(message):
    decomposer = _Decomposer()
    service, _, _ = _service(
        decomposer=decomposer, grader=_Grader({AGENT_QUERY: Grade.CORRECT}),
        compound_semantic_routing_enabled=True,
    )
    await service.answer(AGENT_QUERY, original_message=message)
    assert not decomposer.messages


def _context_service(*, issues=(), grader=None, **options):
    verifier = MagicMock()
    verifier.verify = AsyncMock(return_value=CompoundAnswerCheck(issues))
    service, gemini, retriever = _service(
        decomposer=_Decomposer(),
        grader=grader or _Grader({SUB_A.question: Grade.CORRECT, SUB_B.question: Grade.AMBIGUOUS,
                                 AGENT_QUERY: Grade.CORRECT, MESSAGE: Grade.CORRECT}),
        compound_context_enabled=True, compound_answer_verifier=verifier, **options,
    )
    return service, gemini, retriever, verifier


async def test_context_preserves_original_and_checks_only_actual_evidence():
    import json
    service, gemini, _, verifier = _context_service()
    await service.answer(AGENT_QUERY, original_message=MESSAGE)
    prompt = _prompt_text(gemini)
    assert MESSAGE in prompt
    assert '"supported_questions": [' + json.dumps(SUB_A.question, ensure_ascii=False) in prompt
    assert '"unresolved_questions": [' + json.dumps(SUB_B.question, ensure_ascii=False) in prompt
    payload = verifier.verify.await_args.kwargs
    assert payload["original_message"] == MESSAGE
    assert payload["supported_questions"] == [SUB_A.question]
    assert payload["unresolved_questions"] == [SUB_B.question]
    assert [d.page_content for d in payload["docs"]] == [d.page_content for d in DOCS_A]
    assert "出血風險" not in prompt


async def test_failed_condition_check_discards_draft_and_uses_original_query(caplog):
    service, gemini, retriever, verifier = _context_service(issues=("condition_drift",))
    gemini.chat_model.ainvoke.side_effect = [AIMessage(content="錯換藥名的草稿 [1]。"),
                                            AIMessage(content="完整原題回答 [1]。")]
    with caplog.at_level("INFO"):
        out = await service.answer(AGENT_QUERY, original_message=MESSAGE)
    assert "錯換藥名" not in out and "完整原題回答" in out
    assert retriever.queries[-1] == MESSAGE
    verifier.verify.assert_awaited_once()
    assert "stage=rag_compound_verify" in caplog.text and "passed=0" in caplog.text
    assert MESSAGE not in caplog.text


async def test_invalid_citation_falls_back_before_model_verification():
    service, gemini, retriever, verifier = _context_service()
    gemini.chat_model.ainvoke.side_effect = [AIMessage(content="草稿 [99]。"), AIMessage(content="原題 [1]。")]
    out = await service.answer(AGENT_QUERY, original_message=MESSAGE)
    assert "[99]" not in out and retriever.queries[-1] == MESSAGE
    verifier.verify.assert_not_awaited()


@pytest.mark.parametrize("error", [RuntimeError("down"), ValueError("invalid payload")])
async def test_verifier_failure_does_not_release_unverified_draft(error):
    service, gemini, retriever, verifier = _context_service()
    verifier.verify.side_effect = error
    gemini.chat_model.ainvoke.side_effect = [AIMessage(content="未核對草稿 [1]。"), AIMessage(content="原題 [1]。")]
    out = await service.answer(AGENT_QUERY, original_message=MESSAGE)
    assert "未核對草稿" not in out
    assert retriever.queries[-1] == MESSAGE


async def test_verifier_timeout_is_bounded_and_falls_back():
    service, _, retriever, verifier = _context_service(compound_verification_timeout_seconds=0.01)
    async def slow(**kwargs):
        await asyncio.Event().wait()
    verifier.verify.side_effect = slow
    await service.answer(AGENT_QUERY, original_message=MESSAGE)
    assert retriever.queries[-1] == MESSAGE


async def test_total_timeout_during_verification_clears_sources():
    service, _, _, verifier = _context_service(total_timeout_seconds=0.02)
    async def slow(**kwargs):
        await asyncio.Event().wait()
    verifier.verify.side_effect = slow
    token = begin_request_rag_sources()
    try:
        assert "[RAG_ERR:TIMEOUT]" in await service.answer(AGENT_QUERY, original_message=MESSAGE)
        assert get_request_rag_sources() == ()
    finally:
        reset_request_rag_sources(token)


async def test_external_cancellation_reaches_verifier():
    started, cancelled = asyncio.Event(), asyncio.Event()
    service, _, _, verifier = _context_service()
    async def slow(**kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()
    verifier.verify.side_effect = slow
    task = asyncio.create_task(service.answer(AGENT_QUERY, original_message=MESSAGE))
    await asyncio.wait_for(started.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cancelled.is_set()


def test_context_mode_requires_verifier():
    with pytest.raises(ValueError, match="requires compound_answer_verifier"):
        _service(decomposer=_Decomposer(), grader=_Grader({}), compound_context_enabled=True)
