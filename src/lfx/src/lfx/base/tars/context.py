"""The LibreChat tool call a flow run is serving, for the logs of the tools that run inside it.

langflow's TARS MCP server sets it around the flow run (``api/v1/tars/tools.py``) once it has staged
the call's attachments; components read it to tag every log line with the same ``call`` id LibreChat
logged when it sent the files, and with each staged file's LibreChat ``file_id``. Outside such a run
(the canvas playground, a direct API run) it is unset and logs say ``call=-``.
"""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class LibreChatCall:
    call: str
    file_ids: dict[str, str] = field(default_factory=dict)
    """Staged file name (as it lands in the flow's storage) -> LibreChat ``file_id``."""

    def file_id_of(self, path: str | Path) -> str:
        return self.file_ids.get(Path(path).name, "-")


librechat_call: ContextVar[LibreChatCall | None] = ContextVar("tars_librechat_call", default=None)


def current_librechat_call() -> LibreChatCall:
    return librechat_call.get() or LibreChatCall(call="-")
