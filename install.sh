#!/usr/bin/env bash
# One-command installer for global Rust sccache backed by Google Drive (no rclone, no FUSE).
#
# Usage:
#   bash install.sh [--project GCP_PROJECT_ID] [--max-local-gb 4] \
#                   [--folder rust-sccache] [--port 18765] [--python /path/to/python]
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT=""
MAX_LOCAL_GB=4
FOLDER="rust-sccache"
PORT=18765
PY_BIN=""
SCCACHE_VERSION="v0.21.0"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --project) PROJECT="$2"; shift 2 ;;
    --max-local-gb) MAX_LOCAL_GB="$2"; shift 2 ;;
    --folder) FOLDER="$2"; shift 2 ;;
    --port) PORT="$2"; shift 2 ;;
    --python) PY_BIN="$2"; shift 2 ;;
    -h|--help)
      sed -n '2,7p' "$0"
      exit 0
      ;;
    *) echo "Unknown flag: $1" >&2; exit 2 ;;
  esac
done

ARCH="$(uname -m)"
case "$ARCH" in
  aarch64|arm64) TARGET="aarch64-unknown-linux-musl" ;;
  x86_64|amd64)  TARGET="x86_64-unknown-linux-musl" ;;
  *) echo "Unsupported Linux architecture: $ARCH" >&2; exit 1 ;;
esac

# 1. Install official sccache binary (WebDAV-enabled) with SHA-256 verification
SCCACHE_BIN="$HOME/.cargo/bin/sccache"
mkdir -p "$HOME/.cargo/bin" "$HOME/.local/bin" "$HOME/.config/sccache" "$HOME/.config/systemd/user"

if [[ ! -x "$SCCACHE_BIN" ]] || ! "$SCCACHE_BIN" --help 2>&1 | grep -q "WebDAV:    true"; then
  echo "[1/5] Installing official sccache ${SCCACHE_VERSION} (${TARGET})..."
  TMPD="$(mktemp -d)"
  trap 'rm -rf "$TMPD"' EXIT
  BASE="https://github.com/mozilla/sccache/releases/download/${SCCACHE_VERSION}"
  TAR="sccache-${SCCACHE_VERSION}-${TARGET}.tar.gz"
  curl -fsSL "${BASE}/${TAR}" -o "$TMPD/$TAR"
  curl -fsSL "${BASE}/${TAR}.sha256" -o "$TMPD/$TAR.sha256"
  EXPECTED="$(awk '{print $1}' "$TMPD/$TAR.sha256")"
  ACTUAL="$(sha256sum "$TMPD/$TAR" | awk '{print $1}')"
  if [[ "$EXPECTED" != "$ACTUAL" ]]; then
    echo "SHA-256 mismatch for $TAR: expected $EXPECTED, got $ACTUAL" >&2
    exit 1
  fi
  tar -xzf "$TMPD/$TAR" -C "$TMPD"
  "$SCCACHE_BIN" --stop-server 2>/dev/null || true
  install -m 755 "$TMPD/sccache-${SCCACHE_VERSION}-${TARGET}/sccache" "$SCCACHE_BIN"
else
  echo "[1/5] WebDAV-enabled sccache already installed at $SCCACHE_BIN"
fi

# 2. Prepare Python environment (dedicated venv unless --python was passed)
if [[ -z "$PY_BIN" ]]; then
  VENV_DIR="$HOME/.local/share/gdrive-sccache/venv"
  if [[ ! -x "$VENV_DIR/bin/python" ]]; then
    echo "[2/5] Creating Python venv at $VENV_DIR..."
    python3 -m venv "$VENV_DIR"
    "$VENV_DIR/bin/pip" install -q --upgrade pip requests google-auth
  fi
  PY_BIN="$VENV_DIR/bin/python"
else
  echo "[2/5] Using provided Python: $PY_BIN"
fi

# 3. Verify Google credentials, auto-detect GCP project if needed, and enable Drive API
echo "[3/5] Verifying Google credentials and enabling drive.googleapis.com..."
PROJECT="$("$PY_BIN" - "$PROJECT" << 'PY'
import sys, time, requests

pid = sys.argv[1].strip()
creds = None
try:
    import google.auth
    from google.auth.transport.requests import Request
    creds, default_pid = google.auth.default(scopes=[
        "https://www.googleapis.com/auth/drive.file",
        "https://www.googleapis.com/auth/cloud-platform",
    ])
    if not pid and default_pid:
        pid = default_pid
except Exception:
    try:
        from colab_cli.auth import AuthProvider, get_credentials
        from google.auth.transport.requests import Request
        creds = get_credentials(provider=AuthProvider.OAUTH2).credentials
    except Exception as e:
        print(f"ERROR: No Google credentials found. Run:\n"
              f"  gcloud auth application-default login --scopes=openid,https://www.googleapis.com/auth/userinfo.email,https://www.googleapis.com/auth/cloud-platform,https://www.googleapis.com/auth/drive.file\n"
              f"Detail: {e}", file=sys.stderr)
        sys.exit(1)

