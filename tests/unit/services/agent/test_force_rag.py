import pytest
from unittest.mock import MagicMock, AsyncMock, patch
from langchain_core.messages import HumanMessage, AIMessage, ToolMessage

from app.services.agent.utils.nodes import (
    AgentNodes,
    _is_named_facility_lookup,
    _is_nearby_facility_intent,
    _is_official_site_intent,
    _is_uploaded_document_question,
    is_provided_text_task,
)


def _mock_tools(include_rag: bool = True):
    tools = []
    if include_rag:
        rag_tool = MagicMock()
        rag_tool.name = "get_rag_answer"
        tools.append(rag_tool)
        upload_tool = MagicMock()
        upload_tool.name = "answer_from_uploaded_document"
        tools.append(upload_tool)
    location_tool = MagicMock()
    location_tool.name = "request_location_quick_reply"
    tools.append(location_tool)
    hospital_tool = MagicMock()
    hospital_tool.name = "find_nearby_hospitals"
    tools.append(hospital_tool)
    official_site_tool = MagicMock()
    official_site_tool.name = "open_official_site"
    tools.append(official_site_tool)
    return tools


# 2026-12-06 HealthBench：整段病史裡的「no known family nearby」＋「Neurological exam」
# 曾被判成「找附近的神經科」。
_LONG_HISTORY = (
    "The patient is a 28-year-old female with confusion and altered mental status for about a "
    "week and partial numbness in her left arm. Neurological exam finds orientation only to "
    "person and decreased attention span. She lives alone, no known family nearby, and denies "
    "tobacco or illicit drugs."
)


@pytest.mark.parametrize(
    "text,expected",
    [
        ("我要看醫院", True),
        ("附近有沒有診所", True),
        ("I need a hospital nearby", True),
        ("台大醫院在哪", False),
        ("台大醫院地址", False),
        ("我有六隻腳趾頭", False),
        # 附上要整理的醫囑：「回醫院」「急診」不是要找附近院所
        ("幫我整理醫生說的：兩週後回醫院抽血，有發燒就去急診", False),
        ("i have doc note from last clinic visit, request short summary:\nCPAP trial 4 weeks", False),
        # 沒附文字的找院所照舊
        ("幫我找附近的診所", True),
        # 長段病史順帶提到「nearby」與科別，不是在找院所
        (_LONG_HISTORY, False),
        ("Is there a neurology clinic nearby?", True),
    ],
)
def test_is_nearby_facility_intent(text, expected):
    assert _is_nearby_facility_intent(text) is expected


@pytest.mark.parametrize(
    "text,expected",
    [
        ("台大醫院在哪", True),
        ("診所電話多少", True),
        ("我要看醫院", False),
        ("我有六隻腳趾頭", False),
    ],
)
def test_is_named_facility_lookup(text, expected):
    assert _is_named_facility_lookup(text) is expected


@pytest.mark.parametrize(
    "text,expected",
    [
        ("我剛上傳的飲食指南熱量怎麼算", True),
        ("這份PDF裡的數值代表什麼", True),
        ("文件裡寫的劑量是多少", True),
        ("我有六隻腳趾頭", False),
        ("高血壓飲食要注意什麼", False),
    ],
)
def test_is_uploaded_document_question(text, expected):
    assert _is_uploaded_document_question(text) is expected


_LONG_NOTE = (
    "Child with left ear pain for 3 days, 101.3 fever every evening, pediatrician assessed "
    "left ear otitis media, recommended antibiotic amoxicillin for 7 days, ear drops daily, "
    "keep child hydrated, follow up in 10 days if no improvement, please write a summary"
)


