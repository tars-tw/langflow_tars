import httpx
import pytest
from httpx import AsyncClient
from langflow.services.database.models.flow.model import Flow
from langflow.services.database.models.user.model import User
from langflow.services.deps import session_scope
from langflow.services.tars import builder
from langflow.services.tars.tools import collect_tars_tools
from sqlmodel import select

from tests.unit.api.v1.test_tars_accounts import service_token
from tests.unit.api.v1.test_tars_sso import SECRET, make_ticket
from tests.unit.api.v1.test_tars_tools import add_flow, default_folder, enter_workflow

FLOWS_URL = "api/v1/tars/builder/flows"
DESCRIBE_URL = "api/v1/tars/builder/components/describe"

ECHO = """name: Echo
description: Says back what it is told

nodes:
  A: ChatInput
  B: ChatOutput

edges:
  A.message -> B.input_value
"""


@pytest.fixture
def sso_secret(monkeypatch):
    from langflow.services.tars.ticket import TICKET_SECRET_ENV

    monkeypatch.setenv(TICKET_SECRET_ENV, SECRET)


@pytest.fixture
def loopback(client: AsyncClient, sso_secret, monkeypatch):  # noqa: ARG001
    """Point the build's loopback calls at the app under test, which listens on no port.

    Only the hop is replaced: the client is the one the build made, with the credential it minted.
    """
    make_client = builder._loopback_client

    async def in_process(request):
        made = await make_client(request)
        made.server_url = "http://testserver"
        made._http = httpx.AsyncClient(transport=client._transport, follow_redirects=True)
        return made

    monkeypatch.setattr(builder, "_loopback_client", in_process)


@pytest.fixture
async def alice(client: AsyncClient, loopback):  # noqa: ARG001
    return await enter_workflow(client, "tars-alice", "alice")


def as_service() -> dict:
    return {"Authorization": f"Bearer {service_token()}"}


async def build(client: AsyncClient, *, tars_id: str = "tars-alice", flow_id=None, **body):
    payload = {"tars_id": tars_id, "spec": ECHO, **body}
    if flow_id is not None:
        return await client.put(f"{FLOWS_URL}/{flow_id}", json=payload, headers=as_service())
    return await client.post(FLOWS_URL, json=payload, headers=as_service())


async def flows_of(owner_id) -> list[Flow]:
    async with session_scope() as db:
        return list((await db.exec(select(Flow).where(Flow.user_id == owner_id))).all())


# --- Who may ask ---


@pytest.mark.usefixtures("sso_secret")
@pytest.mark.parametrize(
    "token",
    [
        pytest.param(None, id="missing"),
        pytest.param(service_token(audience="langflow"), id="sign-in-audience"),
        pytest.param(make_ticket(), id="sign-in-ticket"),
    ],
)
async def test_only_the_service_may_build(client: AsyncClient, token):
    headers = {"Authorization": f"Bearer {token}"} if token else {}

    response = await client.post(FLOWS_URL, json={"tars_id": "tars-alice", "spec": ECHO}, headers=headers)

    assert response.status_code == 401


@pytest.mark.usefixtures("loopback")
async def test_a_user_who_never_opened_workflow_has_nowhere_to_build(client: AsyncClient):
    response = await build(client, tars_id="tars-nobody")

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "account_missing"


async def test_a_deactivated_account_is_not_built_in(client: AsyncClient, alice):
    async with session_scope() as db:
        (await db.get(User, alice)).is_active = False

    response = await build(client)

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "account_inactive"
    assert await flows_of(alice) == []


# --- Building ---


async def test_builds_the_spec_in_the_users_own_project(client: AsyncClient, alice):
    response = await build(client)

    assert response.status_code == 201, response.text
    built = response.json()
    assert (built["name"], built["node_count"], built["edge_count"]) == ("Echo", 2, 1)
    assert (built["published"], built["tool_name"], built["triggers"]) == (False, None, [])
    [flow] = await flows_of(alice)
    assert str(flow.id) == built["flow_id"]
    assert str(flow.folder_id) == built["project_id"] == str(await default_folder(alice))
    assert flow.mcp_enabled is False


async def test_a_tool_name_publishes_the_flow_to_its_owner(client: AsyncClient, alice):
    response = await build(client, tool_name="echo_back", tool_description="Echoes")

    assert response.status_code == 201, response.text
    assert (response.json()["published"], response.json()["tool_name"]) == (True, "echo_back")
    async with session_scope() as db:
        tools = await collect_tars_tools(db, "tars-alice")
        others = await collect_tars_tools(db, "tars-bob")
    assert [(tool.project_tool_name, tool.owner_user.id) for tool in tools if tool.owner == "personal"] == [
        ("echo_back", alice)
    ]
    assert [tool for tool in others if tool.owner == "personal"] == []


