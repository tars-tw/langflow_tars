"""Files a flow hands back with its reply: the run's outbox, Chat Output's publishing, the MCP resources."""

import base64
import errno
import hashlib
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from langflow.api.v1.mcp_utils import current_request_headers_ctx
from langflow.api.v1.tars import tools as tars_tools_api
from langflow.api.v1.tars.tools import _chatting_tars_user, get_tars_mcp_server
from langflow.services.tars import output_files as output_files_service
from langflow.services.tars.output_files import (
    ATTACHMENT_META_KEY,
    OUTPUT_FILE_REF_HEADER,
    WORKFLOW_FILE_META_KEY,
    returned_file_parts,
    sign_output_file_path,
    verify_output_file_signature,
    wants_file_links,
)
from lfx.base.flow_controls import loop_utils
from lfx.base.tars import outputs
from lfx.base.tars.outputs import (
    MAX_BYTES_ENV,
    MAX_NAME_LENGTH,
    MAX_STORED_NAME_LENGTH,
    OUTBOX_DIRNAME,
    add_output_file,
    has_output_source,
    marker_name,
    publish_outputs,
    published_file,
    run_outbox,
    safe_output_name,
    share_outbox,
)
from lfx.components.files_and_knowledge.filesystem import FileSystemToolComponent
from lfx.components.files_and_knowledge.save_file import SaveToFileComponent
from lfx.components.input_output import ChatInput, ChatOutput, TextOutputComponent
from lfx.components.input_output import chat_output as chat_output_module
from lfx.graph import Graph
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager

from tests.unit.api.v1.test_tars_files import (  # noqa: F401 - fixtures
    WORKFLOW_FILES_ARGUMENT,
    librechat,
    ref,
    storage_dir,
)
from tests.unit.api.v1.test_tars_tools import (  # noqa: F401 - sso_secret is a fixture
    add_flow,
    api_key_for,
    default_folder,
    enter_workflow,
    sso_secret,
    system_user,
)


@pytest.fixture
def data_dir(tmp_path, monkeypatch) -> Path:
    monkeypatch.setattr(outputs, "storage_data_dir", lambda: tmp_path)
    return tmp_path


def a_run(flow_id=None) -> SimpleNamespace:
    return SimpleNamespace(flow_id=flow_id or uuid4())


def test_each_run_has_an_outbox_of_its_own(data_dir):
    flow_id = uuid4()
    first, second = a_run(flow_id), a_run(flow_id)

    assert run_outbox(first) == run_outbox(first)
    assert run_outbox(first) != run_outbox(second)
    assert run_outbox(first).parent == data_dir / OUTBOX_DIRNAME / str(flow_id)
    assert run_outbox(SimpleNamespace(flow_id="../escape")) is None


def test_add_output_file_keeps_names_and_never_overwrites(data_dir):  # noqa: ARG001
    run = a_run()

    assert add_output_file(run, "報表.xlsx", b"one") == "報表.xlsx"
    assert add_output_file(run, "報表.xlsx", b"one") == "報表.xlsx", "the same file is not added twice"
    assert add_output_file(run, "sub/../報表.xlsx", b"two") == "報表 (2).xlsx"
    assert add_output_file(run, ".env", b"x") == "env", "a produced file is never hidden"
    assert sorted(path.name for path in run_outbox(run).iterdir()) == ["env", "報表 (2).xlsx", "報表.xlsx"]


def test_same_name_files_are_compared_on_python_3_10(data_dir, monkeypatch):  # noqa: ARG001
    monkeypatch.delattr(hashlib, "file_digest", raising=False)
    run = a_run()

    assert add_output_file(run, "report.csv", b"one") == "report.csv"
    assert add_output_file(run, "report.csv", b"one") == "report.csv"
    assert add_output_file(run, "report.csv", b"two") == "report (2).csv"


def test_add_output_file_refuses_a_file_over_the_limit(data_dir, monkeypatch):  # noqa: ARG001
    monkeypatch.setenv(MAX_BYTES_ENV, "3")
    assert add_output_file(a_run(), "big.bin", b"four") is None


def test_publish_moves_the_outbox_into_the_flows_storage_with_markers(data_dir):
    run = a_run()
    add_output_file(run, "report.csv", b"a,b\n1,2\n")
    (data_dir / str(run.flow_id)).mkdir(parents=True)
    (data_dir / str(run.flow_id) / "report.csv").write_bytes(b"the author's own upload")

    published = publish_outputs(run, include_outbox=True)

    assert [(item.key, item.display_name) for item in published] == [(f"{run.flow_id}/report (2).csv", "report.csv")]
    flow_dir = data_dir / str(run.flow_id)
    assert (flow_dir / "report.csv").read_bytes() == b"the author's own upload", "nothing is overwritten"
    assert (flow_dir / "report (2).csv").read_bytes() == b"a,b\n1,2\n"
    marker = json.loads((flow_dir / marker_name("report (2).csv")).read_text(encoding="utf-8"))
    assert marker == {"name": "report (2).csv", "display_name": "report.csv"}
    assert not run_outbox(run).exists(), "a published outbox is removed"


def test_publish_without_the_switch_leaves_the_outbox_alone(data_dir):  # noqa: ARG001
    run = a_run()
    add_output_file(run, "draft.md", b"# hi")
    assert publish_outputs(run, include_outbox=False) == []
    assert (run_outbox(run) / "draft.md").exists()


def test_connected_files_must_be_in_this_flows_storage(data_dir):
    run = a_run()
    flow_dir = data_dir / str(run.flow_id)
    flow_dir.mkdir(parents=True)
    (flow_dir / "spec.pdf").write_bytes(b"%PDF")
    other = data_dir / str(uuid4())
    other.mkdir()
    (other / "secret.txt").write_bytes(b"other flow")
    (data_dir / "secret_key").write_bytes(b"key")
    (flow_dir / "link.txt").symlink_to(data_dir / "secret_key")
    connected = [
        SimpleNamespace(data={"file_path": f"{run.flow_id}/spec.pdf"}),
        f"{other.name}/secret.txt",
        f"{run.flow_id}/../secret_key",
        str(data_dir / "secret_key"),
        f"{run.flow_id}/link.txt",
        f"{run.flow_id}/{marker_name('x')}",
    ]

    published = publish_outputs(run, include_outbox=False, connected=connected)

    assert [item.display_name for item in published] == ["spec.pdf"]