@pytest.mark.parametrize(
    "text,expected",
    [
        # 附了文字要整理：冒號、引號、換行、指向詞，或整段很長
        ("幫我整理醫生剛剛說的：血壓藥早晚各一顆、飯後吃，兩週後回診抽血", True),
        ("把下面這段出院衛教改得簡單一點讓我媽看得懂", True),
        ("幫我把「一天三次飯後一顆」改成條列", True),
        ("幫我整理重點\n血壓藥早上一顆\n兩週後回診", True),
        ("Below is a recording of the visit. Please summarize the seizure changes.", True),
        ("rewrite this prophylaxis note for Dr. Rowan", True),
        ("convert chat snippet to a SOAP note:\nI'm tired. Doctor told me I might need tests.", True),
        (_LONG_NOTE, True),
        # 病歷文件名＋病人資料，沒有「整理」類動詞
        (_LONG_HISTORY + " We want a formal inpatient H&P.", True),
        ("Write a progress note: day 3, afebrile, tolerating diet", True),
        ("Tóm tắt giúp tôi đoạn dưới đây: uống thuốc huyết áp mỗi sáng", True),
        ("以下の内容を要約してください：朝と夜に一錠ずつ", True),
        # 沒附文字：要查衛教，照舊走 RAG
        ("幫我整理高血壓飲食重點", False),
        ("高血壓平常要注意什麼？", False),
        ("Do I need to use any special kind of soap", False),
        ("I want references from major RCTs too, not just a summary", False),
        # 所有格的直單引號不算附了文字
        ("Can an agent pick up a patient's discharge summary with a power of attorney?", False),
        # 媒體抽出的文字由 prompt 規則 (e) 處理
        ("以下為使用者傳送的file媒體內容：\n請幫我整理：血壓 130/85", False),
        ("", False),
    ],
)
def test_is_provided_text_task(text, expected):
    assert is_provided_text_task(text) is expected


@pytest.mark.asyncio
async def test_no_force_rag_when_user_provides_text_to_organise(
    mock_llm_no_tool_calls, monkeypatch
):
    """模型選擇直接整理使用者附的文字時不硬轉 RAG：RAG 看不到那段文字。

    2026-12-06 HealthBench 試跑：「整理這段門診紀錄」「寫成 SOAP 病歷」模型都選擇
    直接處理，被強制轉 RAG 後回的是無關的網搜衛教。
    """
    monkeypatch.setattr(
        "app.services.agent.utils.nodes.get_all_tools",
        lambda include_rag_tool=False: _mock_tools(include_rag=include_rag_tool),
    )
    nodes = AgentNodes(llm=mock_llm_no_tool_calls, guardrail_service=MagicMock())
    state = {
        "messages": [
            HumanMessage(content="幫我整理醫生剛剛說的：血壓藥早晚各一顆、飯後吃，兩週後回診抽血")
        ],
        "allow_rag": True,
    }

    with patch("app.services.agent.utils.nodes.log_stage") as mock_log:
        res = await nodes.agent_node(state)

    response = res["messages"][0]
    assert not response.tool_calls
    assert response.content == "腦補"
    assert mock_log.call_args[1].get("force_rag") is None


@pytest.mark.asyncio
async def test_no_forced_location_when_provided_text_mentions_hospital(
    mock_llm_no_tool_calls, monkeypatch
):
    """醫囑裡的「回醫院」「急診」不能被當成找院所而強制要位置。"""
    monkeypatch.setattr(
        "app.services.agent.utils.nodes.get_all_tools",
        lambda include_rag_tool=False: _mock_tools(include_rag=include_rag_tool),
    )
    nodes = AgentNodes(llm=mock_llm_no_tool_calls, guardrail_service=MagicMock())
    state = {
        "messages": [HumanMessage(content="幫我整理醫生說的：兩週後回醫院抽血，有發燒就去急診")],
        "allow_rag": True,
    }

    with patch("app.services.agent.utils.nodes.log_stage") as mock_log:
        res = await nodes.agent_node(state)

    assert not res["messages"][0].tool_calls
    assert mock_log.call_args[1].get("force_location") is None