if not creds.valid or creds.expired:
    creds.refresh(Request())

headers = {"Authorization": f"Bearer {creds.token}"}
if not pid:
    r = requests.get("https://cloudresourcemanager.googleapis.com/v1/projects", headers=headers, timeout=15)
    if r.ok:
        active = [p["projectId"] for p in r.json().get("projects", []) if p.get("lifecycleState") == "ACTIVE"]
        if active:
            pid = active[0]
if not pid:
    print("ERROR: Could not auto-detect an active GCP project. Pass --project YOUR_PROJECT_ID.", file=sys.stderr)
    sys.exit(1)

# Enable drive.googleapis.com (idempotent, free)
requests.post(
    f"https://serviceusage.googleapis.com/v1/projects/{pid}/services/drive.googleapis.com:enable",
    headers=headers,
    timeout=30,
)

for _ in range(8):
    r2 = requests.get(
        "https://www.googleapis.com/drive/v3/about",
        params={"fields": "storageQuota,user(emailAddress)"},
        headers={**headers, "X-Goog-User-Project": pid},
        timeout=15,
    )
    if r2.ok:
        data = r2.json()
        q = data.get("storageQuota", {})
        limit_tb = int(q.get("limit", 0)) / (1000**4)
        used_gb = int(q.get("usage", 0)) / (1000**3)
        print(f"Google Drive OK: {data.get('user',{}).get('emailAddress')} ({used_gb:.1f} GB / {limit_tb:.2f} TB) via project {pid}", file=sys.stderr)
        print(pid)
        sys.exit(0)
    time.sleep(2)

print(f"ERROR: Drive API check failed on project {pid}: HTTP {r2.status_code} {r2.text[:200]}", file=sys.stderr)
sys.exit(1)
PY
)"

# 4. Install server script, systemd user service, sccache config, and global Cargo config
echo "[4/5] Installing service and global Cargo / sccache configuration..."
install -m 755 "$HERE/gdrive-sccache-server.py" "$HOME/.local/bin/gdrive-sccache-server.py"

MAX_LOCAL_BYTES=$(( MAX_LOCAL_GB * 1024 * 1024 * 1024 ))
cat > "$HOME/.config/systemd/user/gdrive-sccache.service" << EOF
[Unit]
Description=Google Drive sccache WebDAV bridge (global Rust compilation cache)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart=${PY_BIN} ${HOME}/.local/bin/gdrive-sccache-server.py
Restart=always
RestartSec=3
Environment=GDRIVE_SCCACHE_HOST=127.0.0.1
Environment=GDRIVE_SCCACHE_PORT=${PORT}
Environment=GDRIVE_SCCACHE_PROJECT=${PROJECT}
Environment=GDRIVE_SCCACHE_FOLDER=${FOLDER}
Environment=GDRIVE_SCCACHE_MAX_LOCAL_BYTES=${MAX_LOCAL_BYTES}
Environment=GDRIVE_SCCACHE_WORKERS=4

[Install]
WantedBy=default.target
EOF

cat > "$HOME/.config/sccache/config" << EOF
# Global sccache config for ALL Rust projects on this machine.
# Backed by Google Drive via local WebDAV bridge (gdrive-sccache.service)
# with a bounded ${MAX_LOCAL_GB} GiB hot local SSD LRU cache.
[cache.webdav]
endpoint = "http://127.0.0.1:${PORT}"
key_prefix = "sccache"
disable_create_dir = true
rw_mode = "READ_WRITE"
EOF

if [[ -f "$HOME/.cargo/config.toml" ]] && ! grep -q "rustc-wrapper" "$HOME/.cargo/config.toml"; then
  cat >> "$HOME/.cargo/config.toml" << EOF

[build]
rustc-wrapper = "${SCCACHE_BIN}"
incremental = false
EOF
elif [[ ! -f "$HOME/.cargo/config.toml" ]]; then
  cat > "$HOME/.cargo/config.toml" << EOF
[build]
rustc-wrapper = "${SCCACHE_BIN}"
incremental = false
EOF
fi

# 5. Start services and verify health
echo "[5/5] Starting gdrive-sccache.service and sccache..."
systemctl --user daemon-reload
systemctl --user enable --now gdrive-sccache.service
systemctl --user restart gdrive-sccache.service

for _ in $(seq 1 15); do
  if curl -fsS "http://127.0.0.1:${PORT}/_health" >/dev/null 2>&1; then
    break
  fi
  sleep 1
done

"$SCCACHE_BIN" --stop-server 2>/dev/null || true
"$SCCACHE_BIN" --start-server
echo ""
echo "=== Bridge Health ==="
curl -fsS "http://127.0.0.1:${PORT}/_health"
echo ""
echo "=== sccache Stats ==="
"$SCCACHE_BIN" --show-stats | grep -E 'Cache location|Version|Cache hits|Cache misses'
echo ""
echo "Done! All Rust projects on this machine now use Google Drive sccache automatically."
