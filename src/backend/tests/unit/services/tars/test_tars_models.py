"""TARS as the unified model provider: pickers list what pwc_tars allows, runs act for the chatter."""

from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING
from uuid import uuid4

import httpx
import pytest
import respx
from fastapi import status
from langflow.schema.message import Message
from langflow.services.database.models.auth import SSOUserProfile
from langflow.services.database.models.flow.model import Flow
from langflow.services.deps import session_scope
from langflow.services.tars import models as tars_models
from langflow.services.tars.actor import bind_actor, encode_actor
from langflow.services.tars.models import (
    BASE_URL_ENV,
    LANGUAGE_MODELS_ONLY_ENV,
    PROVIDER,
    SERVICE_KEY_ENV,
    TarsChatModel,
    TarsEmbeddings,
    TarsUsageReporter,
    chatting_tars_id,
    fetch_live_tars_models,
    register_tars_model_provider,
)
from langflow.services.tars.regroup import regroup_saved_flows, regroup_selections
from langflow.services.tars.ticket import TARS_PROVIDER, TICKET_SECRET_ENV
from lfx.base.models.provider_registry import is_registered, resolve_provider_id, unregister_provider
from lfx.base.models.unified_models import get_llm
from lfx.components.input_output import ChatInput, ChatOutput
from lfx.graph.graph.base import Graph
from lfx.memory.flow_context import (
    reset_current_message_executor_id,
    reset_current_request_variables,
    set_current_message_executor_id,
    set_current_request_variables,
)
from lfx.services.model_provider_policy import (
    ModelProviderPolicyContext,
    ModelProviderPolicyError,
    ModelProviderPolicyPurpose,
    ModelProviderPolicySnapshot,
    language_model_provider_lock,
    lock_language_models_to,
    resolve_model_provider_policy,
)

if TYPE_CHECKING:
    from httpx import AsyncClient

TARS_URL = "http://tars.test:5000"
MODELS_URL = f"{TARS_URL}/api/langflow-service/models"
SERVICE_KEY = "svc-key"  # pragma: allowlist secret
SECRET = "tars-models-test-secret-0123456789abcdef"  # noqa: S105 # pragma: allowlist secret
GATEWAY_URL = f"{TARS_URL}/api/langflow-service/gateway"
USAGE_URL = f"{TARS_URL}/api/langflow-service/usage"
EMBEDDING_MODELS_URL = f"{TARS_URL}/api/langflow-service/embedding-models"
TARS_EMBEDDING_MODELS = [
    {"name": "text-embedding-3-small", "display_name": "OpenAI small", "dimensions": 1536},
    {"name": "gemini-embedding-001", "display_name": "Gemini", "dimensions": 3072},
]
LITELLM_URL = "http://litellm.test:4000"
LITELLM_KEY = "sk-shared"  # pragma: allowlist secret
TARS_MODELS = [
    {"name": "gpt-5.4-mini", "display_name": "GPT mini", "tool_calling": True, "max_output_tokens": 16384},
    {"name": "gemma3", "display_name": "gemma3", "tool_calling": True},
]
# What the gateway tests list: one more model, which LiteLLM says takes no temperature.
GATEWAY_MODELS = [
    *TARS_MODELS,
    {"name": "gemini-3.6-flash", "display_name": "Gemini", "tool_calling": True},
    {"name": "qwen3", "display_name": "Qwen", "tool_calling": True},
]
LITELLM_MODEL_INFO = [
    {
        "model_name": "gemma3",
        "litellm_params": {"model": "hosted_vllm/gemma3"},
        "model_info": {"supported_openai_params": ["temperature", "top_p", "max_tokens"]},
    },
    {
        "model_name": "gemini-3.6-flash",
        "model_info": {"litellm_provider": "gemini", "supported_openai_params": ["max_tokens", "tools"]},
    },
    {"model_name": "gpt-5.4-mini", "model_info": {"litellm_provider": "openai"}},
    {"model_name": "deepseek-flash", "model_info": {"litellm_provider": "deepseek"}},
    {"model_name": "grok-9", "model_info": {"litellm_provider": "some_new_provider"}},
]


