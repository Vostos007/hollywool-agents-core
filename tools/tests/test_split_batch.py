"""Git batch protocol and cache boundaries for the split audit."""
import io
import runpy
from pathlib import Path
from types import SimpleNamespace

import pytest

BlobReader = runpy.run_path(str(Path(__file__).parents[1] / "repo-split" / "audit.py"))["BlobReader"]
OID = "a" * 40
KEY = OID.encode()


def reader(response, status=0):
    return BlobReader(SimpleNamespace(stdin=io.BytesIO(), stdout=io.BytesIO(response), wait=lambda: status))


def test_binary_and_repeated_reads():
    batch = reader(KEY + b" blob 3\na\0\n\n")
    assert batch.read(OID) == batch.read(OID) == b"a\0\n"
    assert batch.process.stdin.getvalue() == KEY + b"\n"
    batch.finish()


def test_no_retention_over_budget():
    batch = reader((KEY + b" blob 1\nx\n") * 2)
    batch.remaining = 0
    assert batch.read(OID) == batch.read(OID) == b"x"
    assert batch.process.stdin.getvalue() == (KEY + b"\n") * 2
    batch.finish()


@pytest.mark.parametrize("reply", [
    b"", KEY + b" missing\n", KEY + b" tree 0\n\n", b"b" * 40 + b" blob 0\n\n",
    KEY + b" blob 2\nx", KEY + b" blob 1\nx!", KEY + b" blob -1\n",
])
def test_invalid_response_is_tool_error(reply):
    with pytest.raises(SystemExit) as exc:
        reader(reply).read(OID)
    assert exc.value.code == 2


@pytest.mark.parametrize("extra,status", [(b"", 1), (b"extra", 0)])
def test_bad_exit_or_extra_input_blocks_report(extra, status):
    with pytest.raises(SystemExit) as exc:
        reader(extra, status).finish()
    assert exc.value.code == 2
