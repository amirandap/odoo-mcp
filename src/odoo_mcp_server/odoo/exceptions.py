"""
Odoo Error Handling

Maps what Odoo reports over XML-RPC and JSON-2 to typed, MCP-friendly exceptions.
``OdooError.message`` is always safe to show to the end user: the sentence Odoo raised,
never a traceback. The raw text is kept in ``details["original_fault"]`` for logs only.

Fault codes of ``/xmlrpc/2`` (identical from Odoo 16 to 20):
- 1: any other exception, with its traceback (ValueError, TypeError, SQL errors, ...)
- 2: UserError and its subclasses, which include ValidationError and MissingError
- 3: AccessDenied (authentication)
- 4: AccessError (permission denied)
"""

import ast
import re
import ssl
from typing import Any
from xmlrpc.client import Fault  # nosec B411 - used for error handling with trusted Odoo server

import httpx


class OdooError(Exception):
    """Base exception for all Odoo-related errors."""

    error_code: str = "ODOO_ERROR"
    is_retryable: bool = False

    def __init__(self, message: str, **kwargs: Any):
        super().__init__(message)
        self.message = message
        self.details = kwargs

    def to_mcp_response(self) -> dict:
        """Convert error to MCP-friendly JSON response (never the raw Odoo fault)."""
        error: dict[str, Any] = {"code": self.error_code, "message": self.message}
        error.update({key: value for key, value in self.details.items() if not key.startswith("original_")})
        return {"error": error}

    def __str__(self) -> str:
        return f"[{self.error_code}] {self.message}"


class OdooAuthenticationError(OdooError):
    """Authentication failed - invalid credentials or API key."""

    error_code = "ACCESS_DENIED"
    is_retryable = False


class OdooPermissionError(OdooError):
    """User lacks permission to access/modify the resource."""

    error_code = "PERMISSION_DENIED"
    is_retryable = False


class OdooRecordNotFoundError(OdooError):
    """Requested record does not exist."""

    error_code = "RECORD_NOT_FOUND"
    is_retryable = False


class OdooValidationError(OdooError):
    """Data validation failed (UserError, ValidationError) or the call itself is wrong."""

    error_code = "VALIDATION_ERROR"
    is_retryable = False

    def __init__(self, message: str, field: str | None = None, **kwargs: Any):
        super().__init__(message, **kwargs)
        if field:
            self.details["field"] = field


class OdooConnectionError(OdooError):
    """Network or connection error communicating with Odoo."""

    error_code = "CONNECTION_ERROR"
    is_retryable = True


class OdooTimeoutError(OdooConnectionError):
    """Request timed out."""

    error_code = "CONNECTION_TIMEOUT"
    is_retryable = True


class OdooServerError(OdooError):
    """Internal server error from Odoo."""

    error_code = "SERVER_ERROR"
    is_retryable = True


_ERROR_BY_EXCEPTION: dict[str, type[OdooError]] = {
    "AccessDenied": OdooAuthenticationError,
    "Unauthorized": OdooAuthenticationError,
    "SessionExpiredException": OdooAuthenticationError,
    "AccessError": OdooPermissionError,
    "MissingError": OdooRecordNotFoundError,
    "UserError": OdooValidationError,
    "ValidationError": OdooValidationError,
    "RedirectWarning": OdooValidationError,
    "LockError": OdooValidationError,
    # The call itself is wrong (unknown model, method, field or argument). The caller can
    # fix it, so the message is worth showing.
    "NotFound": OdooValidationError,
    "BadRequest": OdooValidationError,
    "UnprocessableEntity": OdooValidationError,
    "AttributeError": OdooValidationError,
    "KeyError": OdooValidationError,
    "TypeError": OdooValidationError,
    "ValueError": OdooValidationError,
}

# Exception names that Odoo or a proxy may put in front of the message of a fault.
_NAMED_MESSAGE = re.compile(r"(?:[\w.]+\.)?(\w+):\s+(.*)", re.DOTALL)

# Every MissingError ends with a line such as "(Record: res.partner(7,), User: 2)" or
# "(Records: [7], User: 2)". Only the labels are translated, so match the rest.
_MISSING_RECORD = re.compile(r"\([^\n]*(?:[\w.]+\((?:\d+,\s*)+\d*\)|\[\d+(?:,\s*\d+)*\]),[^\n]*\b\d+\)\s*$")


def map_odoo_fault(fault: Fault) -> OdooError:
    """Map an XML-RPC Fault to the matching OdooError subclass."""
    code = fault.faultCode
    text = str(fault.faultString)

    if code == 3:
        return OdooAuthenticationError(_clean(text), original_fault=text)
    if code == 4:
        return OdooPermissionError(_clean(text), original_fault=text)
    if code == 2:
        message = _redirect_warning_message(text) or text
        named = _NAMED_MESSAGE.fullmatch(message)
        missing = _MISSING_RECORD.search(message) or (named and named[1] == "MissingError")
        error = OdooRecordNotFoundError if missing else OdooValidationError
        return error(_clean(message), original_fault=text)
    if code == 1:
        name, message = _raised_exception(text)
        return _map_exception(name, message, original=text)
    return OdooServerError(f"Odoo reported an unknown error (code {code}).", fault_code=code, original_fault=text)


