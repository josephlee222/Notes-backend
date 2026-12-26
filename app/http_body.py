"""What a request's JSON body may look like, checked in one place for every route."""
import re

from flask import Request

from .utils import APIError

HALF_CHARACTER = re.compile("[\ud800-\udfff]")


def whole_text(value):
    """value (any JSON) with half characters replaced: half an emoji, which some programs leave on the clipboard,
    can't be written as UTF-8, so storing or sending it fails."""
    if isinstance(value, str):
        return HALF_CHARACTER.sub("\ufffd", value.encode("utf-16", "surrogatepass").decode("utf-16", "surrogatepass"))
    if isinstance(value, list):
        return [whole_text(v) for v in value]
    if isinstance(value, dict):
        return {whole_text(k): whole_text(v) for k, v in value.items()}
    return value


class JsonRequest(Request):
    def get_json(self, force=False, silent=False, cache=True):
        """Routes call get_json(silent=True): it gives them an object, or None when nothing was sent. Anything
        else that was sent (a list, a bare text, half a message) is the caller's mistake and answered with 400."""
        if not silent:
            return super().get_json(force=force, silent=False, cache=cache)
        if "_json_object" not in self.__dict__:
            data = super().get_json(force=force, silent=True, cache=cache)
            raw = self.get_data(cache=True) if data is None and self.is_json else b""
            if raw.strip() not in (b"", b"null") or not isinstance(data, (dict, type(None))):
                raise APIError("The request must be a JSON object")
            # Only a \\ud8.. escape can hold half a character: bytes that do are not valid JSON.
            if data and re.search(rb"\\u[dD][89a-fA-F]", self.get_data(cache=True)):
                data = whole_text(data)
            self.__dict__["_json_object"] = data
        return self.__dict__["_json_object"]
