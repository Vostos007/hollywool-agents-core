#!/usr/bin/env python3
"""Relocation adapter only; does not modify archived source or original tests."""
import os,pathlib,subprocess,tempfile
root=pathlib.Path(__file__).resolve().parent
original=(root/'regression.test.mjs').read_text()
# All three original absolute references point to this same candidate directory.
relocated=original.replace('/workspace/shared/companion-local-fixes-20261030',str(root))
with tempfile.TemporaryDirectory(prefix='companion-relocated-tests-') as tmp:
 p=pathlib.Path(tmp)/'regression.test.mjs';p.write_text(relocated)
 env=dict(os.environ,SOURCE_DIR=str(root/'patched/plugins/codex/scripts/lib'))
 raise SystemExit(subprocess.run(['node','--test',str(p)],cwd=root,env=env).returncode)
