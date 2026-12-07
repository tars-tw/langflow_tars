"""pwc_tars as Langflow's model provider, its models called on the LiteLLM gateway.

The unified model picker (Language Model, Agent) lists the chat models pwc_tars lets the
person use (``model_profile``, pwc_tars's mirror of LiteLLM's model list, filtered by the
person's model permissions). A run calls a listed model on the LiteLLM gateway itself, as
LibreChat does: the gateway's address and shared key come from pwc_tars
(``/api/langflow-service/gateway``, so they live in pwc_tars's sys_config alone), the
person rides as ``x-litellm-customer-id`` and the call is tagged ``app=langflow``. Each
call's token usage goes back to pwc_tars (``/api/langflow-service/usage``) for the
person's quota and token reports, which LiteLLM's spend log does not feed.

The picker groups the models by who makes them, as LibreChat's model menu does: one provider per
maker on the gateway at startup (``TARS · OpenAI``, ``TARS · Google``, ``TARS · DeepSeek``, ...),
the maker read off LiteLLM's ``litellm_provider``. Plain ``TARS`` stays registered for flows saved
before the groups and lists only what no group does (everything while LiteLLM cannot be read); a
maker new since startup is listed there until Langflow restarts. When startup could not read the
gateway, the groups are retried in the background. Every one builds the same clients.

Embedding models come from the same providers: the ones the gateway serves
(``/api/langflow-service/embedding-models``), embedded on the gateway with the same headers,
each request's usage reported as ``kind: "embedding"`` (pwc_tars's embedding log, outside the
chat quota). There is no relay for embeddings: a run naming nobody, or a pwc_tars that cannot
hand out the gateway, fails with a message saying so.

A model that is not on the person's list, a run that names nobody, or a pwc_tars that
cannot hand out the gateway (unconfigured, or older than the direct path) falls back to
pwc_tars's relay, ``/api/langflow-service/v1/chat/completions``, which refuses or serves
the call as it always has.

Who a call is for:

* the picker (editing a flow) lists the models of the pwc_tars user the editor's account is
  linked to, or the operator an actor cookie names;
* a run is checked against the person chatting: the run's ``TARS_USER_ID`` request
  variable (LibreChat's MCP header, or the canvas operator), else the pwc_tars user the
  executing account is linked to. pwc_tars refuses a call that names nobody.

Once registered, language models come from TARS alone (``TARS_LANGUAGE_MODELS_ONLY=false``
lifts that); embedding models keep their own providers.
"""

from __future__ import annotations

import asyncio
import os
import re
import threading
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from uuid import UUID

import httpx
from langchain_core.callbacks import BaseCallbackHandler
from langchain_openai import ChatOpenAI, OpenAIEmbeddings
from lfx.base.models.model_metadata import ModelMetadata, create_model_metadata
from lfx.base.models.provider_registry import (
    ProviderDescriptor,
    is_registered,
    register_provider,
    unregister_provider,
)
from lfx.log.logger import logger
from lfx.memory.flow_context import get_current_message_executor_id, get_current_request_variables
from lfx.services.deps import get_model_provider_policy_service
from lfx.services.model_provider_policy import lock_language_models_to
from lfx.utils.async_helpers import run_until_complete
from pydantic import Field, model_validator

from langflow.services.tars.actor import TARS_USER_VARIABLE, current_actor

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from langchain_core.outputs import LLMResult

PROVIDER = "TARS"
PROVIDER_ID = "tars"
ICON = "Bot"
BASE_URL_ENV = "TARS_BASE_URL"
SERVICE_KEY_ENV = "TARS_SERVICE_KEY"
LANGUAGE_MODELS_ONLY_ENV = "TARS_LANGUAGE_MODELS_ONLY"
DEFAULT_BASE_URL = "http://localhost:5000"
SERVICE_KEY_HEADER = "X-TARS-Service-Key"
USER_HEADER = "X-TARS-User-Id"
COMPLETIONS_PATH = "/api/langflow-service/v1"
MODELS_PATH = "/api/langflow-service/models"
EMBEDDING_MODELS_PATH = "/api/langflow-service/embedding-models"
GATEWAY_PATH = "/api/langflow-service/gateway"
GATEWAY_MODEL_INFO_PATH = "/model/info"
USAGE_PATH = "/api/langflow-service/usage"

