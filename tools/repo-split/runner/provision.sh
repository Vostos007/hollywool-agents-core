#!/usr/bin/env bash
# repo-split: one isolated self-hosted runner for a PRIVATE repository (never a public one).
# Run by the coordinator as root (canon: root steps of an authorized task), token on stdin.
#
#   provision.sh --repo OWNER/NAME --name RUNNER --label LABEL --user USER \
#                --tarball actions-runner-linux-x64-V.tar.gz --sha256 HEX [--dry-run DIR]
#
# One system user per trust class: jobs that hold the deploy key and jobs that run PR code get
# different users and labels. Every runner home is hidden from every other runner.
# Host-specific paths to hide (data of other projects) come from /etc/repo-split/hide-paths,
# one absolute path per line; that file belongs to the host, not to this repository, and a real
# run refuses without it (the agents' home and other projects' data are listed there).
# --dry-run DIR: no user, no download, no registration; unit files are written under DIR.
# Rollback: systemctl disable --now <unit>; rm the unit and its .d; config.sh remove (as USER);
# userdel USER when it has no other runner.
set -euo pipefail

die() { echo "provision: $*" >&2; exit 2; }
repo= name= label= user= tarball= want= dry=
while [ $# -gt 0 ]; do
  case $1 in
    --repo) repo=$2; shift 2 ;; --name) name=$2; shift 2 ;; --label) label=$2; shift 2 ;;
    --user) user=$2; shift 2 ;; --tarball) tarball=$2; shift 2 ;; --sha256) want=$2; shift 2 ;;
    --dry-run) dry=$2; shift 2 ;; *) die "unknown argument $1" ;;
  esac
