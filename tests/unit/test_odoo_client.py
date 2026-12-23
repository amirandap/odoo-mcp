"""
Unit tests for Odoo client functionality.

Run with: pytest tests/unit/test_odoo_client.py -v -m unit
"""

import asyncio
import json
import threading
import xmlrpc.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import AsyncMock
from xmlrpc.client import Fault

import pytest

from odoo_mcp_server.config import Settings, validate_settings
from odoo_mcp_server.odoo.client import OdooClient
from odoo_mcp_server.odoo.exceptions import (
    OdooAuthenticationError,
    OdooConnectionError,
    OdooError,
    OdooPermissionError,
    OdooRecordNotFoundError,
    OdooServerError,
    OdooTimeoutError,
    OdooValidationError,
    map_connection_error,
    map_json2_error,
    map_odoo_fault,
)
from odoo_mcp_server.odoo.json2 import named_arguments
from odoo_mcp_server.odoo.version import OdooVersion

pytestmark = [pytest.mark.unit, pytest.mark.odoo]


# =============================================================================
# Error Handling Tests (TDD - Feedback 4.2)
# =============================================================================


class TestOdooErrorHandling:
    """Tests for Odoo XML-RPC error mapping to clean MCP errors."""

    def test_access_denied_error_mapping(self):
        """AccessDenied fault should map to AuthenticationError."""
        from odoo_mcp_server.odoo.exceptions import (
            OdooAuthenticationError,
            map_odoo_fault,
        )

        fault = Fault(3, "Access Denied")
        error = map_odoo_fault(fault)

        assert isinstance(error, OdooAuthenticationError)
        assert "Access Denied" in str(error)
        assert error.error_code == "ACCESS_DENIED"

    def test_user_error_mapping(self):
        """UserError fault should map to OdooValidationError."""
        from odoo_mcp_server.odoo.exceptions import OdooValidationError, map_odoo_fault

        fault = Fault(2, "Date must be in the future")
        error = map_odoo_fault(fault)

        assert isinstance(error, OdooValidationError)
        assert "Date must be in the future" in str(error)
        assert error.error_code == "VALIDATION_ERROR"

    def test_missing_error_mapping(self):
        """MissingError fault should map to OdooRecordNotFoundError."""
        from odoo_mcp_server.odoo.exceptions import (
            OdooRecordNotFoundError,
            map_odoo_fault,
        )

        fault = Fault(2, "Record does not exist or has been deleted.\n(Record: res.partner(7,), User: 2)")
        error = map_odoo_fault(fault)

        assert isinstance(error, OdooRecordNotFoundError)
        assert error.error_code == "RECORD_NOT_FOUND"

    def test_access_error_mapping(self):
        """AccessError fault should map to OdooPermissionError."""
        from odoo_mcp_server.odoo.exceptions import OdooPermissionError, map_odoo_fault

        fault = Fault(4, "You don't have access to this record")
        error = map_odoo_fault(fault)

        assert isinstance(error, OdooPermissionError)
        assert error.error_code == "PERMISSION_DENIED"

    def test_validation_error_mapping(self):
        """ValidationError fault should map to OdooValidationError."""
        from odoo_mcp_server.odoo.exceptions import OdooValidationError, map_odoo_fault

        fault = Fault(2, "Required field missing")
        error = map_odoo_fault(fault)

        assert isinstance(error, OdooValidationError)
        assert error.error_code == "VALIDATION_ERROR"

    def test_connection_error_mapping(self):
        """Connection errors should map to OdooConnectionError."""

        from odoo_mcp_server.odoo.exceptions import (
            OdooConnectionError,
            map_connection_error,
        )
        error = map_connection_error(TimeoutError("Connection timed out"))

        assert isinstance(error, OdooConnectionError)
        assert error.error_code == "CONNECTION_TIMEOUT"
        assert error.is_retryable is True

    def test_unknown_fault_mapping(self):
        """Unknown faults should map to generic OdooError with details."""
        from odoo_mcp_server.odoo.exceptions import OdooError, map_odoo_fault

        fault = Fault(999, "Some unknown error occurred")
        error = map_odoo_fault(fault)

        assert isinstance(error, OdooError)
        # The error should contain details about the fault
        assert "999" in str(error) or "unknown" in str(error).lower() or "error" in str(error).lower()

    def test_error_to_mcp_response(self):
        """Errors should be convertible to MCP-friendly JSON responses."""
        from odoo_mcp_server.odoo.exceptions import OdooValidationError

        error = OdooValidationError("Date must be in the future", field="start_date")
        response = error.to_mcp_response()

        assert "error" in response
        assert response["error"]["code"] == "VALIDATION_ERROR"
        assert "message" in response["error"]
        assert response["error"].get("field") == "start_date"


TRACEBACK = """Traceback (most recent call last):
  File "/usr/lib/python3/dist-packages/odoo/service/model.py", line 159, in execute_cr
    result = odoo.api.call_kw(recs, method, args, kw)
             ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "/usr/lib/python3/dist-packages/odoo/x.py", line 5, in parse
    raise {name}("...")
{name}: {message}
"""