@pytest.fixture
def tars_env(monkeypatch):
    monkeypatch.setenv(SERVICE_KEY_ENV, SERVICE_KEY)
    monkeypatch.setenv(BASE_URL_ENV, f"{TARS_URL}/")
    monkeypatch.setenv(TICKET_SECRET_ENV, SECRET)
    tars_models.clear_model_list_cache()
    yield
    tars_models.clear_model_list_cache()
    # The test app's create_app registers TARS (and locks language models) while these are set.
    tars_models.unregister_tars_model_providers()
    unregister_provider(PROVIDER)
    lock_language_models_to(None)


@pytest.fixture
def tars_provider(tars_env):  # noqa: ARG001
    unregister_provider(PROVIDER)
    # No maker groups: their own tests register them against a gateway.
    assert register_tars_model_provider(vendors=list)


@pytest.fixture
def pwc_tars():
    with respx.mock(assert_all_called=False) as router:
        route = router.get(MODELS_URL).mock(
            return_value=httpx.Response(200, json={"success": True, "data": {"models": TARS_MODELS}})
        )
        yield route


@pytest.fixture
def gateway():
    """pwc_tars hands out the LiteLLM gateway; yields the respx router for further routes."""
    router = respx.mock(assert_all_called=False)
    with router:
        router.get(MODELS_URL).mock(
            return_value=httpx.Response(200, json={"success": True, "data": {"models": GATEWAY_MODELS}})
        )
        router.get(EMBEDDING_MODELS_URL).mock(
            return_value=httpx.Response(200, json={"success": True, "data": {"models": TARS_EMBEDDING_MODELS}})
        )
        router.get(f"{LITELLM_URL}/model/info").mock(
            return_value=httpx.Response(200, json={"data": LITELLM_MODEL_INFO})
        )
        router.get(GATEWAY_URL).mock(
            return_value=httpx.Response(
                200, json={"success": True, "data": {"base_url": LITELLM_URL, "api_key": LITELLM_KEY}}
            )
        )
        yield router


@pytest.fixture
def chatting_carol():
    variables = set_current_request_variables({"TARS_USER_ID": "carol"})
    yield
    reset_current_request_variables(variables)


@pytest.fixture
async def linked_user(active_user):
    """``active_user`` signed in through TARS as pwc_tars user ``amy``."""
    async with session_scope() as db:
        db.add(SSOUserProfile(user_id=active_user.id, sso_provider=TARS_PROVIDER, sso_user_id="amy"))
    return active_user


def _tars_only(user_id) -> ModelProviderPolicySnapshot:
    candidates = frozenset({resolve_provider_id(PROVIDER), "openai", "anthropic"})
    return ModelProviderPolicySnapshot(
        context=ModelProviderPolicyContext(user_id=user_id),
        purpose=ModelProviderPolicyPurpose.USE,
        candidate_provider_ids=candidates,
        allowed_provider_ids=frozenset({"tars"}),
    )


def test_not_registered_without_a_service_key(monkeypatch):
    monkeypatch.delenv(SERVICE_KEY_ENV, raising=False)
    registered = []

    assert register_tars_model_provider(registered.append) is False
    assert registered == []


@pytest.mark.usefixtures("tars_provider")
def test_registered_as_a_keyless_live_provider():
    assert is_registered(PROVIDER)
    assert resolve_provider_id(PROVIDER) == "tars"


@pytest.mark.usefixtures("tars_env")
async def test_discovery_lists_what_pwc_tars_allows_the_linked_user(linked_user, pwc_tars):
    rows = fetch_live_tars_models(linked_user.id, "llm")

    assert [row["name"] for row in rows] == ["gpt-5.4-mini", "gemma3"]
    assert all(row["provider"] == PROVIDER and row["default"] and row["tool_calling"] for row in rows)
    request = pwc_tars.calls.last.request
    assert request.headers["X-TARS-User-Id"] == "amy"
    assert request.headers["X-TARS-Service-Key"] == SERVICE_KEY


@pytest.mark.usefixtures("tars_env")
async def test_discovery_is_cached_per_person(linked_user, pwc_tars):
    fetch_live_tars_models(linked_user.id, "llm")
    fetch_live_tars_models(linked_user.id, "llm")

    assert pwc_tars.call_count == 1


@pytest.mark.usefixtures("tars_env")
async def test_discovery_offers_nothing_for_embeddings_or_unlinked_accounts(active_user, pwc_tars):
    assert fetch_live_tars_models(active_user.id, "embeddings") == []
    assert fetch_live_tars_models(active_user.id, "llm") == []
    assert fetch_live_tars_models(None, "llm") == []
    assert pwc_tars.call_count == 0


