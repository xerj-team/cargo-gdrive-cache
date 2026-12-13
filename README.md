# `gdrive-sccache` — Global Rust Compilation Cache on Google Drive (No `rclone`, No FUSE)

**Turn your existing Google Drive storage (2 TB – 50 TB Google One / Google AI Pro / Ultra) into a machine-wide Rust `sccache` backend with `< 1 ms` hot SSD hits, a hard 4 GiB local disk cap, and $0 extra cloud storage cost.**

---

## Install With One Prompt (For AI Coding Agents)

Paste this single prompt into **Antigravity (`agy`), Claude Code, Codex, Cursor, or Gemini CLI**:

> Clone `https://github.com/xerj-team/gdrive-sccache` into `~/ai/gdrive-sccache`, check if I already have Google OAuth credentials (`gcloud` ADC or `google-colab-cli`; if not, guide me through `gcloud auth application-default login` with `drive.file` + `cloud-platform` scopes), run `bash ~/ai/gdrive-sccache/install.sh` to wire global `sccache` + `systemd --user` `gdrive-sccache.service` for all Rust projects on this machine, verify an end-to-end cold cache hit fetched from Google Drive after wiping local hot cache, and install `agent-rules/disk-and-rust-cache.md` into my global agent rules so future sessions never disable `sccache` or re-enable `CARGO_INCREMENTAL=1`.

*(Standalone copy: [`AGENT_INSTALL_PROMPT.md`](./AGENT_INSTALL_PROMPT.md))*

---

## The Pain Every Rust Developer Hits

1. **`ENOSPC` from `target/debug/incremental/`:** Working across branches, git worktrees, or multiple Rust workspaces routinely balloons `target/debug/` to **100–250 GB** until your SSD hits 100% full and crashes builds and editors mid-session.
2. **`cargo clean` wastes hours:** Freeing disk wipes compiled dependency artifacts, forcing repeated full rebuilds.
3. **Cloud caches (S3 / GCS / R2) add recurring bills & IAM ops:** Yet millions of developers already have **2 TB, 30 TB, or 50 TB** of unused Google Drive storage included in Google One / Google AI Pro / Ultra subscriptions.
4. **Why `rclone` and FUSE fail for Rust caching in 2026:**
   - `rclone`'s shared Google Drive OAuth app hits `Error 403: rate_limit_exceeded` (and `rclone`'s own docs note the shared client ID is being retired during 2026).
   - Mounting Drive over FUSE stalls `rustc` on network RTTs and breaks Cargo's POSIX `flock`/hardlink expectations.

---

## The Solution & Engineering Tricks Inside

```text
Any Rust project on your machine (`cargo build` / `test` / `clippy` / `check`)
  │  ~/.cargo/config.toml: rustc-wrapper = "sccache", incremental = false
  ▼
sccache (official mozilla/sccache release binary with WebDAV: true)
  │  ~/.config/sccache/config: [cache.webdav] endpoint = "http://127.0.0.1:18765"
  ▼
gdrive-sccache-server.py (systemd --user service, loopback-only 127.0.0.1:18765)
  ├── Tier 1: Local SSD Hot LRU (~/.cache/gdrive-sccache-hot, strictly capped at 4 GiB)
  │     • PUT writes atomically to SSD and returns 201 immediately (< 1 ms, never blocks rustc)
  │     • Hot GET serves straight from SSD (< 1 ms)
  │     • LRU evicts oldest already-uploaded objects once local size > 4 GiB
  └── Tier 2: Google Drive API v3 (`rust-sccache/` folder, isolated `drive.file` scope)
        • 4 background worker threads upload asynchronously (multipart <= 4 MiB, resumable > 4 MiB)
        • Cold GET downloads transparently from Google Drive and re-warms local SSD LRU
        • SQLite WAL index (~/.cache/gdrive-sccache-index.db) tracks all Drive file IDs
```

### The 5 Key Tricks That Make It Work
1. **Zero `rclone`, zero FUSE — native `sccache` WebDAV over loopback:**
   Instead of mounting Google Drive as a flaky FUSE filesystem, `sccache` talks standard HTTP (`GET`/`PUT`/`HEAD`/`DELETE`) to a tiny single-file Python WebDAV bridge on `127.0.0.1:18765` backed directly by Google Drive API v3.
2. **The `X-Goog-User-Project` + Service Usage API unlock:**
   Local `gcloud` ADC / `google-colab-cli` tokens with `drive.file` scope fail on `drive.googleapis.com` with `HTTP 403: requires a quota project`. Passing `X-Goog-User-Project: <any-free-gcp-project>` and enabling `drive.googleapis.com` via Google's Service Usage API (free, zero billing required) immediately unlocks your full Google One / Drive quota — no manual OAuth client creation in Cloud Console.
3. **Non-blocking two-tier caching (`< 1 ms` writes + bounded 4 GiB SSD cap):**
   `rustc` never waits on Google Drive upload latency. `PUT` lands atomically on local SSD and enqueues to 4 background upload threads (multipart for objects `<= 4 MiB`, Drive resumable upload for large `.rlib`s `> 4 MiB`). Once local hot storage crosses 4 GiB, LRU evicts the oldest *already-uploaded* entries down to 80% while keeping their Drive `file_id` indexed in SQLite.
4. **Global `incremental = false` in `~/.cargo/config.toml`:**
   Cargo enables incremental compilation by default for `dev`/`test` profiles — which **prevents `sccache` from caching Rust crates** and causes 200+ GB `target/debug/incremental/` blowups. Turning it off globally lets `sccache` cache `cargo check`, `cargo test`, `cargo clippy`, and `cargo build` across every worktree and project while keeping `target/` small.
