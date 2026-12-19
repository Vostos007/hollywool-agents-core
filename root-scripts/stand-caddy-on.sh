#!/usr/bin/env bash
# stand-caddy-on — добавляет в Caddy (email-mcp-caddy-1) маршрут hollywool-test.ru, www.hollywool-test.ru
# на тестовый сайт (стенд редизайна) HWwork (rootless nginx за пересылкой stand-relay, порт 18093 на шлюзе сети Caddy). MCP-маршрут не трогается.
# Без --apply: сухой прогон — показывает будущий Caddyfile и результат `caddy validate`, ничего не меняет.
# С --apply: бэкап, запись Caddyfile НА МЕСТЕ (тот же inode — файл примонтирован в контейнер), caddy reload,
# обратное чтение; если reload упал или MCP перестал отвечать — возврат бэкапа и FAIL.
# Откат: sudo hw-root-apply stand-caddy-off --apply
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
HW_PORT="18093"
# END HW PATHS

BEGIN_MARK="# BEGIN stand hollywool-test.ru"
END_MARK="# END stand hollywool-test.ru"

case "${1:-}" in
  "") mode="dry" ;;
  --apply) mode="apply" ;;
  *) printf 'stand-caddy-on: неизвестный аргумент: %s\n' "${1}" >&2; exit 2 ;;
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
"${HW_DOCKER}" inspect "${HW_CONTAINER}" >/dev/null 2>&1 || die "нет контейнера ${HW_CONTAINER}"

# Куда Caddyfile смонтирован внутри контейнера (файлом или каталогом).
cfg_dir="$(dirname -- "${HW_CADDYFILE}")"
inner=""
while read -r src dst; do
  [ -n "${src}" ] || continue
  if [ "${src}" = "${HW_CADDYFILE}" ]; then inner="${dst}"; break; fi
  if [ "${src}" = "${cfg_dir}" ]; then inner="${dst}/$(basename -- "${HW_CADDYFILE}")"; fi
done < <("${HW_DOCKER}" inspect -f '{{range .Mounts}}{{.Source}} {{.Destination}}{{"\n"}}{{end}}' "${HW_CONTAINER}")
[ -n "${inner}" ] || die "не нашёл монтирование ${HW_CADDYFILE} в ${HW_CONTAINER}"

# Шлюз сети Caddy, через который тестовый сайт (стенд редизайна) реально отвечает (перебор всех сетей контейнера).
# Проба — /robots.txt: остальное на стенде закрыто паролем (401), robots отдаётся без него.
gw=""
for cand in $("${HW_DOCKER}" inspect -f '{{range .NetworkSettings.Networks}}{{.Gateway}} {{end}}' "${HW_CONTAINER}"); do
  case "${cand}" in *[!0-9.]*|"") continue ;; esac
  if "${HW_DOCKER}" exec "${HW_CONTAINER}" wget -q -T 10 -O /dev/null --header 'Host: hollywool-test.ru' "http://${cand}:${HW_PORT}/robots.txt" 2>/dev/null; then
    gw="${cand}"; break
  fi
  echo "шлюз ${cand}:${HW_PORT} не отвечает из контейнера Caddy"
done
[ -n "${gw}" ] || die "тестовый сайт (стенд редизайна) не отвечает ни через один шлюз сети ${HW_CONTAINER} — маршрут не добавляю"
echo "== Caddyfile: ${HW_CADDYFILE} (в контейнере ${inner}), тестовый сайт (стенд редизайна) отвечает через ${gw}:${HW_PORT}"

# Состояние MCP до изменений: после reload каждое имя должно отвечать так же (не хуже).
mcp_code() { "${HW_CURL}" -sk -o /dev/null -m 15 -w '%{http_code}' --resolve "${1}:443:127.0.0.1" "https://${1}/" 2>/dev/null || true; }
MCP_HOSTS="mcp.hollywool.ru mcp.159-195-250-245.sslip.io hollywool.ru"  # + основной сайт: не должен измениться
declare -A mcp_before=()
for host in ${MCP_HOSTS}; do mcp_before[${host}]="$(mcp_code "${host}")"; echo "MCP до: ${host} ${mcp_before[${host}]}"; done
# Сторож годен, только если всё под охраной отвечает уже сейчас: 000 «до» и «после» — не «без изменений».
for host in ${MCP_HOSTS}; do
  case "${mcp_before[${host}]}" in 000|"") die "сторож без точки отсчёта: ${host} не отвечает через Caddy ещё до изменений — ничего не меняю" ;; esac
done
case "${mcp_before[hollywool.ru]}" in 2??|3??) ;; *) die "основной сайт hollywool.ru отвечает ${mcp_before[hollywool.ru]} ещё до изменений — ничего не меняю" ;; esac
mcp_regressed() {
  local host now
  for host in ${MCP_HOSTS}; do
    now="$(mcp_code "${host}")"; echo "MCP после: ${host} ${now}"
    [ "${now}" = "${mcp_before[${host}]}" ] || return 0
  done
  return 1
}