@pytest.mark.usefixtures("tars_env")
async def test_discovery_follows_the_operator_an_actor_cookie_names(active_user, pwc_tars):
    with bind_actor(encode_actor("bob", str(active_user.id), 3600, SECRET)):
        fetch_live_tars_models(active_user.id, "llm")

    assert pwc_tars.calls.last.request.headers["X-TARS-User-Id"] == "bob"


@pytest.mark.usefixtures("tars_env")
async def test_discovery_degrades_to_no_models_when_pwc_tars_fails(linked_user):
    with respx.mock() as router:
        router.get(MODELS_URL).mock(return_value=httpx.Response(503))
        assert fetch_live_tars_models(linked_user.id, "llm") == []


@pytest.mark.usefixtures("tars_env")
async def test_a_run_acts_for_the_chatter_over_the_executing_account(linked_user):
    executor = set_current_message_executor_id(linked_user.id)
    try:
        # The executing account is linked to amy...
        assert chatting_tars_id() == "amy"
        # ...but the run carries the person chatting (LibreChat's MCP header), who wins.
        variables = set_current_request_variables({"TARS_USER_ID": "carol"})
        try:
            assert chatting_tars_id() == "carol"
        finally:
            reset_current_request_variables(variables)
    finally:
        reset_current_message_executor_id(executor)


@pytest.mark.usefixtures("tars_provider")
def test_get_llm_relays_through_pwc_tars_when_it_cannot_list_models():
    variables = set_current_request_variables({"TARS_USER_ID": "carol"})
    try:
        llm = get_llm(
            [{"name": "gemma3", "provider": PROVIDER, "metadata": {}}],
            user_id=None,
            temperature=0.2,
            stream=True,
            provider_policy=_tars_only(None),
        )
    finally:
        reset_current_request_variables(variables)

    assert isinstance(llm, TarsChatModel)
    assert llm.model_name == "gemma3"
    assert llm.openai_api_base == f"{TARS_URL}/api/langflow-service/v1"
    assert llm.default_headers == {"X-TARS-Service-Key": SERVICE_KEY, "X-TARS-User-Id": "carol"}
    assert llm.streaming is True
    assert llm.stream_usage is True


@pytest.mark.usefixtures("tars_provider")
def test_a_tars_only_policy_refuses_other_providers():
    with pytest.raises(ModelProviderPolicyError):
        get_llm(
            [{"name": "gpt-4o", "provider": "OpenAI", "metadata": {}}],
            user_id=None,
            api_key="sk-test",  # pragma: allowlist secret
            provider_policy=_tars_only(None),
        )


def test_the_client_needs_the_service_key(monkeypatch):
    monkeypatch.delenv(SERVICE_KEY_ENV, raising=False)

    with pytest.raises(ValueError, match=SERVICE_KEY_ENV):
        TarsChatModel(model="gemma3", api_key="EMPTY")  # pragma: allowlist secret


@pytest.mark.usefixtures("tars_provider", "pwc_tars")
async def test_language_model_options_list_tars_models(client: AsyncClient, linked_user, logged_in_headers):
    assert linked_user is not None
    response = await client.get("api/v1/model_options/language", headers=logged_in_headers)

    assert response.status_code == status.HTTP_200_OK
    tars_options = [option["name"] for option in response.json() if option["provider"] == PROVIDER]
    assert tars_options == ["gpt-5.4-mini", "gemma3"]


@pytest.mark.usefixtures("tars_provider", "pwc_tars")
async def test_an_unlinked_account_sees_no_tars_models(client: AsyncClient, logged_in_headers):
    response = await client.get("api/v1/model_options/language", headers=logged_in_headers)

    assert response.status_code == status.HTTP_200_OK
    assert [option for option in response.json() if option["provider"] == PROVIDER] == []


class _ChatterProbe(ChatInput):
    """Reports who a model client built inside this component would act for."""

    name = "ChatterProbe"

    async def message_response(self) -> Message:
        return Message(text=chatting_tars_id() or "")


async def test_a_graph_run_exposes_its_chatter_to_components(client):  # noqa: ARG001
    probe = _ChatterProbe(_id="probe")
    chat_output = ChatOutput(_id="chat_output")
    chat_output.set(input_value=probe.message_response)
    graph = Graph(probe, chat_output, flow_id=str(uuid4()), user_id=str(uuid4()))
    graph.context = {"request_variables": {"TARS_USER_ID": "carol"}}

    async for _ in graph.async_start():
        pass

    assert probe.get_output_by_method(probe.message_response).value.text == "carol"
    # Outside the run nothing is bound.
    assert chatting_tars_id() is None


