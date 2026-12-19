---
name: hw-run-memory-burst
description: Diagnose a temporary RAM request when a local lane on the current host is waiting for memory.
---

When a normal local lane is waiting for RAM, use `exec_command` to run the read-only
`hw-permit memory-burst` from the same cgroup context. Check
`hw-permit status --safe-json` separately for slots and queue constraints.

Follow the installed host policy. The coordinator
uses the existing reviewed root entry manually only with authorization and
only when the worker cgroup is the blocker. This command and workers never invoke sudo. Do not retry by changing limits, priority, or permit thresholds.

If the policy or launcher is unavailable, stop and report the missing prerequisite.
