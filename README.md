# `cargo-gdrive-cache` — Stop Rust `target/` Directories From Eating 200 GB of Your SSD

**Turn your existing Google Drive storage (2 TB – 50 TB Google One / Google AI Pro / Ultra) into a global Cargo / `sccache` build cache across every Rust project and git worktree on your machine — `< 1 ms` hot SSD hits, a hard 4 GiB local disk cap, `$0` extra cloud bills, no `rclone`, no FUSE.**

---

## Install in 60 Seconds With One Prompt (AI Coding Agents)

Paste this into **Antigravity (`agy`), Claude Code, Codex, Cursor, or Gemini CLI**:

> Clone `https://github.com/xerj-team/cargo-gdrive-cache` into `~/ai/cargo-gdrive-cache`, check if I already have Google OAuth credentials (`gcloud` ADC or `google-colab-cli`; if not, guide me through `gcloud auth application-default login` with `drive.file` + `cloud-platform` scopes), run `bash ~/ai/cargo-gdrive-cache/install.sh` to enable global `sccache` + `systemd --user` `gdrive-sccache.service` for all Rust projects on this machine, verify an end-to-end cold cache hit fetched from Google Drive after wiping local hot cache, and install `agent-rules/disk-and-rust-cache.md` into my global agent rules so future sessions never disable `sccache` or re-enable `CARGO_INCREMENTAL=1`.

*(Standalone prompt: [`AGENT_INSTALL_PROMPT.md`](./AGENT_INSTALL_PROMPT.md))*

---

## The Pain Every Rust Developer Knows

If you work on Rust in 2026 — especially with **multiple git worktrees, feature flags, or AI coding agents running parallel builds** — you have hit this wall:

- **Your `target/` folder eats 75–250 GB of SSD** until your disk hits 100% (`No space left on device (os error 28)`) and crashes your build and editor mid-session.
- **`cargo clean` & `cargo-sweep` hurt:** Reclaiming disk space deletes compiled dependencies (`tokio`, `serde`, `axum`, `arrow`, `ring`, proc-macros), forcing painful full rebuilds.
- **Sharing one `CARGO_TARGET_DIR` causes lock contention** (`Blocking waiting for file lock on build directory`) when multiple worktrees or agents run simultaneously.
- **S3 / GCS / R2 build caches cost extra money & IAM setup** — even though you *already* pay for **2 TB, 30 TB, or 50 TB of Google Drive** (Google One / Google AI Pro / Ultra) sitting mostly empty.
- **`rclone mount` & FUSE fail for Rust builds in 2026:** `rclone`'s shared Google Drive OAuth client hits `Error 403: rate_limit_exceeded` (and is being retired during 2026), while FUSE mounts stall `rustc` and break Cargo's `flock`/hardlinks.

**`cargo-gdrive-cache` solves all five at once.** Keep small local `target/` directories (wipe them anytime with `cargo clean` without fear!), cap your local compilation cache at **4 GiB**, and let your **2 TB–50 TB Google Drive** store every compiled crate across every repo and worktree automatically.

---

## How It Works (The 5 Engineering Tricks Inside)

```text
Any Rust repo or git worktree (`cargo build` / `test` / `clippy` / `check`)
  │  ~/.cargo/config.toml: rustc-wrapper = "sccache", incremental = false
  ▼
sccache (official mozilla/sccache release binary with WebDAV: true)
  │  ~/.config/sccache/config: [cache.webdav] endpoint = "http://127.0.0.1:18765"
  ▼
gdrive-sccache-server.py  (systemd --user service, loopback-only 127.0.0.1:18765)
  ├── Tier 1 — Hot Local SSD LRU (~/.cache/gdrive-sccache-hot, hard 4 GiB cap)
  │     • PUT writes atomically to SSD & returns 201 in < 1 ms (never stalls rustc)
  │     • Hot GET serves straight from SSD in < 1 ms
  │     • LRU evicts oldest already-uploaded artifacts down to 80% when > 4 GiB
  └── Tier 2 — Your Google Drive (`rust-sccache/` folder, isolated `drive.file` scope)
        • 4 background worker threads upload asynchronously (multipart <= 4 MiB, resumable > 4 MiB)
        • Cold GET downloads transparently from Google Drive and re-warms local SSD LRU
        • SQLite WAL index (~/.cache/gdrive-sccache-index.db) tracks every Drive file_id
```

