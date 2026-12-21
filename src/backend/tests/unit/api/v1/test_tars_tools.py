import json
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient
from langflow.api.v1.mcp_utils import authenticated_caller_ctx, current_user_ctx
from langflow.api.v1.tars import tools as tars_tools_api
from langflow.api.v1.tars.tools import (
    TARS_DELEGATION_METHOD,
    _agent_share_access,
    _chatting_project,
    _chatting_tars_user,
    _description,
    delegated_credential,
    get_tars_mcp_server,
)
from langflow.initial_setup.setup import get_or_create_default_folder
from langflow.services.auth.context import (
    AUTH_METHOD_API_KEY,
    AuthCredentialContext,
    current_auth_is_api_key,
    get_current_auth_context,
    set_current_auth_context,
)
from langflow.services.database.models.api_key.crud import create_api_key
from langflow.services.database.models.api_key.model import ApiKeyCreate
from langflow.services.database.models.flow.model import Flow
from langflow.services.database.models.folder.model import Folder
from langflow.services.database.models.jobs.model import Job, JobStatus
from langflow.services.database.models.user.crud import get_user_by_username
from langflow.services.deps import session_scope
from langflow.services.jobs.api_key_authorization import API_KEY_AUTHORIZATION_METADATA
from langflow.services.tars.accounts import find_tars_account
from langflow.services.tars.ticket import TICKET_SECRET_ENV
from langflow.services.tars.tools import (
    TarsTool,
    collect_tars_projects,
    collect_tars_tools,
    find_personal_tars_project,
    flow_tars_model,
    list_all_tars_projects,
)
from lfx.components.input_output import ChatInput, ChatOutput
from lfx.graph.graph.base import Graph
from sqlmodel import select

from tests.unit.api.v1.test_tars_sso import SECRET, make_ticket
from tests.unit.services.tars.test_workflow_share_authorization import tars_authz

FLOWS_URL = "api/v1/tars/flows"
PROJECTS_URL = "api/v1/tars/projects"
TARS_HEADER = "x-langflow-global-var-tars_user_id"


@pytest.fixture
def sso_secret(monkeypatch):
    monkeypatch.setenv(TICKET_SECRET_ENV, SECRET)


def chat_flow_data() -> dict:
    """A real, buildable flow: MCP derives each tool's input schema from it."""
    chat_input = ChatInput()
    chat_output = ChatOutput()
    chat_output.set(input_value=chat_input.message_response)
    return Graph(chat_input, chat_output).dump()["data"]


def tars_agent_flow_data(model: str, node_type: str = "TarsAgent") -> dict:
    return {
        "nodes": [
            {"data": {"type": "ChatInput", "node": {"template": {}}}},
            {"data": {"type": node_type, "node": {"template": {"model_name": {"value": model}}}}},
        ],
        "edges": [],
    }


async def enter_workflow(client: AsyncClient, tars_id: str, username: str) -> UUID:
    client.cookies.clear()
    response = await client.get(
        "api/v1/tars/sso", params={"ticket": make_ticket(sub=tars_id, preferred_username=username)}
    )
    assert response.status_code == 302
    client.cookies.clear()
    async with session_scope() as db:
        return (await find_tars_account(db, tars_id)).id


async def add_flow(
    owner_id: UUID, folder_id: UUID, name: str, *, mcp: bool = True, data: dict | None = None, action: str | None = None
) -> Flow:
    async with session_scope() as db:
        flow = Flow(
            name=name,
            action_name=action,
            user_id=owner_id,
            folder_id=folder_id,
            mcp_enabled=mcp,
            data=data or chat_flow_data(),
        )
        db.add(flow)
        await db.flush()
        await db.refresh(flow)
        return flow


async def default_folder(owner_id: UUID) -> UUID:
    async with session_scope() as db:
        return (await get_or_create_default_folder(db, owner_id)).id


async def add_folder(owner_id: UUID, name: str) -> UUID:
    async with session_scope() as db:
        folder = Folder(name=name, user_id=owner_id)
        db.add(folder)
        await db.flush()
        return folder.id


