"""Административные маршруты с общей проверкой роли."""
from fastapi import APIRouter, Depends

from app.api.admin import (
    context,
    dynamics,
    expedition,
    feedback,
    intakes,
    journal,
    notifications,
    plans,
    survey,
    tasks,
    torch,
    users,
)
from app.api.deps import require_admin

# Префикс задан в дочерних роутерах: middleware метрик читает путь исходного маршрута.
router = APIRouter(
    tags=["admin"],
    dependencies=[Depends(require_admin)],
)

router.include_router(context.router)
router.include_router(intakes.router)
router.include_router(expedition.router)
router.include_router(plans.router)
router.include_router(users.router)
router.include_router(dynamics.router)
router.include_router(tasks.router)
router.include_router(journal.router)
router.include_router(feedback.router)
router.include_router(notifications.router)
router.include_router(survey.router)
router.include_router(torch.router)
