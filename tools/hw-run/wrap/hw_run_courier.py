#!/usr/bin/env python3
"""Courier selection and fallback, independent of the host shell."""
import argparse
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import re


@dataclass(frozen=True)
class CourierSpec:
    shell: str
    model: str
    effort: str | None
    tier: str
    fallback_reason: str | None


_PROFILES = json.loads(Path(__file__).with_name("couriers.json").read_text(encoding="utf-8"))
_FAILURES = {"model_unavailable", "format_error", "protocol_error", "quota_exceeded", "timeout"}


def select_courier(shell: str, *, prior_failure: str | None = None) -> CourierSpec:
    if shell not in _PROFILES:
        raise ValueError(f"unknown shell: {shell}")
    primary, fallback = _PROFILES[shell]
    use_fallback = prior_failure in _FAILURES and fallback is not None
    model, effort = fallback if use_fallback else primary
    return CourierSpec(shell, model, effort, "fallback" if use_fallback else "primary",
                       prior_failure if use_fallback else None)


def classify_courier_failure(text: str, rc: int = 0) -> str | None:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if (rc == 0 and len(lines) >= 2
            and re.fullmatch(r"категория:\s*\S.*", lines[0])
            and re.fullmatch(r"серия:\s*\d+\s*", lines[1])):
        return None
    lower = text.casefold()
    if any(s in lower for s in ("model not found", "unsupported model", "model unavailable")):
        return "model_unavailable"
    if any(s in lower for s in ("quota exceeded", "rate limit")):
        return "quota_exceeded"
    if any(s in lower for s in ("timed out", "timeout")):
        return "timeout"
    return "format_error"


def main() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    select = sub.add_parser("select")
    select.add_argument("--shell", required=True, choices=_PROFILES)
    select.add_argument("--failure", choices=sorted(_FAILURES))
    args = parser.parse_args()
    print(json.dumps(asdict(select_courier(args.shell, prior_failure=args.failure)), ensure_ascii=False))


if __name__ == "__main__":
    main()
