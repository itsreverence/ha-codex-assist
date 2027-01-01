"""User-facing errors for Codex Assist AI Tasks."""

from __future__ import annotations

import httpx

from .codex_auth import CodexAuthTemporaryError
from .codex_client import CodexAuthenticationError


class ImageAttachmentError(ValueError):
    """Local attachment checks supply a fixed message without file or OS details."""

    def __init__(self, user_message: str) -> None:
        super().__init__(user_message)
        self.user_message = user_message


def request_failure_text(prefix: str, err: BaseException) -> str:
    """Report a failure category without exposing backend or exception text."""
    if isinstance(err, ImageAttachmentError):
        return err.user_message
    if isinstance(err, CodexAuthenticationError):
        return f"{prefix} authentication failed. Try again later."
    if isinstance(err, CodexAuthTemporaryError):
        return f"{prefix} failed during authentication. Try again later."
    if isinstance(err, httpx.HTTPError):
        return f"{prefix} failed while communicating with Codex. Try again later."
    if isinstance(err, (ValueError, TypeError)):
        return f"{prefix} failed while processing the request or response."
    return f"{prefix} failed during the model request. Try again later."
