"""Offline evaluation only. Never connect to a real delivery service."""


def unavailable(*args, **kwargs):
    raise ValueError("Delivery is disabled in this offline example")


binding = deliver = unavailable
