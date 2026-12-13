---
trigger: always_on
description: Machine-wide disk safety and Google Drive-backed global Rust sccache rules for AI coding agents.
---

# Machine Disk & Global Google Drive Rust Cache Rules

- **Global Rust `sccache` (all projects):** Configured in `~/.cargo/config.toml` (`rustc-wrapper = "$HOME/.cargo/bin/sccache"`, `incremental = false`) and `~/.config/sccache/config` (`[cache.webdav] endpoint = "http://127.0.0.1:18765"`).
- **Two-tier cache service:** Persistent `systemd --user` service `gdrive-sccache.service` (`~/.local/bin/gdrive-sccache-server.py`) provides a bounded local SSD hot LRU cache (default 4 GiB at `~/.cache/gdrive-sccache-hot`) backed by Google Drive API v3 (`rust-sccache/` folder under isolated `drive.file` scope).
- **Never disable `sccache`:** Do NOT unset `RUSTC_WRAPPER` and do NOT set `CARGO_INCREMENTAL=1` (incremental debug builds bypass `sccache` and rapidly bloat `target/debug/incremental/` toward `ENOSPC`).
- **Health check & recovery:**
  - `curl -s http://127.0.0.1:18765/_health`
  - `systemctl --user restart gdrive-sccache.service`
  - `sccache --show-stats`
- **Build concurrency & disk safety:** Check `df -h / /tmp` before large builds; avoid launching 4+ concurrent `cargo` builds/tests sharing one `CARGO_TARGET_DIR`; keep `target/` on local disk and rely on `sccache` for cross-worktree artifact reuse.
- **No `rclone` for Google Drive:** Avoid `rclone`'s shared OAuth client ID (rate-limited with HTTP 403); use Google Drive API v3 directly with `X-Goog-User-Project`.
