"""The files a Workflow tool call hands back to TARS.ai, as MCP resource links or embedded resources.

A flow's Chat Output publishes the files it returns into the flow's storage (``lfx.base.tars.outputs``) and puts
their keys on its message; the TARS MCP server collects those keys from the run and hands each back to TARS.ai.

Only a published file of the called flow is sent: the key must be ``<flow id>/<name>`` for that flow and the file
must have its publish marker.

Delivery modes:
* **Out-of-band link mode** (when the request carries ``x-tars-output-file-ref: 1`` and Langflow's signing secret
  is available): each file goes back as a lightweight ``resource_link`` whose ``_meta`` carries a short-lived
  HMAC-signed relative path under ``/api/v1/tars/output-files/{flow_id}/{file_name}``. TARS.ai streams the file
  out-of-band over HTTP, avoiding SSE single-line limits and base64 expansion. Budget defaults to 100 MB.
* **Inline fallback** (older TARS.ai or generic MCP clients without the header): each file goes back as a base64
  ``resource`` part. Because the MCP server answers over SSE on one line and TARS.ai caps an SSE line at 5 MB,
  the inline budget defaults to 3.5 MB.

In both modes, ``TARS_OUTPUT_FILES_MAX_TOTAL_BYTES`` overrides the total reply budget, ``TARS_OUTPUT_FILE_MAX_BYTES``
caps any single file, and files left out are described in text instead.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import time
from typing import TYPE_CHECKING, Literal
from urllib.parse import quote

import anyio.to_thread
from lfx.base.tars.outputs import env_int, guess_mime_type, max_file_bytes, published_file, storage_data_dir
from lfx.log.logger import logger
from mcp import types

from langflow.services.deps import get_settings_service

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path
    from uuid import UUID

ATTACHMENT_META_KEY = "tars/attachment"
"""TARS.ai's ``MCP_ATTACHMENT_META_KEY``: save the part as a file whatever its type."""
WORKFLOW_FILE_META_KEY = "tars/workflowFile"
"""TARS.ai's ``MCP_WORKFLOW_FILE_META_KEY``: signed relative path on Langflow for out-of-band download."""
OUTPUT_FILE_REF_HEADER = "x-tars-output-file-ref"
"""Request header sent by TARS.ai when it supports downloading ``resource_link`` output files out-of-band."""
OUTPUT_FILE_ROUTE_PREFIX = "/api/v1/tars/output-files"

MAX_TOTAL_BYTES_ENV = "TARS_OUTPUT_FILES_MAX_TOTAL_BYTES"
DEFAULT_MAX_TOTAL_BYTES = 3584 * 1024
"""Inline SSE fallback cap (3.5 MB raw); base64 expands it by a third, leaving ~340 KB of TARS.ai's 5 MB SSE line."""
DEFAULT_MAX_LINK_TOTAL_BYTES = 100 * 1024 * 1024
"""Out-of-band link mode total cap (100 MB raw per reply); no file bytes travel through SSE."""
LINK_TTL_SECONDS = 10 * 60
"""Lifetime of a signed output-file download reference; TARS.ai fetches immediately after the tool call."""
STREAM_CHUNK_BYTES = 64 * 1024

_SIGNATURE_CONTEXT = "langflow-tars-output-file"
_CALL_ID = re.compile(r"[\w.:-]{1,128}", re.ASCII)

ReturnedPart = types.TextContent | types.EmbeddedResource | types.ResourceLink
SignatureStatus = Literal["ok", "expired", "invalid"]


def wants_file_links(headers: Mapping[str, str] | None) -> bool:
    """Whether the MCP caller advertised support for out-of-band output file links."""
    if headers is None:
        return False
    try:
        value = headers.get(OUTPUT_FILE_REF_HEADER, "")
    except Exception:  # noqa: BLE001
        return False
    return isinstance(value, str) and value.strip() == "1"


def sanitize_call_id(value: str | None) -> str:
    """A log-safe correlation id from the optional ``c`` query parameter, or ``-``."""
    return value if isinstance(value, str) and _CALL_ID.fullmatch(value) else "-"


def _signing_secret() -> str | None:
    """Langflow's own signing secret for output-file download references, or None if unavailable."""
    try:
        secret = get_settings_service().auth_settings.SECRET_KEY.get_secret_value()
    except Exception:  # noqa: BLE001
        return None
    return secret if isinstance(secret, str) and secret else None


def _compute_signature(secret: str, flow_id: UUID | str, stored_name: str, expires: int) -> str:
    payload = f"{_SIGNATURE_CONTEXT}:{flow_id}:{stored_name}:{expires}".encode()
    digest = hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def sign_output_file_path(
    flow_id: UUID | str,
    stored_name: str,
    *,
    now: float | None = None,
    secret: str | None = None,
) -> str | None:
    """Relative signed download path for one published output file, or None when signing is unavailable."""
    key = secret if secret is not None else _signing_secret()
    if not key:
        return None
    expires = int((time.time() if now is None else now) + LINK_TTL_SECONDS)
    sig = _compute_signature(key, flow_id, stored_name, expires)
    return f"{OUTPUT_FILE_ROUTE_PREFIX}/{flow_id}/{quote(stored_name, safe='')}?exp={expires}&sig={sig}"


