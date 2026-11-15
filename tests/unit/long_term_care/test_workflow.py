from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain_core.messages import ToolMessage

from app.dependencies import CurrentUser
from app.routers.users import long_term_care
from app.services.agent.agent import _route_after_tools
from app.services.agent.utils.nodes import _can_send_original_text_to_rag
from app.services.line_messaging.send_result import SendResult
from app.services.long_term_care import guide
from app.services.long_term_care.scheduler import CareTaskScheduler
from app.tools.long_term_care_tools import get_long_term_care_guide
from tests.unit.appointment.support import FakeCollection, real_authz, to_storage


class TaskCollection(FakeCollection):
    async def find_one_and_update(self, query, update, return_document=None, *, upsert=False):
        if upsert:
            existing = await self.find_one(query)
            if existing is not None:
                return existing
            doc = to_storage({**query, **update["$setOnInsert"]})
            self.docs.append(doc)
            return doc
        return await super().find_one_and_update(query, update, return_document)


@pytest.fixture
def client_and_caller(monkeypatch):
    application = FastAPI()
    application.include_router(long_term_care.router, prefix="/api/long-term-care")
    caller = CurrentUser("patient")
    authz = real_authz("patient", {"sister": "CAREGIVER", "cousin": "CAREGIVER", "brother": None}, "shadow")
    patient_tree = SimpleNamespace(family_members=[
        SimpleNamespace(user_id="sister", display_name="姊姊"),
        SimpleNamespace(user_id="cousin", display_name="表姊"),
        SimpleNamespace(user_id="brother", display_name="哥哥"),
    ])
    family = SimpleNamespace(get_family_tree=AsyncMock(
        side_effect=lambda user_id: (
            patient_tree if user_id == "patient" else SimpleNamespace(family_members=[])
        ),
    ))
    application.dependency_overrides[long_term_care.get_current_user] = lambda: caller
    application.dependency_overrides[long_term_care.get_family_authorization_service] = lambda: authz
    application.dependency_overrides[long_term_care.get_family_tree_service] = lambda: family
    collection = TaskCollection()
    monkeypatch.setattr(
        long_term_care.CareTaskRepository, "collection", property(lambda _: collection)
    )
    with TestClient(application) as client:
        yield client, caller


def test_family_assignment_and_progress_use_strict_permissions(client_and_caller):
    client, caller = client_and_caller
    base = "/api/long-term-care/tasks"
    task_id = str(uuid4())
    payload = {"id": task_id, "topic": "discharge", "assignee_id": "sister"}
    item = f"{base}/{task_id}"

    assert client.post(base, json={**payload, "assignee_id": "brother"}).status_code == 403
    assert client.post(base, json=payload).json()["status"] == "assigned"
    assert client.post(base, json=payload).json()["id"] == task_id
    assert client.post(base, json={**payload, "topic": "respite"}).status_code == 409
    assert len(client.get(base).json()["tasks"]) == 1
    assert client.patch(item, json={"status": "accepted"}).status_code == 403

    caller.line_user_id = "brother"
    assert client.get(base, params={"target_user_id": "patient"}).status_code == 403
    assert client.get(f"{item}/target").status_code == 404

    caller.line_user_id = "sister"
    scoped = client.get(base, params={"target_user_id": "patient"}).json()
    assert {member["id"] for member in scoped["assignees"]} == {"sister", "cousin"}
    assert client.get(f"{item}/target").json() == {"target_user_id": "patient"}
    assert client.patch(item, json={"status": "done"}).status_code == 409
    for state in ("accepted", "contacted", "done"):
        response = client.patch(item, json={"status": state})
        assert response.json()["status"] == state
        assert client.patch(item, json={"status": state}).status_code == 200

    caller.line_user_id = "patient"
    assert client.get(base).json()["tasks"][0]["status"] == "done"


def test_past_reminder_rejected_and_cancel_is_terminal(client_and_caller):
    client, _caller = client_and_caller
    base = "/api/long-term-care/tasks"
    payload = {"id": str(uuid4()), "topic": "respite", "assignee_id": "sister"}
    yesterday = datetime.now(timezone.utc) - timedelta(days=1)
    assert client.post(base, json={**payload, "remind_at": yesterday.isoformat()}).status_code == 422
    assert client.post(base, json=payload).status_code == 200
    path = f"{base}/{payload['id']}"
    assert client.patch(path, json={"status": "cancelled"}).json()["status"] == "cancelled"


@pytest.mark.asyncio
async def test_due_notification_respects_revoked_permissions_and_reuses_deep_link(monkeypatch):
    monkeypatch.setattr(guide.settings, "LIFF_URL", "https://liff.line.me/test/")
    replier = SimpleNamespace(push_text_result=AsyncMock(return_value=SendResult.success()))
    authz = SimpleNamespace(can=AsyncMock(return_value=False))
    scheduler = CareTaskScheduler(replier, None, authz)
    repo = AsyncMock(spec=long_term_care.CareTaskRepository)
    repo.due_ids.return_value = ["task-id"]
    repo.claim.return_value = True
    repo.get.return_value = {"status": "assigned", "patient_id": "patient", "assignee_id": "sister"}
    scheduler._repository = repo

    now = datetime.now(timezone.utc)
    await scheduler.process_ticks(now)
    replier.push_text_result.assert_not_awaited()
    repo.finish.assert_awaited_once_with("task-id", now=now)

    authz.can.return_value = True
    await scheduler.process_ticks(now)
    recipient, message = replier.push_text_result.await_args.args
    assert recipient == "sister"
    assert "https://liff.line.me/test/family/long-term-care?task=task-id" in message
    assert "patient" not in message


def test_application_guide_has_official_sources_and_uses_the_agent_for_mixed_questions(monkeypatch):
    monkeypatch.setattr(guide.settings, "LIFF_URL", "https://liff.line.me/test")
    result = get_long_term_care_guide.invoke({"topic": "discharge"})
    assert "https://1966.gov.tw/LTC/cp-6458-69942-207.html" in result
    assert "https://liff.line.me/test/family/long-term-care?topic=discharge" in result
    name = get_long_term_care_guide.name
    for question in (
        "爸爸今天吃藥了嗎？出院後怎麼申請居服？",
        "爸爸快出院了，回家洗澡需要人幫忙，要找誰？",
    ):
        assert not _can_send_original_text_to_rag(
            {"allow_rag": True, "messages": []}, ["get_rag_answer", name], question
        )
    guide_result = ToolMessage(name=name, content=result, tool_call_id="care")
    meds_result = ToolMessage(name="get_medication_status", content="status", tool_call_id="meds")
    assert _route_after_tools({"messages": [guide_result]}) == "care_guide_direct"
    assert _route_after_tools({"messages": [guide_result, meds_result]}) == "agent"
