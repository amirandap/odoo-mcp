"""Odoo's JSON-2 API: ``POST /json/2/<model>/<method>`` (Odoo 19 and later).

It takes named arguments only and returns a list of ids from ``create``. The helpers here
translate from and to the positional style of XML-RPC, so callers need not know which
protocol is in use.
"""

import json
import ssl
from collections.abc import Mapping, Sequence
from typing import Any

import httpx

from .exceptions import OdooError, OdooValidationError, map_connection_error, map_http_status, map_json2_error


class NotExpressibleError(OdooValidationError):
    """The call has no JSON-2 form. Odoo did not run anything."""


# Positional parameters of the ORM methods (same names in Odoo 19 and 20).
_ORM_PARAMETERS: dict[str, tuple[str, ...]] = {
    "search": ("domain", "offset", "limit", "order"),
    "search_read": ("domain", "fields", "offset", "limit", "order"),
    "search_count": ("domain", "limit"),
    "name_search": ("name", "domain", "operator", "limit"),
    "name_create": ("name",),
    "default_get": ("fields",),
    "fields_get": ("allfields", "attributes"),
    "formatted_read_group": ("domain", "groupby", "aggregates", "having", "offset", "limit", "order"),
    "create": ("vals_list",),
    "read": ("ids", "fields", "load"),
    "write": ("ids", "vals"),
    "unlink": ("ids",),
    "copy": ("ids", "default"),
    "has_access": ("ids", "operation"),
}

# What the endpoint answers when the arguments do not fit the method's signature. It checks
# before calling the method.
_SIGNATURE_MISMATCH = (
    "cannot call ",
    "missing a required",
    "got an unexpected keyword argument",
    "got some positional-only",
)


def named_arguments(method: str, args: Sequence[Any], kwargs: Mapping[str, Any]) -> dict[str, Any]:
    """Build the JSON-2 body for ``method(*args, **kwargs)`` as called over XML-RPC."""
    names = _ORM_PARAMETERS.get(method)
    if names is None and len(args) == 1 and _is_ids(args[0]):
        names = ("ids",)  # a method called on records, e.g. action_confirm([7])
    if args and (names is None or len(args) > len(names)):
        raise NotExpressibleError(
            f"Odoo's JSON-2 API takes named arguments only, and those of {method!r} are not known. "
            "Pass every argument by name, and the record ids as a single list."
        )
    body = dict(zip(names or (), args))
    repeated = body.keys() & kwargs.keys()
    if repeated:
        raise OdooValidationError(f"{method}() got more than one value for: {', '.join(sorted(repeated))}")
    body.update(kwargs)

    if "ids" in body:
        ids = body["ids"]
        body["ids"] = [ids] if isinstance(ids, int) and ids else ids or []
    if body.get("context", ...) is None:
        del body["context"]
    return body


def _is_ids(value: Any) -> bool:
    if isinstance(value, (list, tuple)):
        return all(isinstance(item, int) for item in value)
    return isinstance(value, int)


async def call(
    url: str,
    database: str | None,
    api_key: str,
    model: str,
    method: str,
    arguments: dict[str, Any],
    timeout: float,
    context: ssl.SSLContext,
) -> Any:
    headers = {"Authorization": f"bearer {api_key}", "Content-Type": "application/json"}
    if database:
        headers["X-Odoo-Database"] = database
    try:
        content = json.dumps(arguments)
    except (TypeError, ValueError) as e:
        raise OdooValidationError(f"The values cannot be sent to Odoo: {e}") from e

    try:
        # One connection per call: reusing one that Odoo has just closed would fail the
        # call, and a write must not be sent again to find out.
        async with httpx.AsyncClient(verify=context, timeout=timeout) as http:
            response = await http.post(f"{url}/json/2/{model}/{method}", content=content, headers=headers)
    except (httpx.HTTPError, httpx.InvalidURL) as e:
        raise map_connection_error(e) from e

    try:
        result = response.json()
    except ValueError:
        # Before Odoo 19 the path is an ordinary page: not found, or behind the login page.
        is_page = response.status_code == 200 or "/web/login" in response.headers.get("location", "")
        raise map_http_status(404 if is_page else response.status_code, "JSON-2") from None
    if response.status_code != 200:
        raise _error(response.status_code, result)
    if method == "create" and isinstance(arguments.get("vals_list"), Mapping) and isinstance(result, list) and len(result) == 1:
        return result[0]
    return result


def _error(status: int, body: Any) -> OdooError:
    if not isinstance(body, dict) or "name" not in body:
        return map_http_status(status, "JSON-2")
    message = str(body.get("message", ""))
    if status == 422 and body["name"] == "werkzeug.exceptions.UnprocessableEntity" and message.startswith(_SIGNATURE_MISMATCH):
        return NotExpressibleError(message, original_fault=str(body.get("debug")))
    return map_json2_error(status, body)