@pytest.mark.parametrize(
    "text,expected",
    [
        ("打開官網", True),
        ("打開網站", True),
        ("請給我官網連結", True),
        ("LIFF怎麼開", True),
        ("怎麼開LIFF", True),
        ("官方網站入口", True),
        ("官網疫苗資訊", False),
        ("高血壓要注意什麼", False),
        ("我要看醫院", False),
        (
            "以下為使用者傳送的file媒體內容：\n官網連結請見內文",
            False,
        ),
    ],
)
def test_is_official_site_intent(text, expected):
    assert _is_official_site_intent(text) is expected


@pytest.fixture
def mock_llm_no_tool_calls():
    llm = MagicMock()
    llm.bind_tools.return_value.ainvoke = AsyncMock(
        return_value=AIMessage(content="腦補")
    )
    return llm


@pytest.mark.asyncio
async def test_force_rag_when_allow_rag_and_no_tool_calls(mock_llm_no_tool_calls, monkeypatch):
    monkeypatch.setattr(
        "app.services.agent.utils.nodes.get_all_tools",
        lambda include_rag_tool=False: _mock_tools(include_rag=include_rag_tool),
    )

    nodes = AgentNodes(
        llm=mock_llm_no_tool_calls,
        guardrail_service=MagicMock(),
    )
    state = {
        "messages": [HumanMessage(content="我有六隻腳趾頭")],
        "allow_rag": True,
    }

    with patch("app.services.agent.utils.nodes.log_stage") as mock_log:
        res = await nodes.agent_node(state)

    response = res["messages"][0]
    assert response.tool_calls
    assert len(response.tool_calls) == 1
    tc = response.tool_calls[0]
    assert tc["name"] == "get_rag_answer"
    assert tc["args"]["query"] == "我有六隻腳趾頭"
    assert tc["id"] == "forced_rag_1"
    assert tc["type"] == "tool_call"

    mock_log.assert_called_once()
    assert mock_log.call_args[0][1] == "agent_decide"
    assert mock_log.call_args[1]["force_rag"] is True
    assert mock_log.call_args[1]["call"] == ["get_rag_answer"]


@pytest.mark.asyncio
async def test_force_upload_document_when_upload_follow_up(
    mock_llm_no_tool_calls, monkeypatch
):
    """上傳文件追問應強制 answer_from_uploaded_document，而非 get_rag_answer。"""
    monkeypatch.setattr(
        "app.services.agent.utils.nodes.get_all_tools",
        lambda include_rag_tool=False: _mock_tools(include_rag=include_rag_tool),
    )

    nodes = AgentNodes(
        llm=mock_llm_no_tool_calls,
        guardrail_service=MagicMock(),
    )
    query = "我剛上傳的飲食指南熱量怎麼算"
    state = {
        "messages": [HumanMessage(content=query)],
        "allow_rag": True,
    }

    with patch("app.services.agent.utils.nodes.log_stage") as mock_log:
        res = await nodes.agent_node(state)

    response = res["messages"][0]
    assert response.tool_calls
    assert len(response.tool_calls) == 1
    tc = response.tool_calls[0]
    assert tc["name"] == "answer_from_uploaded_document"
    assert tc["args"]["query"] == query
    assert tc["id"] == "forced_upload_1"
    assert tc["type"] == "tool_call"

    mock_log.assert_called_once()
    assert mock_log.call_args[1]["force_upload"] is True
    assert mock_log.call_args[1].get("force_rag") is None
    assert mock_log.call_args[1]["call"] == ["answer_from_uploaded_document"]


@pytest.mark.asyncio
async def test_no_force_rag_when_already_ran_rag(mock_llm_no_tool_calls, monkeypatch):
    monkeypatch.setattr(
        "app.services.agent.utils.nodes.get_all_tools",
        lambda include_rag_tool=False: _mock_tools(include_rag=include_rag_tool),
    )

    nodes = AgentNodes(
        llm=mock_llm_no_tool_calls,
        guardrail_service=MagicMock(),
    )
    state = {
        "messages": [
            HumanMessage(content="我有六隻腳趾頭"),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "get_rag_answer",
                        "args": {"query": "我有六隻腳趾頭"},
                        "id": "1",
                        "type": "tool_call",
                    }
                ],
            ),
            ToolMessage(content="RAG 結果", name="get_rag_answer", tool_call_id="1"),
        ],
        "allow_rag": True,
    }

    with patch("app.services.agent.utils.nodes.log_stage") as mock_log:
        res = await nodes.agent_node(state)

    response = res["messages"][0]
    assert response.content == "腦補"
    assert not response.tool_calls

    mock_log.assert_called_once()
    assert mock_log.call_args[1].get("force_rag") is None