async def system_user():
    async with session_scope() as db:
        return await get_user_by_username(db, "langflow")


async def api_key_for(user_id: UUID) -> str:
    async with session_scope() as db:
        return (await create_api_key(db, ApiKeyCreate(name="tars-test"), user_id=user_id)).api_key


@pytest.fixture
async def workspace(client: AsyncClient, sso_secret):  # noqa: ARG001
    """A system account with shared flows in two projects, and two pwc_tars users with their own."""
    system = await system_user()
    shared_project = await default_folder(system.id)
    second_project = await add_folder(system.id, "Second")
    await add_flow(system.id, shared_project, "guide")
    await add_flow(system.id, shared_project, "draft", mcp=False)
    await add_flow(system.id, second_project, "guide copy", action="guide")

    alice = await enter_workflow(client, "tars-alice", "alice")
    await add_flow(alice, await default_folder(alice), "guide")
    await add_flow(alice, await default_folder(alice), "private", mcp=False)

    bob = await enter_workflow(client, "tars-bob", "bob")
    await add_flow(bob, await default_folder(bob), "bobs")
    return {"system": system, "alice": alice, "bob": bob}


async def tools_for(tars_id: str | None):
    async with session_scope() as db:
        return await collect_tars_tools(db, tars_id)


async def test_everyone_gets_the_shared_tools_and_only_their_own(workspace):
    tools = await tools_for("tars-alice")

    assert [(tool.name, tool.owner) for tool in tools] == [
        ("guide", "system"),
        ("guide_1", "system"),
        ("my_guide", "personal"),
    ]
    assert {tool.owner_user.id for tool in tools if tool.owner == "personal"} == {workspace["alice"]}
    assert all(tool.project_tool_name == "guide" for tool in tools)


async def test_without_a_chatting_user_only_the_shared_tools_are_offered(workspace):  # noqa: ARG001
    assert [tool.name for tool in await tools_for(None)] == ["guide", "guide_1"]
    assert [tool.name for tool in await tools_for("tars-nobody")] == ["guide", "guide_1"]


async def test_a_deactivated_user_keeps_only_the_shared_tools(workspace):
    async with session_scope() as db:
        from langflow.services.database.models.user.model import User

        user = await db.get(User, workspace["alice"])
        user.is_active = False
        db.add(user)

    assert [tool.name for tool in await tools_for("tars-alice")] == ["guide", "guide_1"]


def test_reads_the_model_a_tars_node_names():
    assert flow_tars_model(Flow(name="x", data=tars_agent_flow_data("gpt-5.4-mini"))) == "gpt-5.4-mini"
    assert flow_tars_model(Flow(name="x", data=tars_agent_flow_data("  "))) is None
    assert flow_tars_model(Flow(name="x", data=chat_flow_data())) is None


def test_reads_the_model_an_extension_tars_node_names():
    extension = tars_agent_flow_data("gemini-3.6-flash", "ext:tars:TarsAgentComponent@extra")
    assert flow_tars_model(Flow(name="x", data=extension)) == "gemini-3.6-flash"
    tool = tars_agent_flow_data("gemini-3.6-flash", "ext:tars:TarsToolComponent@extra")
    assert flow_tars_model(Flow(name="x", data=tool)) == "gemini-3.6-flash"
    other = tars_agent_flow_data("gpt-5.4-mini", "ext:openai:OpenAIModelComponent@official")
    assert flow_tars_model(Flow(name="x", data=other)) is None


def described(name: str = "guide", **fields: str) -> str:
    flow = Flow(name=name, **fields)
    return _description(TarsTool(name=name, flow=flow, owner="system", owner_user=None, project_tool_name=name))


