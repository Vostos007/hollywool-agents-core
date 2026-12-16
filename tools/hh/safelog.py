"""Logging that survives hostile exception texts.

An exception message may carry a token (today it did: a newline in the token
made http.client print the request header). Here an exception is logged as its
type only: no message, no traceback.
"""
from __future__ import annotations

import logging


def log_exc(logger: logging.Logger, action: str, exc: BaseException) -> None:
    logger.error("%s failed: %s", action, type(exc).__name__)