# --- Language models come from TARS alone; embeddings keep their providers ---


@pytest.mark.usefixtures("tars_provider")
def test_registration_locks_language_models_to_tars():
    assert language_model_provider_lock() == frozenset({"tars"})


def test_the_lock_can_be_lifted(tars_env, monkeypatch):  # noqa: ARG001
    monkeypatch.setenv(LANGUAGE_MODELS_ONLY_ENV, "false")
    unregister_provider(PROVIDER)

    assert register_tars_model_provider()
    assert language_model_provider_lock() is None


@pytest.mark.usefixtures("client", "tars_provider")
def test_runs_refuse_language_models_of_other_providers():
    with pytest.raises(ModelProviderPolicyError):
        get_llm(
            [{"name": "gpt-4o", "provider": "OpenAI", "metadata": {}}],
            user_id=None,
            api_key="sk-test",  # pragma: allowlist secret
        )
    snapshot = resolve_model_provider_policy(
        user_id=None,
        providers=["OpenAI", "Anthropic", PROVIDER],
        purpose=ModelProviderPolicyPurpose.USE,
    )
    assert snapshot.allows_model("OpenAI", "text-embedding-3-small", model_type="embeddings")
    assert not snapshot.allows("Anthropic")


@pytest.mark.usefixtures("tars_provider", "pwc_tars")
async def test_model_catalog_keeps_only_embeddings_of_other_providers(
    client: AsyncClient, linked_user, logged_in_headers
):
    assert linked_user is not None
    catalog = await client.get("api/v1/models", headers=logged_in_headers)
    providers = await client.get("api/v1/models/providers", headers=logged_in_headers)
    enabled = await client.get("api/v1/models/enabled_models", headers=logged_in_headers)

    assert catalog.status_code == status.HTTP_200_OK
    groups = {group["provider"]: group for group in catalog.json()}
    assert "Anthropic" not in groups
    assert {model["model_name"] for model in groups[PROVIDER]["models"]} == {"gpt-5.4-mini", "gemma3"}
    openai_types = {(model.get("metadata") or {}).get("model_type") or "llm" for model in groups["OpenAI"]["models"]}
    assert openai_types == {"embeddings"}

    assert providers.status_code == status.HTTP_200_OK
    assert "Anthropic" not in providers.json()
    assert {"OpenAI", PROVIDER} <= set(providers.json())

    assert enabled.status_code == status.HTTP_200_OK
    openai_enabled = enabled.json()["enabled_models_by_type"].get("OpenAI", {})
    assert "llm" not in openai_enabled


# --- the LiteLLM gateway ---------------------------------------------------------------------


@pytest.mark.usefixtures("tars_provider", "chatting_carol")
def test_a_listed_model_is_called_on_the_gateway(gateway):  # noqa: ARG001
    llm = get_llm(
        [{"name": "gemma3", "provider": PROVIDER, "metadata": {}}],
        user_id=None,
        stream=True,
        provider_policy=_tars_only(None),
    )

    assert isinstance(llm, TarsChatModel)
    assert llm.openai_api_base == f"{LITELLM_URL}/v1"
    assert llm.openai_api_key.get_secret_value() == LITELLM_KEY
    assert llm.default_headers == {"x-litellm-customer-id": "carol", "x-litellm-tags": "app=langflow"}
    assert llm.stream_usage is True
    [reporter] = [c for c in llm.callbacks if isinstance(c, TarsUsageReporter)]
    assert (reporter.tars_id, reporter.model) == ("carol", "gemma3")


@pytest.mark.usefixtures("tars_env", "chatting_carol")
def test_the_gateway_call_asks_for_reasoning_and_stays_under_the_output_limit(gateway):  # noqa: ARG001
    llm = TarsChatModel(model="gpt-5.4-mini", max_tokens=99999, reasoning_effort="high")

    assert llm.max_tokens == 16384
    assert llm.default_headers["x-tars-reasoning-effort"] == "high"


