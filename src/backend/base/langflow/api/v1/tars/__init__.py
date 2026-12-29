"""Routes for the TARS (pwc_tars / LibreChat) integration, mounted at ``/api/v1/tars``."""

from fastapi import APIRouter

from langflow.api.v1.tars.accounts import router as accounts_router
from langflow.api.v1.tars.builder import router as builder_router
from langflow.api.v1.tars.sso import router as sso_router
from langflow.api.v1.tars.tools import router as tools_router
from langflow.api.v1.tars.workflow_shares import router as workflow_shares_router
from langflow.api.v1.tars.workflow_shares import user_router as workflow_shares_user_router

router = APIRouter(prefix="/tars")
router.include_router(sso_router)
router.include_router(accounts_router)
router.include_router(builder_router)
router.include_router(tools_router)
router.include_router(workflow_shares_router)
router.include_router(workflow_shares_user_router)

__all__ = ["router"]
