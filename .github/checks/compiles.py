"""Каждый хук и скрипт оркестрации обязан хотя бы компилироваться."""
import py_compile, sys
from _common import files

bad = []
for p in files():
    if p.suffix == ".py":
        try:
            py_compile.compile(str(p), doraise=True)
        except py_compile.PyCompileError as e:
            bad.append(str(e))

if bad:
    print("\n".join(bad))
    sys.exit("не компилируется")
print("всё компилируется")
