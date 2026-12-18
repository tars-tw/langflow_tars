"""Workflow project sharing through pwc_tars, exercised over the real project and flow routes.

``TarsAuthorizationService`` is installed with ``AUTHZ_ENABLED=True`` and the pwc_tars lookup
replaced by an in-test table (``SHARES``), so each test states who has which role on which
project and checks what the routes then allow.
"""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

import pytest
from langflow.services.database.models.flow.model import Flow
from langflow.services.database.models.folder.model import Folder
from langflow.services.database.models.user.model import User
from langflow.services.deps import get_auth_service, get_settings_service, session_scope
from langflow.services.tars import authorization as tars_authorization
from langflow.services.tars import workflow_shares
from langflow.services.tars.authorization import TarsAuthorizationService
from lfx.services.authorization.base import ResourceVisibilityScope

if TYPE_CHECKING:
    from collections.abc import Iterator

pytestmark = pytest.mark.no_blockbuster

_PASSWORD = "testpassword"  # noqa: S105  # pragma: allowlist secret
EMPTY_GRAPH = {"nodes": [], "edges": []}

# Langflow user id -> {project id: role}; what pwc_tars would answer.
SHARES: dict[UUID, dict[UUID, str]] = {}


@contextlib.contextmanager
def tars_authz(monkeypatch) -> Iterator[TarsAuthorizationService]:
    """Install the TARS plugin with enforcement on; pwc_tars answers from ``SHARES``."""
    from langflow.services.schema import ServiceType
    from lfx.services.manager import get_service_manager

    async def fake_roles(user_id):
        return dict(SHARES.get(user_id, {}))

    monkeypatch.setattr(workflow_shares, "roles_for_account", fake_roles)
    settings_service = get_settings_service()
    auth_settings = settings_service.auth_settings
    saved = (auth_settings.AUTHZ_ENABLED, auth_settings.AUTHZ_SUPERUSER_BYPASS)
    manager = get_service_manager()
    previous = manager.services.get(ServiceType.AUTHORIZATION_SERVICE)
    auth_settings.AUTHZ_ENABLED = True
    auth_settings.AUTHZ_SUPERUSER_BYPASS = True  # the TARS plugin ignores it: no superuser bypass
    service = TarsAuthorizationService(settings_service)
    manager.services[ServiceType.AUTHORIZATION_SERVICE] = service
    try:
        yield service
    finally:
        SHARES.clear()
        if previous is not None:
            manager.services[ServiceType.AUTHORIZATION_SERVICE] = previous
        else:
            manager.services.pop(ServiceType.AUTHORIZATION_SERVICE, None)
        auth_settings.AUTHZ_ENABLED, auth_settings.AUTHZ_SUPERUSER_BYPASS = saved


async def _make_user(username: str, *, is_superuser: bool = False) -> UUID:
    async with session_scope() as session:
        user = User(
            username=username,
            password=get_auth_service().get_password_hash(_PASSWORD),
            is_active=True,
            is_superuser=is_superuser,
        )
        session.add(user)
        await session.flush()
        user_id = user.id
        await session.commit()
    return user_id


async def _login(client, username: str) -> dict[str, str]:
    response = await client.post("api/v1/login", data={"username": username, "password": _PASSWORD})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


async def _user(client, prefix: str, *, is_superuser: bool = False) -> tuple[UUID, dict[str, str]]:
    username = f"{prefix}_{uuid4().hex[:10]}"
    user_id = await _make_user(username, is_superuser=is_superuser)
    return user_id, await _login(client, username)


async def _make_project(owner_id: UUID | None, name: str) -> UUID:
    async with session_scope() as session:
        project = Folder(name=name, user_id=owner_id)
        session.add(project)
        await session.flush()
        project_id = project.id
        await session.commit()
    return project_id


async def _make_flow(owner_id: UUID | None, project_id: UUID | None, name: str) -> UUID:
    async with session_scope() as session:
        flow = Flow(name=name, user_id=owner_id, folder_id=project_id, data=dict(EMPTY_GRAPH))
        session.add(flow)
        await session.flush()
        flow_id = flow.id
        await session.commit()
    return flow_id