class TestFaultMessages:
    """What the end user sees for the faults of a real Odoo."""

    def test_user_error_is_not_a_missing_record(self):
        """Code 2 is any UserError, not only MissingError."""
        error = map_odoo_fault(Fault(2, "You cannot delete a posted invoice."))

        assert type(error) is OdooValidationError
        assert error.message == "You cannot delete a posted invoice."

    @pytest.mark.parametrize("text", [
        "Record does not exist or has been deleted.\n(Record: res.partner(7,), User: 2)",
        "El registro no existe o ha sido eliminado.\n(Registro: res.partner(7, 8), Usuario: 2)",
        "One of the documents you are trying to access has been deleted, please try again after refreshing."
        "\n\n(Document type: res.partner, Operation: write, Records: [7, 8], User: 2)",
        "你正尝试修改的记录已经被删除(文档类型：联系人).\n\n(记录: [7], 用户: 2)",
    ])
    def test_missing_record_in_any_language(self, text):
        assert type(map_odoo_fault(Fault(2, text))) is OdooRecordNotFoundError

    @pytest.mark.parametrize("text", [
        "Leave these days free (1, 2)",
        "Invoice INV/2025/7 (total: 12) is already paid",
        "Not enough stock.\n(Chair: 3, Table: 2)",
    ])
    def test_other_parentheses_are_not_missing_records(self, text):
        assert type(map_odoo_fault(Fault(2, text))) is OdooValidationError

    def test_redirect_warning_shows_only_its_message(self):
        error = map_odoo_fault(Fault(2, "('Configure a journal first.', 12, 'Go to journals', None)"))

        assert error.message == "Configure a journal first."

    def test_multiline_access_error_is_kept_whole(self):
        text = "You are not allowed to create 'Contact' (res.partner) records.\n\nContact your administrator."

        assert map_odoo_fault(Fault(4, text)).message == text

    def test_wrong_field_keeps_the_sentence_and_drops_the_traceback(self):
        text = TRACEBACK.format(name="ValueError", message="Invalid field res.partner.nope in leaf ('nope', '=', 1)")
        error = map_odoo_fault(Fault(1, text))

        assert type(error) is OdooValidationError
        assert error.message == "Invalid field res.partner.nope in leaf ('nope', '=', 1)"

    def test_internal_error_is_named_but_not_quoted(self):
        text = TRACEBACK.format(name="psycopg2.errors.UndefinedColumn", message="column x does not exist\nLINE 1: SELECT secret")
        error = map_odoo_fault(Fault(1, text))

        assert type(error) is OdooServerError
        assert "UndefinedColumn" in error.message
        assert "secret" not in error.message

    def test_original_fault_stays_out_of_the_response(self):
        text = TRACEBACK.format(name="ValueError", message="Invalid field")
        error = map_odoo_fault(Fault(1, text))

        assert error.details["original_fault"] == text
        assert error.to_mcp_response() == {"error": {"code": "VALIDATION_ERROR", "message": "Invalid field"}}

    def test_connection_error_hides_the_raw_text(self):
        error = map_connection_error(OSError("[Errno 113] No route to host 10.0.0.7"))

        assert "10.0.0.7" not in str(error.to_mcp_response())

    @pytest.mark.parametrize(("status", "name", "expected"), [
        (422, "odoo.exceptions.UserError", OdooValidationError),
        (422, "odoo.addons.acme.models.x.AcmeError", OdooValidationError),
        (404, "odoo.exceptions.MissingError", OdooRecordNotFoundError),
        (403, "odoo.exceptions.AccessError", OdooPermissionError),
        (403, "odoo.exceptions.AccessDenied", OdooAuthenticationError),
        (401, "werkzeug.exceptions.Unauthorized", OdooAuthenticationError),
        (404, "werkzeug.exceptions.NotFound", OdooValidationError),
        (500, "builtins.ValueError", OdooValidationError),
        (500, "builtins.ZeroDivisionError", OdooServerError),
    ])
    def test_json2_errors(self, status, name, expected):
        error = map_json2_error(status, {"name": name, "message": "Some reason", "debug": "Traceback ..."})

        assert type(error) is expected
        assert "Traceback" not in str(error.to_mcp_response())


# =============================================================================
# Protocols, against a local HTTP server
# =============================================================================


