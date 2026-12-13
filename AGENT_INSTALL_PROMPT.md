# One-Prompt Installation Guide for AI Coding Agents

Copy and paste the prompt below into **Antigravity (`agy`), Claude Code, Codex, Cursor, or Gemini CLI**:

```text
Set up a global Google Drive–backed Rust Cargo/sccache compilation cache on this machine using https://github.com/xerj-team/cargo-gdrive-cache:

1. Clone https://github.com/xerj-team/cargo-gdrive-cache into ~/ai/cargo-gdrive-cache (or pull if it exists).
2. Check whether I already have Google OAuth credentials with `drive.file` + `cloud-platform` scopes (either `gcloud` Application Default Credentials or `google-colab-cli`). If neither exists, guide me through running:
   gcloud auth application-default login --scopes=openid,https://www.googleapis.com/auth/userinfo.email,https://www.googleapis.com/auth/cloud-platform,https://www.googleapis.com/auth/drive.file
3. Run `bash ~/ai/cargo-gdrive-cache/install.sh` (passing `--python` if reusing an existing venv with `google-auth`/`colab-cli`).
4. Verify `curl -s http://127.0.0.1:18765/_health` and `sccache --show-stats` show `webdav` active with 0 errors.
5. Run the cold-fetch smoke test from README.md (build a temp crate, wait for Drive upload, wipe `target/` and `~/.cache/gdrive-sccache-hot/*`, rebuild, and confirm `hits_drive >= 1` and `Cache hits (Rust) >= 1`).
6. Install `~/ai/cargo-gdrive-cache/agent-rules/disk-and-rust-cache.md` into my global agent rules (`~/.gemini/config/rules/` and/or `~/.gemini/GEMINI.md` / `~/.claude/CLAUDE.md`) so future agent sessions keep `sccache` enabled, never set `CARGO_INCREMENTAL=1`, and avoid disk-full build storms.
```
