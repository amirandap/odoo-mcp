"""
Odoo Client

Talks to Odoo 16 to 20 over XML-RPC (``/xmlrpc/2``) or JSON-2 (``/json/2``, Odoo 19+).
Includes async-safe operations and error handling.

Security Note: XML-RPC is used to communicate with trusted internal Odoo servers only.
The B411 bandit warning about XML vulnerabilities is acknowledged - we only connect
to our own Odoo instances, not untrusted external sources.
"""
import asyncio
import functools
import http.client
import logging
import ssl
import xmlrpc.client  # nosec B411 - connecting to trusted internal Odoo server only
from functools import partial
from typing import Any
from xml.parsers.expat import ExpatError  # nosec B406
from xmlrpc.client import Fault, ProtocolError, ResponseError  # nosec B411

import httpx

from . import json2
from .exceptions import (
    OdooAuthenticationError,
    OdooConnectionError,
    OdooServerError,
    OdooValidationError,
    map_connection_error,
    map_http_status,
    map_odoo_fault,
)
from .read_group import FormattedReadGroup, fields_to_describe
from .version import OdooVersion
from .xmlrpc_transport import result_was_none, server_proxy

logger = logging.getLogger(__name__)

PROTOCOLS = ("auto", "xmlrpc", "json2")

# First version with JSON-2 and ``formatted_read_group``, where XML-RPC is deprecated.
_JSON2_SINCE = 19

_OLDEST_SUPPORTED = 16

_versions: dict[str, OdooVersion] = {}  # by URL, for the life of the process


@functools.lru_cache(maxsize=1)
def _ssl_context() -> ssl.SSLContext:
    """The system's trust store, for both protocols (building one per call is slow)."""
    return ssl.create_default_context()


