"""Building a flow for a pwc_tars user on TARS.ai's behalf.

TARS.ai's backend designs a flow as a text spec and has no Langflow session of the user it
designs for. It asks with its service token and names the user; the flow is then built with the
flow-builder tools bound to that user's own account, through the same loopback the MCP mount
uses. Every step is therefore an ordinary REST call of that user: their component list, their
projects, their authorization, and nothing a signed-in user could not do themselves.
"""

from __future__ import annotations

import contextlib
import re
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from fastapi import Request
from lfx.mcp import server as flow_builder
from lfx.mcp.server import client_scope

from langflow.api.v1.agentic_mcp import _loopback_client
from langflow.services.deps import get_auth_service, session_scope
from langflow.services.tars.accounts import find_tars_account

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from uuid import UUID

    from lfx.mcp.client import LangflowClient

    from langflow.services.database.models.user.model import User

ACTING_TOKEN_SECONDS = 120
"""How long the credential a build acts with lives: one build's worth of loopback calls."""

TOOL_NAME_PATTERN = r"^[a-z][a-z0-9_]{2,63}$"
"""A published flow's tool name. ASCII, because the MCP layer strips everything else."""

_TOOL_NAME = re.compile(TOOL_NAME_PATTERN)


class BuilderError(Exception):
    """A build that cannot go ahead, with the HTTP status that says why."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


@dataclass(frozen=True)
class BuiltTrigger:
    id: str
    name: str
    kind: str
    state: str


@dataclass(frozen=True)
class BuiltFlow:
    flow_id: str
    name: str
    project_id: str | None
    published: bool
    tool_name: str | None
    node_count: int
    edge_count: int
    triggers: list[BuiltTrigger]
    """Triggers the flow's trigger components registered. They are left as saved: arming a
    flow to run unattended stays with the user, in Workflow."""


async def builder_account(tars_id: str) -> User:
    """The active Langflow account of a pwc_tars user, who must have entered Workflow once.

    Both refusals are 409: with the frontend served, Langflow rewrites the body of every 404
    under ``/api``, and a caller would have to read two shapes of the same error.
    """
    async with session_scope() as db:
        user = await find_tars_account(db, tars_id)
    if user is None:
        raise BuilderError(
            409, "account_missing", "This user has not opened Workflow yet, so has no account to build in"
        )
    if not user.is_active:
        raise BuilderError(409, "account_inactive", "This user's Workflow account is deactivated")
    return user


@contextlib.asynccontextmanager
async def acting_as(user: User, request: Request) -> AsyncGenerator[LangflowClient]:
    """The flow-builder tools bound to ``user`` for this block.

    The credential is an access token of that account, minted here and kept in this process: it
    is handed to the loopback client and to nothing else, and it expires with the build.
    """
    token = get_auth_service().create_token(
        {"sub": str(user.id), "type": "access", "session_version": user.session_version},
        timedelta(seconds=ACTING_TOKEN_SECONDS),
    )
    as_user = Request(
        {**request.scope, "headers": [(b"authorization", f"Bearer {token}".encode())], "query_string": b""}
    )
    client = await _loopback_client(as_user)
    try:
        async with client_scope(client):
            yield client
    finally:
        await client.aclose()


def _refused(exc: Exception) -> BuilderError:
    """A spec the tools turned down, or a call the user's own account was refused."""
    return BuilderError(400, "build_failed", str(exc))


def models_not_offered(data: dict[str, Any]) -> list[str]:
    """The models a built flow is set to that this user is not offered, as ``provider/name``.

    Langflow keeps a model the user's providers do not offer instead of dropping it, and marks it
    ``not_enabled_locally`` among the field's options so the canvas can point at the provider to
    enable. A flow built for the user on such a model would only fail when it runs.
    """
    missing = []
    for node in data.get("nodes") or []:
        template = ((node.get("data") or {}).get("node") or {}).get("template") or {}
        for field in template.values():
            if not isinstance(field, dict) or field.get("type") != "model":
                continue
            value = field.get("value")
            chosen = value[0] if isinstance(value, list) and value and isinstance(value[0], dict) else None
            if chosen is None:
                continue
            identity = (chosen.get("name"), chosen.get("provider"))
            if any(
                isinstance(option, dict)
                and (option.get("name"), option.get("provider")) == identity
                and (option.get("metadata") or {}).get("not_enabled_locally")
                for option in field.get("options") or []
            ):
                missing.append(f"{identity[1]}/{identity[0]}")
    return missing


