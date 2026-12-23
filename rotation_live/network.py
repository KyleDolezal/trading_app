"""Safe diagnostics for provider reads. Never print URLs, headers or response bodies."""

from http.client import RemoteDisconnected
import socket
import ssl

import requests
from urllib3 import exceptions as http

from .settings import Halt


class TransientReadError(Halt):
    """A read that may succeed again without changing the configuration."""


def _connection_error(operation, exc):
    # Requests can wrap urllib3's MaxRetryError in ConnectionError. Inspect
    # the underlying types only. The exception text may include an account URL.
    reason = exc.args[0] if exc.args and isinstance(exc.args[0], Exception) else exc
    if isinstance(reason, http.MaxRetryError):
        reason = reason.reason
    if isinstance(exc, requests.exceptions.ProxyError) or isinstance(reason, http.ProxyError):
        return Halt(f"{operation} failed at the proxy. Check your HTTPS proxy settings.")
    if isinstance(exc, (requests.exceptions.SSLError, ssl.SSLError)) or isinstance(reason, http.SSLError):
        return Halt(f"{operation} failed TLS verification or negotiation. Check the certificate chain.")
    if isinstance(reason, (socket.gaierror, http.NameResolutionError)):
        return Halt(f"{operation} failed DNS resolution. Check the network and DNS settings.")
    if isinstance(reason, (ConnectionRefusedError, http.NewConnectionError)):
        return TransientReadError(f"{operation} could not establish a connection.")
    if isinstance(exc, (requests.Timeout, TimeoutError)) or isinstance(reason, http.TimeoutError):
        return TransientReadError(f"{operation} timed out.")
    if isinstance(reason, (ConnectionResetError, RemoteDisconnected, http.ProtocolError)):
        return TransientReadError(f"{operation} lost the connection before the response completed.")
    if isinstance(exc, (requests.ConnectionError, ConnectionError)):
        return TransientReadError(f"{operation} failed with a connection error.")
    return Halt(f"{operation} request failed.")


def read(operation, call, *args, **kwargs):
    """Call once. The operation label must never include user input or API parameters."""
    try:
        return call(*args, **kwargs)
    except (requests.RequestException, ConnectionError, TimeoutError,
            socket.gaierror, ssl.SSLError, http.HTTPError) as exc:
        raise _connection_error(operation, exc) from None


def read_json(operation, call, *args, **kwargs):
    response = read(operation, call, *args, **kwargs)
    if response.status_code != 200:
        hint = ""
        if response.status_code in (401, 403):
            hint = (" Verify Schwab authorization and account access."
                    if operation.startswith("Schwab") else " Check Massive credentials and plan access.")
        elif response.status_code == 429:
            hint = " Wait for the rate limit to reset."
        raise Halt(f"{operation} returned HTTP {response.status_code}.{hint}")
    try:
        return response.json()
    except ValueError:
        raise Halt(f"{operation} returned invalid JSON.") from None