def test_published_files_are_purged_after_the_ttl(data_dir):
    run = a_run()
    add_output_file(run, "old.txt", b"old")
    publish_outputs(run, include_outbox=True)
    flow_dir = data_dir / str(run.flow_id)
    stale = time.time() - outputs.DEFAULT_TTL_SECONDS - 10
    for entry in flow_dir.iterdir():
        os.utime(entry, (stale, stale))
    (flow_dir / "uploaded.pdf").write_bytes(b"kept")
    os.utime(flow_dir / "uploaded.pdf", (stale, stale))

    publish_outputs(a_run(run.flow_id), include_outbox=True)
    assert (flow_dir / "old.txt").exists(), "a run that returns nothing skips the folder scans"

    later = a_run(run.flow_id)
    add_output_file(later, "new.txt", b"new")
    publish_outputs(later, include_outbox=True)

    names = sorted(
        entry.name for entry in flow_dir.iterdir() if not entry.name.startswith(outputs.OUTPUT_MARKER_PREFIX)
    )
    assert names == ["new.txt", "uploaded.pdf"]


async def test_returned_parts_are_attachment_resources_of_published_files_only(data_dir, monkeypatch):
    monkeypatch.setattr("langflow.services.tars.output_files.storage_data_dir", lambda: data_dir)
    run = a_run()
    add_output_file(run, "報表.csv", b"a,b\n")
    add_output_file(run, "big.bin", b"x" * 10)
    [csv, big] = publish_outputs(run, include_outbox=True)
    (data_dir / str(run.flow_id) / "input.pdf").write_bytes(b"a chat input attachment")
    monkeypatch.setenv("TARS_OUTPUT_FILES_MAX_TOTAL_BYTES", "6")

    parts = await returned_file_parts(
        run.flow_id,
        [csv.key, big.key, f"{run.flow_id}/input.pdf", f"{uuid4()}/報表.csv", f"{run.flow_id}/../x"],
        head="[test]",
    )

    resource, note = parts
    assert isinstance(resource, types.EmbeddedResource)
    assert str(resource.resource.uri).endswith("/%E5%A0%B1%E8%A1%A8.csv")
    assert resource.resource.mimeType == "text/csv"
    assert base64.b64decode(resource.resource.blob) == b"a,b\n"
    assert resource.resource.meta == {ATTACHMENT_META_KEY: True}
    assert isinstance(note, types.TextContent)
    assert "big.bin" in note.text


async def test_file_system_tool_attaches_a_workspace_file_to_the_run(data_dir, tmp_path):  # noqa: ARG001
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "chart.png").write_bytes(b"\x89PNG\x00binary")
    component = FileSystemToolComponent(root_path="", attach_files=True)
    run = a_run()
    component._validate_root = lambda: workspace.resolve()  # the workspace layout is tested elsewhere
    component._vertex = SimpleNamespace(graph=run)

    tools = {tool.name: tool for tool in await component._get_tools()}
    result = json.loads(tools["attach_file"].invoke({"path": "chart.png"}))
    escaped = json.loads(tools["attach_file"].invoke({"path": "../workspace/../secret"}))

    assert result == {"attached": "chart.png", "path": "chart.png", "bytes": 11}
    assert (run_outbox(run) / "chart.png").read_bytes() == b"\x89PNG\x00binary"
    assert "error" in escaped
    assert "attach_file" not in {tool.name for tool in await FileSystemToolComponent()._get_tools()}


def test_a_newer_version_from_the_same_source_replaces_the_earlier_one(data_dir):  # noqa: ARG001
    run = a_run()

    assert add_output_file(run, "a.csv", b"one", source="/ws/a.csv") == "a.csv"
    assert add_output_file(run, "a.csv", b"two", source="/ws/a.csv") == "a.csv"
    assert add_output_file(run, "a.csv", b"two", source="/ws/sub/a.csv") == "a.csv", "same name and content"
    assert add_output_file(run, "a.csv", b"three", source="/ws/sub/a.csv") == "a (2).csv"
    assert has_output_source(run, "/ws/a.csv")
    assert not has_output_source(run, "/ws/other.csv")

    files = {path.name: path.read_bytes() for path in run_outbox(run).iterdir()}
    assert files == {"a.csv": b"two", "a (2).csv": b"three"}, "an entry another source still uses stays"


async def test_file_system_tool_attaches_what_write_file_writes(data_dir, tmp_path):  # noqa: ARG001
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "notes.txt").write_text("not attached")
    run = a_run()

    def tools_of(component: FileSystemToolComponent):
        component._validate_root = lambda: workspace.resolve()  # the workspace layout is tested elsewhere
        component._vertex = SimpleNamespace(graph=run)
        return component._get_tools()

    tools = {tool.name: tool for tool in await tools_of(FileSystemToolComponent(root_path="", attach_files=True))}
    written = json.loads(tools["write_file"].invoke({"path": "out/report.csv", "content": "a,b\n1,2\n"}))
    edited = json.loads(tools["edit_file"].invoke({"path": "out/report.csv", "old_string": "1,2", "new_string": "3,4"}))
    untouched = json.loads(
        tools["edit_file"].invoke({"path": "notes.txt", "old_string": "not", "new_string": "still not"})
    )

    assert written["attached"] == "report.csv"
    assert edited["attached"] == "report.csv"
    assert "attached" not in untouched, "edit_file attaches only a file already attached this run"
    assert "automatically" in tools["write_file"].description
    assert {path.name: path.read_bytes() for path in run_outbox(run).iterdir()} == {"report.csv": b"a,b\n3,4\n"}

    plain = {tool.name: tool for tool in await tools_of(FileSystemToolComponent(root_path=""))}
    result = json.loads(plain["write_file"].invoke({"path": "plain.txt", "content": "x"}))
    assert "attached" not in result
    assert "automatically" not in plain["write_file"].description
    assert not (run_outbox(run) / "plain.txt").exists()


