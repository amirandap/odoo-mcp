"""OdooClient against real Odoo servers.

    tests/matrix/odoo_matrix.sh up 16 17 18 19 20
    ODOO_MATRIX_STATE=.odoo-matrix pytest tests/matrix/test_client_matrix.py
"""

import uuid

import pytest

from odoo_mcp_server.odoo import client as client_module
from odoo_mcp_server.odoo.client import OdooClient
from odoo_mcp_server.odoo.exceptions import (
    OdooAuthenticationError,
    OdooError,
    OdooPermissionError,
    OdooRecordNotFoundError,
    OdooValidationError,
)

from .conftest import ADMIN, ALICE, BOB, CAROL

NOWHERE = 999_999_999


@pytest.fixture(params=["auto", "xmlrpc", "json2"])
def protocol(request, odoo):
    if request.param == "json2" and odoo.version < 19:
        pytest.skip("JSON-2 starts with Odoo 19")
    return request.param


@pytest.fixture
def admin(odoo, protocol):
    return odoo.client(ADMIN, protocol=protocol)


@pytest.fixture
async def partners(admin):
    """Three contacts that belong to this test only: (tag, ids)."""
    tag = f"clientmx-{uuid.uuid4().hex[:10]}"
    ids = [
        await admin.create("res.partner", {"name": f"{tag}-{i}", "ref": tag, "city": city, "partner_latitude": latitude})
        for i, (city, latitude) in enumerate([("Azua", 1.5), ("Azua", 2.5), ("Moca", 8.0)])
    ]
    yield tag, ids
    await admin.unlink("res.partner", ids)


class TestVersionAndLogin:
    async def test_version(self, odoo, protocol):
        client_module._versions.pop(odoo.url, None)
        client = OdooClient(odoo.url, db=odoo.db, api_key="unused", protocol=protocol)

        version = await client.server_version()

        assert (version.major, version.minor, version.series) == (odoo.version, 0, f"{odoo.version}.0")
        assert (await client.get_version())["server_serie"] == f"{odoo.version}.0"

    async def test_auto_protocol(self, odoo):
        assert await odoo.client(ADMIN)._uses_json2() is (odoo.version >= 19)

    @pytest.mark.parametrize("login", [ADMIN, BOB, ALICE, CAROL])
    async def test_api_key(self, odoo, protocol, login):
        assert await odoo.client(login, protocol=protocol).authenticate() == odoo.users[login]["id"]

    async def test_password(self, odoo):
        client = OdooClient(odoo.url, db=odoo.db, username=ALICE, password=ALICE)

        assert await client.authenticate() == odoo.users[ALICE]["id"]
        assert await client.search_count("res.users", [["login", "=", ALICE]]) == 1

    async def test_wrong_key(self, odoo, protocol):
        client = OdooClient(odoo.url, db=odoo.db, username=ALICE, api_key="0" * 40, protocol=protocol)

        with pytest.raises(OdooAuthenticationError):
            await client.authenticate()
        with pytest.raises(OdooAuthenticationError):
            await client.search_count("res.partner", [])

    async def test_revoked_key_after_login(self, odoo, protocol):
        client = odoo.client(ALICE, protocol=protocol)
        await client.authenticate()
        client.api_key = "0" * 40

        with pytest.raises(OdooAuthenticationError):
            await client.search_count("res.partner", [])

    async def test_key_of_another_user(self, odoo, protocol):
        client = OdooClient(odoo.url, db=odoo.db, username=ALICE, api_key=odoo.key(BOB), protocol=protocol)

        with pytest.raises(OdooAuthenticationError):
            await client.search_count("res.partner", [])


