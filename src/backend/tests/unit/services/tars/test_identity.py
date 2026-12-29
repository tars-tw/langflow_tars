from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient
from langflow.api.utils.execution_principal import execution_principal_for
from langflow.api.utils.flow_utils import build_graph_from_data
from langflow.api.v1 import endpoints
from langflow.services.tars.actor import TARS_USER_VARIABLE
from langflow.services.tars.identity import apply_trigger_owner, trusted_request_variables
from langflow.services.triggers.constants import FAMILY_TRIGGER_LISTENER, FAMILY_TRIGGER_PUSH
from lfx.graph.graph.base import Graph

from tests.unit.api.v1.test_tars_sso import SECRET
from tests.unit.api.v1.test_tars_tools import (
    add_flow,
    api_key_for,
    chat_flow_data,
    default_folder,
    enter_workflow,
    system_user,
)

TARS_HEADER = "x-langflow-global-var-tars_user_id"
ACCESS_HEADER = "x-langflow-global-var-tars_access_mode"
FLOW_ID = "c54f9130-f2fa-4a3e-b22a-3856d946351b"


@pytest.fixture
def sso_secret(monkeypatch):
    from langflow.services.tars.ticket import TICKET_SECRET_ENV

    monkeypatch.setenv(TICKET_SECRET_ENV, SECRET)


@pytest.fixture
async def alice(client: AsyncClient, sso_secret) -> UUID:  # noqa: ARG001
    """A Langflow account linked to pwc_tars user ``tars-alice``."""
    return await enter_workflow(client, "tars-alice", "alice")


def request_variables(graph: Graph) -> dict:
    return dict(graph.context.get("request_variables") or {})


def empty_graph() -> Graph:
    return Graph.from_payload(chat_flow_data(), FLOW_ID, "x", None)


# --- A run a trigger started acts as the account it executes as ---


@pytest.mark.parametrize("family", [FAMILY_TRIGGER_PUSH, FAMILY_TRIGGER_LISTENER])
async def test_a_triggered_run_acts_as_the_pwc_tars_user_of_its_account(alice, family):
    graph = empty_graph()

    await apply_trigger_owner(graph, alice, execution_principal_for(family, user_id=alice, job_owner_id=alice))

    assert request_variables(graph)[TARS_USER_VARIABLE] == "tars-alice"


async def test_a_run_nobody_triggered_is_given_no_identity(alice):
    graph = empty_graph()

    await apply_trigger_owner(graph, alice, execution_principal_for("workflow_v2", user_id=alice))
    await apply_trigger_owner(graph, alice, None)

    assert TARS_USER_VARIABLE not in request_variables(graph)


async def test_a_triggered_run_keeps_the_user_it_already_names(alice):
    graph = empty_graph()
    graph.context = {"request_variables": {TARS_USER_VARIABLE: "tars-chatter", "OTHER": "kept"}}

    await apply_trigger_owner(graph, alice, execution_principal_for(FAMILY_TRIGGER_PUSH, user_id=alice))

    assert request_variables(graph) == {TARS_USER_VARIABLE: "tars-chatter", "OTHER": "kept"}


async def test_a_triggered_run_of_an_unlinked_account_has_no_pwc_tars_user(client):  # noqa: ARG001
    system = await system_user()
    graph = empty_graph()

    await apply_trigger_owner(graph, system.id, execution_principal_for(FAMILY_TRIGGER_PUSH, user_id=system.id))
    await apply_trigger_owner(graph, "not-a-uuid", execution_principal_for(FAMILY_TRIGGER_PUSH, user_id=uuid4()))

    assert TARS_USER_VARIABLE not in request_variables(graph)


async def test_building_a_flow_for_a_trigger_carries_its_owner(alice):
    graph = await build_graph_from_data(
        FLOW_ID,
        chat_flow_data(),
        user_id=str(alice),
        flow_name="x",
        execution_principal=execution_principal_for(FAMILY_TRIGGER_PUSH, user_id=alice, job_owner_id=alice),
    )

    assert request_variables(graph)[TARS_USER_VARIABLE] == "tars-alice"


# --- Only the system account may say which pwc_tars user a run is for ---


async def test_the_system_account_names_whoever_is_chatting(client):  # noqa: ARG001
    system = await system_user()
    sent = {TARS_USER_VARIABLE: "tars-bob", "TARS_ACCESS_MODE": "domain", "OTHER": "kept"}

    assert await trusted_request_variables(sent, system.id) == sent


