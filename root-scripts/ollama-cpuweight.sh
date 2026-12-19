#!/usr/bin/env bash
# HW work: ollama (эмбеддинги gbrain, память всех агентов) получает приоритет процессора при конкуренции.
# Вес действует только когда процессор занят: простаивающая ollama у других ничего не отнимает.
# Без --apply: показывает текущие веса. С --apply: drop-in CPUWeight=500 для ollama.service и проверка.
# Откат: rm /etc/systemd/system/ollama.service.d/50-hw-cpuweight.conf && systemctl daemon-reload && systemctl set-property --runtime ollama.service CPUWeight=100
set -euo pipefail
D=/etc/systemd/system/ollama.service.d; F=$D/50-hw-cpuweight.conf
show() { for u in ollama orca-worker github-runner github-runner-2; do printf '   %-16s weight=%s\n' "$u" "$(cat /sys/fs/cgroup/system.slice/$u.service/cpu.weight 2>/dev/null || echo '?')"; done; }
echo "== сейчас:"; show
[ "${1:-}" = "--apply" ] || { echo "== сухой прогон. Применить: sudo bash $0 --apply"; exit 0; }
mkdir -p "$D"
printf '[Service]\n# HW_CLAUDE_OLLAMA_CPUWEIGHT_v1 — приоритет эмбеддингов gbrain под нагрузкой (25.09.2026)\nCPUWeight=500\n' > "$F"
systemctl daemon-reload
systemctl set-property --runtime ollama.service CPUWeight=500   # сразу, без перезапуска ollama
echo "== после:"; show
w=$(cat /sys/fs/cgroup/system.slice/ollama.service/cpu.weight)
if [ "$w" = 500 ]; then echo "OK: ollama weight=500, служба не перезапускалась"; else echo "FAIL: weight=$w"; exit 1; fi
systemctl is-active ollama
