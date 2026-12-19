# shellcheck shell=sh
# Общая подготовка alternate ZCODE_DATA_BASE_DIR для bin/zcode-glm*.
zcode_worker_prepare() {
  BASE=$1
  MODEL_ID=$2
  SRC="$HOME/.zcode/v2"
  DST="$BASE/.zcode/v2"
  ZCODE_AGENTS="$HOME/.zcode/AGENTS.md"

  if [ ! -f "$ZCODE_AGENTS" ]; then
    echo "zcode worker: нет $ZCODE_AGENTS — сначала install/sync (install/instructions.py)" >&2
    return 1
  fi

  if [ ! -f "$SRC/provider_config.json" ]; then
    echo "zcode worker: нет $SRC/provider_config.json — сначала zcode login" >&2
    return 1
  fi

  for p in "$BASE/.zcode" "$DST"; do
    if [ -L "$p" ]; then
      echo "zcode worker: $p — симлинк; alternate tree не должен ссылаться на ~/.zcode" >&2
      return 1
    fi
  done

  mkdir -p "$BASE/.zcode" "$DST"
  chmod 700 "$BASE" "$BASE/.zcode" "$DST" 2>/dev/null || true

  for p in "$BASE/.zcode" "$DST"; do
    if [ -L "$p" ]; then
      echo "zcode worker: $p — симлинк; alternate tree не должен ссылаться на ~/.zcode" >&2
      return 1
    fi
  done

  ln -sfn "$ZCODE_AGENTS" "$BASE/.zcode/AGENTS.md"

  for f in credentials.json certs runtime; do
    if [ -e "$SRC/$f" ]; then
      ln -sfn "$SRC/$f" "$DST/$f"
    fi
  done

  python3 - "$BASE" "$SRC/provider_config.json" "$DST/provider_config.json" "$MODEL_ID" <<'PY'
import json, os, sys, tempfile
base, src, dst, model = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
main_v2 = os.path.realpath(os.path.dirname(src))
for rel in (".zcode", os.path.join(".zcode", "v2")):
    p = os.path.join(base, rel)
    if os.path.islink(p):
        print(
            f"zcode worker: {p} — симлинк; alternate tree не должен ссылаться на ~/.zcode",
            file=sys.stderr,
        )
        sys.exit(1)
if os.path.islink(dst):
    print(
        f"zcode worker: {dst} — симлинк; удалите (нельзя указывать на ~/.zcode/v2)",
        file=sys.stderr,
    )
    sys.exit(1)
dst_v2 = os.path.realpath(os.path.dirname(dst))
if dst_v2 == main_v2:
    print(
        "zcode worker: alternate .zcode/v2 совпадает с основным ~/.zcode/v2",
        file=sys.stderr,
    )
    sys.exit(1)
d = json.load(open(src))
c = d["config"]
c["providerConfigRules"]["providerRules"] = []
c["modelConfigRules"]["providerModelRules"] = []
c["providerOrder"] = []
c["defaultModelSelection"]["modelId"] = model
payload = json.dumps(d, indent=2).encode()
dst_dir = os.path.dirname(dst)
fd, tmp = tempfile.mkstemp(dir=dst_dir, prefix=".provider_config.", suffix=".tmp")
try:
    os.fchmod(fd, 0o600)
    os.write(fd, payload)
finally:
    os.close(fd)
os.replace(tmp, dst)
PY
}
