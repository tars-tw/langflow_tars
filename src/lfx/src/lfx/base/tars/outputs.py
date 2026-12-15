"""Files a flow run hands back to the chat: written to the run's outbox, published by Chat Output.

A run's outbox is a private directory (``<storage data_dir>/.tars-outbox/<flow id>/<run key>/``) that tools
and components put the files they produce into: the File System tool (``write_file`` auto-attach,
``edit_file`` refresh, and ``attach_file``), Write File (``SaveToFileComponent`` with Local storage), or any
custom component through :func:`add_output_file`. Chat Output publishes them when its "Return Generated Files"
is on, together with any file connected to its Files input, into the flow's storage directory as
``<flow id>/<name>`` -- a key the file download routes serve -- and puts them on its message. The Playground shows
them on the reply, and a TARS.ai Workflow tool call returns them as MCP resources
(``langflow/services/tars/output_files.py``).

Only published files ever leave a run. Each has a ``.tars-output-<hash>`` marker beside it naming the file and
the name it is shown under, and the MCP side reads a file only through its marker, so a path that merely names
some other file in the flow's directory (a Chat Input attachment, a file the flow author uploaded) is never sent.
A published file always gets a name of its own (" (2)", " (3)", ...), so removing it never removes anything
else. Published files and their markers are removed once older than ``TARS_OUTPUT_FILE_TTL_SECONDS``; an outbox
is removed once its files are published, and an abandoned one after the same TTL.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import mimetypes
import os
import re
import shutil
import stat
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from lfx.log.logger import logger
from lfx.services.deps import get_settings_service, get_storage_service
from lfx.utils.file_path_security import flow_storage_scope

OUTBOX_DIRNAME = ".tars-outbox"
OUTPUT_MARKER_PREFIX = ".tars-output-"
TTL_ENV = "TARS_OUTPUT_FILE_TTL_SECONDS"
MAX_BYTES_ENV = "TARS_OUTPUT_FILE_MAX_BYTES"
MAX_FILES_ENV = "TARS_OUTPUT_FILE_MAX_COUNT"
DEFAULT_TTL_SECONDS = 24 * 60 * 60
DEFAULT_MAX_BYTES = 50 * 1024 * 1024
DEFAULT_MAX_FILES = 20
MAX_NAME_LENGTH = 200
"""Max UTF-8 bytes for a display name, leaving room under 255-byte NAME_MAX for `` (N)`` suffixes."""
MAX_NAME_ATTEMPTS = 100
MAX_STORED_NAME_LENGTH = MAX_NAME_LENGTH + len(f" ({MAX_NAME_ATTEMPTS})")

_OUTBOX_ATTR = "_tars_outbox_key"
_SOURCES_ATTR = "_tars_outbox_sources"
_SAFE_SEGMENT = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_HARDLINK_UNSUPPORTED_ERRNOS = frozenset(
    code
    for name in ("EPERM", "EOPNOTSUPP", "ENOTSUP", "EXDEV", "EMLINK")
    if isinstance(code := getattr(errno, name, None), int)
)

_MIME_TYPES: dict[str, str] = {
    ".csv": "text/csv",
    ".tsv": "text/tab-separated-values",
    ".md": "text/markdown",
    ".txt": "text/plain",
    ".json": "application/json",
    ".html": "text/html",
    ".htm": "text/html",
    ".pdf": "application/pdf",
    ".zip": "application/zip",
    ".doc": "application/msword",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xls": "application/vnd.ms-excel",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".ppt": "application/vnd.ms-powerpoint",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
}


@dataclass(frozen=True)
class PublishedFile:
    key: str
    """``<flow id>/<stored name>``, as Message.files takes it."""
    display_name: str
    """The name the file was produced under, before any " (2)" suffix."""


def env_int(name: str, default: int) -> int:
    try:
        value = int(os.getenv(name, "").strip() or default)
    except ValueError:
        return default
    return value if value > 0 else default


def max_file_bytes() -> int:
    return env_int(MAX_BYTES_ENV, DEFAULT_MAX_BYTES)


def guess_mime_type(name: str) -> str:
    """A file's MIME type from its name; slim containers lack most of ``mimetypes``' table."""
    suffix = Path(name).suffix.lower()
    return _MIME_TYPES.get(suffix) or mimetypes.guess_type(name)[0] or "application/octet-stream"


def _trim_utf8(text: str, max_bytes: int) -> str:
    """Truncates ``text`` to at most ``max_bytes`` UTF-8 bytes without splitting a character."""
    if max_bytes <= 0:
        return ""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def safe_output_name(name: Any, fallback: str = "file", *, max_bytes: int = MAX_NAME_LENGTH) -> str:
    """A single, visible file name segment keeping the produced name within UTF-8 byte limits."""
    base = name.replace("\\", "/").rsplit("/", 1)[-1] if isinstance(name, str) else ""
    # A name from a model or the filesystem may hold lone surrogates, which UTF-8 cannot encode.
    base = base.encode("utf-8", errors="ignore").decode("utf-8")
    base = re.sub(r"[\x00-\x1f\x7f]+", "", base)
    base = re.sub(r"\.{2,}", ".", base).strip().lstrip(".").strip()
    if not base:
        return fallback
    if len(base.encode("utf-8")) <= max_bytes:
        return base
    stem, dot, suffix = base.rpartition(".")
    if dot and stem and suffix:
        stem_budget = max_bytes - len(suffix.encode("utf-8")) - 1
        if stem_budget > 0:
            # Strip trailing dots and whitespace so trimming cannot form ".." with the suffix or break idempotency.
            trimmed_stem = re.sub(r"[.\s]+$", "", _trim_utf8(stem, stem_budget))
            if trimmed_stem:
                return f"{trimmed_stem}.{suffix}"
    return re.sub(r"[.\s]+$", "", _trim_utf8(base, max_bytes)) or fallback


def marker_name(stored_name: str) -> str:
    return f"{OUTPUT_MARKER_PREFIX}{hashlib.sha256(stored_name.encode('utf-8')).hexdigest()[:32]}"


def storage_data_dir() -> Path | None:
    """The local storage root, or None when files cannot be handed back (no storage, or S3)."""
    try:
        settings = get_settings_service()
        storage_type = getattr(getattr(settings, "settings", None), "storage_type", "local")
        if str(storage_type).lower() == "s3":
            return None
        storage = get_storage_service()
    except Exception as exc:  # noqa: BLE001 - uninitialized or broken service means no storage available
        logger.debug(f"[tars-outputs] storage service unavailable: {type(exc).__name__}: {exc!s}")
        return None
    data_dir = getattr(storage, "data_dir", None)
    return Path(str(data_dir)) if data_dir else None


def _flow_id(graph: Any) -> str | None:
    flow_id = getattr(graph, "flow_id", None)
    flow_id = str(flow_id) if flow_id else ""
    return flow_id if _SAFE_SEGMENT.match(flow_id) else None


def run_outbox(graph: Any, *, create: bool = False) -> Path | None:
    """The outbox of the run ``graph`` is executing, or None when it has no flow or storage.

    The key lives on the graph object, which is built for one run, so concurrent runs of one flow never
    share an outbox.
    """
    data_dir = storage_data_dir()
    flow_id = _flow_id(graph)
    if graph is None or data_dir is None or flow_id is None:
        return None
    key = getattr(graph, _OUTBOX_ATTR, None)
    # Only a key this module set: a stand-in graph object may answer any attribute with something else.
    if not isinstance(key, str) or not _SAFE_SEGMENT.match(key):
        key = uuid.uuid4().hex
        try:
            setattr(graph, _OUTBOX_ATTR, key)
        except (AttributeError, TypeError, ValueError):
            return None
    outbox = data_dir / OUTBOX_DIRNAME / flow_id / key
    if create:
        try:
            outbox.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            logger.warning(f"[tars-outputs] flow={flow_id} could not create run outbox: {exc!s}")
            return None
    return outbox


def share_outbox(parent: Any, child: Any) -> None:
    """Makes ``child``, a graph that runs part of ``parent``'s run (a Loop iteration), use its outbox."""
    if run_outbox(parent) is None:
        return
    with contextlib.suppress(AttributeError, TypeError, ValueError):
        setattr(child, _OUTBOX_ATTR, getattr(parent, _OUTBOX_ATTR))
        setattr(child, _SOURCES_ATTR, _outbox_sources(parent))


