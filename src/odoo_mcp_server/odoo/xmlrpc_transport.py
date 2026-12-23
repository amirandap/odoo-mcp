"""XML-RPC transports with a timeout and without the standard library's automatic resend.

``xmlrpc.client.Transport`` sends a request a second time when the server closes the
connection without answering. Odoo may already have committed the first one, so a create
could run twice.
"""

import http.client
import ssl
import xmlrpc.client  # nosec B411 - connecting to trusted internal Odoo server only


class _OnceTransport(xmlrpc.client.Transport):
    def __init__(self, timeout: float):
        super().__init__()
        self._timeout = timeout

    def request(self, host, handler, request_body, verbose=False):
        return self.single_request(host, handler, request_body, verbose)

    def make_connection(self, host) -> http.client.HTTPConnection:
        connection = super().make_connection(host)
        connection.timeout = self._timeout
        return connection


class _OnceSafeTransport(xmlrpc.client.SafeTransport):
    def __init__(self, timeout: float, context: ssl.SSLContext):
        super().__init__(context=context)
        self._timeout = timeout

    def request(self, host, handler, request_body, verbose=False):
        return self.single_request(host, handler, request_body, verbose)

    def make_connection(self, host) -> http.client.HTTPSConnection:
        connection = super().make_connection(host)
        connection.timeout = self._timeout
        return connection


def server_proxy(url: str, timeout: float, context: ssl.SSLContext) -> xmlrpc.client.ServerProxy:
    transport = _OnceSafeTransport(timeout, context) if url.lower().startswith("https:") else _OnceTransport(timeout)
    # Odoo reads <nil/> as None in requests, although it never sends it.
    return xmlrpc.client.ServerProxy(url, transport=transport, allow_none=True)


def result_was_none(fault: xmlrpc.client.Fault) -> bool:
    """True when the call succeeded and was committed, but returned None.

    Odoo cannot encode None in the answer, so it reports a fault although nothing went wrong.
    The traceback then ends in the encoder, outside of the model layer. A None nested in a
    list or dict goes through ``dump_array``/``dump_struct`` and is a different matter: the
    call returned data that is lost.
    """
    text = str(fault.faultString)
    return (
        fault.faultCode == 1
        and "TypeError: cannot marshal None" in text
        and "/service/model.py" not in text
        and "in dump_array" not in text
        and "in dump_struct" not in text
    )