# What every gateway call carries, the same headers LibreChat and pwc_tars send.
CUSTOMER_HEADER = "x-litellm-customer-id"
TAGS_HEADER = "x-litellm-tags"
APP_TAG = "app=langflow"
REASONING_HEADER = "x-tars-reasoning-effort"
_OUTPUT_LIMIT_FIELDS = ("max_tokens", "max_completion_tokens")
# Sampling settings a component may set that some models refuse; the gateway does not drop them.
_SAMPLING_FIELDS = ("temperature", "top_p", "presence_penalty", "frequency_penalty", "seed")

MODEL_LIST_TTL_SECONDS = 30.0
GATEWAY_TTL_SECONDS = 60.0
# How long to wait before asking again for maker groups startup could not read, doubling up to the max.
MAKER_GROUP_RETRY_SECONDS = 5.0
MAKER_GROUP_RETRY_MAX_SECONDS = 300.0
_LIST_TIMEOUT_SECONDS = 10.0
_RUN_TIMEOUT_SECONDS = 300.0
# pwc_tars authenticates with the service key; the OpenAI client still insists on some key.
_PLACEHOLDER_API_KEY = "tars"  # pragma: allowlist secret

_model_lists: dict[tuple[str, str], tuple[float, list[dict]]] = {}
_model_lists_lock = threading.Lock()


@dataclass(frozen=True)
class Gateway:
    """The LiteLLM gateway the listed models are called on."""

    base_url: str
    api_key: str

    @property
    def openai_base_url(self) -> str:
        return f"{self.base_url.rstrip('/')}/v1"


@dataclass(frozen=True)
class GatewayModelInfo:
    """What LiteLLM's ``/model/info`` says about each model, by name."""

    # The OpenAI parameters a model takes.
    params: dict[str, frozenset[str]]
    # The LiteLLM provider serving a model (``openai``, ``deepseek``, ...).
    providers: dict[str, str]


_NO_MODEL_INFO = GatewayModelInfo(params={}, providers={})
_gateway_cache: list[tuple[float, Gateway | None]] = []
_model_info_cache: list[tuple[float, GatewayModelInfo]] = []
_gateway_lock = threading.Lock()


def tars_base_url() -> str:
    return (os.getenv(BASE_URL_ENV, "").strip() or DEFAULT_BASE_URL).rstrip("/")


def tars_service_key() -> str:
    return os.getenv(SERVICE_KEY_ENV, "").strip()


def is_configured() -> bool:
    return bool(tars_service_key())


def language_models_only() -> bool:
    return os.getenv(LANGUAGE_MODELS_ONLY_ENV, "").strip().lower() not in {"false", "0", "no", "off"}


async def _linked_tars_id(user_id: UUID | str) -> str | None:
    from langflow.services.deps import session_scope
    from langflow.services.tars.accounts import find_tars_id

    async with session_scope() as db:
        return await find_tars_id(db, user_id if isinstance(user_id, UUID) else UUID(str(user_id)))


def tars_id_for_account(user_id: UUID | str | None) -> str | None:
    """The pwc_tars user behind a Langflow account: the operator an actor cookie names, else the linked one."""
    if not user_id or str(user_id).lower() in {"none", "null"}:
        return None
    actor = current_actor()
    if actor is not None and actor.langflow_user_id == str(user_id):
        return actor.tars_id
    try:
        return run_until_complete(_linked_tars_id(user_id))
    except (ValueError, TypeError):
        return None


def chatting_tars_id() -> str | None:
    """The pwc_tars user the executing run is for (see the module docstring)."""
    tars_id = str(get_current_request_variables().get(TARS_USER_VARIABLE) or "").strip()
    if tars_id:
        return tars_id
    return tars_id_for_account(get_current_message_executor_id())


def _service_headers(tars_id: str | None = None) -> dict[str, str]:
    headers = {SERVICE_KEY_HEADER: tars_service_key()}
    if tars_id:
        headers[USER_HEADER] = tars_id
    return headers