async def test_write_file_skips_code_files_unless_asked(data_dir, tmp_path):  # noqa: ARG001
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    run = a_run()

    async def tools_of(**kwargs):
        component = FileSystemToolComponent(root_path="", attach_files=True, **kwargs)
        component._validate_root = lambda: workspace.resolve()  # the workspace layout is tested elsewhere
        component._vertex = SimpleNamespace(graph=run)
        return {tool.name: tool for tool in await component._get_tools()}

    tools = await tools_of()
    script = json.loads(tools["write_file"].invoke({"path": "make.PY", "content": "print(1)"}))
    data = json.loads(tools["write_file"].invoke({"path": "result.json", "content": "{}"}))

    assert "attached" not in script
    assert "not_attached" in script
    assert data["attached"] == "result.json", "JSON, SQL and HTML are often the result itself"
    assert "Code and script files" in tools["write_file"].description
    assert "Do not attach code" in tools["attach_file"].description

    asked = json.loads(tools["attach_file"].invoke({"path": "make.PY"}))
    rewritten = json.loads(tools["write_file"].invoke({"path": "make.PY", "content": "print(2)"}))
    assert asked["attached"] == "make.PY"
    assert rewritten["attached"] == "make.PY", "a code file attached on purpose is refreshed"
    assert (run_outbox(run) / "make.PY").read_bytes() == b"print(2)"

    everything = await tools_of(skip_code_files=False)
    other = json.loads(everything["write_file"].invoke({"path": "other.sh", "content": "echo"}))
    assert other["attached"] == "other.sh"
    assert "Code and script files" not in everything["write_file"].description
    assert "Do not attach code" not in everything["attach_file"].description


def test_file_return_defaults():
    chat_output = {field.name: field for field in ChatOutput.inputs}
    file_system = {field.name: field for field in FileSystemToolComponent.inputs}
    save_file = {field.name: field for field in SaveToFileComponent.inputs}

    assert chat_output["return_generated_files"].value is True, "only files marked for return are sent"
    assert chat_output["return_generated_files"].advanced is False
    assert ChatOutput.minimized is False, "a collapsed node would hide Return Generated Files"
    assert file_system["attach_files"].value is False
    assert file_system["attach_files"].advanced is False, "the switch that turns file return on is on the node"
    assert file_system["skip_code_files"].value is True
    assert file_system["skip_code_files"].advanced is True
    assert save_file["attach_files"].value is False
    assert save_file["attach_files"].advanced is False, "Write File's return switch is shown on the node"


def test_safe_output_name_caps_utf8_bytes_for_long_cjk_names_and_publishes(data_dir):
    long_cjk = "財務分析報表" * 20 + ".xlsx"  # 365 UTF-8 bytes (> 255 NAME_MAX)
    safe = safe_output_name(long_cjk)
    assert safe.endswith(".xlsx")
    assert len(safe.encode("utf-8")) <= MAX_NAME_LENGTH

    long_suffix = "a." + "b" * 260
    assert len(safe_output_name(long_suffix).encode("utf-8")) <= MAX_NAME_LENGTH

    run = a_run()
    (data_dir / str(run.flow_id)).mkdir(parents=True)
    (data_dir / str(run.flow_id) / safe).write_bytes(b"existing")
    assert add_output_file(run, long_cjk, b"generated") == safe

    [item] = publish_outputs(run, include_outbox=True)
    stored_name = item.key.split("/", 1)[1]
    assert stored_name.endswith(" (2).xlsx")
    assert len(stored_name.encode("utf-8")) <= MAX_STORED_NAME_LENGTH
    found = published_file(data_dir / str(run.flow_id), stored_name)
    assert found is not None
    assert found[1] == safe


def test_link_free_name_falls_back_when_hardlinks_are_unsupported(data_dir, monkeypatch):
    def no_hardlinks(_src, _dst):
        raise OSError(errno.EOPNOTSUPP, "Operation not supported")

    monkeypatch.setattr(os, "link", no_hardlinks)
    run = a_run()
    flow_dir = data_dir / str(run.flow_id)
    flow_dir.mkdir(parents=True)
    (flow_dir / "report.csv").write_bytes(b"existing")

    assert add_output_file(run, "report.csv", b"new") == "report.csv"
    [item] = publish_outputs(run, include_outbox=True)

    assert item.key == f"{run.flow_id}/report (2).csv"
    assert (flow_dir / "report.csv").read_bytes() == b"existing"
    assert (flow_dir / "report (2).csv").read_bytes() == b"new"


def test_publish_outputs_is_fail_soft_per_file_and_cleans_up_orphan_on_marker_failure(data_dir, monkeypatch):
    run = a_run()
    assert add_output_file(run, "good.txt", b"ok") == "good.txt"
    assert add_output_file(run, "bad_marker.txt", b"fail") == "bad_marker.txt"
    flow_dir = data_dir / str(run.flow_id)
    bad_marker_path = flow_dir / marker_name("bad_marker.txt")
    real_write_text = Path.write_text

    def fail_one_marker(self: Path, *args, **kwargs):
        if self == bad_marker_path:
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_write_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", fail_one_marker)

    published = publish_outputs(run, include_outbox=True)

    assert [item.display_name for item in published] == ["good.txt"]
    assert not (flow_dir / "bad_marker.txt").exists(), "orphan file without marker must be cleaned up"
    assert not run_outbox(run).exists()


