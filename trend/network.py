"""Do not log credentials, URLs or raw responses."""

from .settings import Halt


def read_json(operation, call, *args, **kwargs):
    try:
        result = call(*args, **kwargs)
    except Exception as exc:
        raise Halt(f"{operation} failed ({type(exc).__name__})") from None
    if result.status_code != 200:
        raise Halt(f"{operation} returned HTTP {result.status_code}. Check access and rate limits.")
    try:
        return result.json()
    except ValueError:
        raise Halt(f"{operation} returned invalid JSON") from None