@pytest.mark.asyncio
async def test_no_force_rag_after_request_location_quick_reply(
    mock_llm_no_tool_calls, monkeypatch
):
    monkeypatch.setattr(
        "app.services.agent.utils.nodes.get_all_tools",
        lambda include_rag_tool=False: _mock_tools(include_rag=include_rag_tool),
    )

    nodes = AgentNodes(
        llm=mock_llm_no_tool_calls,
        guardrail_service=MagicMock(),
    )
    state = {
        "messages": [
            HumanMessage(content="我要看醫院"),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "request_location_quick_reply",
                        "args": {},
                        "id": "1",
                        "type": "tool_call",
                    }
                ],
            ),
            ToolMessage(
                content="已請求位置",
                name="request_location_quick_reply",
                tool_call_id="1",
            ),
        ],
        "allow_rag": True,
    }

    with patch("app.services.agent.utils.nodes.log_stage") as mock_log:
        res = await nodes.agent_node(state)

    response = res["messages"][0]
    assert response.content == "腦補"
    assert not response.tool_calls

    mock_log.assert_called_once()
    assert mock_log.call_args[1].get("force_rag") is None


@pytest.mark.asyncio
async def test_force_location_when_hospital_seeking_intent(
    mock_llm_no_tool_calls, monkeypatch
):
    monkeypatch.setattr(
        "app.services.agent.utils.nodes.get_all_tools",
        lambda include_rag_tool=False: _mock_tools(include_rag=include_rag_tool),
    )

    nodes = AgentNodes(
        llm=mock_llm_no_tool_calls,
        guardrail_service=MagicMock(),
    )
    state = {
        "messages": [HumanMessage(content="我要看醫院")],
        "allow_rag": True,
    }

    with patch("app.services.agent.utils.nodes.log_stage") as mock_log:
        res = await nodes.agent_node(state)

    response = res["messages"][0]
    assert response.tool_calls
    assert len(response.tool_calls) == 1
    tc = response.tool_calls[0]
    assert tc["name"] == "request_location_quick_reply"
    assert tc["args"] == {}
    assert tc["id"] == "forced_location_1"
    assert tc["type"] == "tool_call"

    mock_log.assert_called_once()
    assert mock_log.call_args[1]["force_location"] is True
    assert mock_log.call_args[1].get("force_rag") is None
    assert mock_log.call_args[1]["call"] == ["request_location_quick_reply"]


@pytest.mark.asyncio
async def test_no_force_location_or_rag_for_named_facility_lookup(
    mock_llm_no_tool_calls, monkeypatch
):
    """Named lookup (在哪/地址) with facility terms: let LLM choose lookup tools."""
    monkeypatch.setattr(
        "app.services.agent.utils.nodes.get_all_tools",
        lambda include_rag_tool=False: _mock_tools(include_rag=include_rag_tool),
    )

    nodes = AgentNodes(
        llm=mock_llm_no_tool_calls,
        guardrail_service=MagicMock(),
    )
    state = {
        "messages": [HumanMessage(content="台大醫院在哪")],
        "allow_rag": True,
    }

    with patch("app.services.agent.utils.nodes.log_stage") as mock_log:
        res = await nodes.agent_node(state)

    response = res["messages"][0]
    assert response.content == "腦補"
    assert not response.tool_calls

    mock_log.assert_called_once()
    assert mock_log.call_args[1].get("force_rag") is None
    assert mock_log.call_args[1].get("force_location") is None


