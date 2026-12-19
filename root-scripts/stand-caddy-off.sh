#!/usr/bin/env bash
# stand-caddy-off — убирает из Caddy (email-mcp-caddy-1) маршрут тестового сайта (стенда редизайна) hollywool-test.ru,
# добавленный stand-caddy-on (блок между маркерами). Остальной Caddyfile не меняется.
# Без --apply: сухой прогон. С --apply: бэкап, запись на месте (тот же inode), reload, обратное чтение.
# Откат: sudo hw-root-apply stand-caddy-on --apply
set -euo pipefail
umask 077
PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export PATH

# BEGIN HW PATHS — тест перезаписывает только этот блок
HW_CADDYFILE="/opt/email-mcp/Caddyfile"
HW_BACKUP_DIR="/var/lib/hw-root-apply/stand"
HW_CONTAINER="email-mcp-caddy-1"
HW_DOCKER="docker"
HW_CURL="curl"
# END HW PATHS

BEGIN_MARK="# BEGIN stand hollywool-test.ru"
END_MARK="# END stand hollywool-test.ru"

case "${1:-}" in
  "") mode="dry" ;;
  --apply) mode="apply" ;;
  *) printf 'stand-caddy-off: неизвестный аргумент: %s\n' "${1}" >&2; exit 2 ;;
esac
die() { printf 'FAIL: %s\n' "$*"; exit 1; }

[ -f "${HW_CADDYFILE}" ] || die "нет файла ${HW_CADDYFILE}"
markers_ok() {
  # Ровно одна пара маркеров, BEGIN строго раньше END; иначе FAIL до любых изменений.
  local nb ne lb le
  nb="$(grep -cxF "${BEGIN_MARK}" "${HW_CADDYFILE}" || true)"; ne="$(grep -cxF "${END_MARK}" "${HW_CADDYFILE}" || true)"
  [ "${nb}" = 0 ] && [ "${ne}" = 0 ] && return 0
  [ "${nb}" = 1 ] && [ "${ne}" = 1 ] || die "маркеры блока повреждены (BEGIN ${nb}, END ${ne}) — разберите вручную"
  lb="$(grep -nxF "${BEGIN_MARK}" "${HW_CADDYFILE}" | cut -d: -f1)"; le="$(grep -nxF "${END_MARK}" "${HW_CADDYFILE}" | cut -d: -f1)"
  [ "${lb}" -lt "${le}" ] || die "маркеры блока в неверном порядке — разберите вручную"
}
markers_ok
if ! grep -qF "${BEGIN_MARK}" "${HW_CADDYFILE}"; then
  echo "маршрута hollywool-test.ru нет — ничего не меняю"
  echo OK
  exit 0
fi
grep -qF "${END_MARK}" "${HW_CADDYFILE}" || die "есть начало блока без конца — разберите вручную"

cfg_dir="$(dirname -- "${HW_CADDYFILE}")"
inner=""
while read -r src dst; do
  [ -n "${src}" ] || continue
  if [ "${src}" = "${HW_CADDYFILE}" ]; then inner="${dst}"; break; fi
  if [ "${src}" = "${cfg_dir}" ]; then inner="${dst}/$(basename -- "${HW_CADDYFILE}")"; fi
done < <("${HW_DOCKER}" inspect -f '{{range .Mounts}}{{.Source}} {{.Destination}}{{"\n"}}{{end}}' "${HW_CONTAINER}")
[ -n "${inner}" ] || die "не нашёл монтирование ${HW_CADDYFILE} в ${HW_CONTAINER}"

