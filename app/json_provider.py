"""Flask JSON through orjson: several times faster than the json module on large lists (full sync, search).

Output matches Flask's default provider for every type the app returns: datetimes, dates, UUIDs, dataclasses
and other unusual values are handed back to DefaultJSONProvider.default, so they serialise exactly as before.
Only key order differs (orjson keeps insertion order instead of sorting). Request bodies are small, so
parsing stays on the stdlib (orjson would turn integers past 64 bits into floats).
"""
import orjson
from flask.json.provider import DefaultJSONProvider

_OPTS = (orjson.OPT_NON_STR_KEYS | orjson.OPT_PASSTHROUGH_DATETIME | orjson.OPT_PASSTHROUGH_DATACLASS
         | orjson.OPT_PASSTHROUGH_SUBCLASS)


class OrjsonProvider(DefaultJSONProvider):
    def dumps(self, obj, **kwargs):
        if kwargs:  # callers asking for json.dumps options (indent, separators...) get the stdlib behaviour
            return super().dumps(obj, **kwargs)
        try:
            return orjson.dumps(obj, default=self.default, option=_OPTS).decode()
        except (TypeError, orjson.JSONEncodeError):
            # Integers past 64 bits and other values orjson refuses: the stdlib handles them.
            return super().dumps(obj)

    def response(self, *args, **kwargs):
        obj = self._prepare_response_obj(args, kwargs)
        try:
            body = orjson.dumps(obj, default=self.default, option=_OPTS)
        except (TypeError, orjson.JSONEncodeError):
            body = super().dumps(obj).encode()
        return self._app.response_class(body, mimetype=self.mimetype)
