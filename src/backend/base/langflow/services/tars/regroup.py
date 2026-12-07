"""Move model selections saved under plain ``TARS`` to the maker groups (``TARS · OpenAI``, ...).

Flows saved before the maker groups name their model under ``TARS``. Those still run, but the
picker no longer lists a model there and marks the selection "Not available". So at startup
every saved selection of a ``TARS`` model whose maker has a group is rewritten to that group:
the model and its settings stay, only the provider (and its icon) change.

It runs on every start and changes nothing once nothing is left to move, so any deployment
moves its flows the first time it starts this version. It skips the run while the maker
groups are not registered or LiteLLM cannot say who makes a model, and runs again once the
background retry registers them, or on the next start;
a model LiteLLM no longer lists stays under ``TARS``. Only the flows themselves are rewritten,
not their saved versions.
"""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path
from typing import Any

from filelock import FileLock
from lfx.log.logger import logger
from sqlalchemy import String, cast
from sqlmodel import select

from langflow.services.database.models.flow.model import Flow
from langflow.services.deps import session_scope
from langflow.services.tars import models as tars_models

_LOCK_FILE = Path(tempfile.gettempdir()) / "langflow_tars_regroup.lock"
_MODEL_INPUT = "ModelInput"


def regroup_selections(value: Any, groups: dict[str, tars_models.Vendor]) -> tuple[Any, bool]:
    """``value`` (a flow's data, or any part of it) with its ``TARS`` model selections moved.

    ``groups`` maps a model name to the maker group it moves to. Returns the new value and
    whether anything moved; an unchanged value is returned as is.
    """
    if isinstance(value, list):
        moved = [regroup_selections(item, groups) for item in value]
        if not any(changed for _, changed in moved):
            return value, False
        return [item for item, _ in moved], True
    if not isinstance(value, dict):
        return value, False
    if value.get("_input_type") == _MODEL_INPUT and isinstance(value.get("value"), list):
        selection, changed = _moved_selection(value["value"], groups)
        return ({**value, "value": selection}, True) if changed else (value, False)
    moved = {key: regroup_selections(item, groups) for key, item in value.items()}
    if not any(changed for _, changed in moved.values()):
        return value, False
    return {key: item for key, (item, _) in moved.items()}, True


def _moved_selection(selection: list, groups: dict[str, tars_models.Vendor]) -> tuple[list, bool]:
    changed = False
    moved = []
    for entry in selection:
        vendor = groups.get(entry.get("name")) if isinstance(entry, dict) else None
        if vendor is None or entry.get("provider") != tars_models.PROVIDER:
            moved.append(entry)
            continue
        moved.append({**entry, "provider": vendor.provider, "icon": vendor.icon})
        changed = True
    return moved, changed


def _maker_groups() -> dict[str, tars_models.Vendor] | None:
    """Each gateway model's maker group, for the makers that have one; None when it cannot be told."""
    if not tars_models.registered_vendors():
        return None
    gateway = tars_models.current_gateway()
    if gateway is None:
        return None
    providers = tars_models.gateway_model_info(gateway).providers
    if not providers:
        return None
    registered = tars_models.registered_vendors()
    groups = {}
    for model, litellm_provider in providers.items():
        vendor = tars_models.vendor_of(litellm_provider)
        if vendor.provider in registered:
            groups[model] = vendor
    return groups


async def regroup_saved_flows() -> int:
    """Move every saved ``TARS`` selection to its maker group; returns how many flows changed."""
    groups = await asyncio.to_thread(_maker_groups)
    if groups is None:
        await logger.ainfo("TARS model groups: not moving saved selections yet (no groups or LiteLLM unread)")
        return 0
    changed = 0
    async with session_scope() as session:
        # A coarse text match narrows the scan; the walk decides what actually moves.
        stmt = select(Flow).where(cast(Flow.data, String).contains(f'"{tars_models.PROVIDER}"'))
        for flow in (await session.exec(stmt)).all():
            data, moved = regroup_selections(flow.data, groups)
            if moved:
                flow.data = data
                session.add(flow)
                changed += 1
    if changed:
        await logger.ainfo(f"TARS model groups: moved the model selections of {changed} saved flow(s)")
    return changed


async def regroup_saved_flows_on_startup() -> None:
    """Run :func:`regroup_saved_flows` once per start across workers; a failure never stops startup."""
    try:
        with FileLock(_LOCK_FILE, timeout=1):
            await regroup_saved_flows()
    except TimeoutError:
        await logger.adebug("TARS model groups: another worker is moving saved selections")
    except Exception as exc:  # noqa: BLE001 - startup must go on; the next start tries again
        await logger.awarning(f"TARS model groups: could not move saved selections: {exc}")