async def _flow_row(flow_id: UUID) -> Flow | None:
    async with session_scope() as session:
        return await session.get(Flow, flow_id)


async def _shared_project(client, role: str):
    """Alice's project with one flow, shared with Bob as ``role``."""
    alice_id, alice = await _user(client, "alice")
    bob_id, bob = await _user(client, "bob")
    project_id = await _make_project(alice_id, f"shared_{uuid4().hex[:8]}")
    flow_id = await _make_flow(alice_id, project_id, f"flow_{uuid4().hex[:8]}")
    SHARES[bob_id] = {project_id: role}
    return alice_id, alice, bob_id, bob, project_id, flow_id


# --------------------------------------------------------------------------- #
# Roles over the real routes
# --------------------------------------------------------------------------- #


async def test_viewer_sees_and_runs_but_cannot_change_anything(client, monkeypatch):
    with tars_authz(monkeypatch):
        _alice_id, _alice, _bob_id, bob, project_id, flow_id = await _shared_project(client, "viewer")

        projects = (await client.get("api/v1/projects/", headers=bob)).json()
        shared = [p for p in projects if p["id"] == str(project_id)]
        assert len(shared) == 1
        assert shared[0]["is_owner"] is False
        assert shared[0]["owner_username"].startswith("alice_")

        assert (await client.get(f"api/v1/projects/{project_id}", headers=bob)).status_code == 200
        assert (await client.get(f"api/v1/flows/{flow_id}", headers=bob)).status_code == 200
        build = await client.post(f"api/v1/build/{flow_id}/flow", headers=bob, json={})
        assert build.status_code == 200, build.text

        patch = await client.patch(f"api/v1/flows/{flow_id}", headers=bob, json={"name": "renamed"})
        assert patch.status_code == 403
        assert (await client.delete(f"api/v1/flows/{flow_id}", headers=bob)).status_code == 403
        create = await client.post(
            "api/v1/flows/",
            headers=bob,
            json={"name": f"new_{uuid4().hex[:8]}", "data": EMPTY_GRAPH, "folder_id": str(project_id)},
        )
        assert create.status_code == 403
        rename = await client.patch(f"api/v1/projects/{project_id}", headers=bob, json={"name": "renamed"})
        assert rename.status_code == 403
        assert (await client.delete(f"api/v1/projects/{project_id}", headers=bob)).status_code == 403
        assert (await client.get(f"api/v1/projects/download/{project_id}", headers=bob)).status_code == 200


async def test_editor_edits_and_adds_flows_but_cannot_rename_or_delete(client, monkeypatch):
    with tars_authz(monkeypatch):
        alice_id, _alice, _bob_id, bob, project_id, flow_id = await _shared_project(client, "editor")

        patch = await client.patch(f"api/v1/flows/{flow_id}", headers=bob, json={"name": f"edited_{uuid4().hex[:6]}"})
        assert patch.status_code == 200, patch.text

        create = await client.post(
            "api/v1/flows/",
            headers=bob,
            json={"name": f"added_{uuid4().hex[:8]}", "data": EMPTY_GRAPH, "folder_id": str(project_id)},
        )
        assert create.status_code == 201, create.text
        added = await _flow_row(UUID(create.json()["id"]))
        # A flow added to someone else's project belongs to that project's creator.
        assert added.user_id == alice_id
        assert added.folder_id == project_id

        assert (await client.delete(f"api/v1/flows/{flow_id}", headers=bob)).status_code == 403
        rename = await client.patch(f"api/v1/projects/{project_id}", headers=bob, json={"name": "renamed"})
        assert rename.status_code == 403
        assert (await client.delete(f"api/v1/projects/{project_id}", headers=bob)).status_code == 403


async def test_editor_cannot_move_a_shared_flow_out_of_its_owner(client, monkeypatch):
    with tars_authz(monkeypatch):
        _alice_id, _alice, bob_id, bob, project_id, flow_id = await _shared_project(client, "editor")
        bobs_project = await _make_project(bob_id, f"bobs_{uuid4().hex[:8]}")

        move = await client.patch(f"api/v1/flows/{flow_id}", headers=bob, json={"folder_id": str(bobs_project)})

        assert move.status_code in {403, 404}
        assert (await _flow_row(flow_id)).folder_id == project_id