def _candidate_names(name: str):
    yield name
    stem, dot, suffix = name.rpartition(".")
    if not dot or not stem:
        stem, suffix = name, ""
    for n in range(2, MAX_NAME_ATTEMPTS + 1):
        yield f"{stem} ({n}).{suffix}" if suffix else f"{stem} ({n})"


def _create_exclusive(target: Path, source: Path) -> None:
    """Fallback when a filesystem forbids hardlinks: atomically creates ``target`` without overwriting."""
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    try:
        fh = os.fdopen(fd, "wb")
    except BaseException:
        os.close(fd)
        target.unlink(missing_ok=True)
        raise
    try:
        with fh, source.open("rb") as src:
            shutil.copyfileobj(src, fh)
    except BaseException:
        target.unlink(missing_ok=True)
        raise


def _link_free_name(directory: Path, name: str, source: Path) -> str | None:
    """Publishes ``source`` under the first free name in ``directory``; never overwrites an existing file."""
    use_exclusive = False
    for candidate in _candidate_names(name):
        target = directory / candidate
        if not use_exclusive:
            try:
                os.link(source, target)
            except FileExistsError:
                continue
            except OSError as exc:
                if exc.errno not in _HARDLINK_UNSUPPORTED_ERRNOS:
                    raise
                use_exclusive = True
            else:
                return candidate
        try:
            _create_exclusive(target, source)
        except FileExistsError:
            continue
        return candidate
    return None