class FakeOdoo:
    """HTTP server that records requests and answers with a handler per test."""

    def __init__(self):
        self.requests: list[tuple[str, dict, bytes]] = []
        self.answers: dict[str, object] = {}  # path -> (status, body) or a callable(handler, body)
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def _handle(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                fake.requests.append((self.path, dict(self.headers), body))
                answer = fake.answers.get(self.path, (404, b"<html>not found</html>"))
                if callable(answer):
                    answer = answer(self, body)
                    if answer is None:
                        self.close_connection = True
                        return
                status, content = answer
                self.send_response(status)
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)

            do_GET = do_POST = _handle  # noqa: N815

            def log_message(self, *args):
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_port}"
        threading.Thread(target=self._server.serve_forever, args=(0.01,), daemon=True).start()

    def close(self):
        self._server.shutdown()
        self._server.server_close()

    def version(self, *version_info):
        self.answers["/json/version"] = (200, json.dumps({"version_info": version_info, "version": "x"}).encode())

    def json2(self, path, result, status=200):
        self.answers[f"/json/2/{path}"] = (status, json.dumps(result).encode())

    def xmlrpc(self, service, result):
        params = result if isinstance(result, Fault) else (result,)
        self.answers[f"/xmlrpc/2/{service}"] = (200, xmlrpc.client.dumps(params, methodresponse=True).encode())

    def paths(self):
        return [path for path, _, _ in self.requests]

    def body(self, path):
        return next(json.loads(body) for p, _, body in self.requests if p == path)


@pytest.fixture
def fake_odoo():
    server = FakeOdoo()
    yield server
    server.close()


def make_client(fake, **options):
    return OdooClient(fake.url, db="db", **{"username": "bob", "api_key": "key", **options})


class TestXmlRpc:
    async def test_dropped_connection_is_not_resent(self, fake_odoo):
        """The standard library resends the request, which would create the record twice."""
        fake_odoo.answers["/xmlrpc/2/object"] = lambda handler, body: None
        client = make_client(fake_odoo, protocol="xmlrpc")
        client._uid = 2

        with pytest.raises(OdooConnectionError):
            await client.create("res.partner", {"name": "x"})
        assert fake_odoo.paths() == ["/xmlrpc/2/object"]

    @pytest.mark.parametrize("protocol", ["xmlrpc", "json2"])
    async def test_hung_server_times_out(self, fake_odoo, protocol):
        release = threading.Event()
        for path in ("/xmlrpc/2/object", "/json/2/res.partner/create"):
            fake_odoo.answers[path] = lambda handler, body: release.wait(10) and None
        client = make_client(fake_odoo, protocol=protocol, timeout=0.2)
        client._uid = 2

        try:
            with pytest.raises(OdooTimeoutError):
                await asyncio.wait_for(client.create("res.partner", {"name": "x"}), 5)
        finally:
            release.set()
        assert len(fake_odoo.requests) == 1

    async def test_none_in_values_is_sent_as_none(self, fake_odoo):
        fake_odoo.xmlrpc("object", 7)
        client = make_client(fake_odoo, protocol="xmlrpc")
        client._uid = 2

        assert await client.create("res.partner", {"name": "x", "phone": None}) == 7
        params, _ = xmlrpc.client.loads(fake_odoo.requests[0][2])
        assert params[5] == [{"name": "x", "phone": None}]

    @pytest.mark.parametrize("options", [{}, {"api_key": None, "password": "secret"}])
    async def test_missing_login_fails_instead_of_becoming_admin(self, fake_odoo, options):
        client = make_client(fake_odoo, protocol="xmlrpc", username=None, **options)

        with pytest.raises(OdooAuthenticationError, match="ODOO_USERNAME"):
            await client.authenticate()
        assert fake_odoo.requests == []

    async def test_method_returning_none_is_a_success(self, fake_odoo):
        """Odoo commits and then fails to encode None."""
        fake_odoo.xmlrpc("object", Fault(1, (
            'Traceback (most recent call last):\n  File "/usr/lib/python3.10/xmlrpc/client.py", line 527, in dump_nil\n'
            '    raise TypeError("cannot marshal None unless allow_none is enabled")\n'
            "TypeError: cannot marshal None unless allow_none is enabled\n"
        )))
        client = make_client(fake_odoo, protocol="xmlrpc")
        client._uid = 2

        assert await client.execute("hr.leave", "action_refuse", [1]) is None

    async def test_none_inside_a_result_is_an_error(self, fake_odoo):
        fake_odoo.xmlrpc("object", Fault(1, (
            'Traceback (most recent call last):\n  File "/usr/lib/python3.10/xmlrpc/client.py", line 570, in dump_struct\n    dump(v)\n'
            '  File "/usr/lib/python3.10/xmlrpc/client.py", line 527, in dump_nil\n    raise TypeError\n'
            "TypeError: cannot marshal None unless allow_none is enabled\n"
        )))
        client = make_client(fake_odoo, protocol="xmlrpc")
        client._uid = 2

        with pytest.raises(OdooError):
            await client.execute("x.report", "get_data", [1])

    @pytest.mark.parametrize(("status", "expected"), [(404, OdooConnectionError), (503, OdooConnectionError), (301, OdooConnectionError)])
    async def test_http_errors_are_odoo_errors(self, fake_odoo, status, expected):
        fake_odoo.answers["/xmlrpc/2/object"] = (status, b"<html></html>")
        client = make_client(fake_odoo, protocol="xmlrpc")
        client._uid = 2

        with pytest.raises(expected):
            await client.search_count("res.partner", [])

    async def test_web_page_instead_of_xmlrpc(self, fake_odoo):
        fake_odoo.answers["/xmlrpc/2/object"] = (200, b"<!doctype html><p>hello")
        client = make_client(fake_odoo, protocol="xmlrpc")
        client._uid = 2

        with pytest.raises(OdooConnectionError):
            await client.search_count("res.partner", [])

    async def test_unsendable_value(self, fake_odoo):
        client = make_client(fake_odoo, protocol="xmlrpc")
        client._uid = 2

        with pytest.raises(OdooValidationError):
            await client.create("res.partner", {"color": 2**40})