done
[[ $repo =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] || die "--repo OWNER/NAME"
[[ $name =~ ^[A-Za-z0-9_-]+$ ]] || die "--name"
[[ $label =~ ^[A-Za-z0-9_.-]+$ ]] || die "--label"
[[ $user =~ ^[a-z][a-z0-9-]{1,30}$ ]] || die "--user"
[ -n "$dry" ] || [[ $want =~ ^[0-9a-f]{64}$ ]] || die "--sha256 of the runner tarball"

root=${dry:-}
home=/var/lib/$user
dir=$home/runner-$name
unit=actions.runner.${repo/\//-}.$name.service
units=$root/etc/systemd/system
registry=$root/etc/repo-split/runner-homes
hide_file=$root/etc/repo-split/hide-paths # under DIR in a dry run, like every file written

# Generic paths no CI job needs; the host file adds its own.
HIDE=(/opt /srv /root /usr/local/bin /usr/local/sbin /etc/sudoers.d /etc/ssh
      /run/docker.sock /var/run/docker.sock /run/ssh-unix-local /run/user /run/postgresql
      /run/mysqld /run/redis /var/lib/postgresql /var/lib/mysql /var/lib/redis)
host_hidden=0
if [ -f "$hide_file" ]; then
  while IFS= read -r p; do
    if [[ $p =~ ^/[A-Za-z0-9_./@-]+$ ]]; then HIDE+=("$p"); host_hidden=$((host_hidden + 1)); fi
  done < "$hide_file"
fi
# The host must name its own private trees (agents' home, other projects' data): no file, no runner.
[ "$host_hidden" -gt 0 ] || die "$hide_file is missing or has no valid path"

# The host's own global addresses: jobs must not reach host services through them.
mapfile -t HOST_IPS < <(ip -o addr show scope global | awk '{print $4}' | sed -E 's#/[0-9]+$##' \
  | awk '{ if ($0 ~ /:/) print $0 "/128"; else print $0 "/32" }')
[ "${#HOST_IPS[@]}" -gt 0 ] || die "no global address found (ip addr)"

# Never touch a unit this script did not create: the name maps OWNER/NAME to OWNER-NAME, so two
# repositories can meet on one unit name.
[ ! -e "$units/$unit" ] && [ ! -L "$units/$unit" ] && [ ! -e "$units/$unit.d" ] && [ ! -L "$units/$unit.d" ] || die "$unit already exists; pick another --name"

# IPAddressDeny needs cgroup BPF; without it systemd only warns and the runner would reach host
# services. Probe it in a transient unit: a loopback listener must be reachable without the
# filter (exit 10) and unreachable with it (exit 20). Anything else stops the run.
probe_ip_filter() {
  local portfile pid port rc
  portfile=$(mktemp)
  python3 -c 'import socket,sys,time
s=socket.socket(); s.bind(("127.0.0.1",0)); s.listen()
open(sys.argv[1],"w").write(str(s.getsockname()[1])); time.sleep(60)' "$portfile" & pid=$!
  for _ in 1 2 3 4 5 6 7 8 9 10; do [ -s "$portfile" ] && break; sleep 0.5; done
  port=$(cat "$portfile"); rm -f "$portfile"
  [[ $port =~ ^[0-9]+$ ]] || { kill "$pid"; die "probe listener did not start"; }
  # A filtered connect hangs (packets are dropped): the inner timeout turns that into exit 20.
  local try="if /usr/bin/timeout 3 /usr/bin/bash -c 'exec 3<>/dev/tcp/127.0.0.1/$port'; then exit 10; else exit 20; fi"
  rc=0; systemd-run --quiet --wait --pipe --collect /usr/bin/timeout 10 /usr/bin/bash -c "$try" || rc=$?
  [ "$rc" = 10 ] || { kill "$pid"; die "IP filter probe: listener unreachable without filter (exit $rc)"; }
  rc=0; systemd-run --quiet --wait --pipe --collect -p IPAddressDeny=localhost \
    /usr/bin/timeout 10 /usr/bin/bash -c "$try" 2>/dev/null || rc=$?
  kill "$pid"
  [ "$rc" = 20 ] || die "IPAddressDeny has no effect on this host (exit $rc): no cgroup BPF, refusing"
}

if [ -z "$dry" ]; then
  [ "$(id -u)" = 0 ] || die "run as root"
  [ ! -e "$dir" ] || die "$dir exists"
  probe_ip_filter
  [ "$(sha256sum "$tarball" | cut -d' ' -f1)" = "$want" ] || die "tarball sha256 mismatch"
  id "$user" >/dev/null 2>&1 || useradd --system --create-home --home-dir "$home" \
    --shell /usr/sbin/nologin --user-group "$user"
  chmod 700 "$home"
  install -d -m 750 -o "$user" -g "$user" "$dir"
  runuser -u "$user" -- tar -C "$dir" -xzf - < "$tarball" # stdin: USER need not read the path
  token=$(cat)
  [ -n "$token" ] || die "registration token expected on stdin"
  printf '%s' "$token" | runuser -u "$user" -- env HOME="$home" bash -c \
    "cd '$dir' && ACTIONS_RUNNER_INPUT_TOKEN=\$(cat) ./config.sh --unattended --url 'https://github.com/$repo' --name '$name' --labels '$label' --work _work --disableupdate"
  chmod 600 "$dir/.credentials" "$dir/.credentials_rsaparams" "$dir/.runner"
fi

mkdir -p "$units/$unit.d" "$(dirname "$registry")"
touch "$registry"
grep -qxF "$home" "$registry" || echo "$home" >> "$registry"

cat > "$units/$unit" <<EOF
[Unit]
Description=GitHub Actions Runner ($repo $name, repo-split)
After=network-online.target

[Service]
ExecStart=$dir/run.sh
User=$user
WorkingDirectory=$dir
KillMode=control-group
KillSignal=SIGTERM
TimeoutStopSec=5min

[Install]
WantedBy=multi-user.target
EOF

cat > "$units/$unit.d/isolation.conf" <<EOF
[Service]
Environment=HOME=$home
Environment=USER=$user
Environment=PATH=/usr/bin:/bin
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true
PrivateDevices=true
ProtectProc=invisible
ProtectKernelTunables=true
ProtectKernelModules=true
ProtectControlGroups=true
RestrictSUIDSGID=true
LockPersonality=true
ReadWritePaths=$home
InaccessiblePaths=$(printf -- '-%s ' "${HIDE[@]}")
# Only the outside network: no loopback services, private networks, metadata address or the
# host's own public addresses.
IPAddressDeny=localhost link-local multicast 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 100.64.0.0/10 fc00::/7 ${HOST_IPS[*]}
MemoryMax=4G
CPUQuota=200%
TasksMax=512
UMask=0077
Restart=always
RestartSec=10
EOF

cat > "$units/$unit.d/10-yield.conf" <<'EOF'
[Service]
# Background class: interactive work on the host comes first.
CPUWeight=20
IOWeight=20
Nice=10
EOF

# Every repo-split runner home hidden from every other repo-split runner (regenerated for all,
# including older ones). Units of other projects are left alone.
restart=()
for d in "$units"/actions.runner.*.service.d; do
  u=${d%.d}
  [ -f "$u" ] && grep -q 'repo-split)$' "$u" || continue
  own=$(sed -n 's/^ReadWritePaths=//p' "$d/isolation.conf")
  [ -n "$own" ] || die "no ReadWritePaths in $d/isolation.conf"
  rc=0; grep -vxF "$own" "$registry" > "$d/.others" || rc=$?
  [ "$rc" -le 1 ] || die "cannot read $registry"
  others=$(sed 's/^/-/' "$d/.others" | paste -sd' ' -)
  rm -f "$d/.others"
  [ -n "$others" ] || continue
  new=$(printf '[Service]\nInaccessiblePaths=%s\n' "$others")
  if [ ! -f "$d/20-other-runners.conf" ] || [ "$(cat "$d/20-other-runners.conf")" != "$new" ]; then
    printf '%s\n' "$new" > "$d/20-other-runners.conf"
    [ "$u" = "$units/$unit" ] || restart+=("${u##*/}")
  fi
done

if [ -z "$dry" ]; then
  systemctl daemon-reload
  systemctl enable --now "$unit"
  echo "provisioned $unit (label $label, user $user); rollback in the header of this script"
  # A running runner keeps its old mount namespace until restarted; restarting kills a job in
  # progress, so it is left to the operator when the runner is idle.
  [ "${#restart[@]}" -eq 0 ] || echo "restart when idle so the new hiding applies: ${restart[*]}"
else
  echo "dry run: units under $units"
fi