@pytest.mark.usefixtures("tars_env", "chatting_carol")
def test_sampling_settings_litellm_says_the_model_does_not_take_are_left_out(gateway):  # noqa: ARG001
    llm = TarsChatModel(model="gemini-3.6-flash", temperature=0.1, top_p=0.9)
    assert (llm.temperature, llm.top_p) == (None, None)
    # A model that takes them keeps them; one LiteLLM gives no list for (qwen3 here) keeps everything.
    assert TarsChatModel(model="gemma3", temperature=0.1).temperature == 0.1
    assert TarsChatModel(model="qwen3", temperature=0.1).temperature == 0.1


@pytest.mark.usefixtures("tars_env", "chatting_carol")
def test_without_litellm_model_info_every_setting_is_sent(gateway):
    gateway.get(f"{LITELLM_URL}/model/info").mock(return_value=httpx.Response(500))

    assert TarsChatModel(model="gemini-3.6-flash", temperature=0.1).temperature == 0.1


@pytest.mark.usefixtures("tars_env", "chatting_carol")
def test_a_model_off_the_list_goes_to_pwc_tars_which_refuses_it(gateway):  # noqa: ARG001
    llm = TarsChatModel(model="claude-sonnet")

    assert llm.openai_api_base == f"{TARS_URL}/api/langflow-service/v1"
    assert llm.default_headers == {"X-TARS-Service-Key": SERVICE_KEY, "X-TARS-User-Id": "carol"}
    assert not any(isinstance(c, TarsUsageReporter) for c in llm.callbacks or [])


@pytest.mark.usefixtures("tars_env", "chatting_carol")
@pytest.mark.parametrize("status_code", [404, 503])
def test_without_a_gateway_from_pwc_tars_the_call_is_relayed(gateway, status_code):
    gateway.get(GATEWAY_URL).mock(return_value=httpx.Response(status_code, json={"success": False}))

    llm = TarsChatModel(model="gemma3")

    assert llm.openai_api_base == f"{TARS_URL}/api/langflow-service/v1"


@pytest.mark.usefixtures("tars_env")
def test_a_run_naming_nobody_is_relayed(gateway):  # noqa: ARG001
    llm = TarsChatModel(model="gemma3")

    assert llm.openai_api_base == f"{TARS_URL}/api/langflow-service/v1"
    assert llm.default_headers == {"X-TARS-Service-Key": SERVICE_KEY}


@pytest.mark.usefixtures("tars_env", "chatting_carol")
def test_a_gateway_call_reports_its_usage_to_pwc_tars(gateway):
    completion = gateway.post(f"{LITELLM_URL}/v1/chat/completions").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "chatcmpl-1",
                "object": "chat.completion",
                "created": 0,
                "model": "gemma3",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 5, "total_tokens": 17},
            },
        )
    )
    reported = gateway.post(USAGE_URL).mock(return_value=httpx.Response(200, json={"success": True}))

    assert TarsChatModel(model="gemma3").invoke("hello").content == "hi"

    sent = completion.calls.last.request
    assert sent.headers["authorization"] == f"Bearer {LITELLM_KEY}"
    assert sent.headers["x-litellm-customer-id"] == "carol"
    deadline = time.monotonic() + 5
    while not reported.called and time.monotonic() < deadline:
        time.sleep(0.02)
    report = reported.calls.last.request
    assert report.headers["X-TARS-Service-Key"] == SERVICE_KEY
    assert report.headers["X-TARS-User-Id"] == "carol"
    body = json.loads(report.content)
    assert (body["model"], body["prompt_tokens"], body["completion_tokens"]) == ("gemma3", 12, 5)
    assert body["request_id"]


def test_usage_is_read_from_the_message_or_the_provider_summary():
    from langchain_core.messages import AIMessage
    from langchain_core.outputs import ChatGeneration, LLMResult

    message = AIMessage(content="x", usage_metadata={"input_tokens": 3, "output_tokens": 4, "total_tokens": 7})
    assert tars_models._token_usage(LLMResult(generations=[[ChatGeneration(message=message)]])) == (3, 4)
    summary = LLMResult(
        generations=[[ChatGeneration(message=AIMessage(content="x"))]],
        llm_output={"token_usage": {"prompt_tokens": 8, "completion_tokens": 2}},
    )
    assert tars_models._token_usage(summary) == (8, 2)


def test_a_failed_report_is_logged_not_raised(tars_env):  # noqa: ARG001
    with respx.mock() as router:
        router.post(USAGE_URL).mock(return_value=httpx.Response(500))
        tars_models.report_usage("carol", "gemma3", 1, 1, "run-1")