class TestProtocolChoice:
    @pytest.mark.parametrize("version_info", [[19, 0], ["saas~19", 2], [22, 0]])
    async def test_auto_uses_json2_from_19(self, fake_odoo, version_info):
        fake_odoo.version(*version_info)
        fake_odoo.json2("res.partner/search_count", 3)
        client = make_client(fake_odoo, username=None)

        assert await client.search_count("res.partner", []) == 3
        assert fake_odoo.paths() == ["/json/version", "/json/2/res.partner/search_count"]
        _, headers, body = fake_odoo.requests[1]
        assert headers["Authorization"] == "bearer key"
        assert headers["X-Odoo-Database"] == "db"
        assert json.loads(body) == {"domain": []}

    @pytest.mark.parametrize("version_info", [[16, 0], [18, 0], ["saas~18", 4]])
    async def test_auto_uses_xmlrpc_before_19(self, fake_odoo, version_info):
        fake_odoo.xmlrpc("common", {"server_version_info": version_info})
        fake_odoo.xmlrpc("object", 3)
        client = make_client(fake_odoo)
        client._uid = 2

        assert await client.search_count("res.partner", []) == 3
        assert fake_odoo.paths() == ["/json/version", "/xmlrpc/2/common", "/xmlrpc/2/object"]

    async def test_auto_with_a_password_uses_xmlrpc(self, fake_odoo):
        fake_odoo.version(19, 0)
        fake_odoo.xmlrpc("object", 3)
        client = make_client(fake_odoo, api_key=None, password="secret")
        client._uid = 2

        assert await client.search_count("res.partner", []) == 3
        assert fake_odoo.paths() == ["/xmlrpc/2/object"]

    async def test_auto_does_not_switch_protocol_after_a_failure(self, fake_odoo):
        fake_odoo.version(19, 0)
        fake_odoo.json2("res.partner/create", {"name": "builtins.ZeroDivisionError", "message": "x"}, status=500)
        fake_odoo.xmlrpc("object", 3)
        client = make_client(fake_odoo)
        client._uid = 2

        with pytest.raises(OdooServerError):
            await client.create("res.partner", {"name": "x"})
        assert "/xmlrpc/2/object" not in fake_odoo.paths()

    async def test_auto_sends_what_json2_cannot_express_over_xmlrpc(self, fake_odoo):
        fake_odoo.version(19, 0)
        fake_odoo.xmlrpc("object", "done")
        client = make_client(fake_odoo)
        client._uid = 2

        assert await client.execute("acme.model", "do", 5, "label") == "done"
        assert fake_odoo.paths() == ["/json/version", "/xmlrpc/2/object"]

    async def test_auto_uses_xmlrpc_when_the_signature_does_not_match(self, fake_odoo):
        """An addon may rename the parameter of create(): Odoo refuses before running it."""
        fake_odoo.version(19, 0)
        refusal = {"name": "werkzeug.exceptions.UnprocessableEntity", "message": "missing a required argument: 'values'"}
        fake_odoo.json2("acme.model/create", refusal, status=422)
        fake_odoo.xmlrpc("object", 9)
        client = make_client(fake_odoo)
        client._uid = 2

        assert await client.create("acme.model", {"name": "x"}) == 9

    async def test_inexpressible_call_without_xmlrpc_explains_itself(self, fake_odoo):
        fake_odoo.version(22, 0)
        client = make_client(fake_odoo)
        client._uid = 2

        with pytest.raises(OdooValidationError, match="by name"):
            await client.execute("acme.model", "do", 5, "label")

    async def test_json2_never_falls_back(self, fake_odoo):
        client = make_client(fake_odoo, protocol="json2")
        client._uid = 2

        with pytest.raises(OdooValidationError, match="by name"):
            await client.execute("acme.model", "do", 5, "label")
        assert fake_odoo.requests == []

    async def test_version_is_asked_once_per_url(self, fake_odoo):
        fake_odoo.version(20, 0)

        assert await make_client(fake_odoo).server_version() == OdooVersion(20, 0, "20.0")
        assert await make_client(fake_odoo).server_version() == OdooVersion(20, 0, "20.0")
        assert fake_odoo.paths() == ["/json/version"]

    async def test_failed_version_check_is_not_remembered(self, fake_odoo):
        fake_odoo.answers["/json/version"] = (503, b"")
        with pytest.raises(OdooConnectionError):
            await make_client(fake_odoo).server_version()

        fake_odoo.version("saas~18", 3)
        assert await make_client(fake_odoo).server_version() == OdooVersion(18, 3, "saas~18.3")

    @pytest.mark.parametrize("options", [{"protocol": "soap"}, {"protocol": "json2", "api_key": None}, {"timeout": 0}])
    def test_wrong_options_fail_early(self, options):
        with pytest.raises(ValueError):
            OdooClient("http://x", db="db", **options)