def test_publish_outputs_ignores_nul_byte_connected_path(data_dir):
    run = a_run()
    flow_dir = data_dir / str(run.flow_id)
    flow_dir.mkdir(parents=True)
    (flow_dir / "ok.txt").write_bytes(b"ok")

    published = publish_outputs(
        run,
        include_outbox=False,
        connected=[f"{run.flow_id}/bad\x00name.txt", f"{run.flow_id}/ok.txt"],
    )

    assert [item.display_name for item in published] == ["ok.txt"]


def test_has_output_source_is_readonly_and_safe_on_slotted_graph(data_dir):  # noqa: ARG001
    class SlottedGraph:
        __slots__ = ("flow_id",)

        def __init__(self) -> None:
            self.flow_id = uuid4()

    slotted = SlottedGraph()
    plain = a_run()

    assert has_output_source(slotted, "/ws/a.txt") is False
    assert has_output_source(plain, "/ws/a.txt") is False
    assert not hasattr(plain, outputs._SOURCES_ATTR)
    assert run_outbox(slotted, create=True) is None
    assert add_output_file(slotted, "a.txt", b"data") is None


def test_storage_data_dir_returns_none_when_services_unavailable(monkeypatch):
    def broken():
        msg = "service manager not ready"
        raise RuntimeError(msg)

    monkeypatch.setattr(outputs, "get_settings_service", broken)
    assert outputs.storage_data_dir() is None


async def test_chat_output_keeps_reply_when_publish_outputs_fails(monkeypatch):
    def boom(*_args, **_kwargs):
        msg = "disk failure"
        raise RuntimeError(msg)

    monkeypatch.setattr(chat_output_module, "publish_outputs", boom)
    component = ChatOutput(input_value="answer", should_store_message=False)
    component._vertex = SimpleNamespace(graph=a_run())

    assert await component._returned_files() == []


async def test_returned_file_parts_skips_oversized_file_without_reading_bytes(data_dir, monkeypatch):
    monkeypatch.setattr(output_files_service, "storage_data_dir", lambda: data_dir)
    run = a_run()
    add_output_file(run, "small.txt", b"hi")
    add_output_file(run, "big.bin", b"x" * 20)
    [small, big] = publish_outputs(run, include_outbox=True)
    monkeypatch.setenv("TARS_OUTPUT_FILES_MAX_TOTAL_BYTES", "10")

    read_paths: list[str] = []
    real_read = output_files_service._read

    def spy_read(path: Path) -> bytes:
        read_paths.append(path.name)
        return real_read(path)

    monkeypatch.setattr(output_files_service, "_read", spy_read)

    parts = await returned_file_parts(run.flow_id, [small.key, big.key], head="[test]")

    assert read_paths == ["small.txt"], "oversized file is rejected by stat before reading bytes"
    assert len(parts) == 2
    assert isinstance(parts[0], types.EmbeddedResource)
    assert isinstance(parts[1], types.TextContent)


def test_safe_output_name_stays_idempotent_at_dot_and_space_trim_boundaries(data_dir):
    cases = [
        "a" * 195 + ".b.csv",  # dot falls right at stem trim boundary -> must not form ".."
        "a" * 199 + " bbb",  # ASCII space at fallback trim boundary
        "a" * 198 + "\u3000bbb",  # full-width Unicode space at fallback trim boundary
        "a" * 200 + ".",  # trailing dot over byte limit
    ]
    for raw in cases:
        safe = safe_output_name(raw)
        assert ".." not in safe
        assert len(safe.encode("utf-8")) <= MAX_NAME_LENGTH
        assert safe_output_name(safe, "", max_bytes=MAX_STORED_NAME_LENGTH) == safe

    # End-to-end connected file with dot at trim boundary must stay readable through published_file.
    run = a_run()
    flow_dir = data_dir / str(run.flow_id)
    flow_dir.mkdir(parents=True)
    tricky = "a" * 195 + ".b.csv"
    (flow_dir / tricky).write_bytes(b"x,y\n1,2\n")
    [item] = publish_outputs(run, include_outbox=False, connected=[f"{run.flow_id}/{tricky}"])
    stored_name = item.key.split("/", 1)[1]
    assert ".." not in stored_name
    found = published_file(flow_dir, stored_name)
    assert found is not None
    assert found[0].read_bytes() == b"x,y\n1,2\n"


def test_publish_outputs_ignores_dataframe_in_connected_without_dropping_outbox(data_dir):
    import pandas as pd

    run = a_run()
    flow_dir = data_dir / str(run.flow_id)
    flow_dir.mkdir(parents=True)
    (flow_dir / "ok.txt").write_bytes(b"connected")
    add_output_file(run, "generated.csv", b"a,b\n1,2\n")

    df = pd.DataFrame({"a": [1, 2]})
    published = publish_outputs(
        run,
        include_outbox=True,
        connected=[df, {"file_path": df, "path": f"{run.flow_id}/ok.txt"}],
    )

    assert [item.display_name for item in published] == ["ok.txt", "generated.csv"]


TARS_AI_SSE_LINE_LIMIT = 5 * 1024 * 1024
"""TARS.ai's default ``MCP_STREAMABLE_HTTP_MAX_LINE_BYTES``: a longer line loses the whole reply."""