@pytest.mark.parametrize("tool_name", ["Echo Back", "回音", "ab", "1echo"])
async def test_a_tool_name_the_mcp_layer_would_mangle_is_refused(client: AsyncClient, alice, tool_name):
    response = await build(client, tool_name=tool_name)

    assert response.status_code == 422
    assert await flows_of(alice) == []


async def test_a_spec_that_cannot_be_built_leaves_nothing_behind(client: AsyncClient, alice):
    response = await build(client, spec=ECHO.replace("B: ChatOutput", "B: NoSuchComponent"))

    assert response.status_code == 400
    detail = response.json()["detail"]
    assert detail["code"] == "build_failed"
    assert "NoSuchComponent" in detail["message"]
    assert await flows_of(alice) == []


async def test_a_project_of_someone_else_is_not_built_in(client: AsyncClient, alice):
    bob = await enter_workflow(client, "tars-bob", "bob")

    response = await build(client, project_id=str(await default_folder(bob)))

    assert response.status_code == 400
    assert await flows_of(bob) == []
    assert await flows_of(alice) == []


# --- Replacing ---


async def test_replaces_the_users_own_flow_and_keeps_its_id(client: AsyncClient, alice):
    created = (await build(client)).json()
    longer = ECHO.replace("name: Echo", "name: Echo twice")

    response = await build(client, flow_id=created["flow_id"], spec=longer, tool_name="echo_twice")

    assert response.status_code == 200, response.text
    replaced = response.json()
    assert (replaced["flow_id"], replaced["tool_name"]) == (created["flow_id"], "echo_twice")
    assert [str(flow.id) for flow in await flows_of(alice)] == [created["flow_id"]]


async def test_a_flow_of_someone_else_is_not_replaced(client: AsyncClient, alice):
    bob = await enter_workflow(client, "tars-bob", "bob")
    theirs = await add_flow(bob, await default_folder(bob), "bobs", mcp=False)
    before = theirs.data

    response = await build(client, flow_id=str(theirs.id))

    assert response.status_code == 400
    async with session_scope() as db:
        kept = await db.get(Flow, theirs.id)
    assert (kept.user_id, kept.data, kept.name) == (bob, before, "bobs")
    assert await flows_of(alice) == []


# --- Models ---

LANGUAGE_MODEL = """name: Answer
description: Answers with a language model

nodes:
  A: ChatInput
  B: LanguageModelComponent
  C: ChatOutput

edges:
  A.message -> B.input_value
  B.text_output -> C.input_value

config:
  B.model: {model}
"""


def model_node(value, options):
    return {"data": {"node": {"template": {"model": {"type": "model", "value": value, "options": options}}}}}


def test_a_model_kept_but_not_enabled_counts_as_not_offered():
    chosen = {"name": "gpt-4o", "provider": "OpenAI"}
    flagged = {**chosen, "metadata": {"not_enabled_locally": True}}
    offered = {"name": "gpt-5.4-mini", "provider": "TARS", "metadata": {}}
    nodes = [
        model_node([chosen], [offered, flagged]),
        model_node([offered], [offered, flagged]),
        model_node("", []),
    ]

    assert builder.models_not_offered({"nodes": nodes}) == ["OpenAI/gpt-4o"]


@pytest.mark.parametrize(
    ("model", "named"),
    [
        # Alice has no OpenAI key: Langflow keeps a bare gpt-4o on the node as "not enabled" ...
        ("gpt-4o", "OpenAI/gpt-4o"),
        # ... drops the same model when its provider is spelled out ...
        ('[{"provider": "OpenAI", "name": "gpt-4o"}]', "OpenAI/gpt-4o"),
        # ... and has nothing to select for a name no provider knows.
        ("no-such-model", "no-such-model"),
    ],
)
async def test_a_model_the_user_is_not_offered_is_refused_and_leaves_nothing_behind(
    client: AsyncClient, alice, model, named
):
    response = await build(client, spec=LANGUAGE_MODEL.format(model=model))

    assert response.status_code == 400, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "build_failed"
    assert named in detail["message"]
    assert await flows_of(alice) == []


# --- Describing components ---


async def test_describes_the_components_a_spec_would_name(client: AsyncClient, alice):  # noqa: ARG001
    response = await client.post(
        DESCRIBE_URL,
        json={"tars_id": "tars-alice", "component_types": ["ChatInput", "NoSuchComponent"]},
        headers=as_service(),
    )

    assert response.status_code == 200, response.text
    described = response.json()
    assert "message" in str(described["ChatInput"])
    assert "error" in described["NoSuchComponent"]