def test_the_description_never_names_langflow():
    assert described(description="Design Dialogues with Langflow.") == "Design Dialogues with workflow."
    assert described(description="交給 Langflow 的 Prompt 再由LANGFLOW的模型回答") == (
        "交給 workflow 的 Prompt 再由workflow的模型回答"
    )
    assert described(action_description="Runs langflow", description="ignored") == "Runs workflow"
    assert described(name="langflow_report") == "Tool generated from flow: langflow_report"
    assert described(description="My Langflows and langflow_api stay") == "My Langflows and langflow_api stay"


async def test_flows_list_needs_the_system_accounts_credential(client: AsyncClient, workspace):
    assert (await client.get(FLOWS_URL)).status_code in (401, 403)

    alice_key = await api_key_for(workspace["alice"])
    refused = await client.get(FLOWS_URL, headers={"x-api-key": alice_key, TARS_HEADER: "tars-bob"})
    assert refused.status_code == 403


async def test_flows_list_for_the_chatting_user(client: AsyncClient, workspace):
    system_key = await api_key_for(workspace["system"].id)

    response = await client.get(FLOWS_URL, headers={"x-api-key": system_key, TARS_HEADER: "tars-bob"})

    assert response.status_code == 200
    listed = response.json()
    # Which of the two shared projects claims the bare name follows their ids; both stay listed.
    assert [(row["tool_name"], row["owner"]) for row in listed] == [
        ("guide", "system"),
        ("guide_1", "system"),
        ("my_bobs", "personal"),
    ]
    assert {row["name"] for row in listed} == {"guide", "guide copy", "bobs"}
    assert all(row["tars_model"] is None for row in listed)
    assert {row["action_name"] for row in listed} == {"guide", "bobs"}
    # On its own project's server every tool keeps the bare name.
    assert [row["project_tool_name"] for row in listed] == ["guide", "guide", "bobs"]
    assert {row["project_name"] for row in listed} == {"Starter Project", "Second"}
    assert len({row["project_id"] for row in listed}) == 3


async def test_mcp_lists_the_chatting_users_tools(workspace):  # noqa: ARG001
    token = _chatting_tars_user.set("tars-alice")
    try:
        tools = await get_tars_mcp_server().list_tools()
    finally:
        _chatting_tars_user.reset(token)

    assert [tool.name for tool in tools] == ["guide", "guide_1", "my_guide"]
    # Which of the two shared projects claims the bare name follows their ids; both stay listed.
    assert {tool.title for tool in tools[:2]} == {"guide", "guide copy"}
    assert tools[2].title == "guide"


async def test_mcp_runs_a_personal_tool_as_its_owner(workspace, monkeypatch):
    seen = {}

    async def fake_handle_call_tool(*, name, arguments, server, project_id, is_action):  # noqa: ARG001
        seen.update(
            name=name,
            arguments=arguments,
            project_id=project_id,
            is_action=is_action,
            user=current_user_ctx.get().id,
            caller=authenticated_caller_ctx.get(),
        )
        return []

    monkeypatch.setattr(tars_tools_api, "handle_call_tool", fake_handle_call_tool)
    token = _chatting_tars_user.set("tars-alice")
    try:
        await get_tars_mcp_server().call_tool("my_guide", {"input_value": "hi"})
    finally:
        _chatting_tars_user.reset(token)

    assert seen["name"] == "guide"
    assert seen["is_action"] is True
    assert seen["user"] == workspace["alice"]
    assert seen["caller"] == workspace["alice"]
    assert seen["project_id"] == await default_folder(workspace["alice"])


async def test_mcp_refuses_someone_elses_personal_tool(workspace):  # noqa: ARG001
    token = _chatting_tars_user.set("tars-alice")
    try:
        with pytest.raises(ValueError, match="not found"):
            await get_tars_mcp_server().call_tool("my_bobs", {})
    finally:
        _chatting_tars_user.reset(token)


MCP_URL = "api/v1/tars/mcp/streamable"
MCP_HEADERS = {"accept": "application/json, text/event-stream", "content-type": "application/json"}


