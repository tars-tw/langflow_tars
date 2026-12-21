"""LibreChat's view of Langflow flows: what each pwc_tars user may chat with, and running it.

Both routes authenticate as LibreChat already does for Langflow's MCP: the system account's
API key (``x-api-key``), and they read who is chatting from the header LibreChat already sends
(``x-langflow-global-var-tars_user_id``). The key is refused unless it is the system
account's, since it decides whose personal flows are listed and run.

* ``GET  /api/v1/tars/flows`` — the tools for that user, each with its project, for LibreChat to
  keep its per-project agents in step.
* ``GET  /api/v1/tars/projects`` — every project holding a published flow, shared and personal,
  for LibreChat to register one MCP server per project (it hides personal ones from other users).
* ``/api/v1/tars/mcp/project/{project_id}/streamable`` — one project's tools as an MCP server
  (Streamable HTTP), named as Langflow's own project server names them. A personal project
  answers its owner, and anyone else only when LibreChat vouches for the call with
  ``x-tars-workflow-access: agent-share`` (the owner shared an agent built on it with them;
  LibreChat checks that, and which of its tools the agent binds, before every connection and
  call). Everyone else gets 404.
* ``/api/v1/tars/mcp/streamable`` — every project's tools flattened into one server (deprecated:
  what LibreChat used before it split Workflow by project; kept for configs still pinned to it).
* ``GET  /api/v1/tars/output-files/{flow_id}/{file_name}`` — streams a published output file to
  LibreChat when authenticated as the system account with a valid short-lived HMAC signature.

A call is handed to Langflow's own project tool handler as the flow's owner, so permission
checks, progress and the caller's request variables behave exactly as on a project server.
"""

from __future__ import annotations

import os
import re
import stat
import time
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Annotated, Any
from uuid import UUID

import anyio.to_thread
from anyio.abc import TaskStatus
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import StreamingResponse
from lfx.base.mcp.util import sanitize_mcp_name
from lfx.base.tars.context import LibreChatCall, librechat_call
from lfx.log.logger import logger
from mcp import types
from mcp.server import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from pydantic import BaseModel