5. **Least-privilege `drive.file` isolation:**
   The bridge only requests `drive.file` scope — it can only see and manage artifacts it creates inside its own `rust-sccache/` folder, never your personal Google Drive documents.

---

## Speed, Disk & Cost Comparison

| Approach | Hot Hit Latency | Cold Cloud Fetch | Local SSD Cap | Extra Monthly Cost (100 GB–1 TB Cache) | Setup Friction |
|---|---:|---:|---:|---:|---|
| Plain Cargo (`incremental = true`) | N/A | N/A (full recompile) | Unbounded (100–250 GB+) | $0 | Default (hits `ENOSPC`) |
| `sccache` local disk only | `< 1 ms` | N/A (evicted = recompile) | 10–30 GiB | $0 | Easy, limited by SSD |
| `sccache` + S3 / GCS | ~20–80 ms | ~50–300 ms | 0 | ~$2–$25+/mo + egress | GCP/AWS billing + IAM |
| `rclone mount` + `sccache` | Variable (FUSE) | High + lock stalls | VFS cache | $0 | Blocked by 2026 `rclone` 403 rate limit |
| **`gdrive-sccache` (this project)** | **`< 1 ms` (SSD LRU)** | **`0.47 s` measured cold check*** | **Hard 4 GiB cap** | **$0 extra** on existing Google One / AI Pro / Ultra | **1 command / 1 agent prompt** |

*\*Measured on Linux `aarch64` against a standalone test crate after deleting both `target/` and `~/.cache/gdrive-sccache-hot/*`: Build 1 compiled and uploaded in `0.35 s` (`uploads_ok: 1`); Build 2 fetched cold from Google Drive in `0.47 s` (`hits_drive: 1`, `Cache hits (Rust): 1`, `Cache errors: 0`). Actual cold fetch time scales with crate `.rlib` size and your internet bandwidth.*

---

## Manual Quickstart (Linux `x86_64` & `aarch64`)

### 1. Authenticate with Google (once)

```bash
gcloud auth application-default login \
  --scopes=openid,https://www.googleapis.com/auth/userinfo.email,https://www.googleapis.com/auth/cloud-platform,https://www.googleapis.com/auth/drive.file
```

*(Already authenticated with `google-colab-cli`? Skip step 1 and pass `--python /path/to/colab-venv/bin/python` to `install.sh`.)*

### 2. Install Globally

```bash
git clone https://github.com/xerj-team/gdrive-sccache.git ~/ai/gdrive-sccache
bash ~/ai/gdrive-sccache/install.sh
```

Useful flags:
- `--project YOUR_GCP_PROJECT_ID` — choose a specific GCP quota project (auto-detected if omitted)
- `--max-local-gb 4` — cap local SSD hot LRU cache in GiB (default: `4`)
- `--folder rust-sccache` — Google Drive folder name (default: `rust-sccache`)
- `--port 18765` — loopback port (default: `18765`)
- `--python /path/to/venv/bin/python` — reuse an existing Python environment

### 3. Verify Health & Cold Fetch From Google Drive

```bash
curl -s http://127.0.0.1:18765/_health
sccache --show-stats
systemctl --user status gdrive-sccache.service
```

Run a real cold-fetch verification (uploads a throwaway crate, wipes `target/` and local hot files, then proves `hits_drive >= 1`):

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

## Teaching Your AI Coding Agents About This Setup

AI agents sometimes run `CARGO_INCREMENTAL=1`, unset `RUSTC_WRAPPER`, or launch 8 concurrent `cargo` builds on the same `CARGO_TARGET_DIR`. Drop [`agent-rules/disk-and-rust-cache.md`](./agent-rules/disk-and-rust-cache.md) into your global agent rules directory:
- **Antigravity (`agy`):** `~/.gemini/config/rules/disk-and-rust-cache.md`
- **Gemini CLI:** `~/.gemini/GEMINI.md`
- **Claude Code:** `~/.claude/CLAUDE.md`

---

## Configuration Reference

Edit `~/.config/systemd/user/gdrive-sccache.service` and run `systemctl --user daemon-reload && systemctl --user restart gdrive-sccache.service`:

| Variable | Default | Purpose |
|---|---|---|
| `GDRIVE_SCCACHE_PROJECT` | *(auto-detected)* | Free GCP project ID sent in `X-Goog-User-Project` |
| `GDRIVE_SCCACHE_FOLDER` | `rust-sccache` | Folder in your Google Drive |
| `GDRIVE_SCCACHE_MAX_LOCAL_BYTES` | `4294967296` (4 GiB) | Hard cap on local SSD hot LRU cache |
| `GDRIVE_SCCACHE_WORKERS` | `4` | Concurrent background Drive upload threads |
| `GDRIVE_SCCACHE_PORT` | `18765` | Loopback-only HTTP/WebDAV port (`127.0.0.1`) |
| `GDRIVE_SCCACHE_AUTH` | `auto` | `auto` (ADC then `colab-cli`), `adc`, or `colab` |

## Important Notes
- **Official `sccache` binary required:** Distro packages and default `cargo install sccache` often compile with `WebDAV: false`. `install.sh` downloads and SHA-256-verifies the official `mozilla/sccache` release binary (`WebDAV: true`).
- **Keep `target/` on local disk:** Only `sccache` artifacts live on Google Drive. Cargo's `target/` directory stays local for POSIX `flock` and hardlinks.
- **License:** Apache-2.0 — see [`LICENSE`](./LICENSE).