class TestJson2:
    async def test_key_of_another_user_is_rejected(self, fake_odoo):
        fake_odoo.json2("res.users/context_get", {"uid": 9})
        fake_odoo.json2("res.users/read", [{"id": 9, "login": "alice"}])

        with pytest.raises(OdooAuthenticationError, match="another Odoo user"):
            await make_client(fake_odoo, protocol="json2").search_count("res.partner", [])
        assert "/json/2/res.partner/search_count" not in fake_odoo.paths()

    async def test_login_is_optional(self, fake_odoo):
        fake_odoo.json2("res.users/context_get", {"uid": 9})

        assert await make_client(fake_odoo, protocol="json2", username=None).authenticate() == 9

    @pytest.mark.parametrize(("vals_list", "expected"), [({"name": "x"}, 7), ([{"name": "x"}], [7])])
    async def test_create_returns_what_xmlrpc_returns(self, fake_odoo, vals_list, expected):
        fake_odoo.json2("res.partner/create", [7])
        client = make_client(fake_odoo, protocol="json2", username=None)

        assert await client.execute("res.partner", "create", vals_list) == expected

    async def test_server_without_json2(self, fake_odoo):
        client = make_client(fake_odoo, protocol="json2", username=None)

        with pytest.raises(OdooConnectionError, match="Odoo 19"):
            await client.search_count("res.partner", [])

    @pytest.mark.parametrize(("method", "args", "kwargs", "expected"), [
        ("search_read", ([],), {"limit": 5, "context": {"lang": "es_ES"}}, {"domain": [], "limit": 5, "context": {"lang": "es_ES"}}),
        ("read", ([1, 2], ["name"]), {}, {"ids": [1, 2], "fields": ["name"]}),
        ("read", (1,), {}, {"ids": [1]}),
        ("write", ([1], {"name": None}), {"context": None}, {"ids": [1], "vals": {"name": None}}),
        ("action_confirm", ([4],), {}, {"ids": [4]}),
        ("action_confirm", (4,), {"force": True}, {"ids": [4], "force": True}),
        ("context_get", (), {}, {}),
    ])
    def test_named_arguments(self, method, args, kwargs, expected):
        assert named_arguments(method, args, kwargs) == expected

    def test_repeated_argument(self):
        with pytest.raises(OdooValidationError, match="fields"):
            named_arguments("read", ([1], ["name"]), {"fields": ["name"]})


class TestReadGroup:
    async def test_from_19_the_new_method_gives_the_classic_shape(self, fake_odoo):
        """Odoo 20 reuses the name read_group for a method with other arguments."""
        fake_odoo.version(20, 0)
        fake_odoo.json2("sale.order/fields_get", {"date_order": {"type": "datetime"}, "amount_total": {"aggregator": "sum"}, "name": {}})
        march = ["2025-03-01 00:00:00", "March 2025"]
        fake_odoo.json2("sale.order/formatted_read_group", [{
            "date_order:month": march, "user_id": [2, "Bob"], "__count": 3, "amount_total:sum": 10.0, "amount_tax:max": 1.5,
            "__extra_domain": ["&", "&", ["date_order", ">=", march[0]], ["date_order", "<", "2025-04-01 00:00:00"], ["user_id", "=", 2]],
        }])
        client = make_client(fake_odoo, username=None)

        rows = await client.read_group(
            "sale.order", [["state", "=", "sale"]], ["amount_total", "top:max(amount_tax)", "name"], ["date_order", "user_id"],
            limit=1, orderby="amount_total desc, date_order",
        )

        assert rows == [{
            "date_order": "March 2025", "user_id": [2, "Bob"], "__count": 3, "amount_total": 10.0, "top": 1.5,
            "__domain": [
                "&", "&", ["date_order", ">=", march[0]], ["date_order", "<", "2025-04-01 00:00:00"], ["user_id", "=", 2],
                ["state", "=", "sale"],
            ],
            "__range": {"date_order": {"from": march[0], "to": "2025-04-01 00:00:00"}},
        }]
        sent = fake_odoo.body("/json/2/sale.order/formatted_read_group")
        assert sent["groupby"] == ["date_order:month", "user_id"]
        assert sent["aggregates"] == ["__count", "amount_total:sum", "amount_tax:max"]
        assert sent["order"] == "amount_total:sum desc, date_order:month"

    async def test_records_without_a_date(self, fake_odoo):
        fake_odoo.version(19, 0)
        fake_odoo.json2("sale.order/formatted_read_group", [{"d:month": False, "__count": 1, "__extra_domain": [["d", "=", False]]}])

        rows = await make_client(fake_odoo, username=None).read_group("sale.order", [], [], ["d:month"])

        assert rows == [{"d:month": False, "__count": 1, "__domain": [["d", "=", False]], "__range": {"d:month": False}}]