# --- embedding models on the gateway -----------------------------------------------------------


@pytest.mark.usefixtures("tars_env")
async def test_discovery_lists_the_gateway_embedding_models(linked_user, gateway):  # noqa: ARG001
    rows = fetch_live_tars_models(linked_user.id, "embeddings")

    assert [(row["name"], row["model_type"]) for row in rows] == [
        ("text-embedding-3-small", "embeddings"),
        ("gemini-embedding-001", "embeddings"),
    ]


@pytest.mark.usefixtures("tars_provider", "chatting_carol")
def test_get_embeddings_builds_a_gateway_client(gateway):  # noqa: ARG001
    from lfx.base.models.unified_models import get_embeddings

    wrapped = get_embeddings(
        [{"name": "gemini-embedding-001", "provider": PROVIDER, "metadata": {}}],
        user_id=None,
        dimensions=768,
    )

    embeddings = wrapped.embeddings
    assert isinstance(embeddings, TarsEmbeddings)
    assert embeddings.openai_api_base == f"{LITELLM_URL}/v1"
    assert embeddings.openai_api_key.get_secret_value() == LITELLM_KEY
    assert embeddings.default_headers == {"x-litellm-customer-id": "carol", "x-litellm-tags": "app=langflow"}
    assert embeddings.dimensions == 768
    # Gemini takes strings; only OpenAI's own models take LangChain's token arrays.
    assert embeddings.check_embedding_ctx_length is False
    assert TarsEmbeddings(model="text-embedding-3-small").check_embedding_ctx_length is True


@pytest.mark.usefixtures("tars_env", "chatting_carol")
def test_an_embedding_request_reports_its_usage_to_pwc_tars(gateway):
    embedded = gateway.post(f"{LITELLM_URL}/v1/embeddings").mock(
        return_value=httpx.Response(
            200,
            json={
                "object": "list",
                "model": "gemini-embedding-001",
                "data": [
                    {"object": "embedding", "index": 0, "embedding": [0.1, 0.2]},
                    {"object": "embedding", "index": 1, "embedding": [0.3, 0.4]},
                ],
                "usage": {"prompt_tokens": 9, "total_tokens": 9},
            },
        )
    )
    reported = gateway.post(USAGE_URL).mock(return_value=httpx.Response(200, json={"success": True}))

    vectors = TarsEmbeddings(model="gemini-embedding-001").embed_documents(["hello", "world"])

    assert vectors == [[0.1, 0.2], [0.3, 0.4]]
    sent = embedded.calls.last.request
    assert sent.headers["authorization"] == f"Bearer {LITELLM_KEY}"
    body = json.loads(sent.content)
    assert body["input"] == ["hello", "world"]
    # Floats, not the client's default base64, which the gateway refuses for Gemini.
    assert body["encoding_format"] == "float"
    deadline = time.monotonic() + 5
    while not reported.called and time.monotonic() < deadline:
        time.sleep(0.02)
    report = reported.calls.last.request
    assert report.headers["X-TARS-User-Id"] == "carol"
    assert json.loads(report.content) == {
        "kind": "embedding",
        "model": "gemini-embedding-001",
        "input_tokens": 9,
        "text_count": 2,
    }


@pytest.mark.usefixtures("tars_env")
def test_embeddings_need_the_person_the_flow_runs_for(gateway):  # noqa: ARG001
    with pytest.raises(ValueError, match="TARS user"):
        TarsEmbeddings(model="gemini-embedding-001")


@pytest.mark.usefixtures("tars_env", "chatting_carol")
def test_embeddings_need_the_gateway(gateway):
    gateway.get(GATEWAY_URL).mock(return_value=httpx.Response(503, json={"success": False}))

    with pytest.raises(ValueError, match="no LiteLLM gateway"):
        TarsEmbeddings(model="gemini-embedding-001")


# --- maker groups: TARS · OpenAI, TARS · DeepSeek, ... -----------------------------------------


def test_makers_follow_litellms_providers():
    assert tars_models.vendor_of("azure").provider == "TARS · OpenAI"
    assert tars_models.vendor_of("vertex_ai").provider == "TARS · Google"
    assert tars_models.vendor_of("deepseek").provider_id == "tars-deepseek"
    unknown = tars_models.vendor_of("Some New/Provider")
    assert (unknown.provider, unknown.provider_id, unknown.icon) == (
        "TARS · Some New/Provider",
        "tars-some-new-provider",
        "Bot",
    )


