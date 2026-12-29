"""Service routes TARS.ai's backend calls to build a flow in a pwc_tars user's account."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from lfx.log.logger import logger
from pydantic import BaseModel, Field

from langflow.api.utils.migration_pause import changes_the_instance
from langflow.services.tars.builder import (
    TOOL_NAME_PATTERN,
    BuilderError,
    build_flow,
    builder_account,
    describe_components,
)
from langflow.services.tars.service_auth import TarsService

router = APIRouter(prefix="/builder", tags=["TARS"], include_in_schema=False, dependencies=[TarsService])

MAX_SPEC_CHARS = 60_000
MAX_DESCRIBED_TYPES = 20


class BuildFlowRequest(BaseModel):
    tars_id: str = Field(min_length=1, max_length=200)
    """The pwc_tars user the flow is built for, and in whose account it is saved."""
    spec: str = Field(min_length=1, max_length=MAX_SPEC_CHARS)
    """The flow as a text spec, in the format the flow-builder tools take."""
    project_id: UUID | None = None
    """A project of that user to create the flow in. Their default project when omitted."""
    tool_name: str | None = Field(default=None, pattern=TOOL_NAME_PATTERN)
    """Publishes the flow as a tool of its project under this name. Left unpublished when omitted."""
    tool_description: str | None = Field(default=None, max_length=1000)
    validate_flow: bool = False
    """Build the flow once to check it. This runs its components."""


class BuiltTriggerRead(BaseModel):
    id: str
    name: str
    kind: str
    state: str


class BuiltFlowRead(BaseModel):
    flow_id: str
    name: str
    project_id: str | None
    published: bool
    tool_name: str | None
    node_count: int
    edge_count: int
    triggers: list[BuiltTriggerRead]


class DescribeRequest(BaseModel):
    tars_id: str = Field(min_length=1, max_length=200)
    component_types: list[str] = Field(min_length=1, max_length=MAX_DESCRIBED_TYPES)


def _http_error(exc: BuilderError) -> HTTPException:
    return HTTPException(status_code=exc.status, detail={"code": exc.code, "message": str(exc)})


async def _build(request: Request, body: BuildFlowRequest, flow_id: UUID | None) -> BuiltFlowRead:
    try:
        user = await builder_account(body.tars_id)
        built = await build_flow(
            user,
            request,
            spec=body.spec,
            flow_id=flow_id,
            project_id=body.project_id,
            tool_name=body.tool_name,
            tool_description=body.tool_description,
            validate=body.validate_flow,
        )
    except BuilderError as exc:
        raise _http_error(exc) from exc
    logger.info(
        f"{'Rebuilt' if flow_id else 'Built'} flow {built.flow_id} for tars user {body.tars_id}"
        f"{f', published as {built.tool_name}' if built.published else ''}"
    )
    return BuiltFlowRead(**asdict(built))


@router.post("/flows", status_code=201, dependencies=[Depends(changes_the_instance)])
async def create_flow_for_user(request: Request, body: BuildFlowRequest) -> BuiltFlowRead:
    """Build a new flow from a spec in the named user's account; see ``services.tars.builder``."""
    return await _build(request, body, None)


@router.put("/flows/{flow_id}", dependencies=[Depends(changes_the_instance)])
async def replace_flow_for_user(request: Request, flow_id: UUID, body: BuildFlowRequest) -> BuiltFlowRead:
    """Replace a flow the named user may edit with what the spec defines, keeping its id."""
    return await _build(request, body, flow_id)


@router.post("/components/describe")
async def describe_components_for_user(request: Request, body: DescribeRequest) -> dict[str, Any]:
    """Inputs, outputs and fields of component types as the named user may use them."""
    try:
        user = await builder_account(body.tars_id)
        return await describe_components(user, request, body.component_types)
    except BuilderError as exc:
        raise _http_error(exc) from exc