@pytest.mark.parametrize(
    ("sizes", "sent"),
    [
        ([output_files_service.DEFAULT_MAX_TOTAL_BYTES], 1),
        ([output_files_service.DEFAULT_MAX_TOTAL_BYTES + 1], 0),
        ([2 * 1024 * 1024, 2 * 1024 * 1024], 1),
    ],
    ids=["exactly the limit", "one byte over", "together over"],
)
async def test_the_reply_fits_one_sse_line_of_tars_ai(data_dir, monkeypatch, sizes, sent):
    """Through a real MCP server, with a long text answer beside the files."""
    monkeypatch.setattr(output_files_service, "storage_data_dir", lambda: data_dir)
    run = a_run()
    for index, size in enumerate(sizes):
        assert add_output_file(run, f"{index}.bin", bytes([index]) * size)
    keys = [item.key for item in publish_outputs(run, include_outbox=True)]
    server = Server("line-limit")

    @server.call_tool()
    async def call_tool(name: str, arguments: dict):  # noqa: ARG001
        return [
            types.TextContent(type="text", text="x" * 200_000),
            *await returned_file_parts(run.flow_id, keys, head=""),
        ]

    manager = StreamableHTTPSessionManager(server, stateless=True)
    async with (
        manager.run(),
        AsyncClient(transport=ASGITransport(app=manager.handle_request), base_url="http://localhost") as http,
    ):
        response = await http.post(
            "/",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "run", "arguments": {}}},
            headers={"accept": "application/json, text/event-stream"},
        )

    assert response.headers["content-type"].startswith("text/event-stream")
    assert max(len(line) for line in response.content.splitlines()) < TARS_AI_SSE_LINE_LIMIT
    assert response.text.count('"type":"resource"') == sent
    assert response.text.count("too large to attach") == len(sizes) - sent


async def test_files_a_loop_body_produces_go_back_with_the_parent_run(data_dir, monkeypatch):  # noqa: ARG001
    """Rebase guard: each Loop iteration runs on a graph of its own, which must share the run's outbox."""
    body = TextOutputComponent(_id="body")
    body.set(input_value="row")
    output = ChatOutput(_id="output")
    output.set(input_value=body.text_response)
    graph = Graph(body, output, flow_id=str(uuid4()))
    rows = iter([b"one", b"two"])

    class Coordinator:
        async def stream(self, subgraph, **_kwargs):
            assert subgraph is not graph
            row = next(rows)
            add_output_file(subgraph, f"{row.decode()}.csv", row)
            add_output_file(subgraph, "total.csv", row, source="/ws/total.csv")
            yield SimpleNamespace(valid=True)

    async def coordinator():
        return Coordinator()

    monkeypatch.setattr(loop_utils, "aget_default_coordinator", coordinator)
    monkeypatch.setattr(loop_utils, "extract_loop_output", lambda *_args: None)
    await loop_utils.execute_loop_body(graph, [1, 2], {"body"}, None, None, None)

    assert has_output_source(graph, "/ws/total.csv")
    files = {path.name: path.read_bytes() for path in run_outbox(graph).iterdir()}
    assert files == {"one.csv": b"one", "two.csv": b"two", "total.csv": b"two"}
    assert {item.display_name for item in publish_outputs(graph, include_outbox=True)} == set(files)


def test_sharing_an_outbox_is_fail_soft(monkeypatch, tmp_path):
    monkeypatch.setattr(outputs, "storage_data_dir", lambda: None)
    parent, child = a_run(), a_run()
    share_outbox(parent, child)
    assert not hasattr(child, outputs._OUTBOX_ATTR), "nowhere to keep files: nothing to share"

    monkeypatch.setattr(outputs, "storage_data_dir", lambda: tmp_path)
    share_outbox(parent, object())


def test_a_playground_upload_can_be_connected(data_dir):
    """The upload route stores under ``flow-<id>``; another flow's uploads stay out of reach."""
    run, other = a_run(), a_run()
    for owner in (run, other):
        folder = data_dir / f"flow-{owner.flow_id}"
        folder.mkdir()
        (folder / "upload.csv").write_bytes(b"a,b\n")

    published = publish_outputs(
        run,
        include_outbox=False,
        connected=[f"flow-{run.flow_id}/upload.csv", f"flow-{other.flow_id}/upload.csv"],
    )

    assert [item.key for item in published] == [f"{run.flow_id}/upload.csv"]


def test_a_name_utf8_cannot_encode_is_cleaned(data_dir):  # noqa: ARG001
    run = a_run()
    assert safe_output_name("\ud83d") == "file"
    assert add_output_file(run, "報\udce9表.csv", b"x") == "報表.csv"
    assert [item.display_name for item in publish_outputs(run, include_outbox=True)] == ["報表.csv"]


