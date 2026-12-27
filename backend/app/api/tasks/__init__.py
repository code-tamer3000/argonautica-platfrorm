"""HTTP-маршруты раздела задач."""

from fastapi import APIRouter, Depends

from app.api.deps import require_participant
from app.api.tasks import assignments, comments, crud, pairs, queries, submissions

router = APIRouter(
    tags=["tasks"],
    dependencies=[Depends(require_participant)],
)

# Сохраняем порядок регистрации, включая литеральные пути перед /{task_id}.
for task_router in (
    crud.router,
    submissions.review_router,
    comments.router,
    pairs.router,
    queries.router,
    submissions.router,
    assignments.router,
):
    router.include_router(task_router, prefix="/api/tasks")