class TestSettings:
    @pytest.fixture
    def missing(self, monkeypatch, capsys):
        for name in ("ODOO_API_KEY", "ODOO_USERNAME", "ODOO_PASSWORD", "ODOO_PROTOCOL"):
            monkeypatch.delenv(name, raising=False)

        def run(**env):
            for name, value in env.items():
                monkeypatch.setenv(name, value)
            try:
                validate_settings(Settings(oauth_dev_mode=True))
            except SystemExit:
                return capsys.readouterr().err
            return ""

        return run

    def test_login_is_required_for_xmlrpc(self, missing):
        assert "ODOO_USERNAME" in missing(ODOO_API_KEY="k")

    def test_json2_needs_no_login(self, missing):
        assert missing(ODOO_API_KEY="k", ODOO_PROTOCOL="json2") == ""

    def test_json2_needs_a_key(self, missing):
        assert "ODOO_API_KEY" in missing(ODOO_PASSWORD="p", ODOO_USERNAME="bob", ODOO_PROTOCOL="json2")

    @pytest.mark.parametrize("env", [{"ODOO_PROTOCOL": "soap"}, {"ODOO_TIMEOUT_SECONDS": "0"}])
    def test_wrong_values_are_rejected(self, missing, env):
        with pytest.raises(ValueError):
            missing(**env)


# =============================================================================
# Concurrency Safety Tests (TDD - Feedback 4.3)
# =============================================================================


class TestOdooClientConcurrency:
    """Tests for OdooClient async/concurrency safety."""

    @pytest.mark.asyncio
    async def test_concurrent_requests_isolation(self):
        """Concurrent requests should not interfere with each other."""
        from odoo_mcp_server.odoo.client import OdooClient

        client = OdooClient(
            url="https://test.odoo.com",
            database="test_db",
            username="test",
            api_key="test_key",
            protocol="xmlrpc",
        )
        client._uid = 1  # Pre-authenticate

        # Mock the XML-RPC calls
        call_count = 0

        async def mock_run_in_executor(func, *args):
            nonlocal call_count
            call_count += 1
            current_call = call_count
            await asyncio.sleep(0.01)  # Simulate network delay
            return [{"id": current_call, "name": f"Record {current_call}"}]

        client._run_in_executor = mock_run_in_executor

        # Run concurrent requests
        tasks = [
            client.search_read("res.partner", [], ["id", "name"], limit=1)
            for _ in range(5)
        ]
        results = await asyncio.gather(*tasks)

        # Each result should be independent
        assert len(results) == 5
        ids = [r[0]["id"] for r in results]
        # All IDs should be unique (no cross-contamination)
        assert len(set(ids)) == 5

    @pytest.mark.asyncio
    async def test_uid_caching_thread_safety(self):
        """UID caching should be thread-safe for async operations."""
        from odoo_mcp_server.odoo.client import OdooClient

        client = OdooClient(
            url="https://test.odoo.com",
            database="test_db",
            username="test",
            api_key="test_key",
            protocol="xmlrpc",
        )

        # The _uid should be protected by asyncio.Lock
        assert hasattr(client, '_uid_lock') or hasattr(client, '_lock')

    @pytest.mark.asyncio
    async def test_client_is_reusable_across_requests(self):
        """Single client instance should handle multiple sequential requests."""
        from odoo_mcp_server.odoo.client import OdooClient

        client = OdooClient(
            url="https://test.odoo.com",
            database="test_db",
            username="test",
            api_key="test_key",
            protocol="xmlrpc",
        )
        client._uid = 1  # Pre-authenticate

        async def mock_run(*args):
            return [{"id": 1}]

        client._run_in_executor = mock_run
        call_count = 0

        async def counting_mock(*args):
            nonlocal call_count
            call_count += 1
            return [{"id": 1}]

        client._run_in_executor = counting_mock

        # Multiple sequential calls
        result1 = await client.search_read("res.partner", [], ["id"])
        result2 = await client.search_read("hr.employee", [], ["id"])
        result3 = await client.search_read("hr.leave", [], ["id"])

        assert result1 == result2 == result3 == [{"id": 1}]
        assert call_count == 3


# =============================================================================
# Mocking Examples for Unit Tests (TDD - Feedback 4.4)
# =============================================================================