async def test_another_caller_cannot_name_someone_else(alice):
    sent = {TARS_USER_VARIABLE: "tars-bob", "TARS_ACCESS_MODE": "domain", "tars_user_id": "tars-bob", "OTHER": "kept"}

    assert await trusted_request_variables(sent, alice) == {"OTHER": "kept"}
    assert await trusted_request_variables(sent, None) == {"OTHER": "kept"}
    assert await trusted_request_variables(sent, "not-a-uuid") == {"OTHER": "kept"}


async def test_a_caller_may_name_the_pwc_tars_user_they_are(alice):
    sent = {TARS_USER_VARIABLE: "tars-alice", "TARS_ACCESS_MODE": "domain"}

    assert await trusted_request_variables(sent, alice) == {TARS_USER_VARIABLE: "tars-alice"}


async def test_variables_that_are_not_pwc_tars_ones_pass_through(client):  # noqa: ARG001
    assert await trusted_request_variables({"API-KEY": "x"}, uuid4()) == {"API-KEY": "x"}
    assert await trusted_request_variables(None, uuid4()) == {}


# --- The run route applies it to what a request sends ---


@pytest.fixture
def run_contexts(monkeypatch) -> list:
    """The ``context`` each run the route starts is given, with the run itself left to happen."""
    seen: list = []
    run = endpoints.simple_run_flow

    async def recording(*args, **kwargs):
        seen.append(kwargs.get("context"))
        return await run(*args, **kwargs)

    monkeypatch.setattr(endpoints, "simple_run_flow", recording)
    return seen


def sent_variables(contexts: list) -> dict:
    assert len(contexts) == 1
    return dict((contexts[0] or {}).get("request_variables") or {})


async def test_running_a_flow_with_your_own_key_cannot_borrow_another_user(client, alice, run_contexts):
    flow = await add_flow(alice, await default_folder(alice), "mine")

    response = await client.post(
        f"api/v1/run/{flow.id}",
        headers={"x-api-key": await api_key_for(alice), TARS_HEADER: "tars-bob", ACCESS_HEADER: "domain"},
        json={"input_value": "hi"},
    )

    assert response.status_code == 200, response.text
    assert sent_variables(run_contexts) == {}


async def test_running_a_flow_with_the_system_key_names_the_chatter(client, run_contexts):
    system = await system_user()
    flow = await add_flow(system.id, await default_folder(system.id), "shared")

    response = await client.post(
        f"api/v1/run/{flow.id}",
        headers={"x-api-key": await api_key_for(system.id), TARS_HEADER: "tars-bob", ACCESS_HEADER: "domain"},
        json={"input_value": "hi"},
    )

    assert response.status_code == 200, response.text
    assert sent_variables(run_contexts) == {TARS_USER_VARIABLE: "tars-bob", "TARS_ACCESS_MODE": "domain"}


async def test_a_request_body_cannot_name_another_user_either(client, alice, run_contexts):
    flow = await add_flow(alice, await default_folder(alice), "mine")

    response = await client.post(
        f"api/v1/run/{flow.id}",
        headers={"x-api-key": await api_key_for(alice)},
        json={
            "input_request": {"input_value": "hi"},
            "context": {"request_variables": {TARS_USER_VARIABLE: "tars-bob", "OTHER": "kept"}},
        },
    )

    assert response.status_code == 200, response.text
    assert sent_variables(run_contexts) == {"OTHER": "kept"}


async def test_the_workflow_api_drops_a_borrowed_user_from_its_globals(client, alice, monkeypatch):
    from langflow.api.v2 import workflow_execution

    flow = await add_flow(alice, await default_folder(alice), "mine")
    seen: list = []
    run = workflow_execution.run_graph_internal

    async def recording(*args, **kwargs):
        seen.append(dict(kwargs["graph"].context.get("request_variables") or {}))
        return await run(*args, **kwargs)

    monkeypatch.setattr(workflow_execution, "run_graph_internal", recording)

    response = await client.post(
        "api/v2/workflows",
        headers={"x-api-key": await api_key_for(alice)},
        json={
            "flow_id": str(flow.id),
            "mode": "sync",
            "input_value": "hi",
            "globals": {TARS_USER_VARIABLE: "tars-bob", "OTHER": "kept"},
        },
    )

    assert response.status_code == 200, response.text
    assert seen == [{"OTHER": "kept"}]