@pytest.mark.usefixtures("tars_env")
async def test_the_picker_groups_models_by_maker(linked_user, gateway):
    gateway.get(MODELS_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "success": True,
                "data": {
                    "models": [{"name": n} for n in ("gpt-5.4-mini", "gemini-3.6-flash", "deepseek-flash", "grok-9")]
                },
            },
        )
    )
    unregister_provider(PROVIDER)
    # The test app registered TARS at startup, before the gateway was mocked, and cached that.
    tars_models.clear_model_list_cache()
    assert register_tars_model_provider()

    assert all(is_registered(name) for name in ("TARS", "TARS · OpenAI", "TARS · Google", "TARS · DeepSeek"))
    assert language_model_provider_lock() >= {"tars", "tars-openai", "tars-google", "tars-deepseek"}

    def listed(provider_attr_or_fn):
        return [(row["name"], row["provider"], row["icon"]) for row in provider_attr_or_fn(linked_user.id, "llm")]

    assert listed(tars_models.discover_openai) == [("gpt-5.4-mini", "TARS · OpenAI", "OpenAI")]
    assert listed(tars_models.discover_google) == [("gemini-3.6-flash", "TARS · Google", "GoogleGenerativeAI")]
    assert listed(tars_models.discover_deepseek) == [("deepseek-flash", "TARS · DeepSeek", "DeepSeek")]
    # A maker registered at startup gets its own group too; plain TARS keeps none of these.
    assert listed(tars_models.discover_some_new_provider) == [("grok-9", "TARS · some_new_provider", "Bot")]
    assert listed(fetch_live_tars_models) == []


@pytest.mark.usefixtures("tars_env")
async def test_a_maker_new_since_startup_stays_under_plain_tars(linked_user, gateway):
    unregister_provider(PROVIDER)
    tars_models.clear_model_list_cache()
    assert register_tars_model_provider(vendors=lambda: [tars_models.vendor_of("openai")])
    gateway.get(MODELS_URL).mock(
        return_value=httpx.Response(
            200, json={"success": True, "data": {"models": [{"name": "gpt-5.4-mini"}, {"name": "deepseek-flash"}]}}
        )
    )

    assert [row["name"] for row in tars_models.discover_openai(linked_user.id, "llm")] == ["gpt-5.4-mini"]
    assert [row["name"] for row in fetch_live_tars_models(linked_user.id, "llm")] == ["deepseek-flash"]


@pytest.mark.usefixtures("tars_env", "chatting_carol")
def test_a_model_picked_under_a_maker_group_runs_on_the_gateway(gateway):  # noqa: ARG001
    unregister_provider(PROVIDER)
    # The test app registered TARS at startup, before the gateway was mocked, and cached that.
    tars_models.clear_model_list_cache()
    assert register_tars_model_provider()

    llm = get_llm(
        [{"name": "gemini-3.6-flash", "provider": "TARS · Google", "metadata": {}}],
        user_id=None,
        provider_policy=resolve_model_provider_policy(
            user_id=None, providers=["TARS · Google"], purpose=ModelProviderPolicyPurpose.USE
        ),
    )

    assert isinstance(llm, TarsChatModel)
    assert llm.openai_api_base == f"{LITELLM_URL}/v1"


@pytest.fixture
def started_before_pwc_tars(tars_env, gateway):  # noqa: ARG001
    """Langflow registered TARS while pwc_tars was down, so without the maker groups."""
    unregister_provider(PROVIDER)
    tars_models.unregister_tars_model_providers()
    lock_language_models_to(None)
    working = gateway.get(GATEWAY_URL).mock(side_effect=httpx.ConnectError("not up yet"))
    assert register_tars_model_provider()
    assert not tars_models.registered_vendors()
    return working


HANDED_OUT = httpx.Response(200, json={"success": True, "data": {"base_url": LITELLM_URL, "api_key": LITELLM_KEY}})


async def test_maker_groups_are_added_once_pwc_tars_answers(started_before_pwc_tars):
    started_before_pwc_tars.mock(side_effect=[httpx.ConnectError("not up yet"), HANDED_OUT])
    moved = []

    async def on_registered():
        moved.append(sorted(tars_models.registered_vendors()))

    await tars_models.register_maker_groups_when_readable(on_registered, first_delay=0, max_delay=0)

    assert len(moved) == 1
    assert "TARS · Google" in moved[0]
    assert is_registered("TARS · Google")
    assert language_model_provider_lock() >= {"tars", "tars-google"}
    resolve_model_provider_policy(
        user_id=None, providers=["TARS · Google"], purpose=ModelProviderPolicyPurpose.USE
    ).require("TARS · Google")


