"""configure_component must save the model a caller names, or refuse.

Bug (TARS flow builder): a spec set a Language Model to ``[{"provider": "TARS", "name": ...}]``. The
value reached the server as text, the refresh did not recognise it and fell back to its first option,
and the flow was saved on a model nobody asked for.
"""

import copy
from unittest.mock import AsyncMock

import pytest
from lfx.mcp import server

LUNA = {"name": "gpt-6-luna", "provider": "TARS", "icon": "Bot", "metadata": {"model_class": "TarsChatModel"}}
MINI = {"name": "gpt-5.4-mini", "provider": "TARS", "icon": "Bot", "metadata": {"model_class": "TarsChatModel"}}


def _flow() -> dict:
    template = {
        "code": {"type": "code", "value": "class LanguageModelComponent: ..."},
        "model": {"type": "model", "real_time_refresh": True, "value": "", "options": []},
    }
    return {
        "data": {"nodes": [{"data": {"id": "llm", "type": "LanguageModelComponent", "node": {"template": template}}}]}
    }


@pytest.fixture
def configure(monkeypatch):
    """Run configure_component against a server whose refresh answers with ``selected`` and ``options``."""

    async def run(requested, *, selected, options):
        flow = _flow()
        refreshed = copy.deepcopy(flow["data"]["nodes"][0]["data"]["node"])
        refreshed["template"]["model"].update(value=selected, options=options)
        client = AsyncMock()
        client.post.return_value = refreshed
        save = AsyncMock()
        monkeypatch.setattr(server, "_get_client", lambda: client)
        monkeypatch.setattr(server, "_get_flow", AsyncMock(return_value=flow))
        monkeypatch.setattr(server, "_patch_flow", save)
        run.save = save
        result = await server.configure_component("flow", "llm", {"model": requested})
        stored = flow["data"]["nodes"][0]["data"]["node"]["template"]["model"]["value"]
        return result, stored, client, save

    return run


async def test_a_selection_written_as_text_is_sent_as_a_list_and_saved_as_the_full_option(configure):
    requested = '[{"provider": "TARS", "name": "gpt-5.4-mini"}]'
    kept = [{"provider": "TARS", "name": "gpt-5.4-mini"}]

    result, stored, client, save = await configure(requested, selected=kept, options=[LUNA, MINI])

    assert client.post.call_args.kwargs["json_data"]["field_value"] == [{"provider": "TARS", "name": "gpt-5.4-mini"}]
    assert stored == [MINI]
    assert "warnings" not in result
    save.assert_awaited_once()


async def test_a_model_the_server_replaced_is_refused_and_nothing_is_saved(configure):
    with pytest.raises(
        ValueError, match=r"Model 'TARS/gpt-9' is not available .* Available: \['gpt-5.4-mini', 'gpt-6-luna'\]"
    ):
        await configure([{"provider": "TARS", "name": "gpt-9"}], selected=[LUNA], options=[LUNA, MINI])


async def test_a_replaced_model_leaves_the_flow_unsaved(configure):
    with pytest.raises(ValueError, match="is not available"):
        await configure("gpt-9", selected=[LUNA], options=[LUNA, MINI])

    configure.save.assert_not_awaited()


async def test_a_bare_name_takes_the_provider_the_server_resolved(configure):
    _, stored, client, _ = await configure("gpt-5.4-mini", selected=[dict(MINI)], options=[LUNA, MINI])

    assert client.post.call_args.kwargs["json_data"]["field_value"] == "gpt-5.4-mini"
    assert stored == [MINI]


async def test_a_named_provider_must_be_the_one_selected(configure):
    openai_mini = {"name": "gpt-5.4-mini", "provider": "OpenAI"}

    with pytest.raises(ValueError, match=r"Model 'OpenAI/gpt-5\.4-mini' is not available"):
        await configure([openai_mini], selected=[MINI], options=[LUNA, MINI])


async def test_a_kept_model_that_is_not_enabled_is_reported_not_swapped(configure):
    kept = {"name": "gpt-4o", "provider": "OpenAI"}
    shown = {**kept, "metadata": {"not_enabled_locally": True}}

    result, stored, _, save = await configure("gpt-4o", selected=[kept], options=[LUNA, shown])

    assert stored == [kept]
    assert "not enabled for this user" in result["warnings"][0]
    save.assert_awaited_once()


async def test_a_model_the_server_dropped_is_refused(configure):
    with pytest.raises(ValueError, match=r"Model 'OpenAI/gpt-4o' is not available .* Available: \[\]"):
        await configure([{"provider": "OpenAI", "name": "gpt-4o"}], selected="", options=[])

    configure.save.assert_not_awaited()