### Why This Works Where Other Setups Fail
1. **Zero `rclone`, zero FUSE — native `sccache` WebDAV over loopback:**
   Instead of mounting Google Drive as a slow, flaky FUSE filesystem, `sccache` speaks clean HTTP (`GET`/`PUT`/`HEAD`/`DELETE`) to a tiny single-file Python WebDAV bridge on `127.0.0.1:18765` backed directly by **Google Drive API v3**.
2. **The `X-Goog-User-Project` + Service Usage API unlock (bypasses `rclone` 403s cleanly):**
   Standard `gcloud` ADC / `google-colab-cli` OAuth tokens with `drive.file` scope get rejected by `drive.googleapis.com` with `HTTP 403: requires a quota project`. Enabling `drive.googleapis.com` via Google's Service Usage API (free, no billing required) on any active GCP project and sending `X-Goog-User-Project: <project-id>` immediately unlocks your full Google Drive storage — with **no manual OAuth Client ID creation in Cloud Console**.
3. **Non-blocking async uploads (`< 1 ms` writes, resumable uploads for huge `.rlib`s):**
   `rustc` never blocks on network latency. Every compiled crate lands on local SSD first, uploads asynchronously across 4 worker threads (fast multipart `<= 4 MiB`, Drive resumable upload `> 4 MiB`), and evicts locally once uploaded so your SSD stays under **4 GiB**.
4. **Global `incremental = false` in `~/.cargo/config.toml`:**
   Cargo enables incremental compilation by default for `dev`/`test` builds — which **silently disables `sccache` caching** and is the #1 reason `target/debug/incremental/` explodes past 200 GB across worktrees. Turning it off globally unlocks full `sccache` hits for `cargo check`, `cargo test`, `cargo clippy`, and `cargo build` across every project on the machine.
5. **Least-privilege `drive.file` isolation:**
   The bridge only uses the narrow `drive.file` scope — it can only see and manage artifacts it creates inside its own `rust-sccache/` folder, never your personal Google Drive files.

---

## Speed, Disk & Cost Comparison

| Strategy | Hot Hit Latency | Cold Cloud Recovery | Local Disk Cap | Extra Monthly Cost (100 GB–1 TB) | Verdict |
|---|---:|---:|---:|---:|---|
| Default Cargo (`incremental = true`) | N/A | Full recompile | Unbounded (75–250+ GB) | $0 | Eventually hits `ENOSPC` |
| `cargo clean` / `cargo-sweep` | N/A | Full recompile | Manual cleanup | $0 | Throws away compile time |
| Shared `CARGO_TARGET_DIR` | Instant | N/A | Unbounded | $0 | File-lock stalls on parallel worktrees/agents |
| Local `sccache` only | `< 1 ms` | Evicted = recompile | 10–30 GiB SSD | $0 | Limited by SSD size |
| `sccache` + AWS S3 / GCS | ~20–80 ms | ~50–300 ms | 0 | ~$2–$25+/mo + egress | Extra billing + IAM setup |
| `rclone mount` + `sccache` | Variable (FUSE) | Slow + FUSE stalls | VFS cache | $0 | Hit by 2026 `rclone` 403 rate limit |
| **`cargo-gdrive-cache`** | **`< 1 ms` (SSD LRU)** | **`0.47 s` cold fetch*** | **Hard 4 GiB cap** | **$0 extra** (uses your 2–50 TB Google Drive) | **Fast, bounded SSD, massive cloud cache** |

*\*Measured on Linux `aarch64` against a standalone test crate after deleting both `target/` and `~/.cache/gdrive-sccache-hot/*`: Build 1 compiled & uploaded in `0.35 s` (`uploads_ok: 1`); Build 2 fetched cold directly from Google Drive in `0.47 s` (`hits_drive: 1`, `Cache hits (Rust): 1`, `Cache errors: 0`). Larger `.rlib` cold fetches scale with object size and internet speed.*

---

## Manual Quickstart (Linux `x86_64` & `aarch64`)

### 1. Authenticate with Google (once)

```bash
gcloud auth application-default login \
  --scopes=openid,https://www.googleapis.com/auth/userinfo.email,https://www.googleapis.com/auth/cloud-platform,https://www.googleapis.com/auth/drive.file
```

