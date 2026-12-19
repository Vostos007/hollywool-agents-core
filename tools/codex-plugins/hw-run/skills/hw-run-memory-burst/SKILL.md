---
name: hw-run-memory-burst
description: Diagnose a temporary RAM request when a local lane on HWwork waits on orca-worker.service memory.
---

On HWwork, when a normal local lane is waiting for RAM, use `exec_command` to run the read-only
`hw-permit memory-burst` from the same cgroup context. Check
`hw-permit status --safe-json` separately for slots and queue constraints.

Follow `docs/HW_MEMORY_BURST.md` in the installed agents checkout. The coordinator
uses the existing reviewed root entry manually only with authorization and
only when the worker cgroup is the blocker. This command and workers never invoke sudo. Do not retry by changing limits, priority, or permit thresholds.

Длительный срок, до 24 часов, — `orca host mem hold --for 2h` или `--until 07:00`: тот же заём и тот же следящий возврат; 15 минут остаются значением по умолчанию.
