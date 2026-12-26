from ...utils import APIError


class RpcError(APIError):
    """A refused module call. code: a machine-readable reason; extra: details for the module."""

    def __init__(self, message, status=400, code=None, **extra):
        super().__init__(message, status)
        self.code = code
        self.extra = extra