async def test_shared_owner_renames_and_deletes_and_shares_are_dropped(client, monkeypatch):
    forgotten: list[dict] = []
    monkeypatch.setattr(
        "langflow.api.v1.projects.schedule_forget_project_shares", lambda **kwargs: forgotten.append(kwargs)
    )
    with tars_authz(monkeypatch):
        _alice_id, _alice, _bob_id, bob, project_id, flow_id = await _shared_project(client, "owner")

        rename = await client.patch(f"api/v1/projects/{project_id}", headers=bob, json={"name": f"r_{uuid4().hex[:6]}"})
        assert rename.status_code == 200, rename.text
        second = await _make_flow(_alice_id, project_id, f"flow2_{uuid4().hex[:8]}")
        assert (await client.delete(f"api/v1/flows/{second}", headers=bob)).status_code == 200

        delete = await client.delete(f"api/v1/projects/{project_id}", headers=bob)
        assert delete.status_code == 204, delete.text
        assert await _flow_row(flow_id) is None
        assert forgotten == [{"project_ids": [project_id]}]


async def test_without_a_share_nothing_is_visible(client, monkeypatch):
    with tars_authz(monkeypatch):
        alice_id, _alice = await _user(client, "alice")
        _bob_id, bob = await _user(client, "bob")
        project_id = await _make_project(alice_id, f"private_{uuid4().hex[:8]}")
        flow_id = await _make_flow(alice_id, project_id, f"flow_{uuid4().hex[:8]}")

        projects = (await client.get("api/v1/projects/", headers=bob)).json()
        assert str(project_id) not in {p["id"] for p in projects}
        flows = (await client.get("api/v1/flows/", headers=bob, params={"get_all": True})).json()
        assert str(flow_id) not in {f["id"] for f in flows}
        assert (await client.get(f"api/v1/flows/{flow_id}", headers=bob)).status_code == 404
        assert (await client.get(f"api/v1/projects/{project_id}", headers=bob)).status_code == 404


async def test_superuser_gets_no_bypass(client, monkeypatch):
    with tars_authz(monkeypatch):
        alice_id, _alice = await _user(client, "alice")
        _admin_id, admin = await _user(client, "admin", is_superuser=True)
        project_id = await _make_project(alice_id, f"private_{uuid4().hex[:8]}")
        flow_id = await _make_flow(alice_id, project_id, f"flow_{uuid4().hex[:8]}")

        assert (await client.get(f"api/v1/flows/{flow_id}", headers=admin)).status_code == 404
        projects = (await client.get("api/v1/projects/", headers=admin)).json()
        assert str(project_id) not in {p["id"] for p in projects}


async def test_owner_keeps_full_access_and_own_work_is_untouched(client, monkeypatch):
    with tars_authz(monkeypatch):
        alice_id, alice, _bob_id, _bob, project_id, flow_id = await _shared_project(client, "viewer")

        assert (await client.patch(f"api/v1/flows/{flow_id}", headers=alice, json={"name": "mine"})).status_code == 200
        own = await client.post(
            "api/v1/flows/", headers=alice, json={"name": f"own_{uuid4().hex[:8]}", "data": EMPTY_GRAPH}
        )
        assert own.status_code == 201, own.text
        new_project = await client.post("api/v1/projects/", headers=alice, json={"name": f"p_{uuid4().hex[:8]}"})
        assert new_project.status_code == 201, new_project.text
        assert (await client.get(f"api/v1/projects/{project_id}", headers=alice)).status_code == 200
        assert (await _flow_row(flow_id)).user_id == alice_id


