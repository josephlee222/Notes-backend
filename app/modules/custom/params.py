"""Reading what a module sends along with a call: the value, or an RpcError that says what it should be."""
from .errors import RpcError


def _int(params, key, default, lo, hi):
    v = params.get(key, default)
    if not isinstance(v, int) or isinstance(v, bool) or not lo <= v <= hi:
        raise RpcError(f"\"{key}\" must be a whole number from {lo} to {hi}")
    return v


def _text(params, key, limit=None):
    v = params.get(key)
    if v is None:
        return None
    if not isinstance(v, str) or (limit and len(v) > limit):
        raise RpcError(f"\"{key}\" must be text" + (f" of up to {limit} characters" if limit else ""))
    return v


def _flag(params, key):
    v = params.get(key, False)
    if not isinstance(v, bool):
        raise RpcError(f"\"{key}\" must be true or false")
    return v