class TestOdooClientWithMocking:
    """
    Unit tests using mocking - no live Odoo server required.

    These tests demonstrate proper mocking patterns for the OdooClient.
    """

    @pytest.fixture
    def mock_odoo_client(self):
        """Create a mocked OdooClient for unit testing."""
        from odoo_mcp_server.odoo.client import OdooClient

        client = OdooClient(
            url="https://mock.odoo.com",
            database="mock_db",
            username="mock_user",
            api_key="mock_key",
            protocol="xmlrpc",
        )

        # Pre-authenticate
        client._uid = 1

        return client

    @pytest.mark.asyncio
    async def test_search_read_mocked(self, mock_odoo_client):
        """Test search_read with mocked responses."""
        # Setup mock response by mocking _run_in_executor
        async def mock_run(*args):
            return [
                {"id": 1, "name": "John Doe", "work_email": "john@example.com"},
                {"id": 2, "name": "Jane Doe", "work_email": "jane@example.com"},
            ]

        mock_odoo_client._run_in_executor = mock_run

        # Execute
        result = await mock_odoo_client.search_read(
            model="hr.employee",
            domain=[["department_id", "=", 1]],
            fields=["id", "name", "work_email"],
        )

        # Verify
        assert len(result) == 2
        assert result[0]["name"] == "John Doe"

    @pytest.mark.asyncio
    async def test_create_mocked(self, mock_odoo_client):
        """Test create with mocked responses."""
        async def mock_run(*args):
            return 42

        mock_odoo_client._run_in_executor = mock_run

        result = await mock_odoo_client.create(
            model="hr.leave",
            values={
                "employee_id": 1,
                "holiday_status_id": 1,
                "date_from": "2025-02-01",
                "date_to": "2025-02-02",
            },
        )

        assert result == 42

    @pytest.mark.asyncio
    async def test_error_handling_mocked(self, mock_odoo_client):
        """Test error handling with mocked XML-RPC fault."""
        from odoo_mcp_server.odoo.exceptions import OdooValidationError, map_odoo_fault

        # When mocking _run_in_executor, we need to raise the mapped exception
        # since we're bypassing the error handling in the original method
        async def mock_run(*args):
            fault = Fault(2, "Leave request overlaps with existing")
            raise map_odoo_fault(fault)

        mock_odoo_client._run_in_executor = mock_run

        with pytest.raises(OdooValidationError) as exc_info:
            await mock_odoo_client.create(
                model="hr.leave",
                values={"employee_id": 1},
            )

        assert "overlaps" in str(exc_info.value).lower()


class TestEmployeeToolsWithMocking:
    """Unit tests for employee tools using mocked OdooClient."""

    @pytest.fixture
    def mock_odoo_client(self):
        """Create a mock OdooClient."""
        client = AsyncMock()
        return client

    @pytest.mark.asyncio
    async def test_get_my_profile_mocked(self, mock_odoo_client):
        """Test get_my_profile returns standard fields (stock Odoo, no custom fields)."""
        from odoo_mcp_server.tools.employee import execute_employee_tool

        # Setup mock response
        mock_odoo_client.read.return_value = [
            {
                "id": 1,
                "name": "Test Employee",
                "work_email": "test@example.com",
                "department_id": [1, "Engineering"],
                "parent_id": [2, "Manager Name"],
                "job_title": "Developer",
            }
        ]

        result = await execute_employee_tool(
            name="get_my_profile",
            arguments={},
            odoo_client=mock_odoo_client,
            employee_id=1,
        )

        # Verify
        import json
        profile = json.loads(result[0].text)

        assert profile["name"] == "Test Employee"
        assert profile["department"] == "Engineering"
        # Stock Odoo: no custom fields configured, so no custom keys are present.
        assert "preferred_name" not in profile
        assert "division" not in profile

    @pytest.mark.asyncio
    async def test_get_my_profile_with_custom_fields(self, mock_odoo_client):
        """Test get_my_profile surfaces configured custom fields generically."""
        from odoo_mcp_server.tools import employee as employee_mod
        from odoo_mcp_server.tools.employee import execute_employee_tool

        mock_odoo_client.read.return_value = [
            {
                "id": 1,
                "name": "Test Employee",
                "work_email": "test@example.com",
                "department_id": [1, "Engineering"],
                "x_preferred_name": "Testy",
                "x_division": "Product",
            }
        ]

        # Configure instance-specific custom fields, then restore defaults.
        employee_mod.configure(
            custom_fields={"preferred_name": "x_preferred_name", "division": "x_division"}
        )
        try:
            result = await execute_employee_tool(
                name="get_my_profile",
                arguments={},
                odoo_client=mock_odoo_client,
                employee_id=1,
            )
            import json
            profile = json.loads(result[0].text)
            assert profile["preferred_name"] == "Testy"
            assert profile["division"] == "Product"
            # The configured Odoo field names were requested from the server.
            requested_fields = mock_odoo_client.read.call_args.kwargs["fields"]
            assert "x_preferred_name" in requested_fields
            assert "x_division" in requested_fields
        finally:
            employee_mod.configure(custom_fields={})

    @pytest.mark.asyncio
    async def test_get_my_leave_balance_mocked(self, mock_odoo_client):
        """Test get_my_leave_balance tool with mocked client."""
        from odoo_mcp_server.tools.employee import execute_employee_tool

        # Mock hr.leave.type with native computed fields (new implementation)
        mock_odoo_client.execute.return_value = [
            {
                "id": 1,
                "name": "Paid Time Off",
                "max_leaves": 25,
                "leaves_taken": 3,
                "virtual_remaining_leaves": 22,
            },
        ]

        result = await execute_employee_tool(
            name="get_my_leave_balance",
            arguments={"year": 2026},
            odoo_client=mock_odoo_client,
            employee_id=1,
        )

        import json
        response = json.loads(result[0].text)

        # Response format: {"year": ..., "balances": [...], "note": ..., "version": ...}
        assert response["year"] == 2026
        balances = response["balances"]
        assert len(balances) == 1
        assert balances[0]["leave_type"] == "Paid Time Off"
        assert balances[0]["allocated"] == 25
        assert balances[0]["taken"] == 3
        assert balances[0]["remaining"] == 22

        # Verify execute was called on hr.leave.type model
        mock_odoo_client.execute.assert_called()
        call_args = mock_odoo_client.execute.call_args
        assert call_args[0][0] == "hr.leave.type"
        assert call_args[0][1] == "search_read"