def _write_temp(directory: Path, data: bytes) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    tmp = directory / f".tmp-{os.getpid()}-{time.monotonic_ns()}-{uuid.uuid4().hex[:8]}.part"
    tmp.write_bytes(data)
    return tmp


def _copy_to_temp(directory: Path, source: Path) -> Path:
    """Streams ``source`` into a temp file without loading it all into memory or following symlinks."""
    directory.mkdir(parents=True, exist_ok=True)
    tmp = directory / f".tmp-{os.getpid()}-{time.monotonic_ns()}-{uuid.uuid4().hex[:8]}.part"
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(source, flags)
        try:
            src = os.fdopen(fd, "rb")
        except BaseException:
            os.close(fd)
            raise
        with src, tmp.open("wb") as dst:
            if not stat.S_ISREG(os.fstat(src.fileno()).st_mode):
                msg = f"Not a regular file: {source.name}"
                raise OSError(errno.EINVAL, msg)
            shutil.copyfileobj(src, dst)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return tmp


def _outbox_sources(graph: Any) -> dict[str, str]:
    """Source -> outbox name of the files added from a known source this run; kept on the run's graph."""
    sources = getattr(graph, _SOURCES_ATTR, None)
    if not isinstance(sources, dict):
        sources = {}
        with contextlib.suppress(AttributeError, TypeError, ValueError):
            setattr(graph, _SOURCES_ATTR, sources)
    return sources


def has_output_source(graph: Any, source: str) -> bool:
    """Whether this run already put a file from ``source`` (e.g. a workspace path) in its outbox."""
    if graph is None:
        return False
    sources = getattr(graph, _SOURCES_ATTR, None)
    return isinstance(sources, dict) and source in sources


def add_output_file(graph: Any, name: str, data: bytes, *, source: str | None = None) -> str | None:
    """Puts a produced file in the run's outbox; returns the name it got there, or None.

    None when the run has nowhere to keep it (no flow id, S3 storage), the file is over
    ``TARS_OUTPUT_FILE_MAX_BYTES``, the outbox already holds ``TARS_OUTPUT_FILE_MAX_COUNT`` files, or a
    filesystem error prevents writing. A file with the same name and content as one already there is not
    added twice. ``source`` names where the file came from (a workspace path): a newer version from the
    same source replaces the one added before, so a file written and then edited goes back once, as it
    ended up.
    """
    if len(data) > max_file_bytes():
        return None
    outbox = run_outbox(graph, create=True)
    if outbox is None:
        return None
    try:
        if source is not None:
            sources = _outbox_sources(graph)
            previous = sources.pop(source, None)
            # Another source may share the entry (same name and content were added once); it stays for that one.
            if (
                isinstance(previous, str)
                and previous
                and "/" not in previous
                and not previous.startswith(".")
                and previous not in sources.values()
            ):
                (outbox / previous).unlink(missing_ok=True)
        added = _add_to_outbox(outbox, name, data)
    except OSError as exc:
        logger.warning(f"[tars-outputs] could not write outbox file {safe_output_name(name)}: {exc!s}")
        return None
    if added is not None and source is not None:
        _outbox_sources(graph)[source] = added
    return added