mcp_code() { "${HW_CURL}" -sk -o /dev/null -m 15 -w '%{http_code}' --resolve "${1}:443:127.0.0.1" "https://${1}/" 2>/dev/null || true; }
MCP_HOSTS="mcp.hollywool.ru mcp.159-195-250-245.sslip.io hollywool.ru"  # + основной сайт: не должен измениться
declare -A mcp_before=()
for host in ${MCP_HOSTS}; do mcp_before[${host}]="$(mcp_code "${host}")"; echo "MCP до: ${host} ${mcp_before[${host}]}"; done
# Сторож годен, только если всё под охраной отвечает уже сейчас: 000 «до» и «после» — не «без изменений».
for host in ${MCP_HOSTS}; do
  case "${mcp_before[${host}]}" in 000|"") die "сторож без точки отсчёта: ${host} не отвечает через Caddy ещё до изменений — ничего не меняю" ;; esac
done
case "${mcp_before[hollywool.ru]}" in 2??|3??) ;; *) die "основной сайт hollywool.ru отвечает ${mcp_before[hollywool.ru]} ещё до изменений — ничего не меняю" ;; esac

new="$(mktemp)"
trap 'rm -f "${new}"' EXIT
# Убрать блок и одну пустую строку перед ним, которую добавил on.
awk -v b="${BEGIN_MARK}" -v e="${END_MARK}" '
  $0==b {skip=1; if (held) {held=0}; next}
  skip && $0==e {skip=0; next}
  skip {next}
  { if (held) print ""; if ($0=="") {held=1} else {held=0; print} }
  END { if (held) print "" }
' "${HW_CADDYFILE}" > "${new}"

echo "== Caddyfile после снятия маршрута:"
cat -- "${new}"
if [ "${mode}" = "dry" ]; then
  echo "== сухой прогон, ничего не изменено. Применить: sudo hw-root-apply stand-caddy-off --apply"
  exit 0
fi

mkdir -p -- "${HW_BACKUP_DIR}"
backup="${HW_BACKUP_DIR}/Caddyfile.off.$(date -u +%Y%m%dT%H%M%SZ)"
cp -p -- "${HW_CADDYFILE}" "${backup}"
inode_before="$(stat -c %i -- "${HW_CADDYFILE}")"
mcp_regressed() {
  local host now
  for host in ${MCP_HOSTS}; do
    now="$(mcp_code "${host}")"; echo "MCP после: ${host} ${now}"
    [ "${now}" = "${mcp_before[${host}]}" ] || return 0
  done
  return 1
}
restore() {
  cat -- "${backup}" > "${HW_CADDYFILE}" || die "КРИТИЧНО: не удалось вернуть Caddyfile из ${backup} — вручную"
  "${HW_DOCKER}" exec "${HW_CONTAINER}" caddy reload --config "${inner}" --adapter caddyfile \
    || die "КРИТИЧНО: файл возвращён из ${backup}, но reload отката упал — вручную: docker exec ${HW_CONTAINER} caddy reload --config ${inner} --adapter caddyfile"
  if mcp_regressed; then die "КРИТИЧНО: после отката MCP отвечает иначе, чем до изменений — проверьте вручную"; fi
  echo "откат выполнен, MCP отвечает как до изменений"
}
"${HW_DOCKER}" exec -i "${HW_CONTAINER}" caddy validate --config /dev/stdin --adapter caddyfile < "${new}" \
  || die "caddy validate отклонил Caddyfile без маршрута — ничего не меняю"
cat -- "${new}" > "${HW_CADDYFILE}" || { restore; die "запись Caddyfile не удалась — возвращён бэкап"; }
if ! "${HW_DOCKER}" exec "${HW_CONTAINER}" caddy reload --config "${inner}" --adapter caddyfile; then
  restore
  die "caddy reload упал — Caddyfile возвращён из ${backup}"
fi
[ "$(stat -c %i -- "${HW_CADDYFILE}")" = "${inode_before}" ] || die "inode Caddyfile сменился"
grep -qF "${BEGIN_MARK}" "${HW_CADDYFILE}" && die "маркер остался после записи"
if mcp_regressed; then restore; die "MCP ответил иначе, чем до изменений — Caddyfile возвращён"; fi
printf 'бэкап: %s\nsha256: %s\n' "${backup}" "$(sha256sum -- "${HW_CADDYFILE}" | awk '{print $1}')"
echo OK