from langflow.api.utils import CurrentActiveMCPUser, DbSessionReadOnly, extract_global_variables_from_headers
from langflow.api.v1.mcp import ResponseNoOp
from langflow.api.v1.mcp_projects import get_project_task_group
from langflow.api.v1.mcp_utils import (
    authenticated_caller_ctx,
    current_request_headers_ctx,
    current_request_variables_ctx,
    current_user_ctx,
    handle_call_tool,
    handle_mcp_errors,
    returned_files_ctx,
)
from langflow.helpers.flow import json_schema_from_flow
from langflow.services.auth.context import (
    AUTH_METHOD_API_KEY,
    AuthCredentialContext,
    get_current_auth_context,
    set_current_auth_context,
)
from langflow.services.database.models.user.model import User
from langflow.services.deps import session_scope
from langflow.services.tars.accounts import find_system_account
from langflow.services.tars.actor import TARS_USER_VARIABLE
from langflow.services.tars.files import (
    FILES_FIELD,
    WORKFLOW_FILES_ARGUMENT,
    accepts_files,
    parse_refs,
    stage_librechat_files,
    without_files_field,
)
from langflow.services.tars.output_files import (
    STREAM_CHUNK_BYTES,
    ReturnedPart,
    attachment_disposition,
    resolve_published_output,
    returned_file_parts,
    sanitize_call_id,
    verify_output_file_signature,
    wants_file_links,
)
from langflow.services.tars.tools import (
    TarsTool,
    aggregate_tars_tools,
    collect_tars_projects,
    collect_tars_tools,
    find_personal_tars_project,
    find_tars_project,
    flow_tars_model,
    list_all_tars_projects,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Generator
    from pathlib import Path

    from sqlmodel.ext.asyncio.session import AsyncSession

    from langflow.services.tars.tools import TarsProject

router = APIRouter(tags=["TARS"], include_in_schema=False)

_chatting_tars_user: ContextVar[str | None] = ContextVar("tars_chatting_user", default=None)
_chatting_project: ContextVar[UUID | None] = ContextVar("tars_chatting_project", default=None)
_agent_share_access: ContextVar[bool] = ContextVar("tars_agent_share_access", default=False)

AGENT_SHARE_HEADER = "x-tars-workflow-access"
AGENT_SHARE_ACCESS = "agent-share"
"""LibreChat's word that the chatting user reaches this personal project through an agent its
owner shared with them. Only the system account's credential is accepted here, so only LibreChat
can say it."""

TARS_DELEGATION_METHOD = "tars_delegation"
"""The credential a vouched call runs under: LibreChat's system key, speaking for the flow's owner."""


async def require_system_caller(current_user: CurrentActiveMCPUser, db: DbSessionReadOnly) -> User:
    """Only the system account's credential may speak for whichever pwc_tars user is chatting."""
    system = await find_system_account(db)
    if system is None or current_user.id != system.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only the system account may call this")
    return current_user


SystemCaller = Annotated[User, Depends(require_system_caller)]


def chatting_tars_user(request: Request) -> str | None:
    value = extract_global_variables_from_headers(request.headers).get(TARS_USER_VARIABLE, "").strip()
    return value or None


def vouched_by_agent_share(request: Request) -> bool:
    return request.headers.get(AGENT_SHARE_HEADER, "").strip().lower() == AGENT_SHARE_ACCESS


async def usable_tars_project(
    db: AsyncSession, tars_id: str | None, project_id: UUID, *, agent_share: bool
) -> TarsProject | None:
    """The project if ``tars_id`` may use it: shared, their own, or vouched for as an agent share."""
    project = await find_tars_project(db, tars_id, project_id)
    if project is None and agent_share and tars_id:
        return await find_personal_tars_project(db, project_id)
    return project


PRODUCT_LABEL = "workflow"
"""What LibreChat's users call a flow; they never see the Langflow brand."""

# ASCII word boundaries, as LibreChat's ``labels.ts`` matches (JS ``\b``): "Langflow的" still counts.
_BRAND_PATTERN = re.compile(r"\blangflow\b", re.IGNORECASE | re.ASCII)


def _unbranded(text: str) -> str:
    return _BRAND_PATTERN.sub(PRODUCT_LABEL, text)


def _description(tool: TarsTool) -> str:
    """A flow's description as LibreChat shows it and hands it to the model.

    Langflow seeds new flows with taglines that name itself ("Design Dialogues with Langflow."),
    so the brand is rewritten rather than passed through.
    """
    flow = tool.flow
    return _unbranded(flow.action_description or flow.description or f"Tool generated from flow: {tool.name}")


class TarsToolRead(BaseModel):
    tool_name: str
    flow_id: str
    name: str
    description: str
    owner: str
    tars_model: str | None
    action_name: str
    """The flow's action name as Langflow's project listing reports it (sanitized, untruncated):
    the key LibreChat named its shared agents by before this list existed."""
    project_id: str
    project_name: str
    project_description: str
    project_tool_name: str
    """The tool's name on its project's server (``/mcp/project/{project_id}/streamable``)."""


class TarsProjectRead(BaseModel):
    project_id: str
    name: str
    description: str
    owner: str
    tars_id: str | None
    """The pwc_tars user a personal project belongs to; None for a shared one."""


@router.get("/flows")
async def list_flows(request: Request, _caller: SystemCaller, db: DbSessionReadOnly) -> list[TarsToolRead]:
    """The tools the chatting user may use: shared flows plus their own, MCP switch on."""
    projects = await collect_tars_projects(db, chatting_tars_user(request))
    project_of = {tool.flow.id: project for project in projects for tool in project.tools}
    return [
        TarsToolRead(
            tool_name=tool.name,
            flow_id=str(tool.flow.id),
            name=tool.flow.name,
            description=_description(tool),
            owner=tool.owner,
            tars_model=flow_tars_model(tool.flow),
            action_name=sanitize_mcp_name(tool.flow.action_name or tool.flow.name),
            project_id=str(project_of[tool.flow.id].id),
            project_name=project_of[tool.flow.id].name,
            project_description=_unbranded(project_of[tool.flow.id].description or ""),
            project_tool_name=tool.project_tool_name,
        )
        for tool in aggregate_tars_tools(projects)
    ]


@router.get("/projects")
async def list_projects(_caller: SystemCaller, db: DbSessionReadOnly) -> list[TarsProjectRead]:
    """Every project holding a published flow, shared and personal alike."""
    return [
        TarsProjectRead(
            project_id=str(project.id),
            name=project.name,
            description=_unbranded(project.description or ""),
            owner=project.owner,
            tars_id=project.tars_id,
        )
        for project in await list_all_tars_projects(db)
    ]


async def _tools_for_chatting_user() -> list[TarsTool]:
    """The aggregate server's tools, or one project's when the request came in on its server."""
    async with session_scope() as db:
        project_id = _chatting_project.get()
        if project_id is None:
            return await collect_tars_tools(db, _chatting_tars_user.get())
        project = await usable_tars_project(
            db, _chatting_tars_user.get(), project_id, agent_share=_agent_share_access.get()
        )
        return project.tools if project else []


@contextmanager
def delegated_credential() -> Generator[None]:
    """Run a vouched call under a credential that names the delegation rather than the system key.

    Since Langflow 1.14 a run started with a database API key records that key on its job, and
    right before the run starts checks that the key's owner may execute the flow
    (``services/jobs/api_key_authorization``). Here the key is the system account's and the flow
    runs as its owner, so that check asks whether the system account may run somebody's personal
    flow, which Workflow project sharing refuses ("Job authorization is no longer valid."). The
    check guards work that waits in a queue while its key could be revoked. This run starts in the
    request that just authenticated the key (``require_system_caller``), after the tool was looked
    up for the chatting user, so there is nothing left for it to recheck.

    A restricted key keeps its credential: its caveats must still bind the run.
    """
    credential = get_current_auth_context()
    if credential is None or credential.method != AUTH_METHOD_API_KEY or credential.api_key_restricted:
        yield
        return
    set_current_auth_context(
        AuthCredentialContext(
            method=TARS_DELEGATION_METHOD,
            api_key_id=credential.api_key_id,
            api_key_source=credential.api_key_source,
        )
    )
    try:
        yield
    finally:
        set_current_auth_context(credential)


class TarsMCPServer:
    """One stateless Streamable HTTP MCP server for every user; each request says who is chatting."""

    def __init__(self) -> None:
        self.server = Server("langflow-tars")
        self.session_manager = StreamableHTTPSessionManager(self.server, stateless=True)
        self._manager_lock = anyio.Lock()
        self._manager_started = False

        @self.server.list_tools()
        @handle_mcp_errors
        async def list_tools(_request: types.ListToolsRequest) -> types.ListToolsResult:
            result = types.ListToolsResult(tools=await self.list_tools())
            # As on the project server: the SDK only clears its cache on the list[Tool] branch.
            self.server._tool_cache.clear()  # noqa: SLF001
            return result

        @self.server.call_tool()
        @handle_mcp_errors
        async def call_tool(name: str, arguments: dict) -> list[ReturnedPart]:
            return await self.call_tool(name, arguments)

    async def list_tools(self) -> list[types.Tool]:
        """The chatting user's tools, as MCP tool definitions."""
        tools: list[types.Tool] = []
        for tool in await _tools_for_chatting_user():
            # One flow whose schema cannot be derived must not take every other tool down with it.
            try:
                input_schema = without_files_field(json_schema_from_flow(tool.flow))
            except Exception as e:  # noqa: BLE001
                await logger.aerror(f"Flow excluded from TARS tool list -- {tool.name} ({tool.flow.id}): {e!s}")
                continue
            tools.append(
                types.Tool(
                    name=tool.name,
                    # The name is sanitized to ASCII, which empties a CJK flow name ("製作48腳位比對表格"
                    # -> "_48"); the title keeps what the flow is called, for clients to show instead.
                    title=tool.flow.name,
                    description=_description(tool),
                    inputSchema=input_schema,
                )
            )
        return tools

    async def call_tool(self, name: str, arguments: dict) -> list[ReturnedPart]:
        """Run the named tool's flow as its owner, through Langflow's own project tool handler.

        The text the flow answered comes first, then the files its Chat Output returned, as resources.
        """
        tool = next((tool for tool in await _tools_for_chatting_user() if tool.name == name), None)
        if tool is None:
            msg = (
                f"Tool '{name}' not found: its flow was renamed, unpublished or deleted in Langflow. "
                "Re-select the flow's tool in the agent builder."
            )
            raise ValueError(msg)
        # The flow runs as its owner, who is also the caller of record: LibreChat's system
        # credential vouches for the chatting user, so this is not an anonymous public call.
        arguments, librechat = await _with_librechat_files(tool, arguments)
        user_token = current_user_ctx.set(tool.owner_user)
        caller_token = authenticated_caller_ctx.set(tool.owner_user.id)
        call_token = librechat_call.set(librechat)
        returned_files: list[str] = []
        files_token = returned_files_ctx.set(returned_files)
        try:
            with delegated_credential():
                texts: list[ReturnedPart] = list(
                    await handle_call_tool(
                        name=tool.project_tool_name,
                        arguments=arguments,
                        server=self.server,
                        project_id=tool.flow.folder_id,
                        is_action=True,
                    )
                )
        finally:
            returned_files_ctx.reset(files_token)
            librechat_call.reset(call_token)
            authenticated_caller_ctx.reset(caller_token)
            current_user_ctx.reset(user_token)
        if not returned_files:
            return texts
        call = librechat.call if librechat else "-"
        head = f"[tars-files] call={call} flow={tool.flow.id}"
        link_mode = wants_file_links(current_request_headers_ctx.get())
        try:
            files = await returned_file_parts(tool.flow.id, returned_files, head=head, link_mode=link_mode)
        except Exception as e:  # noqa: BLE001 - the flow already answered; a file failure must not lose that answer
            await logger.awarning(f"{head} could not return files: {type(e).__name__}: {e!s}")
            return texts
        return [*texts, *files]

    async def ensure_session_manager_running(self) -> None:
        if self._manager_started:
            return
        async with self._manager_lock:
            if self._manager_started:
                return
            await get_project_task_group().start_task(self._run_session_manager)

    async def _run_session_manager(self, *, task_status: TaskStatus[None] = anyio.TASK_STATUS_IGNORED) -> None:
        try:
            async with self.session_manager.run():
                self._manager_started = True
                task_status.started()
                await anyio.sleep_forever()
        finally:
            self._manager_started = False


_mcp_server: TarsMCPServer | None = None


async def _with_librechat_files(tool: TarsTool, arguments: dict) -> tuple[dict, LibreChatCall | None]:
    """The call's arguments with LibreChat's file references swapped for the staged files.

    ``files`` is never taken from the caller: it names server paths, so only the staged LibreChat
    attachments go there, and only for a flow that opted in by putting Chat Input's Files on the node.
    Also returns the LibreChat call the flow run serves (its ``call`` id and each staged file's
    ``file_id``), which the run's components log with; ``None`` when LibreChat sent no files.
    """
    arguments = dict(arguments or {})
    refs = parse_refs(arguments.pop(WORKFLOW_FILES_ARGUMENT, None))
    arguments.pop(FILES_FIELD, None)
    if not refs:
        return arguments, None
    call = refs[0].call
    flow_name = " ".join(str(tool.flow.name).split())
    head = f"[tars-files] call={call} flow={tool.flow.id} name={flow_name}"
    try:
        flow_schema = json_schema_from_flow(tool.flow)
    except Exception as e:  # noqa: BLE001 - a malformed flow schema must not drop the whole tool call before handling
        await logger.awarning(f"{head} could not derive flow schema, skipping attachments: {type(e).__name__}: {e!s}")
        return arguments, LibreChatCall(call=call)
    if not accepts_files(flow_schema):
        names = ", ".join(f"{ref.id}:{ref.filename}" for ref in refs)
        await logger.awarning(
            f"{head} received {len(refs)} attachment(s) but the flow's Chat Input does not show its Files "
            f"field, so none were staged: {names}"
        )
        return arguments, LibreChatCall(call=call)
    await logger.ainfo(f"{head} received {len(refs)} attachment(s)")
    try:
        staged = await stage_librechat_files(tool.flow.id, refs)
    except Exception as e:  # noqa: BLE001 - staging is per-file fail-soft; anything else still lets the flow run
        await logger.awarning(f"{head} could not stage attachments, running without them: {type(e).__name__}: {e!s}")
        return arguments, LibreChatCall(call=call)
    if staged:
        arguments[FILES_FIELD] = [item.key for item in staged]
    return arguments, LibreChatCall(call=call, file_ids={item.name: item.ref.id for item in staged})


def get_tars_mcp_server() -> TarsMCPServer:
    global _mcp_server  # noqa: PLW0603
    if _mcp_server is None:
        _mcp_server = TarsMCPServer()
    return _mcp_server


def _open_regular_file(path: Path) -> tuple[Any, int] | None:
    """Opens ``path`` without following symlinks and returns ``(file_obj, size)``, or None."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            os.close(fd)
            return None
        return os.fdopen(fd, "rb"), st.st_size
    except OSError:
        os.close(fd)
        return None


@router.get("/output-files/{flow_id}/{file_name}")
async def download_output_file(
    flow_id: UUID,
    file_name: str,
    _caller: SystemCaller,
    exp: str = "",
    sig: str = "",
    c: str = "",
) -> StreamingResponse:
    """Streams one published flow output file to LibreChat after verifying caller and HMAC signature."""
    started = time.monotonic()
    call = sanitize_call_id(c)
    head = f"[tars-files] call={call} flow={flow_id}"
    try:
        expires = int(exp) if exp else None
    except ValueError:
        expires = None
    sig_status = verify_output_file_signature(flow_id, file_name, expires, sig)
    if sig_status != "ok":
        await logger.awarning(f"{head} refused (403 {sig_status}) file={file_name!r}")
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden")

    resolved = await anyio.to_thread.run_sync(resolve_published_output, flow_id, file_name)
    if resolved is None:
        await logger.awarning(f"{head} refused (404 not_found) file={file_name!r}")
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File not found")

    path, display_name, _ = resolved
    opened = await anyio.to_thread.run_sync(_open_regular_file, path)
    if opened is None:
        await logger.awarning(f"{head} refused (404 unreadable) file={file_name!r}")
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File not found")
    fh, size = opened

    async def stream() -> AsyncIterator[bytes]:
        sent_bytes = 0
        completed = False
        errored = False
        try:
            while True:
                chunk = await anyio.to_thread.run_sync(fh.read, STREAM_CHUNK_BYTES)
                if not chunk:
                    break
                sent_bytes += len(chunk)
                yield chunk
            completed = True
            elapsed_ms = int((time.monotonic() - started) * 1000)
            await logger.ainfo(f"{head} served name={display_name} bytes={sent_bytes} ms={elapsed_ms}")
        except OSError as exc:
            errored = True
            await logger.awarning(f"{head} stream failed name={display_name}: {exc!s}")
            raise
        finally:
            with anyio.CancelScope(shield=True):
                if not completed and not errored:
                    elapsed_ms = int((time.monotonic() - started) * 1000)
                    await logger.awarning(
                        f"{head} aborted name={display_name} sent={sent_bytes}/{size} ms={elapsed_ms}"
                    )
                await anyio.to_thread.run_sync(fh.close)

    headers = {
        "Content-Disposition": attachment_disposition(display_name),
        "Content-Length": str(size),
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "no-store",
    }
    return StreamingResponse(stream(), media_type="application/octet-stream", headers=headers)


@router.head("/mcp/streamable")
async def mcp_health() -> ResponseNoOp:
    return ResponseNoOp(status_code=status.HTTP_200_OK)


@router.get("/mcp/streamable")
@router.get("/mcp/streamable/")
async def refuse_mcp_stream() -> Response:
    """No standalone SSE stream: the server is stateless, so nothing could ever be pushed on one.

    Clients treat 405 as "no stream offered". Holding one open instead leaves a GET for every
    connection that the client aborts when it closes -- LibreChat right after listing the tools --
    and an aborted GET fails in the HTTP middleware chain with "No response returned". Answered
    before the caller is authenticated, so it never waits on the database.
    """
    return Response(status_code=status.HTTP_405_METHOD_NOT_ALLOWED, headers={"Allow": "POST, DELETE"})


@router.api_route("/mcp/streamable", methods=["POST", "DELETE"], response_class=ResponseNoOp)
@router.api_route("/mcp/streamable/", methods=["POST", "DELETE"], response_class=ResponseNoOp)
async def handle_mcp(request: Request, _caller: SystemCaller) -> Any:
    return await _serve_mcp(request, None)


@router.head("/mcp/project/{project_id}/streamable")
async def project_mcp_health(project_id: UUID) -> ResponseNoOp:  # noqa: ARG001
    return ResponseNoOp(status_code=status.HTTP_200_OK)


@router.get("/mcp/project/{project_id}/streamable")
@router.get("/mcp/project/{project_id}/streamable/")
async def refuse_project_mcp_stream(project_id: UUID) -> Response:  # noqa: ARG001
    """As on the aggregate server: stateless, so no standalone stream is offered."""
    return Response(status_code=status.HTTP_405_METHOD_NOT_ALLOWED, headers={"Allow": "POST, DELETE"})


@router.api_route("/mcp/project/{project_id}/streamable", methods=["POST", "DELETE"], response_class=ResponseNoOp)
@router.api_route("/mcp/project/{project_id}/streamable/", methods=["POST", "DELETE"], response_class=ResponseNoOp)
async def handle_project_mcp(project_id: UUID, request: Request, _caller: SystemCaller, db: DbSessionReadOnly) -> Any:
    """One project's tools, for whoever may use it.

    Anyone may use a shared project; a personal one its owner, and whoever LibreChat vouches for as
    an agent share. Every other caller, and a project with nothing published, gets 404.
    """
    agent_share = vouched_by_agent_share(request)
    if await usable_tars_project(db, chatting_tars_user(request), project_id, agent_share=agent_share) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project not found")
    return await _serve_mcp(request, project_id)


async def _serve_mcp(request: Request, project_id: UUID | None) -> Any:
    server = get_tars_mcp_server()
    await server.ensure_session_manager_running()

    project_token = _chatting_project.set(project_id)
    chatting_token = _chatting_tars_user.set(chatting_tars_user(request))
    agent_share_token = _agent_share_access.set(project_id is not None and vouched_by_agent_share(request))
    variables = extract_global_variables_from_headers(request.headers, include_auth_headers=True)
    variables_token = current_request_variables_ctx.set(variables or None)
    headers_token = current_request_headers_ctx.set(request.headers)
    try:
        await server.session_manager.handle_request(request.scope, request.receive, request._send)  # noqa: SLF001
    except HTTPException:
        raise
    except Exception as exc:
        await logger.aexception(f"Error handling the TARS MCP request: {exc!s}")
        raise HTTPException(status_code=500, detail="Internal server error in the TARS MCP transport") from exc
    finally:
        current_request_headers_ctx.reset(headers_token)
        current_request_variables_ctx.reset(variables_token)
        _agent_share_access.reset(agent_share_token)
        _chatting_tars_user.reset(chatting_token)
        _chatting_project.reset(project_token)
    return ResponseNoOp(status_code=status.HTTP_200_OK)