def _add_to_outbox(outbox: Path, name: str, data: bytes) -> str | None:
    safe = safe_output_name(name)
    digest = hashlib.sha256(data).hexdigest()
    existing = [entry for entry in outbox.iterdir() if entry.is_file() and not entry.name.startswith(".")]
    for entry in existing:
        if _same_stem(entry.name, safe) and _sha256_of(entry) == digest:
            return entry.name
    if len(existing) >= env_int(MAX_FILES_ENV, DEFAULT_MAX_FILES):
        return None
    tmp = _write_temp(outbox, data)
    try:
        return _link_free_name(outbox, safe, tmp)
    finally:
        tmp.unlink(missing_ok=True)


def _same_stem(stored: str, name: str) -> bool:
    return any(stored == candidate for candidate in _candidate_names(name))


def _sha256_of(path: Path) -> str | None:
    # Not hashlib.file_digest: it needs Python 3.11, and lfx still supports 3.10.
    digest = hashlib.sha256()
    try:
        with path.open("rb") as fh:
            while chunk := fh.read(1024 * 1024):
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()


def _regular_file(path: Path) -> bool:
    try:
        return stat.S_ISREG(path.lstat().st_mode)
    except (OSError, ValueError):
        return False


def _safe_mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _path_of(item: Any) -> list[str]:
    """The file paths an item connected to Chat Output's Files input names."""
    if item is None:
        return []
    if isinstance(item, str):
        return [item] if item else []
    if isinstance(item, list | tuple):
        return [path for value in item for path in _path_of(value)]
    if isinstance(item, dict):
        for key in ("file_path", "path"):
            value = item.get(key)
            if isinstance(value, str) and value:
                return [value]
        return []
    # Data (``file_path`` in its data, as File / Read File emit it), Message (its ``files``), Image (``path``).
    paths: list[str] = []
    data = getattr(item, "data", None)
    if isinstance(data, dict):
        paths.extend(_path_of({"file_path": data.get("file_path"), "path": data.get("path")}))
    files = getattr(item, "files", None)
    if isinstance(files, list | tuple):
        paths.extend(_path_of(files))
    path = getattr(item, "path", None)
    if not paths and isinstance(path, str) and path:
        paths.append(path)
    return paths


def _resolve_connected(raw: str, data_dir: Path, flow_dirs: list[Path], outbox: Path | None) -> Path | None:
    """A connected path, if it is a regular file in this flow's storage or this run's outbox."""
    path = Path(raw)
    if not path.is_absolute():
        path = data_dir / raw
    # lstat, not stat: a symlink is refused rather than followed out of the allowed directories.
    if path.name.startswith(".") or not _regular_file(path):
        return None
    try:
        resolved = path.resolve(strict=True)
    except (OSError, ValueError):
        return None
    for root in flow_dirs + ([outbox] if outbox else []):
        try:
            if resolved.parent == root.resolve():
                return resolved
        except (OSError, ValueError):
            continue
    return None


def purge_expired(flow_dir: Path, outbox_root: Path, ttl_seconds: int) -> None:
    """Removes published files, their markers and abandoned outboxes once unused for the TTL."""
    cutoff = time.time() - ttl_seconds
    try:
        markers = [entry for entry in flow_dir.iterdir() if entry.name.startswith(OUTPUT_MARKER_PREFIX)]
    except OSError:
        markers = []
    for marker in markers:
        try:
            if marker.stat().st_mtime > cutoff:
                continue
            record = read_marker_record(marker)
            if record is not None:
                stored = flow_dir / record["name"]
                if _regular_file(stored):
                    stored.unlink()
            marker.unlink()
        except OSError:
            continue
    try:
        outboxes = list(outbox_root.iterdir())
    except OSError:
        return
    for outbox in outboxes:
        try:
            if outbox.is_dir() and outbox.stat().st_mtime <= cutoff:
                shutil.rmtree(outbox, ignore_errors=True)
        except OSError:
            continue


def read_marker_record(marker: Path) -> dict[str, str] | None:
    try:
        record = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict):
        return None
    name, display = record.get("name"), record.get("display_name")
    if (
        not isinstance(name, str)
        or safe_output_name(name, "", max_bytes=MAX_STORED_NAME_LENGTH) != name
        or marker.name != marker_name(name)
    ):
        return None
    return {"name": name, "display_name": display if isinstance(display, str) and display else name}


