"""Общий HTTP-роутер базы знаний."""

from fastapi import APIRouter

from app.api import kb_categories, kb_comments, kb_items, kb_progress

router = APIRouter(tags=["kb"])

router.include_router(kb_categories.router)
router.include_router(kb_items.router)
router.include_router(kb_progress.router)
router.include_router(kb_comments.router)