def test_starter_projects_and_component_index_stay_in_sync_with_chat_output():
    """Rebase guard: keeps component_index.json, starter projects and locales aligned with file-return components."""
    repo_root = Path(__file__).resolve().parents[6]

    def code_hash_of(rel_path: str) -> str:
        src = (repo_root / rel_path).read_text(encoding="utf-8")
        return hashlib.sha256(src.encode("utf-8")).hexdigest()[:12]

    chat_output_hash = code_hash_of("src/lfx/src/lfx/components/input_output/chat_output.py")
    filesystem_hash = code_hash_of("src/lfx/src/lfx/components/files_and_knowledge/filesystem.py")
    save_file_hash = code_hash_of("src/lfx/src/lfx/components/files_and_knowledge/save_file.py")
    expected_info = {field.name: field for field in ChatOutput.inputs}["return_generated_files"].info

    index = json.loads((repo_root / "src/lfx/src/lfx/_assets/component_index.json").read_text(encoding="utf-8"))
    entries = dict(index["entries"])
    indexed_chat_output = entries["input_output"]["ChatOutput"]
    assert indexed_chat_output["metadata"]["code_hash"] == chat_output_hash
    assert indexed_chat_output["minimized"] is False
    assert indexed_chat_output["template"]["return_generated_files"]["value"] is True
    assert indexed_chat_output["template"]["return_generated_files"]["advanced"] is False

    indexed_fs = entries["files_and_knowledge"]["FileSystemTool"]
    assert indexed_fs["metadata"]["code_hash"] == filesystem_hash
    assert indexed_fs["template"]["attach_files"]["value"] is False
    assert indexed_fs["template"]["attach_files"]["advanced"] is False
    assert indexed_fs["template"]["skip_code_files"]["value"] is True
    assert indexed_fs["template"]["skip_code_files"]["advanced"] is True

    indexed_save = entries["files_and_knowledge"]["SaveToFile"]
    assert indexed_save["metadata"]["code_hash"] == save_file_hash
    assert indexed_save["template"]["attach_files"]["value"] is False
    assert indexed_save["template"]["attach_files"]["advanced"] is False

    # Guard en.json and zh-Hans.json locale keys against English copy drift.
    en_locale = json.loads((repo_root / "src/backend/base/langflow/locales/en.json").read_text(encoding="utf-8"))
    zh_locale = json.loads((repo_root / "src/backend/base/langflow/locales/zh-Hans.json").read_text(encoding="utf-8"))
    for comp_key, cls, field_names in (
        ("chatoutput", ChatOutput, ("return_generated_files", "output_files")),
        ("filesystemtool", FileSystemToolComponent, ("attach_files", "skip_code_files")),
        ("savetofile", SaveToFileComponent, ("attach_files",)),
    ):
        fields = {field.name: field for field in cls.inputs}
        for field_name in field_names:
            for attr in ("display_name", "info"):
                text = getattr(fields[field_name], attr)
                digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]
                key = f"components.{comp_key}.inputs.{field_name}.{attr}.{digest}"
                assert en_locale.get(key) == text, f"Missing/stale en.json key: {key}"
                assert zh_locale.get(key), f"Missing zh-Hans.json key: {key}"

    starter_paths = sorted(
        list((repo_root / "src/backend/base/langflow/initial_setup/starter_projects").glob("*.json"))
        + list((repo_root / "src/bundles/lfx-bundles/src/lfx_bundles/youtube/starter_projects").glob("*.json"))
    )
    assert starter_paths
    for path in starter_paths:
        flow = json.loads(path.read_text(encoding="utf-8"))
        for node in flow.get("data", {}).get("nodes", []):
            node_type = node.get("data", {}).get("type")
            nd = node.get("data", {}).get("node", {})
            if node_type == "ChatOutput":
                assert nd["metadata"]["code_hash"] == chat_output_hash, f"{path.name} has stale ChatOutput code_hash"
                assert not bool(nd.get("minimized")), f"{path.name} has minimized ChatOutput"
                rgf = nd["template"]["return_generated_files"]
                assert rgf["value"] is True, f"{path.name} has return_generated_files != True"
                assert rgf["advanced"] is False, f"{path.name} hides return_generated_files"
                assert rgf["info"] == expected_info, f"{path.name} has stale return_generated_files.info"
            elif node_type == "SaveToFile":
                assert nd["metadata"]["code_hash"] == save_file_hash, f"{path.name} has stale SaveToFile code_hash"
                assert nd["template"]["attach_files"]["value"] is False, f"{path.name} has attach_files != False"
                assert nd["template"]["attach_files"]["advanced"] is False, f"{path.name} hides SaveToFile attach_files"


def echo_flow_data() -> dict:
    """Chat Input's attachment, handed straight back through Chat Output's Files input."""
    chat_input = ChatInput()
    chat_output = ChatOutput()
    chat_output.set(input_value=chat_input.message_response, output_files=chat_input.message_response)
    data = Graph(chat_input, chat_output).dump()["data"]
    for node in data["nodes"]:
        if node["data"]["type"] == "ChatInput":
            node["data"]["node"]["template"]["files"]["advanced"] = False
    return data


@pytest.mark.usefixtures("sso_secret")
async def test_a_real_run_returns_chat_outputs_files_as_resources(client: AsyncClient, librechat):  # noqa: F811
    served, _ = librechat
    served["doc"] = b"pin,net\nA1,VCC\n"
    alice = await enter_workflow(client, "tars-out-alice", "out-alice")
    await add_flow(alice, await default_folder(alice), "echo", data=echo_flow_data())

    token = _chatting_tars_user.set("tars-out-alice")
    try:
        parts = await get_tars_mcp_server().call_tool(
            "my_echo", {"input_value": "here", WORKFLOW_FILES_ARGUMENT: [ref("doc", "pins.csv")]}
        )
    finally:
        _chatting_tars_user.reset(token)

    texts = [part for part in parts if isinstance(part, types.TextContent)]
    resources = [part for part in parts if isinstance(part, types.EmbeddedResource)]
    assert [part.text for part in texts] == ["here"]
    assert len(resources) == 1
    assert str(resources[0].resource.uri).endswith("/pins.csv")
    assert base64.b64decode(resources[0].resource.blob) == b"pin,net\nA1,VCC\n"


@pytest.mark.usefixtures("sso_secret")
async def test_files_never_reach_a_call_that_returned_none(client: AsyncClient, librechat, monkeypatch):  # noqa: F811, ARG001
    alice = await enter_workflow(client, "tars-out-bob", "out-bob")
    await add_flow(alice, await default_folder(alice), "plain")

    async def fake_handle_call_tool(**_kwargs):
        return [types.TextContent(type="text", text="ok")]

    monkeypatch.setattr(tars_tools_api, "handle_call_tool", fake_handle_call_tool)
    token = _chatting_tars_user.set("tars-out-bob")
    try:
        parts = await get_tars_mcp_server().call_tool("my_plain", {"input_value": "hi"})
    finally:
        _chatting_tars_user.reset(token)

    assert parts == [types.TextContent(type="text", text="ok")]


@pytest.mark.usefixtures("sso_secret")
async def test_tars_mcp_call_tool_keeps_text_when_returned_file_parts_fails(
    client: AsyncClient,
    librechat,  # noqa: F811, ARG001
    monkeypatch,
):
    alice = await enter_workflow(client, "tars-out-fail", "out-fail")
    await add_flow(alice, await default_folder(alice), "fail_files")

    async def fake_handle_call_tool(**_kwargs):
        tars_tools_api.returned_files_ctx.get().append("flow/file.txt")
        return [types.TextContent(type="text", text="reply survives")]

    async def boom(*_args, **_kwargs):
        msg = "storage down"
        raise RuntimeError(msg)

    monkeypatch.setattr(tars_tools_api, "handle_call_tool", fake_handle_call_tool)
    monkeypatch.setattr(tars_tools_api, "returned_file_parts", boom)
    token = _chatting_tars_user.set("tars-out-fail")
    try:
        parts = await get_tars_mcp_server().call_tool("my_fail_files", {"input_value": "hi"})
    finally:
        _chatting_tars_user.reset(token)

    assert parts == [types.TextContent(type="text", text="reply survives")]