async def test_ui_permissions_follow_the_role(client, monkeypatch):
    with tars_authz(monkeypatch):
        _alice_id, _alice, _bob_id, bob, project_id, flow_id = await _shared_project(client, "editor")

        flows = await client.post(
            "api/v1/authz/me/permissions",
            headers=bob,
            json={"resource_type": "flow", "resource_ids": [str(flow_id)], "actions": ["read", "write", "delete"]},
        )
        assert flows.status_code == 200, flows.text
        assert sorted(flows.json()["permissions"][str(flow_id)]) == ["read", "write"]

        projects = await client.post(
            "api/v1/authz/me/permissions",
            headers=bob,
            json={
                "resource_type": "project",
                "resource_ids": [str(project_id)],
                "actions": ["read", "write", "delete"],
            },
        )
        assert projects.status_code == 200, projects.text
        assert projects.json()["permissions"][str(project_id)] == ["read"]


# --------------------------------------------------------------------------- #
# Decisions the routes above do not reach
# --------------------------------------------------------------------------- #


async def test_other_resources_stay_with_their_owner(monkeypatch):
    with tars_authz(monkeypatch) as service:
        me, someone = uuid4(), uuid4()
        variable = f"variable:{uuid4()}"
        assert await service.enforce(user_id=me, domain="*", obj="variable:*", act="create") is True
        assert (
            await service.enforce(
                user_id=me, domain="*", obj=variable, act="read", context={"variable_user_id": someone}
            )
            is False
        )
        # Ownerless (instance / system) resources stay usable.
        assert (
            await service.enforce(user_id=me, domain="*", obj=variable, act="read", context={"variable_user_id": None})
            is True
        )
        # A caller that cannot say whose it is (the UI probe) gets no for someone else's.
        assert await service.enforce(user_id=me, domain="*", obj=variable, act="read", context={}) is False


async def test_visibility_lists_shared_projects_by_action(monkeypatch):
    with tars_authz(monkeypatch) as service:
        me = uuid4()
        viewer_project, editor_project, owner_project = uuid4(), uuid4(), uuid4()
        SHARES[me] = {viewer_project: "viewer", editor_project: "editor", owner_project: "owner"}

        read = await service.get_resource_visibility(user_id=me, resource_type="flow", act="read")
        write = await service.get_resource_visibility(user_id=me, resource_type="flow", act="write")
        delete = await service.get_resource_visibility(user_id=me, resource_type="project", act="delete")
        files = await service.get_resource_visibility(user_id=me, resource_type="file", act="read")

        assert set(read.project_ids) == {viewer_project, editor_project, owner_project}
        assert set(write.project_ids) == {editor_project, owner_project}
        assert set(delete.project_ids) == {owner_project}
        assert files == ResourceVisibilityScope()


async def test_ownerless_projects_are_read_only(client, monkeypatch):  # noqa: ARG001 - client sets up the DB
    with tars_authz(monkeypatch) as service:
        me = uuid4()
        project_id = await _make_project(None, f"system_{uuid4().hex[:8]}")
        obj = f"project:{project_id}"
        assert await service.enforce(user_id=me, domain=f"project:{project_id}", obj=obj, act="read") is True
        assert await service.enforce(user_id=me, domain=f"project:{project_id}", obj=obj, act="write") is False
        assert (
            await service.enforce(
                user_id=me,
                domain=f"project:{project_id}",
                obj="flow:*",
                act="create",
                context={"folder_id": project_id},
            )
            is False
        )


# --------------------------------------------------------------------------- #
# The pwc_tars side: cached roles, cleanup calls
# --------------------------------------------------------------------------- #


@pytest.fixture
def tars_configured(monkeypatch):
    monkeypatch.setenv("TARS_SERVICE_KEY", "service-key")
    monkeypatch.setenv("TARS_BASE_URL", "http://pwc-tars.test")
    workflow_shares.clear_caches()
    yield
    workflow_shares.clear_caches()


@pytest.mark.usefixtures("tars_configured")
async def test_roles_are_cached_until_invalidated(monkeypatch):
    calls: list[str] = []
    project_id = uuid4()

    async def fake_fetch(tars_id):
        calls.append(tars_id)
        return {project_id: "editor"}

    monkeypatch.setattr(workflow_shares, "_fetch_roles", fake_fetch)

    assert await workflow_shares.shared_project_roles("tars-1") == {project_id: "editor"}
    assert await workflow_shares.shared_project_roles("tars-1") == {project_id: "editor"}
    assert calls == ["tars-1"]

    assert workflow_shares.invalidate(["tars-1"]) == 1
    await workflow_shares.shared_project_roles("tars-1")
    assert calls == ["tars-1", "tars-1"]
    assert await workflow_shares.shared_project_roles(None) == {}


