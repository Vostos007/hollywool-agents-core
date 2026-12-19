# Companion thread unload

This source-only package builds on [idle-recycle](../codex-companion-idle-recycle/).
It passes `thread_unload_delay_secs=0` to the app-server, so an unsubscribed,
inactive thread can unload promptly. It does not replace the subscription backport
or idle-recycle: the latter still exits an idle broker. Running brokers retain their
old code until they exit; no existing processes are stopped by this package.

`HW_CODEX_THREAD_UNLOAD_DELAY_SEC` accepts decimal integers from 0 to 86400.
Missing, empty, malformed or out-of-range values mean 0. Set it to 60 to restore
upstream's default delay for newly started brokers.

The coordinator measured Companion 1.0.6 with Codex 0.162.0: five sequential
checks raised broker descendants from 2 to 82 and they returned to 2 after about
61 seconds. In a separate plugin copy the zero delay returned to 2 after each
check; resume-last, background tasks and review also worked. These are prior
observations, not a live acceptance result for this export.

## Build and installation

Build with `python3 tools/codex-companion-thread-unload/build.py --source <upstream-checkout> --output <new-export>`.
The output must not already exist. Verify hashes before copying, stop on mismatch.
The single runtime file is relative to each plugin root:

| File | Before SHA256 (idle-recycle) | After SHA256 |
|---|---|---|
| `scripts/lib/app-server.mjs` | `841646afab679de403ce2db04adaaa9546b22f2ae66454be5b0c2c7aa5477cd4` | `f4e01cbcdfe150aa70c989c40b6e25b0d4397f914f1930fbdcaac6976436713b` |

Back up the original file separately from both the plugin cache and marketplace
plugin roots, then copy the exported file to both locations and verify their final
hashes. To roll back, restore each backup and verify its hash, or set
`HW_CODEX_THREAD_UNLOAD_DELAY_SEC=60` for newly started brokers. A plugin update
can overwrite this patch. Do not stop an active broker to install it.

## CI and manual verification

CI runs the offline Python tests. Without `COMPANION_UPSTREAM_SOURCE`, it skips
building the package and running its Node tests. Before installation, run these
commands from the repository root, replacing the example paths with relative paths
to a pinned upstream checkout and a new export directory:

```sh
python3 tools/codex-companion-thread-unload/build.py --source upstream-checkout --output new-export
(cd new-export && env -u CLAUDE_PLUGIN_DATA -u CLAUDE_PLUGIN_ROOT -u CODEX_COMPANION_SESSION_ID -u CODEX_COMPANION_TRANSCRIPT_PATH node --test tests/thread-unload.test.mjs)
```

The four variables must be unset so status tests do not use another session.

## Optional live check

`python3 tools/codex-companion-thread-unload/check_drain.py --plugin <plugin-root> --tasks 5 --settle 10`
uses a new Git repository and a private plugin data directory. It starts its broker
and app-server without a thread and records their descendants' identities as the
baseline. After each task, the broker and baseline processes must remain alive and
the descendants must return to exactly that baseline within the settle window. It uses
real Codex tasks and can consume resources; run only with suitable capacity. The
check shuts down only its own broker and checks observed descendants have exited.