class TestRecords:
    async def test_round_trip_with_none(self, admin):
        name = f"clientmx-{uuid.uuid4().hex[:10]}"
        partner_id = await admin.create(
            "res.partner",
            {"name": name, "phone": None, "country_id": None, "partner_latitude": None, "category_id": None, "city": "Azua"},
        )
        assert isinstance(partner_id, int)

        [record] = await admin.read("res.partner", [partner_id], ["name", "phone", "country_id", "partner_latitude", "city"])
        assert record == {
            "id": partner_id, "name": name, "phone": False, "country_id": False, "partner_latitude": 0.0, "city": "Azua",
        }

        assert await admin.write("res.partner", [partner_id], {"city": None, "comment": "x"}) is True
        found = await admin.search_read("res.partner", [["name", "=", name], ["city", "=", None]], ["city"], limit=1, order="id desc")
        assert found == [{"id": partner_id, "city": False}]

        assert await admin.unlink("res.partner", [partner_id]) is True
        assert await admin.search_count("res.partner", [["name", "=", name]]) == 0
        assert await admin.read("res.partner", [partner_id], ["name"]) == []

    async def test_several_records_at_once(self, admin):
        ids = await admin.execute("res.partner", "create", [{"name": "clientmx-a"}, {"name": "clientmx-b"}])
        try:
            assert len(ids) == 2
            assert await admin.execute("res.partner", "search", [["id", "in", ids]], order="id") == sorted(ids)
        finally:
            await admin.unlink("res.partner", ids)

    async def test_search_count_and_paging(self, admin, partners):
        tag, ids = partners
        domain = [["ref", "=", tag]]

        assert await admin.search_count("res.partner", domain) == 3
        page = await admin.search_read("res.partner", domain, ["name"], limit=2, offset=1, order="name")
        assert [row["id"] for row in page] == ids[1:]

    async def test_fields_get(self, admin):
        fields = await admin.fields_get("res.partner", attributes=["type", "relation"])

        assert fields["country_id"] == {"type": "many2one", "relation": "res.country"}
        assert fields["name"] == {"type": "char"}

    async def test_context(self, admin, partners):
        _, ids = partners
        await admin.write("res.partner", ids[:1], {"active": False})

        assert await admin.search_count("res.partner", [["id", "in", ids]]) == 2
        assert await admin.execute("res.partner", "search_count", [["id", "in", ids]], context={"active_test": False}) == 3

    async def test_method_that_returns_none(self, odoo, admin, partners):
        """XML-RPC reports a fault for these although Odoo ran and committed them."""
        _, ids = partners
        calls = {16: ("check_access_rule", ids, "read"), 17: ("check_access_rule", ids, "read"), 18: ("check_access", ids, "read")}
        call = calls.get(odoo.version, ("action_reschedule_my_next_today", ids[:1]))

        assert await admin.execute("res.partner", *call) is None


class TestReadGroup:
    async def test_by_month_and_text(self, admin, partners):
        tag, ids = partners
        domain = [["ref", "=", tag]]
        [created] = await admin.read("res.partner", ids[:1], ["create_date"])
        month = created["create_date"][:7]

        rows = await admin.read_group("res.partner", domain, ["partner_latitude:sum"], ["create_date:month", "city"])

        assert [(row["city"], row["partner_latitude"], row["__count"]) for row in rows] == [("Azua", 4.0, 2), ("Moca", 8.0, 1)]
        for row in rows:
            assert row["create_date:month"].endswith(month[:4])
            period = row["__range"]["create_date:month"]
            assert period["from"] == f"{month}-01 00:00:00"
            assert period["to"] > created["create_date"]
            assert await admin.search_count("res.partner", row["__domain"]) == row["__count"]

    async def test_date_without_granularity_means_month(self, admin, partners):
        rows = await admin.read_group("res.partner", [["ref", "=", partners[0]]], [], ["create_date"])

        assert len(rows) == 1
        assert rows[0]["__count"] == 3
        assert rows[0]["create_date"]
        assert set(rows[0]["__range"]) == {"create_date"}
        assert set(rows[0]) == {"create_date", "__count", "__domain", "__range"}

    async def test_default_aggregator_alias_order_and_limit(self, admin, partners):
        domain = [["ref", "=", partners[0]]]
        fields = ["partner_latitude", "highest:max(partner_latitude)", "name"]

        rows = await admin.read_group("res.partner", domain, fields, ["city"], orderby="partner_latitude desc")
        assert [(row["city"], row["partner_latitude"], row["highest"]) for row in rows] == [("Moca", 8.0, 8.0), ("Azua", 4.0, 2.5)]
        assert "name" not in rows[0]

        second = await admin.read_group("res.partner", domain, fields, ["city"], limit=1, offset=1, orderby="partner_latitude desc")
        assert [row["city"] for row in second] == ["Azua"]

    async def test_order_by_count(self, admin, partners):
        rows = await admin.read_group("res.partner", [["ref", "=", partners[0]]], [], ["city"], orderby="__count desc", limit=1)

        assert [(row["city"], row["__count"]) for row in rows] == [("Azua", 2)]
        assert set(rows[0]) == {"city", "__count", "__domain"}

    async def test_many2one_and_empty_groups(self, admin, partners):
        tag, ids = partners
        [country] = await admin.search_read("res.country", [["code", "=", "DO"]], ["display_name"])
        await admin.write("res.partner", ids[:1], {"country_id": country["id"]})

        rows = await admin.read_group("res.partner", [["ref", "=", tag]], [], ["country_id"])

        assert sorted((str(row["country_id"]), row["__count"]) for row in rows) == sorted([
            (str([country["id"], country["display_name"]]), 1), ("False", 2),
        ])


