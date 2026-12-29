"""HTTP-маршруты раздела задач."""

from fastapi import APIRouter, Depends

from app.api.deps import get_current_active_user
from app.api.tasks import assignments, comments, crud, pairs, queries, submissions

router = APIRouter(
    tags=["tasks"],
    dependencies=[Depends(get_current_active_user)],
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