async def test_returned_file_parts_link_mode_emits_signed_resource_links_without_reading_bytes(data_dir, monkeypatch):
    monkeypatch.setattr(output_files_service, "storage_data_dir", lambda: data_dir)
    monkeypatch.setattr(output_files_service, "_signing_secret", lambda: "test-signing-secret")
    run = a_run()
    payload = b"a,b\n" * 1024
    add_output_file(run, "100% 報表.csv", payload)
    add_output_file(run, "too_big.bin", b"z" * 10_000)
    [csv, big] = publish_outputs(run, include_outbox=True)
    monkeypatch.setenv("TARS_OUTPUT_FILES_MAX_TOTAL_BYTES", str(len(payload) + 10))
    info_logs: list[str] = []

    async def capture_info(message: str) -> None:
        info_logs.append(message)

    monkeypatch.setattr(output_files_service.logger, "ainfo", capture_info)

    def forbid_read(_path: Path) -> bytes:
        msg = "link mode must not read file bytes into memory"
        raise AssertionError(msg)

    monkeypatch.setattr(output_files_service, "_read", forbid_read)

    parts = await returned_file_parts(run.flow_id, [csv.key, big.key], head="[test]", link_mode=True)

    link, note = parts
    assert isinstance(link, types.ResourceLink)
    assert link.name == "100% 報表.csv"
    assert str(link.uri).startswith("file:///")
    assert "sig=" not in str(link.uri), "signed path must stay in _meta and never leak into uri"
    assert link.mimeType == "text/csv"
    assert link.size == len(payload)
    assert link.meta is not None
    assert link.meta[ATTACHMENT_META_KEY] is True
    signed_path = link.meta[WORKFLOW_FILE_META_KEY]
    assert signed_path.startswith(f"/api/v1/tars/output-files/{run.flow_id}/")
    assert "exp=" in signed_path
    assert "sig=" in signed_path
    assert isinstance(note, types.TextContent)
    assert "too_big.bin" in note.text
    assert any("mode=link" in line and "100% 報表.csv" in line and "link, stored as" in line for line in info_logs)


async def test_returned_file_parts_link_mode_falls_back_to_inline_when_secret_unavailable(data_dir, monkeypatch):
    monkeypatch.setattr(output_files_service, "storage_data_dir", lambda: data_dir)
    monkeypatch.setattr(output_files_service, "_signing_secret", lambda: None)
    run = a_run()
    add_output_file(run, "small.txt", b"hello")
    [small] = publish_outputs(run, include_outbox=True)

    [part] = await returned_file_parts(run.flow_id, [small.key], head="[test]", link_mode=True)

    assert isinstance(part, types.EmbeddedResource)
    assert base64.b64decode(part.resource.blob) == b"hello"


async def test_link_mode_sse_line_stays_tiny_for_multi_megabyte_file(data_dir, monkeypatch):
    """Out-of-band links let files larger than TARS.ai's 5 MB SSE line cap travel with minimal SSE framing."""
    monkeypatch.setattr(output_files_service, "storage_data_dir", lambda: data_dir)
    monkeypatch.setattr(output_files_service, "_signing_secret", lambda: "test-signing-secret")
    run = a_run()
    big_size = 6 * 1024 * 1024
    assert add_output_file(run, "large_report.bin", b"x" * big_size)
    keys = [item.key for item in publish_outputs(run, include_outbox=True)]
    server = Server("link-mode-sse")

    @server.call_tool()
    async def call_tool(name: str, arguments: dict):  # noqa: ARG001
        return [
            types.TextContent(type="text", text="report ready"),
            *await returned_file_parts(run.flow_id, keys, head="", link_mode=True),
        ]

    manager = StreamableHTTPSessionManager(server, stateless=True)
    async with (
        manager.run(),
        AsyncClient(transport=ASGITransport(app=manager.handle_request), base_url="http://localhost") as http,
    ):
        response = await http.post(
            "/",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "run", "arguments": {}}},
            headers={"accept": "application/json, text/event-stream"},
        )

    assert response.headers["content-type"].startswith("text/event-stream")
    assert max(len(line) for line in response.content.splitlines()) < 4096
    assert response.text.count('"type":"resource_link"') == 1
    assert f'"size":{big_size}' in response.text


def test_verify_output_file_signature_and_header_detection():
    flow_id = uuid4()
    key = "unit-test-signing-key"
    now = 1_700_000_000.0
    signed = sign_output_file_path(flow_id, "報表 (2).csv", now=now, secret=key)
    assert signed is not None
    query = signed.split("?", 1)[1]
    params = dict(item.split("=", 1) for item in query.split("&"))
    exp = int(params["exp"])
    sig = params["sig"]
    bool_exp: int = True

    assert verify_output_file_signature(flow_id, "報表 (2).csv", exp, sig, now=now + 10, secret=key) == "ok"
    assert verify_output_file_signature(flow_id, "報表 (2).csv", exp, sig, now=exp + 1, secret=key) == "expired"
    assert verify_output_file_signature(uuid4(), "報表 (2).csv", exp, sig, now=now, secret=key) == "invalid"
    assert verify_output_file_signature(flow_id, "other.csv", exp, sig, now=now, secret=key) == "invalid"
    assert verify_output_file_signature(flow_id, "報表 (2).csv", exp, "bad", now=now, secret=key) == "invalid"
    assert verify_output_file_signature(flow_id, "報表 (2).csv", exp, "簽章", now=now, secret=key) == "invalid"
    assert verify_output_file_signature(flow_id, "報表 (2).csv", None, sig, now=now, secret=key) == "invalid"
    assert verify_output_file_signature(flow_id, "報表 (2).csv", bool_exp, sig, now=now, secret=key) == "invalid"
    assert wants_file_links({OUTPUT_FILE_REF_HEADER: "1"}) is True
    assert wants_file_links({OUTPUT_FILE_REF_HEADER: " 1 "}) is True
    assert wants_file_links({OUTPUT_FILE_REF_HEADER: "0"}) is False
    assert wants_file_links(None) is False


