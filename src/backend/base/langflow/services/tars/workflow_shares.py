"""Workflow project sharing: which Langflow projects pwc_tars says a person may use, and how.

pwc_tars keeps the shares (``sys_workflow_permission``): a project goes to a pwc_tars user or
group as viewer, editor or owner. LibreChat writes them; Langflow only reads them, through
``/api/langflow-service/workflow-permissions`` with the service key, to let
``TarsAuthorizationService`` decide what a person who is not the project's creator may do.

* A person's roles are cached for ``ROLES_TTL_SECONDS``; LibreChat asks Langflow to drop the
  cache after saving a share, so changes show up at once. Langflow runs one worker, so the
  in-process cache is the only copy.
* pwc_tars being unreachable means no shares for now (creators are unaffected): the failure is
  cached briefly so every check does not wait on the same timeout.
* When a project is deleted, or its creator's flows are handed to the system account, the
  shares are removed from pwc_tars too (best effort; a leftover share points at nothing).
"""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING
from uuid import UUID

import httpx
from lfx.log.logger import logger

from langflow.services.tars.models import SERVICE_KEY_HEADER, is_configured, tars_base_url, tars_service_key

if TYPE_CHECKING:
    from collections.abc import Iterable

ROLE_VIEWER = "viewer"
ROLE_EDITOR = "editor"
ROLE_OWNER = "owner"
ROLE_RANK = {ROLE_VIEWER: 0, ROLE_EDITOR: 1, ROLE_OWNER: 2}

PERMISSIONS_PATH = "/api/langflow-service/workflow-permissions"
ROLES_TTL_SECONDS = 30.0
FAILURE_TTL_SECONDS = 5.0
TARS_ID_TTL_SECONDS = 300.0
_TIMEOUT_SECONDS = 5.0

# tars_id -> (expires_at, {project_id: role})
_roles: dict[str, tuple[float, dict[UUID, str]]] = {}
# Langflow user id -> (expires_at, tars_id or None)
_tars_ids: dict[UUID, tuple[float, str | None]] = {}
# Cleanup calls still running (a reference keeps them from being garbage-collected mid-flight).
_pending: set[asyncio.Task] = set()


def _headers() -> dict[str, str]:
    return {SERVICE_KEY_HEADER: tars_service_key()}


def _parse_roles(payload: dict) -> dict[UUID, str]:
    roles: dict[UUID, str] = {}
    for item in (payload.get("data") or {}).get("projects") or []:
        role = item.get("role")
        if role not in ROLE_RANK:
            continue
        try:
            roles[UUID(str(item.get("project_id")))] = role
        except (TypeError, ValueError):
            continue
    return roles


async def _fetch_roles(tars_id: str) -> dict[UUID, str]:
    async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS) as client:
        response = await client.get(
            f"{tars_base_url()}{PERMISSIONS_PATH}/user", params={"user_id": tars_id}, headers=_headers()
        )
    response.raise_for_status()
    return _parse_roles(response.json())


async def shared_project_roles(tars_id: str | None) -> dict[UUID, str]:
    """``{project_id: role}`` for the projects shared with the pwc_tars user (their own are not listed)."""
    if not tars_id or not is_configured():
        return {}
    now = time.monotonic()
    cached = _roles.get(tars_id)
    if cached is not None and cached[0] > now:
        return cached[1]
    try:
        roles = await _fetch_roles(tars_id)
        expires_at = now + ROLES_TTL_SECONDS
    except Exception as exc:  # noqa: BLE001 - any failure means "no shares for now", never an error page
        logger.warning(f"Could not read Workflow shares for tars user {tars_id} from pwc_tars: {exc}")
        roles = {}
        expires_at = now + FAILURE_TTL_SECONDS
    _roles[tars_id] = (expires_at, roles)
    return roles


async def linked_tars_id(user_id: UUID) -> str | None:
    """The pwc_tars user behind a Langflow account (the link rarely changes, so it is cached)."""
    now = time.monotonic()
    cached = _tars_ids.get(user_id)
    if cached is not None and cached[0] > now:
        return cached[1]
    from langflow.services.deps import session_scope
    from langflow.services.tars.accounts import find_tars_id

    async with session_scope() as db:
        tars_id = await find_tars_id(db, user_id)
    _tars_ids[user_id] = (now + TARS_ID_TTL_SECONDS, tars_id)
    return tars_id


async def roles_for_account(user_id: UUID | None) -> dict[UUID, str]:
    """``{project_id: role}`` for the projects shared with the person behind a Langflow account."""
    if user_id is None or not is_configured():
        return {}
    try:
        tars_id = await linked_tars_id(user_id)
    except Exception as exc:  # noqa: BLE001 - an unreadable link means no shares, not a failed request
        logger.warning(f"Could not find the tars user of Langflow account {user_id}: {exc}")
        return {}
    return await shared_project_roles(tars_id)


def invalidate(tars_ids: Iterable[str] | None = None) -> int:
    """Forget cached roles (everyone's when ``tars_ids`` is None); returns how many entries went."""
    if tars_ids is None:
        count = len(_roles)
        _roles.clear()
        return count
    count = 0
    for tars_id in tars_ids:
        if _roles.pop(str(tars_id), None) is not None:
            count += 1
    return count


def clear_caches() -> None:
    """Forget everything (tests, or after an account link changes)."""
    _roles.clear()
    _tars_ids.clear()


async def forget_project_shares(
    *, project_ids: Iterable[UUID | str] = (), owner_tars_ids: Iterable[str] = ()
) -> int | None:
    """Remove pwc_tars shares of deleted projects, or of every project a creator had; best effort.

    Returns how many shares pwc_tars removed, or None when it was not asked or could not be reached.
    """
    body: dict[str, list[str]] = {}
    project_list = [str(project_id) for project_id in project_ids if project_id]
    owner_list = [str(tars_id) for tars_id in owner_tars_ids if tars_id]
    if project_list:
        body["project_ids"] = project_list
    if owner_list:
        body["project_owner_ids"] = owner_list
    if not body or not is_configured():
        return None
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS) as client:
            response = await client.post(f"{tars_base_url()}{PERMISSIONS_PATH}/delete", json=body, headers=_headers())
        response.raise_for_status()
        deleted = int(((response.json().get("data") or {}).get("deleted")) or 0)
    except Exception as exc:  # noqa: BLE001 - a leftover share points at nothing; never fail the caller
        logger.warning(f"Could not remove Workflow shares {body} from pwc_tars: {exc}")
        return None
    finally:
        invalidate()
    return deleted


def schedule_forget_project_shares(
    *, project_ids: Iterable[UUID | str] = (), owner_tars_ids: Iterable[str] = ()
) -> asyncio.Task | None:
    """Run ``forget_project_shares`` in the background so the caller's response does not wait on pwc_tars."""
    project_list = [str(project_id) for project_id in project_ids if project_id]
    owner_list = [str(tars_id) for tars_id in owner_tars_ids if tars_id]
    if not (project_list or owner_list) or not is_configured():
        return None
    task = asyncio.get_running_loop().create_task(
        forget_project_shares(project_ids=project_list, owner_tars_ids=owner_list)
    )
    _pending.add(task)
    task.add_done_callback(_pending.discard)
    return task