async def test_mcp_offers_no_standalone_stream(client: AsyncClient):
    """A standalone GET stream is refused at once with 405.

    LibreChat aborts a held-open GET stream whenever it closes a connection, which the HTTP
    middleware chain reports as "No response returned"; a stateless server has nothing to push on
    one, so it is refused (clients read 405 as "no stream offered").
    """
    response = await client.get(MCP_URL, headers={"accept": "text/event-stream"})

    assert response.status_code == 405
    assert response.headers["allow"] == "POST, DELETE"


async def test_mcp_still_answers_posts(client: AsyncClient, workspace):
    system_key = await api_key_for(workspace["system"].id)
    initialize = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}},
    }

    response = await client.post(
        MCP_URL, json=initialize, headers={**MCP_HEADERS, "x-api-key": system_key, TARS_HEADER: "tars-alice"}
    )

    assert response.status_code == 200
    assert '"serverInfo"' in response.text


async def test_projects_group_each_owners_published_flows(workspace):
    projects = await projects_for("tars-alice")

    assert [(project.owner, project.tars_id, [tool.name for tool in project.tools]) for project in projects] == [
        *[("system", None, ["guide"])] * 2,
        ("personal", "tars-alice", ["guide"]),
    ]
    assert projects[2].id == await default_folder(workspace["alice"])
    assert projects[2].owner_user.id == workspace["alice"]


async def test_every_published_project_is_listed_for_registration(client: AsyncClient, workspace):
    async with session_scope() as db:
        everyone = await list_all_tars_projects(db)
    assert sorted((project.owner, project.tars_id) for project in everyone) == [
        ("personal", "tars-alice"),
        ("personal", "tars-bob"),
        ("system", None),
        ("system", None),
    ]

    system_key = await api_key_for(workspace["system"].id)
    response = await client.get(PROJECTS_URL, headers={"x-api-key": system_key})
    assert response.status_code == 200
    assert {row["project_id"] for row in response.json()} == {str(project.id) for project in everyone}

    alice_key = await api_key_for(workspace["alice"])
    assert (await client.get(PROJECTS_URL, headers={"x-api-key": alice_key})).status_code == 403


async def projects_for(tars_id: str | None):
    async with session_scope() as db:
        return await collect_tars_projects(db, tars_id)


async def test_a_project_server_lists_only_that_projects_tools(workspace):  # noqa: ARG001
    second = next(project for project in await projects_for(None) if project.name == "Second")
    user_token = _chatting_tars_user.set("tars-alice")
    project_token = _chatting_project.set(second.id)
    try:
        tools = await get_tars_mcp_server().list_tools()
    finally:
        _chatting_project.reset(project_token)
        _chatting_tars_user.reset(user_token)

    assert [(tool.name, tool.title) for tool in tools] == [("guide", "guide copy")]


async def test_a_project_server_runs_its_tool_in_that_project(workspace, monkeypatch):
    seen = {}

    async def fake_handle_call_tool(*, name, arguments, server, project_id, is_action):  # noqa: ARG001
        seen.update(name=name, project_id=project_id, user=current_user_ctx.get().id)
        return []

    monkeypatch.setattr(tars_tools_api, "handle_call_tool", fake_handle_call_tool)
    alice_project = await default_folder(workspace["alice"])
    user_token = _chatting_tars_user.set("tars-alice")
    project_token = _chatting_project.set(alice_project)
    try:
        await get_tars_mcp_server().call_tool("guide", {"input_value": "hi"})
    finally:
        _chatting_project.reset(project_token)
        _chatting_tars_user.reset(user_token)

    assert seen == {"name": "guide", "project_id": alice_project, "user": workspace["alice"]}


def project_mcp_url(project_id: UUID) -> str:
    return f"api/v1/tars/mcp/project/{project_id}/streamable"