def verify_output_file_signature(
    flow_id: UUID | str,
    stored_name: str,
    expires: int | None,
    signature: str,
    *,
    now: float | None = None,
    secret: str | None = None,
) -> SignatureStatus:
    """Checks an output-file download signature; distinguishes expired tokens from invalid ones for logs."""
    key = secret if secret is not None else _signing_secret()
    if not key or not signature or not isinstance(expires, int) or isinstance(expires, bool) or expires <= 0:
        return "invalid"
    # compare_digest raises on non-ASCII text, and the signature comes straight from the query string.
    if not signature.isascii():
        return "invalid"
    expected = _compute_signature(key, flow_id, stored_name, expires)
    if not hmac.compare_digest(signature, expected):
        return "invalid"
    current = time.time() if now is None else now
    return "expired" if expires < int(current) else "ok"


def attachment_disposition(display_name: str) -> str:
    """RFC 5987 Content-Disposition header for a downloaded output file."""
    cleaned = display_name.encode("utf-8", errors="ignore").decode("utf-8").strip() if display_name else ""
    encoded = quote(cleaned or "download", safe="")
    return f"attachment; filename*=UTF-8''{encoded}"


def resolve_published_output(flow_id: UUID | str, stored_name: str) -> tuple[Path, str, int] | None:
    """Resolves a published output file to ``(path, display_name, size)``, or None if not published."""
    data_dir = storage_data_dir()
    if data_dir is None:
        return None
    found = published_file(data_dir / str(flow_id), stored_name)
    if found is None:
        return None
    path, display_name = found
    try:
        size = _size(path)
    except OSError:
        return None
    return path, display_name, size


def _size(path: Path) -> int:
    return path.stat().st_size


def _read(path: Path) -> bytes:
    return path.read_bytes()


def _too_large_note(display_name: str, size: int) -> types.TextContent:
    return types.TextContent(
        type="text",
        text=f'File "{display_name}" ({size} bytes) was produced but is too large to attach to the reply.',
    )


async def returned_file_parts(
    flow_id: UUID | str,
    keys: list[str],
    *,
    head: str,
    link_mode: bool = False,
) -> list[ReturnedPart]:
    """The MCP parts for the published files ``keys`` names, plus a note for each one left out."""
    data_dir = storage_data_dir()
    if data_dir is None or not keys:
        return []
    flow_dir = data_dir / str(flow_id)
    per_file = max_file_bytes()
    secret = _signing_secret() if link_mode else None
    use_links = bool(link_mode and secret)
    if link_mode and not use_links:
        await logger.awarning(f"{head} output-file signing secret unavailable; falling back to inline resources")
    default_budget = DEFAULT_MAX_LINK_TOTAL_BYTES if use_links else DEFAULT_MAX_TOTAL_BYTES
    budget = env_int(MAX_TOTAL_BYTES_ENV, default_budget)
    parts: list[ReturnedPart] = []
    sent: list[str] = []
    for key in keys:
        owner, _, stored = key.replace("\\", "/").partition("/")
        if owner != str(flow_id) or not stored or "/" in stored:
            await logger.awarning(f"{head} returned file key {key!r} is not a file of this flow, skipped")
            continue
        found = await anyio.to_thread.run_sync(published_file, flow_dir, stored)
        if found is None:
            await logger.awarning(f"{head} returned file {stored} is not published in the flow folder, skipped")
            continue
        path, display_name = found
        try:
            stat_size = await anyio.to_thread.run_sync(_size, path)
        except OSError as e:
            await logger.awarning(f"{head} returned file {stored} unreadable: {e!s}")
            continue
        if stat_size > per_file or stat_size > budget:
            await logger.awarning(
                f"{head} returned file {display_name} ({stat_size} bytes) over the reply limit "
                f"(per_file={per_file}, remaining_budget={budget})"
            )
            parts.append(_too_large_note(display_name, stat_size))
            continue
        mime_type = guess_mime_type(display_name)
        if use_links:
            signed_path = sign_output_file_path(flow_id, stored, secret=secret)
            if signed_path is None:
                await logger.awarning(f"{head} could not sign download path for {stored}, skipped")
                continue
            budget -= stat_size
            parts.append(
                types.ResourceLink(
                    type="resource_link",
                    name=display_name,
                    uri=f"file:///{quote(display_name, safe='')}",
                    mimeType=mime_type,
                    size=stat_size,
                    _meta={
                        ATTACHMENT_META_KEY: True,
                        WORKFLOW_FILE_META_KEY: signed_path,
                    },
                )
            )
            sent.append(f"{display_name} ({mime_type}, {stat_size} bytes, link, stored as {stored})")
            continue
        try:
            data = await anyio.to_thread.run_sync(_read, path)
        except OSError as e:
            await logger.awarning(f"{head} returned file {stored} unreadable: {e!s}")
            continue
        size = len(data)
        if size > per_file or size > budget:
            await logger.awarning(f"{head} returned file {display_name} ({size} bytes) over the reply limit")
            parts.append(_too_large_note(display_name, size))
            continue
        budget -= size
        parts.append(
            types.EmbeddedResource(
                type="resource",
                resource=types.BlobResourceContents(
                    uri=f"file:///{quote(display_name, safe='')}",
                    mimeType=mime_type,
                    blob=base64.b64encode(data).decode("ascii"),
                    _meta={ATTACHMENT_META_KEY: True},
                ),
            )
        )
        sent.append(f"{display_name} ({mime_type}, {size} bytes, stored as {stored})")
    # One line names every file TARS.ai gets to offer for download, to match against its `[mcp/files]` log.
    mode = "link" if use_links else "inline"
    listed = "; ".join(sent) if sent else "none"
    await logger.ainfo(
        f"{head} files for TARS.ai to download (mode={mode}): {len(sent)} of {len(keys)} returned -- {listed}"
    )
    return parts