async def _publish(client: LangflowClient, flow_id: str, tool_name: str, description: str | None) -> None:
    settings: dict[str, Any] = {"mcp_enabled": True, "action_name": tool_name}
    if description:
        settings["action_description"] = description
    await client.patch(f"/flows/{flow_id}", json_data=settings)


async def _triggers(client: LangflowClient, flow_id: str) -> list[BuiltTrigger]:
    listed = await client.get("/triggers", params={"flow_id": flow_id})
    return [
        BuiltTrigger(
            id=str(entry["id"]),
            name=entry.get("name") or "",
            kind=entry.get("kind") or "",
            state=entry.get("state") or "",
        )
        for entry in listed
    ]


async def _discard_unfinished(flow_id: str, *, created: bool) -> None:
    """Remove a flow this build created and could not finish; one it only replaced is kept."""
    if created:
        with contextlib.suppress(Exception):
            await flow_builder.delete_flow(flow_id)


async def build_flow(
    user: User,
    request: Request,
    *,
    spec: str,
    flow_id: UUID | None = None,
    project_id: UUID | None = None,
    tool_name: str | None = None,
    tool_description: str | None = None,
    validate: bool = False,
) -> BuiltFlow:
    """Create a flow from ``spec`` in the user's account, or replace the flow ``flow_id`` names.

    With ``tool_name`` the flow is published as a tool of its project. ``validate`` builds the
    flow once, which runs its components: it can spend model tokens and perform whatever the
    components do, so it is off unless asked for. A new flow that cannot be finished is removed.
    """
    if tool_name is not None and not _TOOL_NAME.fullmatch(tool_name):
        raise BuilderError(400, "tool_name_invalid", f"tool_name must match {TOOL_NAME_PATTERN}")
    async with acting_as(user, request) as client:
        try:
            if flow_id is None:
                info = await flow_builder.create_flow_from_spec(
                    spec, validate=validate, project_id=str(project_id) if project_id else None
                )
            else:
                info = await flow_builder.update_flow_from_spec(str(flow_id), spec)
        except (ValueError, RuntimeError) as exc:
            raise _refused(exc) from exc
        built_id = str(flow_id or info["id"])
        try:
            if flow_id is not None and validate:
                checked = await flow_builder.validate_flow(built_id)
                if not checked.get("valid", False):
                    reasons = "; ".join(str(error.get("error")) for error in checked.get("errors", []))
                    raise BuilderError(400, "build_failed", f"Flow validation failed: {reasons}")
            if tool_name is not None:
                await _publish(client, built_id, tool_name, tool_description)
            flow = await client.get(f"/flows/{built_id}")
            missing = models_not_offered(flow.get("data") or {})
            if missing:
                raise BuilderError(400, "build_failed", f"This user is not offered the model {', '.join(missing)}")
            if project_id is not None and flow_id is None and str(flow.get("folder_id")) != str(project_id):
                # Langflow saves into the caller's default project when it cannot use the one named.
                raise BuilderError(400, "project_unavailable", "This user cannot build in that project")
            triggers = await _triggers(client, built_id)
        except BuilderError:
            await _discard_unfinished(built_id, created=flow_id is None)
            raise
        except (ValueError, RuntimeError) as exc:
            await _discard_unfinished(built_id, created=flow_id is None)
            raise _refused(exc) from exc
    data = flow.get("data") or {}
    return BuiltFlow(
        flow_id=built_id,
        name=flow.get("name") or "",
        project_id=str(flow["folder_id"]) if flow.get("folder_id") else None,
        published=bool(flow.get("mcp_enabled")),
        tool_name=flow.get("action_name") if flow.get("mcp_enabled") else None,
        node_count=len(data.get("nodes") or []),
        edge_count=len(data.get("edges") or []),
        triggers=triggers,
    )


async def describe_components(user: User, request: Request, component_types: list[str]) -> dict[str, Any]:
    """What a spec needs to know of each type as this user may use it: its inputs, outputs and fields.

    A type the user cannot use, or that does not exist, is reported with the reason rather than
    failing the rest.
    """
    described: dict[str, Any] = {}
    async with acting_as(user, request):
        for component_type in component_types:
            try:
                described[component_type] = await flow_builder.describe_component_type(component_type)
            except (ValueError, RuntimeError) as exc:
                described[component_type] = {"error": str(exc)}
    return described