async def test_a_personal_project_server_answers_only_its_owner(client: AsyncClient, workspace, monkeypatch):
    # The server's session manager runs once per instance; an earlier test's app already ran it.
    monkeypatch.setattr(tars_tools_api, "_mcp_server", None)
    system_key = await api_key_for(workspace["system"].id)
    bob_project = await default_folder(workspace["bob"])
    initialize = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}},
    }

    def post(tars_id: str):
        return client.post(
            project_mcp_url(bob_project),
            json=initialize,
            headers={**MCP_HEADERS, "x-api-key": system_key, TARS_HEADER: tars_id},
        )

    assert (await post("tars-alice")).status_code == 404
    owner = await post("tars-bob")
    assert owner.status_code == 200
    assert '"serverInfo"' in owner.text

    alice_key = await api_key_for(workspace["alice"])
    refused = await client.post(
        project_mcp_url(bob_project),
        json=initialize,
        headers={**MCP_HEADERS, "x-api-key": alice_key, TARS_HEADER: "tars-bob"},
    )
    assert refused.status_code == 403


async def test_a_project_server_offers_no_standalone_stream(client: AsyncClient, workspace):
    response = await client.get(
        project_mcp_url(await default_folder(workspace["system"].id)), headers={"accept": "text/event-stream"}
    )

    assert response.status_code == 405


AGENT_SHARE = {"x-tars-workflow-access": "agent-share"}
INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}},
}


async def test_a_personal_project_server_answers_an_agent_share_librechat_vouches_for(
    client: AsyncClient, workspace, monkeypatch
):
    monkeypatch.setattr(tars_tools_api, "_mcp_server", None)
    system_key = await api_key_for(workspace["system"].id)
    bob_project = await default_folder(workspace["bob"])

    def post(key: str, tars_id: str, extra: dict):
        return client.post(
            project_mcp_url(bob_project),
            json=INITIALIZE,
            headers={**MCP_HEADERS, "x-api-key": key, TARS_HEADER: tars_id, **extra},
        )

    assert (await post(system_key, "tars-alice", {})).status_code == 404
    vouched = await post(system_key, "tars-alice", AGENT_SHARE)
    assert vouched.status_code == 200
    assert '"serverInfo"' in vouched.text
    assert (await post(system_key, "", AGENT_SHARE)).status_code == 404
    alice_key = await api_key_for(workspace["alice"])
    assert (await post(alice_key, "tars-alice", AGENT_SHARE)).status_code == 403


async def owner_project_tools(tars_id: str, project_id: UUID, *, agent_share: bool):
    tokens = (
        _chatting_tars_user.set(tars_id),
        _chatting_project.set(project_id),
        _agent_share_access.set(agent_share),
    )
    try:
        return await get_tars_mcp_server().list_tools()
    finally:
        _agent_share_access.reset(tokens[2])
        _chatting_project.reset(tokens[1])
        _chatting_tars_user.reset(tokens[0])


async def test_an_agent_share_lists_the_owners_project_and_runs_it_as_the_owner(workspace, monkeypatch):
    seen = {}

    async def fake_handle_call_tool(*, name, arguments, server, project_id, is_action):  # noqa: ARG001
        seen.update(name=name, project_id=project_id, user=current_user_ctx.get().id)
        return []

    monkeypatch.setattr(tars_tools_api, "handle_call_tool", fake_handle_call_tool)
    bob_project = await default_folder(workspace["bob"])

    assert await owner_project_tools("tars-alice", bob_project, agent_share=False) == []
    assert [tool.name for tool in await owner_project_tools("tars-alice", bob_project, agent_share=True)] == ["bobs"]

    tokens = (
        _chatting_tars_user.set("tars-alice"),
        _chatting_project.set(bob_project),
        _agent_share_access.set(True),
    )
    try:
        await get_tars_mcp_server().call_tool("bobs", {"input_value": "hi"})
    finally:
        _agent_share_access.reset(tokens[2])
        _chatting_project.reset(tokens[1])
        _chatting_tars_user.reset(tokens[0])

    assert seen == {"name": "bobs", "project_id": bob_project, "user": workspace["bob"]}