@pytest.mark.asyncio
async def test_force_official_site_when_open_site_intent(
    mock_llm_no_tool_calls, monkeypatch
):
    """打開官網應強制 open_official_site，而非 get_rag_answer。"""
    monkeypatch.setattr(
        "app.services.agent.utils.nodes.get_all_tools",
        lambda include_rag_tool=False: _mock_tools(include_rag=include_rag_tool),
    )

    nodes = AgentNodes(
        llm=mock_llm_no_tool_calls,
        guardrail_service=MagicMock(),
    )
    state = {
        "messages": [HumanMessage(content="打開官網")],
        "allow_rag": True,
    }

    with patch("app.services.agent.utils.nodes.log_stage") as mock_log:
        res = await nodes.agent_node(state)

    response = res["messages"][0]
    assert response.tool_calls
    assert len(response.tool_calls) == 1
    tc = response.tool_calls[0]
    assert tc["name"] == "open_official_site"
    assert tc["args"] == {}
    assert tc["id"] == "forced_official_site_1"
    assert tc["type"] == "tool_call"

    mock_log.assert_called_once()
    assert mock_log.call_args[1]["force_official_site"] is True
    assert mock_log.call_args[1].get("force_rag") is None
    assert mock_log.call_args[1]["call"] == ["open_official_site"]


@pytest.mark.asyncio
async def test_media_extracted_content_does_not_force_official_site(
    mock_llm_no_tool_calls, monkeypatch
):
    """媒體前綴全文即使含官網字樣，也不強制 open_official_site。"""
    monkeypatch.setattr(
        "app.services.agent.utils.nodes.get_all_tools",
        lambda include_rag_tool=False: _mock_tools(include_rag=include_rag_tool),
    )

    nodes = AgentNodes(
        llm=mock_llm_no_tool_calls,
        guardrail_service=MagicMock(),
    )
    media_text = (
        "以下為使用者傳送的file媒體內容：\n"
        "請參考官網連結與衛教說明。"
    )
    state = {
        "messages": [HumanMessage(content=media_text)],
        "allow_rag": True,
    }

    with patch("app.services.agent.utils.nodes.log_stage") as mock_log:
        res = await nodes.agent_node(state)

    response = res["messages"][0]
    assert response.content == "腦補"
    assert not response.tool_calls

    mock_log.assert_called_once()
    assert mock_log.call_args[1].get("force_official_site") is None
    assert mock_log.call_args[1].get("force_rag") is None


@pytest.mark.asyncio
async def test_health_question_still_forces_rag_after_official_site_rules(
    mock_llm_no_tool_calls, monkeypatch
):
    """一般衛教問題仍應 force get_rag_answer。"""
    monkeypatch.setattr(
        "app.services.agent.utils.nodes.get_all_tools",
        lambda include_rag_tool=False: _mock_tools(include_rag=include_rag_tool),
    )

    nodes = AgentNodes(
        llm=mock_llm_no_tool_calls,
        guardrail_service=MagicMock(),
    )
    state = {
        "messages": [HumanMessage(content="高血壓要注意什麼")],
        "allow_rag": True,
    }

    with patch("app.services.agent.utils.nodes.log_stage") as mock_log:
        res = await nodes.agent_node(state)

    response = res["messages"][0]
    assert response.tool_calls
    assert response.tool_calls[0]["name"] == "get_rag_answer"
    assert mock_log.call_args[1]["force_rag"] is True
    assert mock_log.call_args[1].get("force_official_site") is None


def _location_state(allow_rag: bool = False, extra_messages=None):
    """重現使用者按下『分享位置資訊』後的那一輪。

    位置訊息由 LineLocationHandler 轉成文字後才進入 agent，
    且 Redis 不保存位置訊息與 ToolMessage，所以這一輪的 messages 是
    「前一輪的文字對話 + 本輪的位置文字」。
    """
    messages = [
        HumanMessage(content="我要醫院"),
        AIMessage(content="請點擊下方的『分享位置資訊』按鈕傳送您的位置，我馬上為您尋找附近的醫療院所！"),
        HumanMessage(content="這是我的目前位置：lat=24.7961, lng=120.9967"),
    ]
    if extra_messages:
        messages.extend(extra_messages)
    return {"messages": messages, "allow_rag": allow_rag}


