"""Routes about Workflow project sharing.

``router``: service routes LibreChat's backend calls. LibreChat stores the shares in pwc_tars; it
asks Langflow who created a project before it lets someone share it, and tells Langflow to drop
its cached roles once a share changes.

``user_router``: what the Workflow page itself asks, as the signed-in user: which projects were
shared with them, by whom and with which role, for the project sidebar.
"""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, Field
from sqlmodel import col, select

from langflow.api.utils import CurrentActiveUser, DbSessionReadOnly
from langflow.services.database.models.folder.model import Folder
from langflow.services.database.models.user.model import User
from langflow.services.deps import get_authorization_service
from langflow.services.tars import workflow_shares
from langflow.services.tars.accounts import display_names, find_system_account, find_tars_id
from langflow.services.tars.authorization import TarsAuthorizationService
from langflow.services.tars.service_auth import TarsService

router = APIRouter(tags=["TARS"], include_in_schema=False, dependencies=[TarsService])
user_router = APIRouter(tags=["TARS"], include_in_schema=False)


class WorkflowProjectRead(BaseModel):
    project_id: str
    name: str
    owner_tars_id: str | None
    """The pwc_tars user who created the project; None for the system account's (and unlinked) ones."""
    owner_username: str | None
    owner_is_system: bool


@router.get("/workflow-shares/projects/{project_id}")
async def read_workflow_project(project_id: UUID, db: DbSessionReadOnly) -> WorkflowProjectRead:
    """Who created a project, so LibreChat can tell whether the person sharing it may."""
    project = await db.get(Folder, project_id)
    if project is None or project.user_id is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project not found")
    owner = await db.get(User, project.user_id)
    system = await find_system_account(db)
    return WorkflowProjectRead(
        project_id=str(project.id),
        name=project.name,
        owner_tars_id=await find_tars_id(db, project.user_id),
        owner_username=owner.username if owner else None,
        owner_is_system=system is not None and system.id == project.user_id,
    )


class InvalidateRequest(BaseModel):
    tars_ids: list[str] | None = Field(default=None, max_length=1000)
    """Whose cached roles to drop; omitted = everyone's."""


class InvalidateRead(BaseModel):
    invalidated: int


@router.post("/workflow-shares/invalidate")
async def invalidate_workflow_shares(body: InvalidateRequest | None = None) -> InvalidateRead:
    """Drop cached share roles so a saved share takes effect now rather than after the cache expires."""
    tars_ids = body.tars_ids if body is not None else None
    return InvalidateRead(invalidated=workflow_shares.invalidate(tars_ids))


class SharedProjectRead(BaseModel):
    project_id: str
    role: str
    """viewer, editor or owner."""
    owner_name: str
    """The creator's pwc_tars display name (their Langflow username until they sign in again)."""


class MyWorkflowSharesRead(BaseModel):
    enabled: bool
    """Whether sharing is in force here: the TARS plugin installed and LANGFLOW_AUTHZ_ENABLED on."""
    projects: list[SharedProjectRead]


@user_router.get("/workflow-shares/mine")
async def read_my_workflow_shares(current_user: CurrentActiveUser, db: DbSessionReadOnly) -> MyWorkflowSharesRead:
    """The projects other people shared with the signed-in user, for the project sidebar."""
    authz = get_authorization_service()
    if not isinstance(authz, TarsAuthorizationService) or not await authz.is_enabled():
        return MyWorkflowSharesRead(enabled=False, projects=[])
    roles = await workflow_shares.roles_for_account(current_user.id)
    if not roles:
        return MyWorkflowSharesRead(enabled=True, projects=[])
    rows = (await db.exec(select(Folder.id, Folder.user_id).where(col(Folder.id).in_(list(roles))))).all()
    owners = {project_id: owner_id for project_id, owner_id in rows if owner_id not in {None, current_user.id}}
    names = await display_names(db, set(owners.values()))
    projects = [
        SharedProjectRead(project_id=str(project_id), role=roles[project_id], owner_name=names.get(owner_id, ""))
        for project_id, owner_id in owners.items()
    ]
    return MyWorkflowSharesRead(enabled=True, projects=sorted(projects, key=lambda project: project.project_id))