*(Already signed in with `google-colab-cli`? Skip step 1 and pass `--python /path/to/colab-venv/bin/python` to `install.sh`.)*

### 2. Install Globally for All Rust Projects

```bash
git clone https://github.com/xerj-team/cargo-gdrive-cache.git ~/ai/cargo-gdrive-cache
bash ~/ai/cargo-gdrive-cache/install.sh
```

Options:
- `--project YOUR_GCP_PROJECT_ID` — choose a specific free GCP project (auto-detected if omitted)
- `--max-local-gb 4` — cap local SSD hot LRU cache in GiB (default: `4`)
- `--folder rust-sccache` — Google Drive folder name (default: `rust-sccache`)
- `--port 18765` — loopback WebDAV port (default: `18765`)
- `--python /path/to/venv/bin/python` — reuse an existing Python environment

### 3. Verify Health & Cold Fetch From Google Drive

```bash
curl -s http://127.0.0.1:18765/_health
sccache --show-stats
systemctl --user status gdrive-sccache.service
```

Run an end-to-end cold-fetch proof (uploads a throwaway crate, wipes `target/` and local hot files, then proves `hits_drive >= 1`):

```bash
TMP=$(mktemp -d)
cat > "$TMP/Cargo.toml" << 'EOF'
[package]
name = "gdrive_smoke"
version = "0.1.0"
edition = "2021"
EOF
mkdir -p "$TMP/src"
echo 'pub fn f(x: u64) -> u64 { x.wrapping_mul(3) + 1 }' > "$TMP/src/lib.rs"

(cd "$TMP" && cargo check --lib)        # Build 1: miss -> async upload to Google Drive
sleep 3
rm -rf "$TMP/target"
find ~/.cache/gdrive-sccache-hot -type f -delete
(cd "$TMP" && cargo check --lib)        # Build 2: cold fetch directly from Google Drive!

sccache --show-stats | grep -E 'Cache hits|Cache misses|Cache location'
curl -s http://127.0.0.1:18765/_health
rm -rf "$TMP"
```

---

## Protecting Against AI Agent Build Storms

AI coding agents often run `CARGO_INCREMENTAL=1`, unset `RUSTC_WRAPPER`, or fire 8 concurrent `cargo` builds into one `CARGO_TARGET_DIR`. Copy [`agent-rules/disk-and-rust-cache.md`](./agent-rules/disk-and-rust-cache.md) into your global agent rules:
- **Antigravity (`agy`):** `~/.gemini/config/rules/disk-and-rust-cache.md`
- **Gemini CLI:** `~/.gemini/GEMINI.md`
- **Claude Code:** `~/.claude/CLAUDE.md`

---

## Configuration & Tuning

Edit `~/.config/systemd/user/gdrive-sccache.service` and reload (`systemctl --user daemon-reload && systemctl --user restart gdrive-sccache.service`):

| Variable | Default | Purpose |
|---|---|---|
| `GDRIVE_SCCACHE_PROJECT` | *(auto-detected)* | Free GCP project ID sent in `X-Goog-User-Project` |
| `GDRIVE_SCCACHE_FOLDER` | `rust-sccache` | Folder created in your Google Drive |
| `GDRIVE_SCCACHE_MAX_LOCAL_BYTES` | `4294967296` (4 GiB) | Hard cap on local SSD hot LRU cache |
| `GDRIVE_SCCACHE_WORKERS` | `4` | Concurrent background Drive upload threads |
| `GDRIVE_SCCACHE_PORT` | `18765` | Loopback-only HTTP/WebDAV port (`127.0.0.1`) |
| `GDRIVE_SCCACHE_AUTH` | `auto` | `auto` (ADC then `colab-cli`), `adc`, or `colab` |

## Important Notes
- **Official `sccache` binary required:** Distro packages and minimal `cargo install sccache` builds often ship with `WebDAV: false`. `install.sh` downloads and SHA-256-verifies the official `mozilla/sccache` release binary (`WebDAV: true`).
- **Keep `target/` local:** Only `sccache` artifacts go to Google Drive; Cargo's `target/` directory stays local for POSIX `flock` and hardlinks.
- **License:** Apache-2.0 — see [`LICENSE`](./LICENSE).