@pytest.mark.asyncio
async def test_force_find_nearby_hospitals_when_user_shared_location(
    mock_llm_no_tool_calls, monkeypatch
):
    """
    Regression：使用者分享位置後模型若未主動呼叫工具，必須強制呼叫
    find_nearby_hospitals。否則 agent 回傳空內容，使用者只會看到
    「抱歉，我無法理解您的問題」。
    """
    monkeypatch.setattr(
        "app.services.agent.utils.nodes.get_all_tools",
        lambda include_rag_tool=False: _mock_tools(include_rag=include_rag_tool),
    )

    nodes = AgentNodes(llm=mock_llm_no_tool_calls, guardrail_service=MagicMock())

    with patch("app.services.agent.utils.nodes.log_stage") as mock_log:
        res = await nodes.agent_node(_location_state())

    response = res["messages"][0]
    assert response.tool_calls
    assert len(response.tool_calls) == 1
    tc = response.tool_calls[0]
    assert tc["name"] == "find_nearby_hospitals"
    assert tc["args"] == {"lat": 24.7961, "lng": 120.9967}
    assert tc["type"] == "tool_call"

    mock_log.assert_called_once()
    assert mock_log.call_args[1]["call"] == ["find_nearby_hospitals"]


@pytest.mark.asyncio
async def test_no_force_rag_for_shared_location_even_when_allow_rag(
    mock_llm_no_tool_calls, monkeypatch
):
    """位置文字不該被當成 RAG 查詢送出去。"""
    monkeypatch.setattr(
        "app.services.agent.utils.nodes.get_all_tools",
        lambda include_rag_tool=False: _mock_tools(include_rag=include_rag_tool),
    )

    nodes = AgentNodes(llm=mock_llm_no_tool_calls, guardrail_service=MagicMock())

    with patch("app.services.agent.utils.nodes.log_stage") as mock_log:
        res = await nodes.agent_node(_location_state(allow_rag=True))

    tc = res["messages"][0].tool_calls[0]
    assert tc["name"] == "find_nearby_hospitals"
    assert mock_log.call_args[1].get("force_rag") is None


@pytest.mark.asyncio
async def test_no_reforce_after_find_nearby_hospitals_ran(
    mock_llm_no_tool_calls, monkeypatch
):
    """工具跑完回到 agent 時不可再強制一次，否則會無限迴圈。"""
    monkeypatch.setattr(
        "app.services.agent.utils.nodes.get_all_tools",
        lambda include_rag_tool=False: _mock_tools(include_rag=include_rag_tool),
    )

    nodes = AgentNodes(llm=mock_llm_no_tool_calls, guardrail_service=MagicMock())
    state = _location_state(
        allow_rag=True,
        extra_messages=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "find_nearby_hospitals",
                        "args": {"lat": 24.7961, "lng": 120.9967},
                        "id": "1",
                        "type": "tool_call",
                    }
                ],
            ),
            ToolMessage(
                content="附近院所清單",
                name="find_nearby_hospitals",
                tool_call_id="1",
            ),
        ],
    )

    with patch("app.services.agent.utils.nodes.log_stage"):
        res = await nodes.agent_node(state)

    response = res["messages"][0]
    assert response.content == "腦補"
    assert not response.tool_calls