new="$(mktemp)"
base="$(mktemp)"
trap 'rm -f "${new}" "${base}"' EXIT
# База = текущий Caddyfile без нашего блока (если блок уже есть — он пересобирается с актуальным шлюзом).
if grep -qF "${BEGIN_MARK}" "${HW_CADDYFILE}"; then
  grep -qF "${END_MARK}" "${HW_CADDYFILE}" || die "есть начало блока без конца — разберите вручную"
  awk -v b="${BEGIN_MARK}" -v e="${END_MARK}" '
    $0==b {skip=1; held=0; next}
    skip && $0==e {skip=0; next}
    skip {next}
    { if (held) print ""; if ($0=="") {held=1} else {held=0; print} }
    END { if (held) print "" }
  ' "${HW_CADDYFILE}" > "${base}"
else
  cat -- "${HW_CADDYFILE}" > "${base}"
fi
{
  cat -- "${base}"
  printf '\n%s\n' "${BEGIN_MARK}"
  cat <<BLOCK
hollywool-test.ru, www.hollywool-test.ru {
    encode gzip
    reverse_proxy ${gw}:${HW_PORT} {
        header_up Host {host}
        header_up X-Forwarded-Proto https
        transport http {
            read_timeout 130s
        }
    }
}
BLOCK
  printf '%s\n' "${END_MARK}"
} > "${new}"

if cmp -s -- "${new}" "${HW_CADDYFILE}"; then
  echo "маршрут hollywool-test.ru уже есть и указывает на ${gw}:${HW_PORT} — ничего не меняю"
  echo OK
  exit 0
fi
echo "== будущий Caddyfile:"
cat -- "${new}"
# Проверка без записи в контейнер: конфиг идёт через stdin.
"${HW_DOCKER}" exec -i "${HW_CONTAINER}" caddy validate --config /dev/stdin --adapter caddyfile < "${new}" \
  || die "caddy validate отклонил новый Caddyfile"
echo "caddy validate: OK"

if [ "${mode}" = "dry" ]; then
  echo "== сухой прогон, ничего не изменено. Применить: sudo hw-root-apply stand-caddy-on --apply"
  exit 0
fi

mkdir -p -- "${HW_BACKUP_DIR}"
ts="$(date -u +%Y%m%dT%H%M%SZ)"
backup="${HW_BACKUP_DIR}/Caddyfile.${ts}"
cp -p -- "${HW_CADDYFILE}" "${backup}"
inode_before="$(stat -c %i -- "${HW_CADDYFILE}")"

restore() {
  cat -- "${backup}" > "${HW_CADDYFILE}" || die "КРИТИЧНО: не удалось вернуть Caddyfile из ${backup} — вручную"
  "${HW_DOCKER}" exec "${HW_CONTAINER}" caddy reload --config "${inner}" --adapter caddyfile \
    || die "КРИТИЧНО: файл возвращён из ${backup}, но reload отката упал — Caddy может работать с новым конфигом, вручную: docker exec ${HW_CONTAINER} caddy reload --config ${inner} --adapter caddyfile"
  if mcp_regressed; then die "КРИТИЧНО: после отката MCP отвечает иначе, чем до изменений — проверьте вручную"; fi
  echo "откат выполнен, MCP отвечает как до изменений"
}

cat -- "${new}" > "${HW_CADDYFILE}" || { restore; die "запись Caddyfile не удалась — возвращён бэкап"; }
if ! "${HW_DOCKER}" exec "${HW_CONTAINER}" caddy reload --config "${inner}" --adapter caddyfile; then
  restore
  die "caddy reload упал — Caddyfile возвращён из ${backup}"
fi

inode_after="$(stat -c %i -- "${HW_CADDYFILE}")"
[ "${inode_before}" = "${inode_after}" ] || { restore; die "inode Caddyfile сменился — возвращено"; }
grep -qF "${BEGIN_MARK}" "${HW_CADDYFILE}" || { restore; die "маркер не прочитался — возвращено"; }

if mcp_regressed; then restore; die "MCP ответил иначе, чем до изменений — Caddyfile возвращён"; fi

# Caddy обслуживает hollywool-test.ru: по http должен быть редирект на https (сертификат может ещё выпускаться).
code="$("${HW_CURL}" -s -o /dev/null -m 15 -w '%{http_code}' -H 'Host: hollywool-test.ru' http://127.0.0.1/ || true)"
case "${code}" in
  301|302|307|308) echo "Caddy обслуживает hollywool-test.ru (http ${code})" ;;
  *) restore; die "Caddy не обслуживает hollywool-test.ru после reload (http ${code}) — Caddyfile возвращён" ;;
esac
tls="$("${HW_CURL}" -sk -o /dev/null -m 30 -w '%{http_code}' --resolve hollywool-test.ru:443:127.0.0.1 https://hollywool-test.ru/ || true)"
echo "https hollywool-test.ru через Caddy: ${tls} (если не 2xx/3xx — сертификат ещё выпускается после переключения DNS)"
printf 'бэкап: %s\nsha256: %s\n' "${backup}" "$(sha256sum -- "${HW_CADDYFILE}" | awk '{print $1}')"
echo OK
