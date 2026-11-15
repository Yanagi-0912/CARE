from datetime import datetime, timezone
from functools import partial

from app.services.long_term_care.guide import task_url
from app.services.long_term_care.tasks import OPEN_STATES, CareTaskRepository
from app.services.scheduling.push_tick_scheduler import DispatchOutcome, PushTickScheduler


class CareTaskScheduler(PushTickScheduler):
    HEARTBEAT_NAME = "long_term_care"
    LOG_PREFIX = "[CareTaskScheduler]"

    def __init__(self, replier, user_profile_service, authorization_service):
        super().__init__(replier, user_profile_service)
        self._authz = authorization_service
        self._repository = CareTaskRepository()

    async def process_ticks(self, now: datetime | None = None) -> None:
        now = now or datetime.now(timezone.utc)
        repo = self._repository
        self._quota_blocked = 0
        for task_id in await repo.due_ids(now):
            finish = partial(repo.finish, now=now)
            await self._dispatch(
                stage="long-term care follow-up",
                log_id=task_id,
                claim=partial(repo.claim, now=now),
                release=partial(repo.release, now=now),
                send=partial(self._send, task_id),
                mark_sent=finish,
                mark_skipped=finish,
                give_up=lambda failed_id, _error: finish(failed_id),
            )
            if self._quota_blocked:
                break

    async def _send(self, task_id: str):
        task = await self._repository.get(task_id)
        if task is None or task["status"] not in OPEN_STATES:
            return DispatchOutcome.SKIPPED
        assignee, patient = task["assignee_id"], task["patient_id"]
        if not await self._authz.can(assignee, patient, "GENERAL", "WRITE"):
            return DispatchOutcome.SKIPPED

        prefs = await self._resolve_prefs(assignee)
        if not prefs.notify_reminder or (assignee != patient and not prefs.notify_family):
            return DispatchOutcome.SKIPPED

        # LINE 通知只提示開啟待辦。照顧對象與服務細節在登入後才顯示。
        message = (
            "您的長照待辦到了追蹤時間。請開啟 CARE「家庭 → 長照待辦」查看。"
            if prefs.language in ("zh-TW", "nan-TW")
            else "A long-term care follow-up is due. Open Family → Care tasks in CARE."
        )
        if url := task_url():
            message = f"{message}\n{url}?task={task_id}"
        return await self._replier.push_text_result(assignee, message)