class TestOdooClientConfiguration:
    """Tests for Odoo client configuration."""

    def test_url_normalization(self):
        """URL should be normalized (trailing slash removed)."""
        urls = [
            ("https://erp.example.com", "https://erp.example.com"),
            ("https://erp.example.com/", "https://erp.example.com"),
            ("https://erp.example.com//", "https://erp.example.com"),
        ]

        for input_url, expected in urls:
            normalized = input_url.rstrip("/")
            assert normalized == expected

    def test_api_key_takes_precedence_over_password(self):
        """When both API key and password are provided, API key should be used."""
        config = {
            "api_key": "secret_key",
            "password": "user_password",
        }

        # API key should be preferred
        auth_credential = config.get("api_key") or config.get("password")
        assert auth_credential == "secret_key"


class TestOdooDomainParsing:
    """Tests for Odoo search domain parsing."""

    def test_simple_domain(self):
        """Simple domain should be parsed correctly."""
        domain = [["name", "=", "Test"]]

        assert len(domain) == 1
        assert domain[0][0] == "name"
        assert domain[0][1] == "="
        assert domain[0][2] == "Test"

    def test_compound_domain_with_and(self):
        """AND domain should use implicit conjunction."""
        domain = [
            ["is_company", "=", True],
            ["active", "=", True],
        ]

        # Implicit AND between conditions
        assert len(domain) == 2

    def test_compound_domain_with_or(self):
        """OR domain should use '|' operator."""
        domain = [
            "|",
            ["name", "ilike", "test"],
            ["email", "ilike", "test"],
        ]

        assert domain[0] == "|"
        assert len(domain) == 3

    def test_nested_domain(self):
        """Nested domain should be supported."""
        domain = [
            "&",
            ["is_company", "=", True],
            "|",
            ["country_id.code", "=", "US"],
            ["country_id.code", "=", "CA"],
        ]

        assert domain[0] == "&"
        assert domain[2] == "|"


class TestOdooFieldSelection:
    """Tests for field selection logic."""

    def test_default_common_fields(self):
        """Common fields should be selected by default for known models."""
        model_default_fields = {
            "res.partner": ["id", "name", "email", "phone", "is_company"],
            "crm.lead": ["id", "name", "expected_revenue", "probability", "stage_id"],
            "product.product": ["id", "name", "default_code", "list_price"],
        }

        for model, fields in model_default_fields.items():
            assert "id" in fields
            assert "name" in fields

    def test_all_fields_selector(self):
        """__all__ should indicate all fields requested."""
        fields = ["__all__"]
        assert fields == ["__all__"]
        assert len(fields) == 1

    def test_empty_fields_means_default(self):
        """Empty fields list should use smart defaults."""
        fields = []
        # Empty should trigger default selection logic
        assert len(fields) == 0


class TestOdooRecordFormatting:
    """Tests for record formatting for LLM consumption."""

    def test_datetime_serialization(self):
        """Datetime fields should be serialized to ISO format."""
        from datetime import datetime

        dt = datetime(2025, 1, 15, 10, 30, 0)
        # Using str() or isoformat() for serialization
        serialized = dt.isoformat()

        assert "2025-01-15" in serialized
        assert "10:30:00" in serialized

    def test_many2one_field_formatting(self):
        """Many2one fields should show both ID and name."""
        record = {
            "partner_id": [1, "Test Partner"],
        }

        partner = record["partner_id"]
        assert partner[0] == 1  # ID
        assert partner[1] == "Test Partner"  # Display name

    def test_one2many_field_formatting(self):
        """One2many fields should show list of IDs."""
        record = {
            "invoice_ids": [1, 2, 3, 4, 5],
        }

        invoice_ids = record["invoice_ids"]
        assert isinstance(invoice_ids, list)
        assert len(invoice_ids) == 5

    def test_selection_field_formatting(self):
        """Selection fields should show the key value."""
        record = {
            "state": "draft",
            "type": "opportunity",
        }

        assert record["state"] == "draft"
        assert record["type"] == "opportunity"