@pytest.mark.usefixtures("tars_configured")
async def test_unreachable_pwc_tars_means_no_shares(monkeypatch):
    async def failing_fetch(_tars_id):
        msg = "connection refused"
        raise OSError(msg)

    monkeypatch.setattr(workflow_shares, "_fetch_roles", failing_fetch)
    assert await workflow_shares.shared_project_roles("tars-1") == {}


def test_parse_roles_skips_bad_rows():
    project_id = uuid4()
    payload = {
        "data": {
            "projects": [
                {"project_id": str(project_id), "role": "owner"},
                {"project_id": "not-a-uuid", "role": "viewer"},
                {"project_id": str(uuid4()), "role": "admin"},
            ]
        }
    }
    assert workflow_shares._parse_roles(payload) == {project_id: "owner"}


@pytest.mark.usefixtures("tars_configured")
async def test_forget_project_shares_posts_to_pwc_tars(monkeypatch):
    sent: list[tuple[str, dict, dict]] = []

    class FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {"success": True, "data": {"deleted": 3}}

    class FakeClient:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def post(self, url, json, headers):
            sent.append((url, json, headers))
            return FakeResponse()

    monkeypatch.setattr(workflow_shares.httpx, "AsyncClient", FakeClient)
    project_id = uuid4()

    deleted = await workflow_shares.forget_project_shares(project_ids=[project_id], owner_tars_ids=["tars-9"])

    assert deleted == 3
    assert sent == [
        (
            "http://pwc-tars.test/api/langflow-service/workflow-permissions/delete",
            {"project_ids": [str(project_id)], "project_owner_ids": ["tars-9"]},
            {"X-TARS-Service-Key": "service-key"},
        )
    ]
    assert await workflow_shares.forget_project_shares() is None


def test_registration_needs_a_pwc_tars_link(monkeypatch):
    from langflow.services.schema import ServiceType
    from lfx.services.manager import get_service_manager

    manager = get_service_manager()
    saved_class = manager.service_classes.get(ServiceType.AUTHORIZATION_SERVICE)
    try:
        monkeypatch.delenv("TARS_SERVICE_KEY", raising=False)
        assert tars_authorization.register_tars_authorization() is False
        monkeypatch.setenv("TARS_SERVICE_KEY", "service-key")
        assert tars_authorization.register_tars_authorization() is True
        assert manager.service_classes[ServiceType.AUTHORIZATION_SERVICE] is TarsAuthorizationService
    finally:
        if saved_class is None:
            manager.service_classes.pop(ServiceType.AUTHORIZATION_SERVICE, None)
        else:
            manager.service_classes[ServiceType.AUTHORIZATION_SERVICE] = saved_class


@pytest.fixture
def tars_link(monkeypatch):
    """Langflow linked to pwc_tars, as the app starts; the OSS service is put back afterwards."""
    from langflow.services.authorization.service import LangflowAuthorizationService
    from langflow.services.schema import ServiceType
    from lfx.services.manager import get_service_manager

    monkeypatch.setenv("TARS_SERVICE_KEY", "service-key")
    yield
    manager = get_service_manager()
    manager.register_service_class(ServiceType.AUTHORIZATION_SERVICE, LangflowAuthorizationService, override=True)
    manager.services.pop(ServiceType.AUTHORIZATION_SERVICE, None)


async def test_the_plugin_outlasts_app_startup(tars_link, client):  # noqa: ARG001
    """``initialize_services()`` registers the OSS service again at startup; the TARS one must win."""
    from langflow.main import _enterprise_lifespan_hooks
    from langflow.services.deps import get_authorization_service

    assert isinstance(get_authorization_service(), TarsAuthorizationService)
    assert _enterprise_lifespan_hooks["startup"].count(tars_authorization.activate_tars_authorization) == 1
