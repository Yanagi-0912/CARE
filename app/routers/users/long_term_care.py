from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query

from app.dependencies import (
    CurrentUser,
    get_current_user,
    get_family_authorization_service,
    get_family_tree_service,
)
from app.models.family_authorization import CLASSIFICATION_OF, is_allowed
from app.services.family.family_authorization_service import FamilyAuthorizationService
from app.services.family.family_tree_service import FamilyTreeService
from app.services.long_term_care.tasks import (
    CareAssignee,
    CareTask,
    CareTaskList,
    CareTaskRepository,
    CareTaskStatusUpdate,
    NewCareTask,
    as_task,
)

router = APIRouter()
repository = CareTaskRepository()
CARE_TASK_READ = CLASSIFICATION_OF["long_term_care_task"]


@router.get("/tasks", response_model=CareTaskList)
async def list_tasks(
    target_user_id: str | None = Query(default=None, max_length=128),
    current: CurrentUser = Depends(get_current_user),
    authz: FamilyAuthorizationService = Depends(get_family_authorization_service),
    family: FamilyTreeService = Depends(get_family_tree_service),
):
    operator_id = current.line_user_id
    patient_id = target_user_id or operator_id
    role = await authz.authorize(
        operator_id, patient_id, CARE_TASK_READ, "READ", has_legacy_equivalent=False
    )
    assignees = []
    if is_allowed(role, "GENERAL", "WRITE"):
        assignees.append(CareAssignee(id=operator_id))
        tree = await family.get_family_tree(patient_id)
        for member in tree.family_members:
            if member.user_id != operator_id and await authz.can(
                member.user_id, patient_id, "GENERAL", "WRITE"
            ):
                assignees.append(CareAssignee(id=member.user_id, name=member.display_name))
    return CareTaskList(tasks=await repository.list_for(patient_id), assignees=assignees)


@router.post("/tasks", response_model=CareTask)
async def create_task(
    request: NewCareTask,
    target_user_id: str | None = Query(default=None, max_length=128),
    current: CurrentUser = Depends(get_current_user),
    authz: FamilyAuthorizationService = Depends(get_family_authorization_service),
):
    operator_id = current.line_user_id
    patient_id = target_user_id or operator_id
    await authz.authorize(
        operator_id, patient_id, "GENERAL", "WRITE", has_legacy_equivalent=False
    )
    await authz.authorize(
        request.assignee_id, patient_id, "GENERAL", "WRITE", has_legacy_equivalent=False
    )
    now = datetime.now(timezone.utc)
    # 重送同一份請求時，即使已過提醒時間也應能取得原本的待辦。
    doc = await repository.get(str(request.id))
    if doc is None:
        if request.remind_at is not None and request.remind_at <= now:
            raise HTTPException(422, "請選擇未來的提醒時間。")
        doc = await repository.create(patient_id, operator_id, request, now)
    saved = as_task(doc)
    remind_at = request.remind_at
    if remind_at is not None:
        # BSON 的日期精度是毫秒。
        remind_at = remind_at.replace(microsecond=remind_at.microsecond // 1000 * 1000)
    if (
        doc["patient_id"] != patient_id
        or doc["creator_id"] != operator_id
        or saved.topic != request.topic
        or saved.assignee_id != request.assignee_id
        or saved.remind_at != remind_at
    ):
        raise HTTPException(409, "待辦識別碼已使用，請重新建立。")
    return saved


async def _read_task(task_id: UUID, operator_id: str, authz: FamilyAuthorizationService) -> dict:
    doc = await repository.get(str(task_id))
    if doc is None or not await authz.can(operator_id, doc["patient_id"], CARE_TASK_READ, "READ"):
        raise HTTPException(404, "找不到這筆長照待辦。")
    return doc


@router.get("/tasks/{task_id}/target")
async def get_task_target(
    task_id: UUID,
    current: CurrentUser = Depends(get_current_user),
    authz: FamilyAuthorizationService = Depends(get_family_authorization_service),
) -> dict[str, str]:
    doc = await _read_task(task_id, current.line_user_id, authz)
    return {"target_user_id": doc["patient_id"]}


@router.patch("/tasks/{task_id}", response_model=CareTask)
async def change_status(
    task_id: UUID,
    request: CareTaskStatusUpdate,
    current: CurrentUser = Depends(get_current_user),
    authz: FamilyAuthorizationService = Depends(get_family_authorization_service),
):
    operator_id = current.line_user_id
    doc = await _read_task(task_id, operator_id, authz)
    patient_id = doc["patient_id"]
    await authz.authorize(
        operator_id, patient_id, "GENERAL", "WRITE", has_legacy_equivalent=False
    )
    allowed = operator_id == doc["assignee_id"] or (
        request.status == "cancelled" and operator_id in (patient_id, doc["creator_id"])
    )
    if not allowed:
        raise HTTPException(403, "請由待辦負責人更新進度。")
    if doc["status"] == request.status:
        return as_task(doc)
    updated = await repository.set_status(str(task_id), request.status, datetime.now(timezone.utc))
    if updated is None:
        latest = await repository.get(str(task_id))
        if latest is None or latest["status"] != request.status:
            raise HTTPException(409, "待辦進度已變更，請重新整理。")
        updated = latest
    return as_task(updated)
