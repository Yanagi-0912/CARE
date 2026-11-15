from datetime import datetime, timedelta, timezone
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from app.db.mongodb import MongoDBManager
from app.services.long_term_care.guide import CareTopic

TaskStatus = Literal["assigned", "accepted", "contacted", "done", "cancelled"]
OPEN_STATES = ("assigned", "accepted", "contacted")
PREVIOUS_STATUS = {"accepted": "assigned", "contacted": "accepted", "done": "contacted"}
MAX_ATTEMPTS = 5
CLAIM_LEASE = timedelta(minutes=5)


class NewCareTask(BaseModel):
    id: UUID
    topic: CareTopic
    assignee_id: str = Field(min_length=1, max_length=128)
    remind_at: AwareDatetime | None = None


class CareTaskStatusUpdate(BaseModel):
    status: Literal["accepted", "contacted", "done", "cancelled"]


class CareTask(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: UUID = Field(validation_alias="_id")
    creator_id: str
    topic: CareTopic
    assignee_id: str
    remind_at: AwareDatetime | None = None
    status: TaskStatus
    updated_at: AwareDatetime


class CareAssignee(BaseModel):
    id: str
    name: str | None = None


class CareTaskList(BaseModel):
    tasks: list[CareTask]
    assignees: list[CareAssignee]


def as_task(doc: dict) -> CareTask:
    # MongoDB 讀出的 naive datetime 是 UTC。
    return CareTask.model_validate({
        **doc,
        **{
            key: doc[key].replace(tzinfo=timezone.utc)
            for key in ("updated_at", "remind_at")
            if doc.get(key) is not None and doc[key].tzinfo is None
        },
    })


class CareTaskRepository:
    @property
    def collection(self):
        return MongoDBManager.get_database()["long_term_care_tasks"]

    async def ensure_indexes(self) -> None:
        await self.collection.create_index([("patient_id", 1), ("updated_at", -1)])
        await self.collection.create_index([("reminder_finished", 1), ("remind_at", 1)])

    async def list_for(self, patient_id: str) -> list[CareTask]:
        docs = self.collection.find({"patient_id": patient_id})
        return [as_task(doc) for doc in await docs.sort("updated_at", -1).to_list(length=None)]

    async def get(self, task_id: str) -> dict | None:
        return await self.collection.find_one({"_id": task_id})

    async def create(
        self, patient_id: str, creator_id: str, request: NewCareTask, now: datetime
    ) -> dict:
        try:
            return await self.collection.find_one_and_update(
                {"_id": str(request.id)},
                {"$setOnInsert": {
                    "patient_id": patient_id,
                    "creator_id": creator_id,
                    "topic": request.topic,
                    "assignee_id": request.assignee_id,
                    "remind_at": request.remind_at,
                    "status": "assigned",
                    "updated_at": now,
                    "reminder_finished": request.remind_at is None,
                    "reminder_attempts": 0,
                }},
                upsert=True,
                return_document=ReturnDocument.AFTER,
            )
        except DuplicateKeyError:
            # 同一個識別碼由兩個請求同時建立，保留原子 upsert 的勝出者。
            existing = await self.get(str(request.id))
            if existing is None:
                raise
            return existing

    async def set_status(self, task_id: str, status: str, now: datetime) -> dict | None:
        expected = (
            {"$in": list(OPEN_STATES)} if status == "cancelled" else PREVIOUS_STATUS[status]
        )
        return await self.collection.find_one_and_update(
            {"_id": task_id, "status": expected},
            {"$set": {"status": status, "updated_at": now}},
            return_document=ReturnDocument.AFTER,
        )

    @staticmethod
    def _due(now: datetime) -> dict:
        return {
            "status": {"$in": list(OPEN_STATES)},
            "remind_at": {"$lte": now},
            "reminder_finished": False,
            "reminder_attempts": {"$lt": MAX_ATTEMPTS},
            "$or": [
                {"reminder_claimed_at": None},
                {"reminder_claimed_at": {"$lte": now - CLAIM_LEASE}},
            ],
        }

    async def due_ids(self, now: datetime) -> list[str]:
        cursor = self.collection.find(self._due(now), {"_id": 1})
        return [doc["_id"] for doc in await cursor.sort("remind_at", 1).limit(50).to_list(length=50)]

    async def claim(self, task_id: str, now: datetime) -> bool:
        result = await self.collection.update_one(
            {"_id": task_id, **self._due(now)},
            {"$set": {"reminder_claimed_at": now}},
        )
        return bool(result.modified_count)

    async def finish(self, task_id: str, now: datetime) -> None:
        await self.collection.update_one(
            {"_id": task_id, "reminder_claimed_at": now},
            {"$set": {"reminder_finished": True}, "$unset": {"reminder_claimed_at": ""}},
        )

    async def release(self, task_id: str, now: datetime, *, count_attempt=True, error=None):
        update = {"$unset": {"reminder_claimed_at": ""}}
        if count_attempt:
            update["$inc"] = {"reminder_attempts": 1}
        await self.collection.update_one({"_id": task_id, "reminder_claimed_at": now}, update)
