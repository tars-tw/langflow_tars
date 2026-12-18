"""Routes about Workflow project sharing: LibreChat's service routes and the sidebar's own."""

import time
from uuid import uuid4

import pytest
from httpx import AsyncClient
from langflow.services.database.models.auth import SSOUserProfile
from langflow.services.database.models.folder.model import Folder
from langflow.services.deps import session_scope
from langflow.services.tars import workflow_shares
from sqlmodel import select

from tests.unit.api.v1.test_tars_accounts import enter_workflow, service_token, sso_secret  # noqa: F401
from tests.unit.api.v1.test_tars_sso import make_ticket, sign_in, tars_profile
from tests.unit.services.tars.test_workflow_share_authorization import SHARES, tars_authz

PROJECTS_URL = "api/v1/tars/workflow-shares/projects"
INVALIDATE_URL = "api/v1/tars/workflow-shares/invalidate"
MINE_URL = "api/v1/tars/workflow-shares/mine"


def auth(token: str | None = None) -> dict[str, str]:
    return {"Authorization": f"Bearer {token or service_token()}"}


async def user_of(tars_id: str):
    async with session_scope() as session:
        stmt = select(SSOUserProfile.user_id).where(SSOUserProfile.sso_user_id == tars_id)
        return (await session.exec(stmt)).first()


async def project_of(tars_id: str, name: str):
    user_id = await user_of(tars_id)
    async with session_scope() as session:
        project = Folder(name=name, user_id=user_id)
        session.add(project)
        await session.flush()
        project_id = project.id
        await session.commit()
    return project_id


@pytest.mark.usefixtures("sso_secret")
async def test_needs_a_service_token(client: AsyncClient):
    assert (await client.get(f"{PROJECTS_URL}/{uuid4()}")).status_code == 401
    assert (await client.post(INVALIDATE_URL, json={})).status_code == 401
    wrong = service_token(audience="langflow-ticket")
    assert (await client.get(f"{PROJECTS_URL}/{uuid4()}", headers=auth(wrong))).status_code == 401


@pytest.mark.usefixtures("sso_secret")
async def test_reads_who_created_a_project(client: AsyncClient):
    await enter_workflow(client, "tars-amy", "amy")
    project_id = await project_of("tars-amy", "Amy 的專案")

    response = await client.get(f"{PROJECTS_URL}/{project_id}", headers=auth())

    assert response.status_code == 200, response.text
    assert response.json() == {
        "project_id": str(project_id),
        "name": "Amy 的專案",
        "owner_tars_id": "tars-amy",
        "owner_username": "amy",
        "owner_is_system": False,
    }
    assert (await client.get(f"{PROJECTS_URL}/{uuid4()}", headers=auth())).status_code == 404


@pytest.mark.usefixtures("sso_secret")
async def test_invalidate_drops_cached_roles(client: AsyncClient):
    workflow_shares.clear_caches()
    later = time.monotonic() + 60
    workflow_shares._roles["tars-1"] = (later, {})
    workflow_shares._roles["tars-2"] = (later, {})
    workflow_shares._roles["tars-3"] = (later, {})

    some = await client.post(INVALIDATE_URL, json={"tars_ids": ["tars-1", "tars-9"]}, headers=auth())
    assert some.status_code == 200, some.text
    assert some.json() == {"invalidated": 1}
    assert set(workflow_shares._roles) == {"tars-2", "tars-3"}

    everyone = await client.post(INVALIDATE_URL, headers=auth())
    assert everyone.json() == {"invalidated": 2}
    assert workflow_shares._roles == {}


@pytest.mark.usefixtures("sso_secret")
async def test_sign_in_keeps_the_display_name(client: AsyncClient):
    await sign_in(client, make_ticket(sub="tars-mei", preferred_username="mei", name="林小美"))
    assert (await tars_profile("tars-mei")).first_name == "林小美"

    await sign_in(client, make_ticket(sub="tars-mei", preferred_username="mei", name="林美"))
    assert (await tars_profile("tars-mei")).first_name == "林美"

    await sign_in(client, make_ticket(sub="tars-mei", preferred_username="mei", drop=("name",)))
    assert (await tars_profile("tars-mei")).first_name == "林美"


@pytest.mark.usefixtures("sso_secret")
async def test_mine_is_off_without_the_plugin(client: AsyncClient):
    await sign_in(client, make_ticket(sub="tars-ken", preferred_username="ken"))

    response = await client.get(MINE_URL)

    assert response.status_code == 200, response.text
    assert response.json() == {"enabled": False, "projects": []}


@pytest.mark.usefixtures("sso_secret")
async def test_mine_lists_what_others_shared(client: AsyncClient, monkeypatch):
    await enter_workflow(client, "tars-amy", "amy")
    await sign_in(client, make_ticket(sub="tars-amy", preferred_username="amy", name="Amy Lin"))
    amys = await project_of("tars-amy", "Amy 的專案")
    unnamed = await project_of("tars-amy", "Amy 的另一個專案")
    await enter_workflow(client, "tars-bob", "bob")
    bobs_own = await project_of("tars-bob", "Bob 的專案")

    with tars_authz(monkeypatch):
        SHARES[await user_of("tars-bob")] = {amys: "editor", unnamed: "viewer", bobs_own: "owner", uuid4(): "owner"}
        await sign_in(client, make_ticket(sub="tars-bob", preferred_username="bob"))
        response = await client.get(MINE_URL)
        client.cookies.clear()
        signed_out = await client.get(MINE_URL)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["enabled"] is True
    # Bob's own project and one that no longer exists are left out.
    assert sorted(body["projects"], key=lambda project: project["role"]) == [
        {"project_id": str(amys), "role": "editor", "owner_name": "Amy Lin"},
        {"project_id": str(unnamed), "role": "viewer", "owner_name": "Amy Lin"},
    ]
    assert signed_out.status_code in {401, 403}
