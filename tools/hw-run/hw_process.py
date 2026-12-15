"""Process identity checks shared by hw-run readers."""
import os
from pathlib import Path


STAT_STARTTIME = 19


def start_ticks(pid: int) -> int | None:
    """Linux process start time in clock ticks since boot."""
    try:
        fields = Path(f"/proc/{pid}/stat").read_bytes().rpartition(b")")[2].split()
        return int(fields[STAT_STARTTIME]) if len(fields) > STAT_STARTTIME else None
    except (OSError, ValueError):
        return None


def process_alive(pid, expected=None, *, alive=None, ticks=None):
    if type(pid) is not int or pid <= 0:
        return False
    if alive is None:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            pass
        except OverflowError:
            return False
    elif not alive(pid):
        return False
    return expected is None or (ticks or start_ticks)(pid) == expected