async def test_an_agent_share_reaches_only_an_active_owners_personal_project(workspace):
    from langflow.services.database.models.user.model import User

    bob_project = await default_folder(workspace["bob"])
    async with session_scope() as db:
        assert (await find_personal_tars_project(db, bob_project)).id == bob_project
        assert await find_personal_tars_project(db, await default_folder(workspace["system"].id)) is None
        assert await find_personal_tars_project(db, await default_folder(workspace["alice"])) is not None

    async with session_scope() as db:
        user = await db.get(User, workspace["bob"])
        user.is_active = False
        db.add(user)

    async with session_scope() as db:
        assert await find_personal_tars_project(db, bob_project) is None


def tool_call(name: str, arguments: dict) -> dict:
    return {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}


def rpc_result(response) -> dict:
    """The JSON-RPC result a stateless Streamable HTTP POST answers with: one SSE ``data:`` line, or JSON."""
    if response.headers["content-type"].startswith("text/event-stream"):
        data = next(line for line in response.text.splitlines() if line.startswith("data:"))
        return json.loads(data.removeprefix("data:"))["result"]
    return response.json()["result"]


async def flow_named(owner_id: UUID, name: str) -> Flow:
    async with session_scope() as db:
        return (await db.exec(select(Flow).where(Flow.user_id == owner_id, Flow.name == name))).one()


async def jobs_of(flow_id: UUID) -> list[Job]:
    async with session_scope() as db:
        return list((await db.exec(select(Job).where(Job.flow_id == flow_id))).all())


@pytest.mark.no_blockbuster
@pytest.mark.parametrize(
    ("tars_id", "vouch"),
    [("tars-alice", {}), ("tars-bob", AGENT_SHARE)],
    ids=["the owner", "an agent share"],
)
async def test_a_vouched_call_runs_a_personal_flow_while_project_sharing_is_on(
    client: AsyncClient, workspace, monkeypatch, tars_id, vouch
):
    """Regression: since Langflow 1.14 a run started with a database API key rechecks the key's owner.

    LibreChat's key is the system account's, which Workflow project sharing does not let run somebody's
    personal flow, so every Agent call to one failed with "Job authorization is no longer valid."
    Through the real route, flow run and job, with the TARS authorization plugin enforcing.
    """
    monkeypatch.setattr(tars_tools_api, "_mcp_server", None)
    system_key = await api_key_for(workspace["system"].id)
    alice_project = await default_folder(workspace["alice"])
    flow = await flow_named(workspace["alice"], "guide")

    with tars_authz(monkeypatch):
        response = await client.post(
            project_mcp_url(alice_project),
            json=tool_call("guide", {"input_value": "hello from LibreChat"}),
            headers={**MCP_HEADERS, "x-api-key": system_key, TARS_HEADER: tars_id, **vouch},
        )

    assert response.status_code == 200, response.text
    result = rpc_result(response)
    assert not result.get("isError"), result
    assert "hello from LibreChat" in result["content"][0]["text"]
    jobs = await jobs_of(flow.id)
    assert [job.status for job in jobs] == [JobStatus.COMPLETED]
    assert API_KEY_AUTHORIZATION_METADATA not in (jobs[0].job_metadata or {})


def test_a_vouched_call_names_the_delegation_and_a_restricted_key_keeps_its_credential():
    full = AuthCredentialContext(method=AUTH_METHOD_API_KEY, api_key_id=uuid4(), api_key_source="db")
    restricted = AuthCredentialContext(
        method=AUTH_METHOD_API_KEY,
        api_key_id=uuid4(),
        api_key_source="db",
        api_key_restricted=True,
        api_key_permissions={"flows": ["execute"]},
    )
    previous = get_current_auth_context()
    try:
        set_current_auth_context(full)
        with delegated_credential():
            inner = get_current_auth_context()
            assert inner.method == TARS_DELEGATION_METHOD
            assert inner.api_key_id == full.api_key_id
            assert not current_auth_is_api_key()
        assert get_current_auth_context() is full

        set_current_auth_context(restricted)
        with delegated_credential():
            assert get_current_auth_context() is restricted
        assert get_current_auth_context() is restricted
    finally:
        set_current_auth_context(previous)
