"""Flask JSON through pydantic_core: several times faster than the json module on large lists (full sync, search).

Output matches Flask's default provider for everything the app returns, except that keys keep their order instead of
being sorted; unusual types (dataclasses, objects with __html__) are handed back to DefaultJSONProvider.default. Dates
must already be text, made by models.iso(). Request bodies are small, so parsing stays on the stdlib.
"""
from flask.json.provider import DefaultJSONProvider
from pydantic_core import PydanticSerializationError, to_json


class FastJSONProvider(DefaultJSONProvider):
    def _bytes(self, obj):
        try:
            return to_json(obj, fallback=self.default, inf_nan_mode="null")
        except (PydanticSerializationError, ValueError, TypeError, RecursionError):
            # Half an emoji (a lone surrogate) can't be written as UTF-8; the stdlib escapes it (\ud83d).
            return super().dumps(obj).encode()

    def dumps(self, obj, **kwargs):
        if kwargs:  # callers asking for json.dumps options (indent, separators...) get the stdlib behaviour
            return super().dumps(obj, **kwargs)
        return self._bytes(obj).decode()

    def response(self, *args, **kwargs):
        body = self._bytes(self._prepare_response_obj(args, kwargs))
        return self._app.response_class(body, mimetype=self.mimetype)