@pytest.mark.usefixtures("sso_secret")
async def test_download_output_file_route_security_and_streaming(client: AsyncClient, storage_dir):  # noqa: F811
    system = await system_user()
    sys_key = await api_key_for(system.id)
    alice = await enter_workflow(client, "tars-dl-alice", "dl-alice")
    alice_key = await api_key_for(alice)

    run = a_run()
    flow_dir = storage_dir / str(run.flow_id)
    flow_dir.mkdir(parents=True)
    # Existing author upload forces a collision suffix on the published file and tests unpublished rejection.
    (flow_dir / "100% 報表.csv").write_bytes(b"author upload")
    (flow_dir / "input.pdf").write_bytes(b"%PDF-unpublished")
    secret_file = storage_dir / "outside.txt"
    secret_file.write_bytes(b"secret")
    (flow_dir / "sym.txt").symlink_to(secret_file)

    payload = b"col1,col2\n" * 10_000  # > STREAM_CHUNK_BYTES to verify multi-chunk streaming
    add_output_file(run, "100% 報表.csv", payload)
    [published] = publish_outputs(run, include_outbox=True)
    stored_name = published.key.split("/", 1)[1]
    assert stored_name == "100% 報表 (2).csv"

    signed = sign_output_file_path(run.flow_id, stored_name)
    assert signed is not None
    url = signed.lstrip("/") + "&c=call_abc123"

    ok = await client.get(url, headers={"x-api-key": sys_key})
    assert ok.status_code == 200
    assert ok.content == payload
    assert ok.headers["content-length"] == str(len(payload))
    assert ok.headers["x-content-type-options"] == "nosniff"
    assert ok.headers["cache-control"] == "no-store"
    assert "attachment; filename*=UTF-8''" in ok.headers["content-disposition"]
    assert "%E5%A0%B1%E8%A1%A8" in ok.headers["content-disposition"]

    # Non-system API key and missing key are refused.
    assert (await client.get(url, headers={"x-api-key": alice_key})).status_code == 403
    assert (await client.get(url)).status_code in (401, 403)

    # Tampered signature, invalid exp, expired token, and cross-flow replay are refused with 403.
    assert (await client.get(signed.lstrip("/") + "tamper", headers={"x-api-key": sys_key})).status_code == 403
    bad_exp = f"api/v1/tars/output-files/{run.flow_id}/100%25%20%E5%A0%B1%E8%A1%A8%20%282%29.csv?exp=abc&sig=deadbeef"
    assert (await client.get(bad_exp, headers={"x-api-key": sys_key})).status_code == 403
    non_ascii_sig = signed.split("&sig=")[0].lstrip("/") + "&sig=%E7%B0%BD%E7%AB%A0"
    assert (await client.get(non_ascii_sig, headers={"x-api-key": sys_key})).status_code == 403
    expired_path = sign_output_file_path(run.flow_id, stored_name, now=time.time() - 3600)
    assert expired_path is not None
    assert (await client.get(expired_path.lstrip("/"), headers={"x-api-key": sys_key})).status_code == 403
    cross_flow = signed.replace(str(run.flow_id), str(uuid4())).lstrip("/")
    assert (await client.get(cross_flow, headers={"x-api-key": sys_key})).status_code == 403

    # Unpublished file, symlink, and deleted file are refused with 404 even with a valid signature.
    unpublished_signed = sign_output_file_path(run.flow_id, "input.pdf")
    assert unpublished_signed is not None
    assert (await client.get(unpublished_signed.lstrip("/"), headers={"x-api-key": sys_key})).status_code == 404
    symlink_signed = sign_output_file_path(run.flow_id, "sym.txt")
    assert symlink_signed is not None
    assert (await client.get(symlink_signed.lstrip("/"), headers={"x-api-key": sys_key})).status_code == 404
    (flow_dir / stored_name).unlink()
    assert (await client.get(url, headers={"x-api-key": sys_key})).status_code == 404


@pytest.mark.usefixtures("sso_secret")
async def test_real_mcp_run_with_ref_header_returns_resource_link_and_downloads(client: AsyncClient, librechat):  # noqa: F811
    served, _ = librechat
    served["doc"] = b"pin,net\nA1,VCC\nB2,GND\n"
    system = await system_user()
    sys_key = await api_key_for(system.id)
    alice = await enter_workflow(client, "tars-link-alice", "link-alice")
    await add_flow(alice, await default_folder(alice), "echo_link", data=echo_flow_data())

    user_token = _chatting_tars_user.set("tars-link-alice")
    headers_token = current_request_headers_ctx.set({OUTPUT_FILE_REF_HEADER: "1"})
    try:
        parts = await get_tars_mcp_server().call_tool(
            "my_echo_link", {"input_value": "done", WORKFLOW_FILES_ARGUMENT: [ref("doc", "pins.csv")]}
        )
    finally:
        current_request_headers_ctx.reset(headers_token)
        _chatting_tars_user.reset(user_token)

    texts = [part for part in parts if isinstance(part, types.TextContent)]
    links = [part for part in parts if isinstance(part, types.ResourceLink)]
    assert [part.text for part in texts] == ["done"]
    assert len(links) == 1
    assert links[0].name == "pins.csv"
    assert links[0].size == len(served["doc"])
    assert links[0].meta is not None
    assert links[0].meta[ATTACHMENT_META_KEY] is True
    download_path = links[0].meta[WORKFLOW_FILE_META_KEY]

    downloaded = await client.get(download_path.lstrip("/"), headers={"x-api-key": sys_key})
    assert downloaded.status_code == 200
    assert downloaded.content == served["doc"]
