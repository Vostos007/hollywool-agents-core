---
name: hw-run-list
description: "hw-run list"
---

Call `exec_command` with no user arguments.

```bash
python3 "${PLUGIN_ROOT}/scripts/hw_run_view.py" list
```

If `PLUGIN_ROOT` is unset, use the installed plugin directory relative to this
skill or the shared view script beside the installed `hw-run` launcher at
`$(dirname "$(readlink -f "$HOME/.local/bin/hw-run")")/../tools/hw-run/wrap/hw_run_view.py`.
If neither is available, stop.