def published_file(flow_dir: Path, stored_name: str) -> tuple[Path, str] | None:
    """A published output by its stored name: its path and display name, or None if it is not one."""
    if safe_output_name(stored_name, "", max_bytes=MAX_STORED_NAME_LENGTH) != stored_name:
        return None
    record = read_marker_record(flow_dir / marker_name(stored_name))
    if record is None or record["name"] != stored_name:
        return None
    path = flow_dir / stored_name
    return (path, record["display_name"]) if _regular_file(path) else None


def publish_outputs(graph: Any, *, include_outbox: bool, connected: Any = None) -> list[PublishedFile]:
    """Publishes the run's outbox (when asked) and the connected files into the flow's storage.

    Blocking; call it off the event loop. Fail-soft per file: one that is missing, unreadable, outside the
    flow's storage and the run's outbox, or over the size limit is logged and left out.
    """
    data_dir = storage_data_dir()
    flow_id = _flow_id(graph)
    if data_dir is None or flow_id is None:
        return []
    flow_dir = data_dir / flow_id
    # Playground uploads are stored under the typed ``flow-<id>`` folder, everything else under ``<id>``.
    connected_dirs = [flow_dir, data_dir / flow_storage_scope(flow_id)]
    outbox_root = data_dir / OUTBOX_DIRNAME / flow_id
    outbox = run_outbox(graph)
    # Return Generated Files is on by default, so most runs reach here with nothing produced: skip the
    # folder scans then. Expired files are purged by the next run that does return files.
    try:
        has_outbox = include_outbox and outbox is not None and outbox.is_dir()
    except OSError:
        has_outbox = False
    connected_paths = _path_of(connected)
    if not has_outbox and not connected_paths:
        return []

    published: list[PublishedFile] = []
    try:
        purge_expired(flow_dir, outbox_root, env_int(TTL_ENV, DEFAULT_TTL_SECONDS))

        sources: list[Path] = []
        for raw in connected_paths:
            resolved = _resolve_connected(raw, data_dir, connected_dirs, outbox)
            if resolved is None:
                logger.warning(f"[tars-outputs] flow={flow_id} connected file not returned: {safe_output_name(raw)}")
                continue
            sources.append(resolved)
        if has_outbox and outbox is not None:
            try:
                produced = [
                    entry for entry in outbox.iterdir() if _regular_file(entry) and not entry.name.startswith(".")
                ]
                sources.extend(sorted(produced, key=_safe_mtime))
            except OSError as exc:
                logger.warning(f"[tars-outputs] flow={flow_id} could not read run outbox: {exc!s}")

        max_bytes = max_file_bytes()
        max_files = env_int(MAX_FILES_ENV, DEFAULT_MAX_FILES)
        seen: set[Path] = set()
        for source in sources:
            if source in seen:
                continue
            seen.add(source)
            if len(published) >= max_files:
                logger.warning(f"[tars-outputs] flow={flow_id} more than {max_files} files; the rest are not returned")
                break
            display = safe_output_name(source.name)
            try:
                size = source.stat().st_size
            except OSError as exc:
                logger.warning(f"[tars-outputs] flow={flow_id} could not stat {display}: {exc!s}")
                continue
            if size > max_bytes:
                logger.warning(f"[tars-outputs] flow={flow_id} {display} ({size} bytes) is over {max_bytes} bytes")
                continue
            stored: str | None = None
            try:
                flow_dir.mkdir(parents=True, exist_ok=True)
                tmp = _copy_to_temp(flow_dir, source)
                try:
                    stored = _link_free_name(flow_dir, display, tmp)
                finally:
                    tmp.unlink(missing_ok=True)
                if stored is None:
                    logger.warning(f"[tars-outputs] flow={flow_id} no free name for {display}")
                    continue
                (flow_dir / marker_name(stored)).write_text(
                    json.dumps({"name": stored, "display_name": display}, ensure_ascii=False), encoding="utf-8"
                )
            except OSError as exc:
                if stored is not None:
                    with contextlib.suppress(OSError):
                        (flow_dir / stored).unlink(missing_ok=True)
                logger.warning(f"[tars-outputs] flow={flow_id} could not publish {display}: {exc!s}")
                continue
            published.append(PublishedFile(key=f"{flow_id}/{stored}", display_name=display))
            logger.info(f"[tars-outputs] flow={flow_id} returned {display} as {stored} bytes={size}")
    finally:
        if include_outbox and outbox is not None:
            shutil.rmtree(outbox, ignore_errors=True)
    return published
