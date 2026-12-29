"""Which pwc_tars user a run may act as when nobody is at the browser.

TARS components reach pwc_tars as ``request_variables["TARS_USER_ID"]``. LibreChat and
pwc_tars's own chat name that user in a header on the system account's key, and the canvas
takes it from the actor cookie. Two cases are left, and both are settled here.

A run a trigger started has no caller at all, so it acts as the pwc_tars user linked to the
account it executes as: the flow's owner, who armed the trigger.

A run any other credential started must not get to choose. The header is a claim, and only
the system account's key is trusted to make it for someone else, so the pwc_tars variables
of every other caller are dropped, except a user id that names the caller's own account.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from uuid import UUID

from lfx.log.logger import logger

from langflow.services.deps import session_scope
from langflow.services.tars.accounts import find_system_account, find_tars_id
from langflow.services.tars.actor import TARS_USER_VARIABLE
from langflow.services.triggers.constants import TRIGGER_FAMILIES

if TYPE_CHECKING:
    from collections.abc import Mapping

TARS_VARIABLE_PREFIX = "TARS_"


def _as_uuid(value: UUID | str | None) -> UUID | None:
    if isinstance(value, UUID):
        return value
    try:
        return UUID(str(value)) if value else None
    except ValueError:
        return None


async def apply_trigger_owner(graph: Any, langflow_user_id: UUID | str | None, principal: Any) -> None:
    """Give a graph a trigger is running the pwc_tars id of the account it executes as.

    Only for the trigger families, where the run is the owner's own unattended work, and
    never over a ``TARS_USER_ID`` the run already carries. An unlinked account, such as the
    system account, gets nothing, and its TARS components are refused as before.
    """
    if getattr(principal, "family", None) not in TRIGGER_FAMILIES:
        return
    user_id = _as_uuid(langflow_user_id)
    if user_id is None:
        return
    context = dict(graph.context)
    request_variables = dict(context.get("request_variables") or {})
    if request_variables.get(TARS_USER_VARIABLE):
        return
    async with session_scope() as db:
        tars_id = await find_tars_id(db, user_id)
    if not tars_id:
        return
    request_variables[TARS_USER_VARIABLE] = tars_id
    context["request_variables"] = request_variables
    graph.context = context


def _is_tars_variable(name: object) -> bool:
    return isinstance(name, str) and name.upper().startswith(TARS_VARIABLE_PREFIX)


async def trusted_request_variables(
    variables: Mapping[str, Any] | None, caller_id: UUID | str | None
) -> dict[str, Any]:
    """``variables`` as this caller may set them: the pwc_tars ones only from the system account.

    Anyone else keeps a ``TARS_USER_ID`` that names their own linked pwc_tars user, which
    claims nothing they are not, and loses every other pwc_tars variable.
    """
    kept = dict(variables or {})
    claimed = [name for name in kept if _is_tars_variable(name)]
    if not claimed:
        return kept
    caller = _as_uuid(caller_id)
    async with session_scope() as db:
        system = await find_system_account(db)
        if system is not None and caller is not None and system.id == caller:
            return kept
        own_tars_id = await find_tars_id(db, caller) if caller is not None else None
    named_user = str(kept.get(TARS_USER_VARIABLE) or "").strip()
    for name in claimed:
        del kept[name]
    if own_tars_id and named_user == own_tars_id:
        kept[TARS_USER_VARIABLE] = own_tars_id
    dropped = sorted(name for name in claimed if name not in kept)
    if dropped:
        await logger.awarning("Dropped pwc_tars request variables %s: only the system account may set them", dropped)
    return kept
