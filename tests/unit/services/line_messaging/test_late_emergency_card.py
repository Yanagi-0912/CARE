"""急迫度判斷逾時、緊急判定晚到時，LINE handler 補送紅卡並接上家人通報。

判斷器那一側（逾時先回本地判定、背景繼續等）見 test_urgency_classifier.py；
這裡驗證 handler 有沒有把回呼放好、晚到的判定有沒有變成一張推播的紅卡。
"""

import asyncio
import json
from datetime import datetime

from linebot.v3.webhooks import (
    DeliveryContext,
    MessageEvent,
    TextMessageContent,
    UserSource,
)

from app.services.line_messaging.handler.message_handler import LineMessageHandler
from app.services.medical.symptom_classification import urgency
from app.services.medical.symptom_classification.urgency import (
    URGENCY_EMERGENCY,
    UrgencyVerdict,
)
from tests.unit.services.lost.lost_fakes import ELDER, FakeProfiles, FakeReplier


class History:
    def __init__(self):
        self.saved = []

    async def load_history(self, **kwargs):
        return []

    async def save_turn(self, **kwargs):
        self.saved.append(kwargs)


class LateEmergencyAgent:
    """agent 執行期間判斷器逾時；回覆送出之後，緊急判定才到。"""

    def __init__(self, verdict):
        self._verdict = verdict
        self.late_tasks = []

    async def invoke(self, **kwargs):
        handler = urgency._late_emergency_handler.get()
        assert handler is not None, "handler 必須在呼叫 agent 前設好回呼"

        async def arrive_late():
            await asyncio.sleep(0.01)
            await handler(self._verdict)

        self.late_tasks.append(asyncio.create_task(arrive_late()))
        return {"response": "一般回覆"}


class NoLateAgent:
    async def invoke(self, **kwargs):
        return {"response": "一般回覆"}


def _event(text) -> MessageEvent:
    return MessageEvent(
        timestamp=int(datetime.now().timestamp() * 1000),
        mode="active",
        webhookEventId="01HZLATE00000000000000000",
        deliveryContext=DeliveryContext(isRedelivery=False),
        replyToken="rt",
        source=UserSource(type="user", userId=ELDER),
        message=TextMessageContent(id="M1", text="我爸講話含糊走路一直偏一邊", quoteToken="qt"),
    )


def _handler(agent):
    replier = FakeReplier()
    handler = LineMessageHandler(
        agent=agent,
        history_service=History(),
        user_profile_service=FakeProfiles(),
        replier=replier,
    )
    return handler, replier


async def _drain(handler, agent=None):
    if agent is not None and getattr(agent, "late_tasks", None):
        await asyncio.gather(*agent.late_tasks)
    tasks = list(handler._safety_alert_tasks)
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


async def test_late_emergency_verdict_is_pushed_as_a_red_card_after_the_reply():
    verdict = UrgencyVerdict(level=URGENCY_EMERGENCY, display="你提到家人疑似中風")
    agent = LateEmergencyAgent(verdict)
    handler, replier = _handler(agent)
    followups = []
    handler._schedule_emergency_followup = lambda *args, **kwargs: followups.append(
        (args, kwargs)
    )

    await handler.handle(_event("我爸講話含糊走路一直偏一邊"))
    assert replier.replies[0]["message_text"] == "一般回覆"  # 一般回覆照常、不多等

    await _drain(handler, agent)
    cards = replier.flex_to(ELDER)
    assert len(cards) == 1
    assert "你提到家人疑似中風" in json.dumps(cards[0].contents.to_dict(), ensure_ascii=False)
    # 紅卡之後照常接家人通報
    assert len(followups) == 1
    assert followups[0][0][2] is verdict


async def test_handler_is_cleared_after_the_turn():
    handler, _replier = _handler(NoLateAgent())

    await handler.handle(_event("你好"))

    assert urgency._late_emergency_handler.get() is None