class TestErrors:
    async def test_user_error(self, admin, odoo):
        with pytest.raises(OdooValidationError) as caught:
            await admin.create("res.users", {"name": "clientmx", "login": ALICE})
        assert "login" in caught.value.message
        assert_presentable(caught.value)

    async def test_missing_record(self, admin):
        with pytest.raises(OdooRecordNotFoundError) as caught:
            await admin.write("res.partner", [NOWHERE], {"name": "x"})
        assert str(NOWHERE) in caught.value.message
        assert_presentable(caught.value)

    @pytest.mark.parametrize("login", [ALICE, CAROL])
    async def test_no_rights(self, odoo, protocol, login):
        client = odoo.client(login, protocol=protocol)

        with pytest.raises(OdooPermissionError) as caught:
            await client.create("res.country", {"name": "clientmx", "code": "ZZ"})
        assert "res.country" in caught.value.message
        assert_presentable(caught.value)

    @pytest.mark.parametrize(("model", "method", "args", "word"), [
        ("res.partner", "search_read", ([["nofield", "=", 1]],), "nofield"),
        ("res.partner", "nomethod", ([1],), "nomethod"),
        ("no.model", "search_count", ([],), "no.model"),
    ])
    async def test_mistakes_in_the_call(self, admin, model, method, args, word):
        with pytest.raises(OdooValidationError) as caught:
            await admin.execute(model, method, *args)
        assert word in caught.value.message
        assert_presentable(caught.value)

    async def test_unknown_database(self, odoo, protocol):
        client = OdooClient(odoo.url, db="nope", username=ADMIN, api_key=odoo.key(ADMIN), protocol=protocol)

        with pytest.raises(OdooError) as caught:
            await client.search_count("res.partner", [])
        assert_presentable(caught.value)


def assert_presentable(error):
    response = str(error.to_mcp_response())
    assert "Traceback" not in response
    assert "/usr/lib" not in response
    assert "original_fault" not in response


async def test_both_protocols_agree(odoo):
    """Same calls, same answers, whatever ``auto`` picks."""
    if odoo.version < 19:
        pytest.skip("JSON-2 starts with Odoo 19")

    async def answers(client):
        fields = ["name", "email", "country_id", "category_id", "create_date", "write_date", "partner_latitude", "active", "comment"]
        partner = [["is_company", "=", True]]
        return {
            "search_read": await client.search_read("res.partner", partner, fields, limit=20, order="id"),
            "every field": await client.read("res.country", [61]),
            "own user": await client.search_read("res.users", [["login", "=", BOB]], ["name", "tz", "company_ids", "partner_id"]),
            "count": await client.search_count("res.partner", partner),
            "fields_get": await client.fields_get("sale.order"),
            "name_search": await client.execute("res.partner", "name_search", "a", limit=5),
            "unknown record": await client.read("res.partner", [NOWHERE], ["name"]),
            "default_get": await client.execute("res.partner", "default_get", ["type", "lang", "active"]),
            "read_group": await client.read_group("res.partner", [], ["partner_latitude"], ["create_date:month", "country_id"]),
            "dates": await client.search_read("res.currency.rate", [], ["name", "rate"], order="id"),
            "employees": await client.search_read("hr.employee", [], ["name", "parent_id", "department_id"], order="id"),
        }

    over_xmlrpc = await answers(odoo.client(BOB, protocol="xmlrpc"))
    over_json2 = await answers(odoo.client(BOB, protocol="json2"))

    for name, answer in over_xmlrpc.items():
        assert over_json2[name] == answer, name