class OdooClient:
    """
    Async client for the Odoo external API.

    ``protocol="auto"`` uses JSON-2 when the server is Odoo 19 or later and an API key is
    configured, and XML-RPC otherwise (JSON-2 accepts no password). The choice depends on
    the version only, never on a failed call. The one exception is a call that JSON-2 cannot
    express, which goes over XML-RPC: Odoo has not run anything at that point.

    Thread/task-safe: Uses asyncio.Lock for UID caching to prevent
    race conditions in concurrent async operations.

    Error Handling: every failure is an OdooError. Requests are never repeated
    automatically, because the first one may have been applied.
    """

    def __init__(
        self,
        url: str,
        database: str | None = None,
        db: str | None = None,  # Alias for database
        api_key: str | None = None,
        username: str | None = None,
        password: str | None = None,
        timeout: float = 60.0,
        protocol: str = "auto",
    ):
        if protocol not in PROTOCOLS:
            raise ValueError(f"Unknown Odoo protocol {protocol!r}: use one of {', '.join(PROTOCOLS)}")
        if protocol == "json2" and not api_key:
            raise ValueError("The Odoo JSON-2 API needs an API key, a password is not enough")
        if timeout <= 0:
            raise ValueError("The Odoo timeout must be greater than zero")
        self.url = url.rstrip("/")
        self.db = database or db  # Support both parameter names
        self.api_key = api_key
        self.username = username
        self.password = password
        self.timeout = timeout
        self.protocol = protocol

        self._common_url = f"{self.url}/xmlrpc/2/common"
        self._models_url = f"{self.url}/xmlrpc/2/object"
        self._uid: int | None = None

        # Async lock for thread-safe UID caching
        self._uid_lock = asyncio.Lock()

    def _new_common(self) -> xmlrpc.client.ServerProxy:
        """Create a fresh common endpoint proxy (thread-safe)."""
        return server_proxy(self._common_url, self.timeout, _ssl_context())

    def _new_models(self) -> xmlrpc.client.ServerProxy:
        """Create a fresh models endpoint proxy (thread-safe)."""
        return server_proxy(self._models_url, self.timeout, _ssl_context())

    async def _run_in_executor(self, func, *args) -> Any:
        """
        Run blocking XML-RPC call in executor.

        Wraps XML-RPC errors in typed exceptions.
        """
        loop = asyncio.get_running_loop()
        try:
            return await loop.run_in_executor(
                None, partial(func, *args)
            )
        except Fault as e:
            if result_was_none(e):
                return None
            raise map_odoo_fault(e) from e
        except ProtocolError as e:
            raise map_http_status(e.errcode, "XML-RPC") from e
        except (ExpatError, ResponseError) as e:
            raise map_http_status(404, "XML-RPC") from e
        except (OSError, http.client.HTTPException) as e:
            raise map_connection_error(e) from e
        except (TypeError, ValueError, OverflowError) as e:
            raise OdooValidationError(f"The values cannot be sent to Odoo: {e}") from e

    async def get_version(self) -> dict:
        """Get Odoo server version (asks the server every time, needs no credentials)"""
        if self.protocol != "xmlrpc":
            info = await self._http_version()
            if info is not None:
                return info
            if self.protocol == "json2":
                raise map_http_status(404, "JSON-2")
        return await self._run_in_executor(self._new_common().version)

    async def _http_version(self) -> dict | None:
        """``/json/version``, or None before Odoo 19. It outlives XML-RPC."""
        try:
            async with httpx.AsyncClient(verify=_ssl_context(), timeout=self.timeout) as http_client:
                response = await http_client.get(f"{self.url}/json/version")
        except (httpx.HTTPError, httpx.InvalidURL) as e:
            raise map_connection_error(e) from e
        if response.status_code == 429 or response.status_code >= 500:
            raise map_http_status(response.status_code, "JSON-2")
        try:
            body = response.json()
            version_info = body["version_info"]
            series = OdooVersion.from_version_info(version_info).series
        except (ValueError, KeyError, TypeError):
            return None
        return {"server_version": body.get("version"), "server_version_info": version_info, "server_serie": series}

    async def server_version(self) -> OdooVersion:
        """Version of the server, asked once per URL and process."""
        version = _versions.get(self.url)
        if version is None:
            info = await self.get_version()
            try:
                version = OdooVersion.from_version_info(info["server_version_info"])
            except (KeyError, TypeError, ValueError) as e:
                raise OdooServerError("Odoo did not report its version.", original_error=repr(e)) from e
            _versions[self.url] = version
            logger.info("Odoo %s at %s", version.series, self.url)
            if version.major < _OLDEST_SUPPORTED:
                logger.warning("Odoo %s is not supported: this client is tested with Odoo 16 to 20", version.series)
        return version

    async def _uses_json2(self) -> bool:
        if self.protocol != "auto":
            return self.protocol == "json2"
        return bool(self.api_key) and (await self.server_version()).major >= _JSON2_SINCE

    async def authenticate(self) -> int:
        """
        Authenticate and return user ID.

        Thread-safe: Uses async lock to prevent race conditions
        when multiple coroutines try to authenticate simultaneously.
        """
        # Fast path: already authenticated
        if self._uid:
            return self._uid

        # Acquire lock to prevent concurrent authentication attempts
        async with self._uid_lock:
            # Double-check after acquiring lock
            if self._uid:
                return self._uid

            uid = await (self._json2_uid() if await self._uses_json2() else self._xmlrpc_uid())
            if not uid:
                raise OdooAuthenticationError("Authentication failed - check credentials")
            self._uid = uid
            return uid

    async def _xmlrpc_uid(self) -> int:
        if not self.username:
            raise OdooAuthenticationError("Odoo's XML-RPC API needs a login (ODOO_USERNAME) besides the API key or password.")
        return await self._run_in_executor(
            self._new_common().authenticate,
            self.db, self.username, self.api_key or self.password, {}
        )

    async def _json2_uid(self) -> int:
        """The user the API key belongs to.

        JSON-2 takes the key alone, so a key of someone else would be accepted silently.
        XML-RPC rejects it, and so do we.
        """
        uid = (await self._call_json2("res.users", "context_get", {}))["uid"]
        if self.username:
            user = await self._call_json2("res.users", "read", {"ids": [uid], "fields": ["login"]})
            if user[0]["login"] != self.username:
                raise OdooAuthenticationError("The API key belongs to another Odoo user than the configured login.")
        return uid

    async def execute(
        self,
        model: str,
        method: str,
        *args,
        **kwargs
    ) -> Any:
        """Execute method on Odoo model.

        Pass record ids as the first positional argument and, for methods outside the
        standard ORM, everything else by name: that works with both protocols.
        """
        if not await self._uses_json2():
            return await self._execute_xmlrpc(model, method, args, kwargs)

        if self.username:
            await self.authenticate()  # the key must belong to the configured login
        try:
            return await self._call_json2(model, method, json2.named_arguments(method, args, kwargs))
        except json2.NotExpressibleError as not_expressible:
            if self.protocol == "json2" or not self.username:
                raise
            logger.info("%s.%s has no JSON-2 form, using XML-RPC", model, method)
            try:
                return await self._execute_xmlrpc(model, method, args, kwargs)
            except OdooConnectionError as e:
                if e.details.get("http_status") == 404:  # XML-RPC no longer exists
                    raise not_expressible from e
                raise

    async def _call_json2(self, model: str, method: str, arguments: dict[str, Any]) -> Any:
        assert self.api_key is not None  # nosec B101 - _uses_json2 requires it
        return await json2.call(self.url, self.db, self.api_key, model, method, arguments, self.timeout, _ssl_context())

    async def _execute_xmlrpc(self, model: str, method: str, args: tuple, kwargs: dict[str, Any]) -> Any:
        """Each call creates a fresh ServerProxy to avoid sharing the
        underlying HTTP connection across threads (CannotSendRequest).
        """
        uid = await self.authenticate()
        return await self._run_in_executor(
            self._new_models().execute_kw,
            self.db,
            uid,
            self.api_key or self.password,
            model,
            method,
            args,
            kwargs
        )

    async def search_read(
        self,
        model: str,
        domain: list,
        fields: list[str] | None = None,
        limit: int = 100,
        offset: int = 0,
        order: str | None = None
    ) -> list[dict]:
        """Search and read records"""
        kwargs: dict[str, Any] = {"limit": limit, "offset": offset}
        if fields:
            kwargs["fields"] = fields
        if order:
            kwargs["order"] = order

        return await self.execute(model, "search_read", domain, **kwargs)

    async def read_group(
        self,
        model: str,
        domain: list,
        fields: list[str],
        groupby: list[str],
        limit: int | None = None,
        offset: int = 0,
        orderby: str | None = None,
    ) -> list[dict]:
        """Aggregate query, summed by Odoo instead of shipping every record.

        One row per group, in the same shape on every version: the ``groupby`` values (dates
        as a label, e.g. "January 2025"), each aggregate under its field name, ``__count``,
        ``__domain`` (the records of the group) and, when grouping by a date, ``__range``
        with the ``from``/``to`` of each period. ``fields`` takes ``field``, ``field:agg`` or
        ``name:agg(field)``; ``orderby`` takes the names used in the rows.
        """
        version = await self.server_version()
        if version.major < _JSON2_SINCE:
            fields = list(fields) or ["__count"]  # before Odoo 17 an empty list means every field
            kwargs: dict[str, Any] = {"lazy": False, "offset": offset}
            if limit is not None:
                kwargs["limit"] = limit
            if orderby and version.major < 17 and "__count" in orderby:
                # Odoo 16 sorts by aggregates but not by __count: ask for the count once more.
                fields.append("mcp_count:count(id)")
                orderby = orderby.replace("__count", "mcp_count")
            if orderby:
                kwargs["orderby"] = orderby
            rows = await self.execute(model, "read_group", domain, fields, groupby, **kwargs)
            for row in rows:
                row.pop("mcp_count", None)
            return rows

        names = fields_to_describe(fields, groupby)
        field_info = await self.execute(model, "fields_get", names, attributes=["type", "aggregator"]) if names else {}
        call = FormattedReadGroup(fields, groupby, field_info)
        rows = await self.execute(
            model,
            "formatted_read_group",
            domain,
            groupby=list(call.groups.values()),
            aggregates=list(call.aggregates.values()),
            offset=offset,
            limit=limit,
            order=call.order(orderby),
        )
        return call.classic_rows(rows, domain)

    async def read(
        self,
        model: str,
        ids: list[int],
        fields: list[str] | None = None
    ) -> list[dict]:
        """Read specific records"""
        kwargs = {}
        if fields:
            kwargs["fields"] = fields

        return await self.execute(model, "read", ids, **kwargs)

    async def create(self, model: str, values: dict) -> int:
        """Create new record"""
        return await self.execute(model, "create", values)

    async def write(
        self,
        model: str,
        ids: list[int],
        values: dict
    ) -> bool:
        """Update records"""
        return await self.execute(model, "write", ids, values)

    async def unlink(self, model: str, ids: list[int]) -> bool:
        """Delete records"""
        return await self.execute(model, "unlink", ids)

    async def search_count(self, model: str, domain: list) -> int:
        """Count matching records"""
        return await self.execute(model, "search_count", domain)

    async def fields_get(
        self,
        model: str,
        attributes: list[str] | None = None
    ) -> dict:
        """Get model field definitions"""
        kwargs = {}
        if attributes:
            kwargs["attributes"] = attributes

        return await self.execute(model, "fields_get", **kwargs)

    async def close(self):
        """Cleanup resources"""
        pass  # Both protocols open one connection per call