def _fetch_models(path: str, tars_id: str) -> list[dict]:
    response = httpx.get(
        f"{tars_base_url()}{path}",
        headers=_service_headers(tars_id),
        timeout=_LIST_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    return list((response.json().get("data") or {}).get("models") or [])


def _listed_models(path: str, tars_id: str) -> list[dict] | None:
    """One of the person's model lists from pwc_tars, cached briefly; None when pwc_tars cannot say."""
    now = time.monotonic()
    with _model_lists_lock:
        cached = _model_lists.get((path, tars_id))
    if cached and cached[0] > now:
        return cached[1]
    try:
        models = _fetch_models(path, tars_id)
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning(f"Could not list TARS models ({path}) for {tars_id}: {exc}")
        return None
    with _model_lists_lock:
        _model_lists[(path, tars_id)] = (now + MODEL_LIST_TTL_SECONDS, models)
    return models


def _allowed_models(tars_id: str) -> list[dict] | None:
    """The chat models the person may use."""
    return _listed_models(MODELS_PATH, tars_id)


def _fetch_gateway() -> Gateway | None:
    try:
        response = httpx.get(
            f"{tars_base_url()}{GATEWAY_PATH}", headers=_service_headers(), timeout=_LIST_TIMEOUT_SECONDS
        )
    except httpx.HTTPError as exc:
        logger.warning(f"Could not read the LiteLLM gateway from pwc_tars: {exc}")
        return None
    if response.status_code != httpx.codes.OK:
        # 404: a pwc_tars older than the direct path; 503: LiteLLM is not configured there.
        logger.warning(f"pwc_tars hands out no LiteLLM gateway (HTTP {response.status_code}); relaying through it")
        return None
    data = response.json().get("data") or {}
    base_url = str(data.get("base_url") or "").strip()
    api_key = str(data.get("api_key") or "").strip()
    return Gateway(base_url=base_url, api_key=api_key) if base_url and api_key else None


def _litellm_provider(model: dict) -> str:
    """The LiteLLM provider of a ``/model/info`` row: its own label, else the model path's prefix."""
    named = str((model.get("model_info") or {}).get("litellm_provider") or "").strip()
    if named:
        return named.lower()
    path = str((model.get("litellm_params") or {}).get("model") or "")
    return path.split("/", 1)[0].lower() if "/" in path else ""


def _fetch_model_info(gateway: Gateway) -> GatewayModelInfo:
    response = httpx.get(
        f"{gateway.base_url.rstrip('/')}{GATEWAY_MODEL_INFO_PATH}",
        headers={"Authorization": f"Bearer {gateway.api_key}"},
        timeout=_LIST_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    info = GatewayModelInfo(params={}, providers={})
    for model in response.json().get("data") or []:
        name = model.get("model_name")
        if not name:
            continue
        supported = (model.get("model_info") or {}).get("supported_openai_params")
        if isinstance(supported, list):
            info.params[name] = frozenset(supported)
        provider = _litellm_provider(model)
        if provider:
            info.providers[name] = provider
    return info


def gateway_model_info(gateway: Gateway) -> GatewayModelInfo:
    """LiteLLM's word on each model, cached like the gateway; empty when it cannot be read."""
    now = time.monotonic()
    with _gateway_lock:
        if _model_info_cache and _model_info_cache[0][0] > now:
            return _model_info_cache[0][1]
    try:
        info = _fetch_model_info(gateway)
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning(f"Could not read the LiteLLM model info: {exc}")
        info = _NO_MODEL_INFO
    with _gateway_lock:
        _model_info_cache[:] = [(now + GATEWAY_TTL_SECONDS, info)]
    return info


def gateway_model_params(gateway: Gateway) -> dict[str, frozenset[str]]:
    """The OpenAI parameters LiteLLM says each model takes; empty when unknown."""
    return gateway_model_info(gateway).params


def current_gateway() -> Gateway | None:
    """The gateway pwc_tars names, cached for ``GATEWAY_TTL_SECONDS``; None means relay through pwc_tars."""
    now = time.monotonic()
    with _gateway_lock:
        if _gateway_cache and _gateway_cache[0][0] > now:
            return _gateway_cache[0][1]
    gateway = _fetch_gateway()
    with _gateway_lock:
        _gateway_cache[:] = [(now + GATEWAY_TTL_SECONDS, gateway)]
    return gateway


@dataclass(frozen=True)
class Vendor:
    """A model maker the picker groups TARS models by, as LibreChat's model menu does."""

    key: str
    label: str
    icon: str

    @property
    def provider(self) -> str:
        return f"{PROVIDER} · {self.label}"

    @property
    def provider_id(self) -> str:
        return f"{PROVIDER_ID}-{self.key}"


_OPENAI = Vendor("openai", "OpenAI", "OpenAI")
_GOOGLE = Vendor("google", "Google", "GoogleGenerativeAI")
_COHERE = Vendor("cohere", "Cohere", "Cohere")
_VLLM = Vendor("vllm", "vLLM", "vLLM")
_OLLAMA = Vendor("ollama", "Ollama", "Ollama")
# LiteLLM providers by the maker their models are grouped under; OpenAI's models stay one group
# wherever they are deployed. A provider not listed here is grouped under its own name.
_VENDORS: dict[str, Vendor] = {
    "openai": _OPENAI,
    "azure": _OPENAI,
    "azure_ai": _OPENAI,
    "text-completion-openai": _OPENAI,
    "anthropic": Vendor("anthropic", "Anthropic", "Anthropic"),
    "gemini": _GOOGLE,
    "vertex_ai": _GOOGLE,
    "vertex_ai_beta": _GOOGLE,
    "deepseek": Vendor("deepseek", "DeepSeek", "DeepSeek"),
    "xai": Vendor("xai", "xAI", "xAI"),
    "mistral": Vendor("mistral", "Mistral", "Mistral"),
    "groq": Vendor("groq", "Groq", "Groq"),
    "cohere": _COHERE,
    "cohere_chat": _COHERE,
    "perplexity": Vendor("perplexity", "Perplexity", "Perplexity"),
    "openrouter": Vendor("openrouter", "OpenRouter", "OpenRouter"),
    "hosted_vllm": _VLLM,
    "vllm": _VLLM,
    "ollama": _OLLAMA,
    "ollama_chat": _OLLAMA,
}
_NOT_A_PROVIDER_ID = re.compile(r"[^a-z0-9._-]+")


def vendor_of(litellm_provider: str) -> Vendor:
    """The maker group of a LiteLLM provider; a provider without one is grouped under its own name."""
    known = _VENDORS.get(litellm_provider)
    if known is not None:
        return known
    key = _NOT_A_PROVIDER_ID.sub("-", litellm_provider.lower()).strip("-") or "other"
    return Vendor(key, litellm_provider, ICON)


# The vendor providers registered at startup, or by the retry after it, by provider name. A model
# whose maker has none (it came to the gateway later, or LiteLLM could not be read) is listed under
# the plain TARS provider.
_registered_vendors: dict[str, Vendor] = {}
_maker_group_retry: asyncio.Task[None] | None = None


def registered_vendors() -> dict[str, Vendor]:
    """The maker groups registered at startup, by provider name."""
    return dict(_registered_vendors)


def _model_rows(models: list[dict], model_type: str, provider: str, icon: str) -> list[ModelMetadata]:
    return [
        create_model_metadata(
            provider=provider,
            name=model["name"],
            icon=icon,
            tool_calling=bool(model.get("tool_calling", True)),
            # Everything pwc_tars allows is offered; the user's enabled/disabled toggles still apply.
            default=True,
            model_type=model_type,
        )
        for model in models
        if model.get("name")
    ]


_LIST_PATHS = {"llm": MODELS_PATH, "embeddings": EMBEDDING_MODELS_PATH}


def _provider_of(model: str, providers: dict[str, str]) -> str:
    """The picker provider a model is listed under: its maker's, else plain TARS."""
    litellm_provider = providers.get(model)
    vendor = vendor_of(litellm_provider) if litellm_provider else None
    return vendor.provider if vendor and vendor.provider in _registered_vendors else PROVIDER


def _discover(user_id: UUID | str | None, model_type: str, provider: str, icon: str) -> list[ModelMetadata]:
    path = _LIST_PATHS.get(model_type)
    if path is None or not is_configured():
        return []
    tars_id = tars_id_for_account(user_id)
    if not tars_id:
        return []
    models = _listed_models(path, tars_id) or []
    gateway = current_gateway() if _registered_vendors else None
    providers = gateway_model_info(gateway).providers if gateway else {}
    mine = [model for model in models if _provider_of(str(model.get("name") or ""), providers) == provider]
    return _model_rows(mine, model_type, provider, icon)


def fetch_live_tars_models(user_id: UUID | str | None, model_type: str = "llm") -> list[ModelMetadata]:
    """Live discovery for plain TARS: the person's models no maker group lists (all of them without groups)."""
    return _discover(user_id, model_type, PROVIDER, ICON)


class VendorDiscovery:
    """Live discovery for one maker group: the person's models that maker makes."""

    def __init__(self, vendor: Vendor) -> None:
        self.vendor = vendor

    def __call__(self, user_id: UUID | str | None, model_type: str = "llm") -> list[ModelMetadata]:
        return _discover(user_id, model_type, self.vendor.provider, self.vendor.icon)


def clear_model_list_cache() -> None:
    with _model_lists_lock:
        _model_lists.clear()
    with _gateway_lock:
        _gateway_cache.clear()
        _model_info_cache.clear()


def _token_usage(response: LLMResult) -> tuple[int, int]:
    """``(prompt, completion)`` tokens one model call reported; streamed calls report on the last chunk."""
    prompt = completion = 0
    for generation in (g for batch in response.generations for g in batch):
        usage = getattr(getattr(generation, "message", None), "usage_metadata", None) or {}
        prompt += int(usage.get("input_tokens") or 0)
        completion += int(usage.get("output_tokens") or 0)
    if prompt or completion:
        return prompt, completion
    token_usage = (response.llm_output or {}).get("token_usage") or {}
    return int(token_usage.get("prompt_tokens") or 0), int(token_usage.get("completion_tokens") or 0)


def _post_usage(tars_id: str, body: dict) -> None:
    """Send one usage report to pwc_tars for ``tars_id``; a failure is logged, never raised."""
    try:
        response = httpx.post(
            f"{tars_base_url()}{USAGE_PATH}",
            headers=_service_headers(tars_id),
            json=body,
            timeout=_LIST_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
    except httpx.HTTPError as exc:
        logger.warning(f"Could not report TARS usage of {body.get('model')} for {tars_id}: {exc}")


def report_usage(tars_id: str, model: str, prompt: int, completion: int, request_id: str) -> None:
    """Log one gateway completion's tokens in pwc_tars for ``tars_id``."""
    _post_usage(
        tars_id,
        {"model": model, "prompt_tokens": prompt, "completion_tokens": completion, "request_id": request_id},
    )


def report_embedding_usage(tars_id: str, model: str, input_tokens: int, text_count: int) -> None:
    """Log one gateway embedding request in pwc_tars's embedding log for ``tars_id``."""
    _post_usage(
        tars_id,
        {"kind": "embedding", "model": model, "input_tokens": input_tokens, "text_count": text_count},
    )


def _in_background(target: Callable[..., None], *args: Any) -> None:
    threading.Thread(target=target, args=args, daemon=True).start()


class TarsUsageReporter(BaseCallbackHandler):
    """Sends each gateway call's token usage to pwc_tars, off the run's thread."""

    def __init__(self, tars_id: str, model: str) -> None:
        self.tars_id = tars_id
        self.model = model

    def on_llm_end(self, response: LLMResult, *, run_id: UUID, **kwargs: Any) -> None:  # noqa: ARG002
        prompt, completion = _token_usage(response)
        if not (prompt or completion):
            return
        _in_background(report_usage, self.tars_id, self.model, prompt, completion, str(run_id))


def _with_callback(callbacks: Any, handler: BaseCallbackHandler) -> Any:
    if callbacks is None:
        return [handler]
    if isinstance(callbacks, list):
        return [*callbacks, handler]
    callbacks.add_handler(handler)
    return callbacks


def _model_entry(tars_id: str | None, model: str) -> dict | None:
    """The person's list entry for ``model``; None when nobody is named or it is not on their list."""
    if not tars_id or not model:
        return None
    return next((entry for entry in _allowed_models(tars_id) or [] if entry.get("name") == model), None)


def _reasoning_effort(values: dict) -> str:
    reasoning = values.get("reasoning")
    effort = values.get("reasoning_effort") or (reasoning.get("effort") if isinstance(reasoning, dict) else None)
    return str(effort or "").strip()


def _held_to_output_limit(values: dict, limit: Any) -> dict:
    """Lowers an output limit asked above what the gateway serves for the model (pwc_tars did this on relay)."""
    if not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0:
        return values
    held = dict(values)
    for field in _OUTPUT_LIMIT_FIELDS:
        value = held.get(field)
        if isinstance(value, int) and not isinstance(value, bool) and value > limit:
            held[field] = limit
    return held


def _held_to_supported_params(values: dict, supported: frozenset[str] | None) -> dict:
    """Leaves out sampling settings LiteLLM says the model does not take (a thinking Gemini's temperature).

    The gateway refuses such a parameter rather than dropping it. A model LiteLLM gives no list
    for keeps every setting.
    """
    if supported is None:
        return values
    refused = [field for field in _SAMPLING_FIELDS if values.get(field) is not None and field not in supported]
    if not refused:
        return values
    logger.debug(f"Leaving out {refused} for {values.get('model')}: the gateway does not take them")
    return {**values, **dict.fromkeys(refused)}


def _to_gateway(values: dict, gateway: Gateway, tars_id: str, entry: dict) -> dict:
    headers = dict(values.get("default_headers") or {})
    headers[CUSTOMER_HEADER] = tars_id
    headers[TAGS_HEADER] = APP_TAG
    effort = _reasoning_effort(values)
    if effort:
        headers[REASONING_HEADER] = effort
    values = _held_to_supported_params(
        _held_to_output_limit(values, entry.get("max_output_tokens")),
        gateway_model_params(gateway).get(entry["name"]),
    )
    values["base_url"] = gateway.openai_base_url
    values["api_key"] = gateway.api_key
    values["default_headers"] = headers
    values["callbacks"] = _with_callback(values.get("callbacks"), TarsUsageReporter(tars_id, entry["name"]))
    return values


def _to_relay(values: dict, service_key: str, tars_id: str | None) -> dict:
    headers = dict(values.get("default_headers") or {})
    headers[SERVICE_KEY_HEADER] = service_key
    if tars_id:
        headers[USER_HEADER] = tars_id
    values["base_url"] = f"{tars_base_url()}{COMPLETIONS_PATH}"
    values["default_headers"] = headers
    values["api_key"] = _PLACEHOLDER_API_KEY
    return values


class TarsChatModel(ChatOpenAI):
    """``ChatOpenAI`` on the LiteLLM gateway (or pwc_tars's relay), acting for the person chatting."""

    @model_validator(mode="before")
    @classmethod
    def _connect_to_tars(cls, values: Any) -> Any:
        if not isinstance(values, dict):
            return values
        service_key = tars_service_key()
        if not service_key:
            msg = f"TARS model provider is not configured: set {SERVICE_KEY_ENV} and restart Langflow."
            raise ValueError(msg)
        tars_id = chatting_tars_id()
        # The endpoint and credentials come from TARS alone, whatever the caller passed.
        overridden = {"openai_api_base", "base_url", "openai_api_key", "api_key"}
        values = {key: value for key, value in values.items() if key not in overridden}
        values.setdefault("timeout", _RUN_TIMEOUT_SECONDS)
        # pwc_tars counts tokens per user, so ask for usage on streamed calls too.
        values.setdefault("stream_usage", True)
        model = str(values.get("model") or values.get("model_name") or "")
        entry = _model_entry(tars_id, model)
        gateway = current_gateway() if entry else None
        if tars_id and entry and gateway:
            return _to_gateway(values, gateway, tars_id, entry)
        reason = "no TARS user" if not tars_id else "not on the person's list" if not entry else "no gateway"
        logger.info(f"TARS model {model!r} relayed through pwc_tars: {reason}")
        return _to_relay(values, service_key, tars_id)


# OpenAI's own embedding models take the token arrays LangChain splits long texts into; the
# gateway's other embedding models (Gemini, Vertex AI) expect the strings.
_OPENAI_EMBEDDING_PREFIX = "text-embedding-"


def _text_count(sent: Any) -> int:
    if isinstance(sent, list) and sent and not isinstance(sent[0], int):
        return len(sent)
    return 1


def _prompt_tokens(response: Any) -> int:
    usage = getattr(response, "usage", None)
    return int(getattr(usage, "prompt_tokens", 0) or 0)


class _MeteredEmbeddings:
    """``client.embeddings`` with each response's usage sent to pwc_tars.

    LangChain keeps only the vectors, and splits long texts over several requests, so the
    usage is read off each response, as pwc_tars meters its own gateway embeddings.
    """

    def __init__(self, resource: Any, tars_id: str, model: str) -> None:
        self._resource = resource
        self._tars_id = tars_id
        self._model = model

    def _report(self, sent: Any, response: Any) -> None:
        _in_background(report_embedding_usage, self._tars_id, self._model, _prompt_tokens(response), _text_count(sent))

    def create(self, *args: Any, **kwargs: Any) -> Any:
        response = self._resource.create(*args, **kwargs)
        self._report(kwargs.get("input"), response)
        return response

    def __getattr__(self, name: str) -> Any:
        return getattr(self._resource, name)


class _MeteredAsyncEmbeddings(_MeteredEmbeddings):
    async def create(self, *args: Any, **kwargs: Any) -> Any:
        response = await self._resource.create(*args, **kwargs)
        self._report(kwargs.get("input"), response)
        return response


class TarsEmbeddings(OpenAIEmbeddings):
    """``OpenAIEmbeddings`` on the LiteLLM gateway, acting for the person the flow runs for."""

    tars_user_id: str = Field(default="", exclude=True)

    @model_validator(mode="before")
    @classmethod
    def _connect_to_gateway(cls, values: Any) -> Any:
        if not isinstance(values, dict):
            return values
        if not tars_service_key():
            msg = f"TARS model provider is not configured: set {SERVICE_KEY_ENV} and restart Langflow."
            raise ValueError(msg)
        tars_id = chatting_tars_id()
        if not tars_id:
            msg = "TARS embeddings run for a TARS user: start the flow from TARS, or from a TARS-linked account."
            raise ValueError(msg)
        gateway = current_gateway()
        if gateway is None:
            msg = "pwc_tars hands out no LiteLLM gateway, so TARS embedding models cannot be called."
            raise ValueError(msg)
        overridden = {"openai_api_base", "base_url", "openai_api_key", "api_key"}
        values = {key: value for key, value in values.items() if key not in overridden}
        model = str(values.get("model") or "")
        headers = dict(values.get("default_headers") or {})
        headers[CUSTOMER_HEADER] = tars_id
        headers[TAGS_HEADER] = APP_TAG
        values["base_url"] = gateway.openai_base_url
        values["api_key"] = gateway.api_key
        values["default_headers"] = headers
        values["tars_user_id"] = tars_id
        values.setdefault("check_embedding_ctx_length", model.startswith(_OPENAI_EMBEDDING_PREFIX))
        # The OpenAI client asks for base64 unless told otherwise, which the gateway refuses for Gemini.
        values["model_kwargs"] = {"encoding_format": "float", **(values.get("model_kwargs") or {})}
        return values

    @model_validator(mode="after")
    def _meter_usage(self) -> TarsEmbeddings:
        self.client = _MeteredEmbeddings(self.client, self.tars_user_id, self.model)
        if self.async_client is not None:
            self.async_client = _MeteredAsyncEmbeddings(self.async_client, self.tars_user_id, self.model)
        return self


def _descriptor(name: str, provider_id: str, icon: str, discovery: str) -> ProviderDescriptor:
    """A TARS provider: every one builds the same clients, only its name, icon and listing differ."""
    return ProviderDescriptor(
        name=name,
        provider_id=provider_id,
        display_name=name,
        metadata={
            "icon": icon,
            "variables": [],
            "mapping": {"model_class": "TarsChatModel", "model_param": "model"},
            "max_tokens_field_name": "max_tokens",
        },
        model_class=(__name__, "TarsChatModel", None),
        embedding_class_name="TarsEmbeddings",
        embedding_class=(__name__, "TarsEmbeddings", None),
        # The gateway's address and key are the class's own; the component sets only these.
        embedding_param_mapping={
            "model": "model",
            "dimensions": "dimensions",
            "chunk_size": "chunk_size",
            "request_timeout": "timeout",
            "max_retries": "max_retries",
            "show_progress_bar": "show_progress_bar",
            "model_kwargs": "model_kwargs",
        },
        api_key_required=False,
        live=True,
        live_discovery=discovery,
    )


TARS_PROVIDER_DESCRIPTOR = _descriptor(PROVIDER, PROVIDER_ID, ICON, f"{__name__}:fetch_live_tars_models")


def _discovery_path(vendor: Vendor) -> str:
    """A dotted path to the vendor's discovery: the registry imports discovery callables by path."""
    attr = f"discover_{vendor.key.replace('-', '_').replace('.', '_')}"
    globals()[attr] = VendorDiscovery(vendor)
    return f"{__name__}:{attr}"


def gateway_vendors() -> list[Vendor]:
    """The makers of the models on the gateway now, in name order; none when it cannot be read."""
    gateway = current_gateway()
    if gateway is None:
        return []
    found = {vendor_of(provider) for provider in gateway_model_info(gateway).providers.values()}
    return sorted(found, key=lambda vendor: vendor.label.lower())


def register_maker_groups(
    vendors: list[Vendor],
    register: Callable[[ProviderDescriptor], bool] = register_provider,
    unregister: Callable[[str], bool] = unregister_provider,
) -> bool:
    """Register one provider per maker and let language models come from them too.

    Replaces the groups of an earlier call rather than leaving them behind. Returns whether any
    group is registered.
    """
    for name in list(_registered_vendors):
        unregister(name)
    _registered_vendors.clear()
    provider_ids = [PROVIDER_ID]
    for vendor in vendors:
        descriptor = _descriptor(vendor.provider, vendor.provider_id, vendor.icon, _discovery_path(vendor))
        if register(descriptor):
            _registered_vendors[vendor.provider] = vendor
            provider_ids.append(vendor.provider_id)
        else:
            logger.warning(f"TARS model provider {vendor.provider!r} not registered: the name is already taken")
    if language_models_only():
        lock_language_models_to(provider_ids)
        # Policy snapshots resolved before this hold the old lock.
        get_model_provider_policy_service().invalidate()
        logger.info("Language models are limited to the TARS providers; embedding providers are unchanged")
    return bool(_registered_vendors)


def register_tars_model_provider(
    register: Callable[[ProviderDescriptor], bool] = register_provider,
    vendors: Callable[[], list[Vendor]] = gateway_vendors,
    unregister: Callable[[str], bool] = unregister_provider,
) -> bool:
    """Add TARS to the unified model providers when this Langflow can reach pwc_tars.

    Besides plain TARS (which flows saved before the maker groups name), one provider per maker on
    the gateway now — ``TARS · OpenAI``, ``TARS · DeepSeek``, ... — so the picker groups the models
    by who makes them. When the gateway cannot be read yet, :func:`start_maker_group_retry` adds
    the groups later. A maker that comes to the gateway after that is listed under plain TARS until
    Langflow restarts. Also locks language models to these providers unless
    ``TARS_LANGUAGE_MODELS_ONLY`` says otherwise.
    """
    if not is_configured():
        logger.info(f"TARS model provider not registered: {SERVICE_KEY_ENV} is not set")
        return False
    if not register(TARS_PROVIDER_DESCRIPTOR):
        logger.warning("TARS model provider not registered: the name is already taken")
        return False
    register_maker_groups(vendors(), register, unregister)
    return True


async def register_maker_groups_when_readable(
    on_registered: Callable[[], Awaitable[None]],
    first_delay: float = MAKER_GROUP_RETRY_SECONDS,
    max_delay: float = MAKER_GROUP_RETRY_MAX_SECONDS,
) -> None:
    """Ask for the gateway's makers until it names some, then register them and run ``on_registered``.

    Langflow often starts before pwc_tars or LiteLLM answers. Without this, every flow saved with
    a model of a maker group is refused ("provider is not available") until Langflow restarts.
    """
    delay = first_delay
    while not _registered_vendors:
        await asyncio.sleep(delay)
        delay = min(delay * 2, max_delay)
        try:
            # A failed read is cached too.
            clear_model_list_cache()
            # Only the reads leave the event loop: the provider tables change between requests.
            vendors = await asyncio.to_thread(gateway_vendors)
            if not vendors or not register_maker_groups(vendors):
                continue
            await logger.ainfo(f"TARS model groups registered after startup: {', '.join(_registered_vendors)}")
            await on_registered()
        except Exception as exc:  # noqa: BLE001 - one failed try must not end the retries
            await logger.awarning(f"TARS model groups: could not register them yet: {exc}")


async def start_maker_group_retry() -> None:
    """Lifespan startup hook, once per worker: retry in the background when startup got no groups."""
    global _maker_group_retry  # noqa: PLW0603 - one task per process
    if _registered_vendors or not is_configured() or not is_registered(PROVIDER):
        return
    from langflow.services.tars.regroup import regroup_saved_flows_on_startup

    await logger.awarning("TARS model groups: the gateway could not be read at startup; retrying in the background")
    _maker_group_retry = asyncio.create_task(register_maker_groups_when_readable(regroup_saved_flows_on_startup))


async def stop_maker_group_retry() -> None:
    """Lifespan shutdown hook: end the retry if it still runs."""
    global _maker_group_retry
    task, _maker_group_retry = _maker_group_retry, None
    if task is not None:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def unregister_tars_model_providers(unregister: Callable[[str], bool] = unregister_provider) -> None:
    """Take every TARS provider back out of the registry (plain TARS and the maker groups)."""
    for name in [PROVIDER, *_registered_vendors]:
        unregister(name)
    _registered_vendors.clear()