async def test_the_retry_runs_only_while_groups_are_missing_and_stops_at_shutdown(started_before_pwc_tars):
    await tars_models.start_maker_group_retry()
    task = tars_models._maker_group_retry
    assert task is not None
    await tars_models.stop_maker_group_retry()
    assert task.cancelled()

    started_before_pwc_tars.mock(return_value=HANDED_OUT)
    tars_models.clear_model_list_cache()
    assert tars_models.register_maker_groups(tars_models.gateway_vendors())
    await tars_models.start_maker_group_retry()
    assert tars_models._maker_group_retry is None


# --- moving selections saved under plain TARS to the maker groups ------------------------------


def _model_input(*entries) -> dict:
    return {"_input_type": "ModelInput", "value": list(entries)}


def _selection(name: str, provider: str = "TARS", icon: str = "Bot") -> dict:
    return {"name": name, "provider": provider, "icon": icon, "metadata": {"model_class": "TarsChatModel"}}


def test_a_saved_tars_selection_moves_to_its_makers_group():
    groups = {"gpt-5.4-mini": tars_models.vendor_of("openai")}
    data = {"nodes": [{"data": {"node": {"template": {"model": _model_input(_selection("gpt-5.4-mini"))}}}}]}

    moved, changed = regroup_selections(data, groups)

    assert changed
    entry = moved["nodes"][0]["data"]["node"]["template"]["model"]["value"][0]
    assert entry == {**_selection("gpt-5.4-mini"), "provider": "TARS · OpenAI", "icon": "OpenAI"}
    # The flow it came from is left as it was.
    assert data["nodes"][0]["data"]["node"]["template"]["model"]["value"][0]["provider"] == "TARS"


def test_selections_with_nowhere_to_go_are_left_as_they_are():
    groups = {"gpt-5.4-mini": tars_models.vendor_of("openai")}
    data = {
        "a": _model_input(_selection("gemma3")),  # LiteLLM names no maker group for it
        "b": _model_input(_selection("gpt-5.4-mini", "TARS · OpenAI", "OpenAI")),  # already moved
        "c": _model_input({"name": "gpt-5.4-mini", "provider": "OpenAI"}),  # not a TARS selection
        "d": {"_input_type": "StrInput", "value": [_selection("gpt-5.4-mini")]},  # not a model input
    }

    moved, changed = regroup_selections(data, groups)

    assert not changed
    assert moved is data


@pytest.mark.usefixtures("tars_env")
async def test_saved_flows_move_to_the_maker_groups_once(active_user, gateway):  # noqa: ARG001
    unregister_provider(PROVIDER)
    tars_models.clear_model_list_cache()
    assert register_tars_model_provider()
    selections = [_selection(name) for name in ("gemini-3.6-flash", "gemma3", "qwen3")]
    data = {"nodes": [{"template": {"model": _model_input(*selections)}}]}
    async with session_scope() as db:
        flow = Flow(name="saved before the groups", data=data, user_id=active_user.id)
        db.add(flow)
        await db.flush()
        flow_id = flow.id

    assert await regroup_saved_flows() == 1
    assert await regroup_saved_flows() == 0

    async with session_scope() as db:
        saved = await db.get(Flow, flow_id)
        selection = saved.data["nodes"][0]["template"]["model"]["value"]
    assert [(entry["name"], entry["provider"]) for entry in selection] == [
        ("gemini-3.6-flash", "TARS · Google"),
        ("gemma3", "TARS · vLLM"),
        ("qwen3", "TARS"),  # LiteLLM names no maker for it
    ]


@pytest.mark.usefixtures("tars_env")
async def test_saved_flows_wait_while_no_maker_group_is_registered(active_user, gateway):  # noqa: ARG001
    unregister_provider(PROVIDER)
    tars_models.unregister_tars_model_providers()
    data = {"model": _model_input(_selection("gemini-3.6-flash"))}
    async with session_scope() as db:
        db.add(Flow(name="saved before the groups", data=data, user_id=active_user.id))

    assert await regroup_saved_flows() == 0
