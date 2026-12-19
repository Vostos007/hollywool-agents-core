# hw-run plugin for Claude Code

This directory contains a client for an existing hw-run installation.
Install the launcher and its matching runtime before starting work.
The plugin does not include credentials, service configuration or an installer.

From the repository root, inspect the local client without starting a job:
```sh
python3 tools/claude-plugins/hw-run/scripts/hw_run_view.py --help
```

List active jobs before starting work. Resume an existing job by its ID.
Use the filtered result command and keep private logs out of shared output.
If the installed launcher is missing, stop without launching a worker.