def map_json2_error(status: int, body: dict[str, Any]) -> OdooError:
    """Map the JSON body of a failed ``/json/2`` call to the matching OdooError subclass."""
    qualified_name = str(body.get("name", ""))
    message = str(body.get("message", ""))
    name = qualified_name.rpartition(".")[2]
    if name == "RedirectWarning":
        message = _redirect_warning_message(message) or message
    if name not in _ERROR_BY_EXCEPTION and status in (404, 409, 422):
        name = "UserError"  # subclass of UserError defined by an addon
    return _map_exception(name, message, original=str(body.get("debug") or f"{qualified_name}: {message}"))


def _map_exception(name: str, message: str, original: str) -> OdooError:
    error = _ERROR_BY_EXCEPTION.get(name)
    if error is not None and message:
        text = f"Unknown name {message}" if name == "KeyError" else message
        return error(_clean(text), original_fault=original)
    if name == "ExpatError":
        return OdooValidationError(
            "A text contains control characters that cannot be sent to Odoo. Remove them and try again.",
            original_fault=original,
        )
    # Anything else (SQL errors, bugs in an addon) may carry internals: name it, do not quote it.
    cause = f" ({name})" if name else ""
    return OdooServerError(
        f"Odoo failed with an internal error{cause}. The Odoo server log has the details.",
        original_fault=original,
    )


def map_http_status(status: int, api: str) -> OdooError:
    """Map an HTTP error that did not come from an Odoo model (missing API, proxy, overload)."""
    if status == 404:
        needs = " It needs Odoo 19 or later." if api == "JSON-2" else ""
        message = f"There is no Odoo {api} API at the configured address and database.{needs}"
    elif 300 <= status < 400:
        message = "The Odoo address redirects elsewhere. Configure the final URL (check http or https)."
    elif status in (401, 403):
        message = f"Access to the Odoo {api} API was refused before reaching Odoo (HTTP {status})."
    elif status == 413:
        return OdooValidationError("The data is too large for the Odoo server.", http_status=status)
    elif status == 429:
        message = "Odoo is limiting requests. Try again later."
    else:
        message = f"Odoo is unavailable (HTTP {status})."
    return OdooConnectionError(message, http_status=status)


def map_connection_error(error: Exception) -> OdooError:
    """Map connection/network errors (socket, http.client, httpx) to an OdooError."""
    original = f"{type(error).__name__}: {error}"

    if isinstance(error, (TimeoutError, httpx.TimeoutException)):
        return OdooTimeoutError(
            "Odoo did not answer in time. If this was a change, check whether it was applied before repeating it.",
            original_error=original,
        )
    if isinstance(error, ssl.SSLError) or "CERTIFICATE_VERIFY_FAILED" in str(error):
        return OdooConnectionError("The TLS connection to Odoo failed. Check the server's certificate.", original_error=original)
    if isinstance(error, (ConnectionRefusedError, httpx.ConnectError)):
        return OdooConnectionError("Could not connect to Odoo. The server may be down.", original_error=original)
    return OdooConnectionError(
        "The connection to Odoo was lost. If this was a change, check whether it was applied before repeating it.",
        original_error=original,
    )


def _raised_exception(text: str) -> tuple[str, str]:
    """Return (exception class name, message) from a formatted traceback, or from ``Name: message``."""
    lines = text.strip().split("\n")
    frames = [i for i, line in enumerate(lines) if line.startswith('  File "')]
    if frames:
        rest = lines[frames[-1] + 1 :]
        while rest and rest[0].startswith("    "):
            rest.pop(0)
        text = "\n".join(rest)
    match = _NAMED_MESSAGE.fullmatch(text.strip())
    if match:
        return match[1], match[2]
    # No message ("AssertionError") or nothing recognisable.
    name = text.strip().rpartition(".")[2]
    return (name if name.isidentifier() else ""), ""


def _redirect_warning_message(text: str) -> str | None:
    """RedirectWarning reaches us as the repr of its arguments: ``('message', action, 'button', ...)``."""
    if not text.startswith("("):
        return None
    try:
        arguments = ast.literal_eval(text)
    except (ValueError, SyntaxError):
        return None
    if isinstance(arguments, tuple) and len(arguments) >= 3 and isinstance(arguments[0], str):
        return arguments[0]
    return None


def _clean(message: str) -> str:
    message = message.strip()
    match = _NAMED_MESSAGE.fullmatch(message)
    if match and match[1] in _ERROR_BY_EXCEPTION:
        message = match[2].strip()
    return message or "Odoo rejected the request without giving a reason."