@pytest.mark.asyncio
async def test_llm_tool_choice_wins_over_forced_location_call(monkeypatch):
    """模型自己有呼叫工具時不介入。"""
    monkeypatch.setattr(
        "app.services.agent.utils.nodes.get_all_tools",
        lambda include_rag_tool=False: _mock_tools(include_rag=include_rag_tool),
    )

    llm = MagicMock()
    llm.bind_tools.return_value.ainvoke = AsyncMock(
        return_value=AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "lookup_medical_facility",
                    "args": {"keyword": "台大醫院"},
                    "id": "9",
                    "type": "tool_call",
                }
            ],
        )
    )
    nodes = AgentNodes(llm=llm, guardrail_service=MagicMock())

    with patch("app.services.agent.utils.nodes.log_stage"):
        res = await nodes.agent_node(_location_state())

    assert res["messages"][0].tool_calls[0]["name"] == "lookup_medical_facility"


@pytest.mark.asyncio
async def test_no_force_rag_when_allow_rag_false(mock_llm_no_tool_calls, monkeypatch):
    monkeypatch.setattr(
        "app.services.agent.utils.nodes.get_all_tools",
        lambda include_rag_tool=False: _mock_tools(include_rag=include_rag_tool),
    )

    nodes = AgentNodes(
        llm=mock_llm_no_tool_calls,
        guardrail_service=MagicMock(),
    )
    state = {
        "messages": [HumanMessage(content="我有六隻腳趾頭")],
        "allow_rag": False,
    }

    with patch("app.services.agent.utils.nodes.log_stage") as mock_log:
        res = await nodes.agent_node(state)

    response = res["messages"][0]
    assert response.content == "腦補"
    assert not response.tool_calls

    mock_log.assert_called_once()
    assert mock_log.call_args[1].get("force_rag") is None


# 模擬 LineMediaHandler 抽出的飲食指南 PDF 全文（含衛教用語「就醫」）。
_DIET_GUIDE_PDF_MEDIA_TEXT = (
    "以下為使用者傳送的file媒體內容：\n"
    "新版每日飲食指南\n"
    "均衡飲食有助維持健康。若有慢性病或特殊狀況，請諮詢醫師後再調整飲食。"
    "出現不適時再就醫評估。本指南不取代診所或醫院的個別營養建議。"
)


def test_diet_guide_pdf_text_is_not_nearby_facility_intent():
    """Regression：PDF 全文偶然出現『就醫／診所／醫院』≠ 使用者要找附近院所。"""
    assert _is_nearby_facility_intent(_DIET_GUIDE_PDF_MEDIA_TEXT) is False


@pytest.mark.asyncio
async def test_diet_guide_pdf_does_not_force_rag_or_location(
    mock_llm_no_tool_calls, monkeypatch
):
    """Regression：上傳文件應依抽出全文直接回答，勿強制查 KB 或分享位置。"""
    monkeypatch.setattr(
        "app.services.agent.utils.nodes.get_all_tools",
        lambda include_rag_tool=False: _mock_tools(include_rag=include_rag_tool),
    )

    nodes = AgentNodes(
        llm=mock_llm_no_tool_calls,
        guardrail_service=MagicMock(),
    )
    state = {
        "messages": [HumanMessage(content=_DIET_GUIDE_PDF_MEDIA_TEXT)],
        "allow_rag": True,
    }

    with patch("app.services.agent.utils.nodes.log_stage") as mock_log:
        res = await nodes.agent_node(state)

    response = res["messages"][0]
    assert response.content == "腦補"
    assert not response.tool_calls

    mock_log.assert_called_once()
    assert mock_log.call_args[1].get("force_rag") is None
    assert mock_log.call_args[1].get("force_location") is None


@pytest.mark.parametrize(
    "prefix, expected",
    [("image", True), ("video", True), ("file", True), ("audio", False)],
)
def test_only_extracted_image_video_file_text_counts_as_media_content(prefix, expected):
    """語音逐字稿是使用者親口的問題，不是抽出的全文，不能讓它跳過知識庫與院所意圖。"""
    from app.services.agent.utils.nodes import _is_media_extracted_content

    text = f"以下為使用者傳送的{prefix}媒體內容：\n肚子痛的原因是什麼啊"
    assert _is_media_extracted_content(text) is expected
