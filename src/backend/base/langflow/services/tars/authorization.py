"""TARS authorization plugin: Workflow projects shared through pwc_tars.

Langflow's route guards let a resource's creator through on their own (owner override) and ask
the authorization service about everyone else. With ``LANGFLOW_AUTHZ_ENABLED=true`` this
service answers from the project shares pwc_tars keeps (see ``workflow_shares``):

* A project is shared as a whole; its flows follow the project.

  ========================================  ======  ======  =====
  action                                    viewer  editor  owner
  ========================================  ======  ======  =====
  project read (see it, open, download)       ✓       ✓       ✓
  project write (rename, settings)                            ✓
  project delete                                              ✓
  project audit_read                                  ✓       ✓
  flow read / execute (open, Playground)      ✓       ✓       ✓
  flow write / create (edit, add, import)             ✓       ✓
  flow audit_read                                     ✓       ✓
  flow delete / deploy                                        ✓
  ========================================  ======  ======  =====

* Every other resource (variables, files, knowledge bases, deployments, connections, ...) stays
  with its owner, as before: someone else's is refused, an ownerless (instance / system) one and
  creating a new one are allowed.
* Superusers get nothing extra: pwc_tars admins see other people's work by switching workspace.
* Cross-user fetch is on, so routes load a shared project or flow by id and leave the decision
  here; whatever is refused looks "not found" to the caller.

Registered by ``register_tars_authorization`` when Langflow is linked to pwc_tars
(``TARS_SERVICE_KEY``); it only takes effect once ``LANGFLOW_AUTHZ_ENABLED`` is true.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from uuid import UUID

from lfx.log.logger import logger
from lfx.services.authorization.base import BaseAuthorizationService, ResourceVisibilityScope
from sqlmodel import col, select

from langflow.services.tars import workflow_shares
from langflow.services.tars.models import is_configured
from langflow.services.tars.workflow_shares import ROLE_EDITOR, ROLE_OWNER, ROLE_VIEWER

if TYPE_CHECKING:
    from collections.abc import Sequence

    from lfx.services.settings.service import SettingsService

PROJECT_ACTIONS: dict[str, frozenset[str]] = {
    ROLE_VIEWER: frozenset({"read"}),
    ROLE_EDITOR: frozenset({"read", "audit_read"}),
    ROLE_OWNER: frozenset({"read", "write", "delete", "audit_read"}),
}
FLOW_ACTIONS: dict[str, frozenset[str]] = {
    ROLE_VIEWER: frozenset({"read", "execute"}),
    ROLE_EDITOR: frozenset({"read", "execute", "write", "create", "audit_read"}),
    ROLE_OWNER: frozenset({"read", "execute", "write", "create", "delete", "deploy", "audit_read"}),
}
SHARED_ACTIONS = {"project": PROJECT_ACTIONS, "flow": FLOW_ACTIONS}
# What anyone may do with an ownerless (system-managed) project or flow.
OWNERLESS_ACTIONS: dict[str, frozenset[str]] = {
    "project": frozenset({"read"}),
    "flow": frozenset({"read", "execute"}),
}
# Context key a guard puts the owner under, for the resources that are never shared.
OWNER_CONTEXT_KEYS = {
    "deployment": "deployment_user_id",
    "knowledge_base": "kb_user_id",
    "variable": "variable_user_id",
    "file": "file_user_id",
    "share": "share_user_id",
    "provider_account": "provider_account_user_id",
    "connection": "connection_owner_id",
    "voice": "voice_user_id",
}


def _as_uuid(value: Any) -> UUID | None:
    if value is None or isinstance(value, UUID):
        return value
    try:
        return UUID(str(value))
    except (TypeError, ValueError):
        return None


def _parse_object(obj: str) -> tuple[str, str | None]:
    """``"flow:<id>"`` -> ``("flow", "<id>")``; a wildcard (``flow:*``) gives ``None``."""
    kind, _, raw_id = str(obj).partition(":")
    return kind, (None if raw_id in {"", "*"} else raw_id)


def _domain_project(domain: str | None) -> UUID | None:
    kind, _, raw_id = str(domain or "").partition(":")
    return _as_uuid(raw_id) if kind == "project" else None


def _role_allows(kind: str, role: str | None, act: str) -> bool:
    return role is not None and act in SHARED_ACTIONS[kind].get(role, frozenset())


class _Lookups:
    """Owners and projects of the flows / projects one decision batch mentions, read once."""

    def __init__(self) -> None:
        self.flows: dict[UUID, tuple[UUID | None, UUID | None]] = {}  # id -> (owner, project)
        self.projects: dict[UUID, UUID | None] = {}  # id -> owner

    async def load(self, flow_ids: set[UUID], project_ids: set[UUID]) -> None:
        if not flow_ids and not project_ids:
            return
        from langflow.services.database.models.flow.model import Flow
        from langflow.services.database.models.folder.model import Folder
        from langflow.services.deps import session_scope

        async with session_scope() as session:
            if flow_ids:
                rows = await session.exec(
                    select(Flow.id, Flow.user_id, Flow.folder_id).where(col(Flow.id).in_(flow_ids))
                )
                for flow_id, owner_id, folder_id in rows.all():
                    self.flows[flow_id] = (owner_id, folder_id)
                    if folder_id is not None:
                        project_ids.add(folder_id)
            if project_ids:
                rows = await session.exec(select(Folder.id, Folder.user_id).where(col(Folder.id).in_(project_ids)))
                for project_id, owner_id in rows.all():
                    self.projects[project_id] = owner_id


class TarsAuthorizationService(BaseAuthorizationService):
    """Shares Workflow projects (and their flows) the way pwc_tars says; everything else stays private."""

    SUPPORTS_CROSS_USER_FETCH = True

    def __init__(self, settings_service: SettingsService) -> None:
        super().__init__()
        self.settings_service = settings_service
        self.set_ready()

    async def is_enabled(self) -> bool:
        return bool(self.settings_service.auth_settings.AUTHZ_ENABLED)

    async def enforce(
        self,
        *,
        user_id: UUID,
        domain: str,
        obj: str,
        act: str,
        context: dict[str, Any] | None = None,
    ) -> bool:
        results = await self.batch_enforce(user_id=user_id, domain=domain, requests=[(obj, act)], context=context)
        return results[0]

    async def batch_enforce(
        self,
        *,
        user_id: UUID,
        domain: str,
        requests: Sequence[tuple[str, str]],
        context: dict[str, Any] | None = None,
    ) -> list[bool]:
        context = context or {}
        parsed = [(*_parse_object(obj), str(act)) for obj, act in requests]
        destination = _as_uuid(context.get("folder_id")) or _domain_project(domain)

        flow_ids = {uid for kind, rid, _act in parsed if kind == "flow" and (uid := _as_uuid(rid)) is not None}
        project_ids = {uid for kind, rid, _act in parsed if kind == "project" and (uid := _as_uuid(rid)) is not None}
        if destination is not None and any(kind in SHARED_ACTIONS for kind, _rid, _act in parsed):
            project_ids.add(destination)
        lookups = _Lookups()
        await lookups.load(flow_ids, project_ids)

        roles: dict[UUID, str] | None = None

        async def role_of(project_id: UUID | None) -> str | None:
            nonlocal roles
            if project_id is None:
                return None
            if roles is None:
                roles = await workflow_shares.roles_for_account(user_id)
            return roles.get(project_id)

        results: list[bool] = []
        for kind, resource_id, act in parsed:
            try:
                if kind == "flow":
                    allowed = await self._flow_allowed(
                        user_id, _as_uuid(resource_id), act, destination, context, lookups, role_of
                    )
                elif kind == "project":
                    allowed = await self._project_allowed(
                        user_id, _as_uuid(resource_id), resource_id is None, act, destination, lookups, role_of
                    )
                else:
                    allowed = self._private_allowed(user_id, kind, resource_id, context)
            except Exception:  # noqa: BLE001 - fail closed on one request without losing the rest
                logger.exception(f"Workflow share check failed for {kind}:{resource_id} {act}; denying")
                allowed = False
            results.append(allowed)
        return results

    async def _flow_allowed(self, user_id, flow_id, act, destination, context, lookups, role_of) -> bool:
        if flow_id is None or flow_id not in lookups.flows:
            # A new flow (or a probe): it goes into ``destination``, which decides.
            if destination is None:
                return True
            container_owner = _as_uuid(context.get("folder_user_id")) or lookups.projects.get(destination)
            if container_owner == user_id:
                return True
            if destination not in lookups.projects or container_owner is None:
                # A missing or system-managed project is never a target for somebody else's flow.
                return act != "create" and container_owner is None and act in OWNERLESS_ACTIONS["flow"]
            return _role_allows("flow", await role_of(destination), act)

        owner_id, project_id = lookups.flows[flow_id]
        if owner_id is None:
            return act in OWNERLESS_ACTIONS["flow"]
        # A move names the project the flow goes to: never into someone else's.
        target = destination or project_id
        if target != project_id and lookups.projects.get(target) != owner_id:
            return False
        if owner_id == user_id:
            return True
        return _role_allows("flow", await role_of(target), act)

    async def _project_allowed(self, user_id, project_id, wildcard, act, destination, lookups, role_of) -> bool:
        if wildcard:
            if destination is None or lookups.projects.get(destination) == user_id:
                return True
            return _role_allows("project", await role_of(destination), act)
        if project_id is None or project_id not in lookups.projects:
            return act == "create"
        owner_id = lookups.projects[project_id]
        if owner_id == user_id:
            return True
        if owner_id is None:
            return act in OWNERLESS_ACTIONS["project"]
        return _role_allows("project", await role_of(project_id), act)

    @staticmethod
    def _private_allowed(user_id: UUID, kind: str, resource_id: str | None, context: dict[str, Any]) -> bool:
        """Resources that are never shared: creating is fine, someone else's is not."""
        if resource_id is None:
            return True
        key = OWNER_CONTEXT_KEYS.get(kind)
        if key is None or key not in context:
            # The caller could not say whose it is (a list filter, the UI permission probe): the
            # owner override already let the owner through, so this is someone else's.
            return False
        owner_id = _as_uuid(context.get(key))
        return owner_id is None or owner_id == user_id

    async def get_resource_visibility(
        self,
        *,
        user_id: UUID,
        resource_type: str,
        domain: str = "*",  # noqa: ARG002 - shares are not scoped by domain
        act: str = "read",
        context: dict[str, Any] | None = None,  # noqa: ARG002
    ) -> ResourceVisibilityScope:
        """Shared projects (for projects and the flows in them); nothing more for other resources."""
        if resource_type not in SHARED_ACTIONS:
            return ResourceVisibilityScope()
        roles = await workflow_shares.roles_for_account(user_id)
        project_ids = sorted(
            (project_id for project_id, role in roles.items() if _role_allows(resource_type, role, str(act))),
            key=str,
        )
        return ResourceVisibilityScope(project_ids=tuple(project_ids))

    async def invalidate_user(self, user_id: UUID) -> None:
        workflow_shares.clear_caches()
        _ = user_id

    async def invalidate_all(self) -> None:
        workflow_shares.clear_caches()


def register_tars_authorization() -> bool:
    """Use ``TarsAuthorizationService`` when Langflow is linked to pwc_tars; returns whether it did."""
    if not is_configured():
        return False
    from lfx.services.manager import get_service_manager
    from lfx.services.schema import ServiceType

    manager = get_service_manager()
    manager.register_service_class(ServiceType.AUTHORIZATION_SERVICE, TarsAuthorizationService, override=True)
    existing = manager.services.get(ServiceType.AUTHORIZATION_SERVICE)
    if existing is not None and not isinstance(existing, TarsAuthorizationService):
        # Something already built the OSS service: rebuild it on next use.
        manager.services.pop(ServiceType.AUTHORIZATION_SERVICE, None)
    return True


async def activate_tars_authorization() -> None:
    """Lifespan startup hook that installs ``TarsAuthorizationService``.

    ``initialize_services()`` registers the OSS pass-through again on every start, so a
    registration made while the app is built does not last; startup hooks run after it and
    before the first request. Should this fail, Langflow keeps the pass-through, whose fetches
    stay owner-scoped: nothing is shared, nothing leaks.
    """
    if register_tars_authorization():
        await logger.ainfo("Workflow project sharing through pwc_tars is installed")
