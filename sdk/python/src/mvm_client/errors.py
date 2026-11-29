"""Error hierarchy for :mod:`mvm_client`.

Every HTTP failure is normalised to :class:`MvmError`; a connection failure or
a timeout becomes :class:`MvmTransportError` with ``status == 0``.
"""

from __future__ import annotations

from typing import Any


class MvmError(Exception):
    """A mvm API error.

    ``status`` is the HTTP status (0 for local/transport errors), ``code`` is
    the API's machine-readable code when it sent one, ``message`` is always a
    string, and ``payload`` is the untouched response body.
    """

    def __init__(
        self,
        status: int,
        code: str | None,
        message: str,
        payload: dict[str, Any] | None = None,
        *,
        method: str | None = None,
        path: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status = int(status)
        self.code = code
        self.message = message
        self.payload = payload
        self.method = method
        self.path = path

    @classmethod
    def from_response(
        cls,
        status: int,
        payload: Any,
        *,
        method: str | None = None,
        path: str | None = None,
    ) -> "MvmError":
        """Map an error response to the documented shape.

        ``{"error": str, "code": str}`` (TokenError) and ``{"error": str}``
        (ApiError) are both handled; a non-object body is wrapped so that
        ``payload`` is always a dict.
        """
        if isinstance(payload, dict):
            raw = payload.get("error") or payload.get("message")
            message = str(raw) if raw is not None else str(payload)
            code = payload.get("code")
            body = payload
        else:
            message = str(payload)
            code = None
            body = {"error": payload}
        return cls(int(status), code, message, body, method=method, path=path)

    def __repr__(self) -> str:
        return (
            f"{type(self).__name__}(status={self.status}, code={self.code!r}, "
            f"message={self.message!r})"
        )


class MvmTransportError(MvmError):
    """Network failure, DNS failure or timeout (``status == 0``)."""

    def __init__(
        self,
        message: str,
        *,
        cause: BaseException | None = None,
        method: str | None = None,
        path: str | None = None,
    ) -> None:
        super().__init__(0, "transport", message, None, method=method, path=path)
        self.cause = cause


class MvmVersionError(MvmError):
    """The server's API version is older than ``min_api_version``."""

    def __init__(
        self,
        message: str,
        *,
        required: str | None = None,
        actual: str | None = None,
    ) -> None:
        super().__init__(0, "version_mismatch", message)
        self.required = required
        self.actual = actual


class MvmUnsupportedError(MvmError):
    """A route that this SDK deliberately does not implement."""

    def __init__(self, message: str, *, code: str = "unsupported") -> None:
        super().__init__(403, code, message)
