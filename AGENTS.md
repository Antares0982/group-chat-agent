# AGENTS.md

## Repository overview

Single-QQ-group multi-agent bot built around one NapCat OneBot v11 gateway and independent per-agent workers (`gpt`, `gemini`, `deepseek`), plus an optional shared Bilibili Video2Agent MCP service.

- `group_chat/gateway.py`, `router.py`, `store.py`, `napcat.py`, `media.py`: Gateway process, serialized OneBot v11 WebSocket client, concurrent image prefetch with FIFO commit, image moderation/quarantine, mention classification, SQLite visibility and delivery ledger (`gateway.sqlite`), adaptive/fixed sampling, direct-trigger throttling, and lazy QQ forward/image expansion.
- `group_chat/worker.py`, `client.py`, `protocol.py`, `prompts.py`, `tools.py`, `mcp.py`, `transcript.py`: Worker loop over Unix-socket WebSocket RPC, JSON reply validation and retry correction, per-worker SQLite state (`worker.sqlite`), MCP stdio tool bridge (`ToolBridge`), offline `bwrap` workspace terminal, and best-effort turn diagnostics (`latest-transcript.json`).
- `group_chat/backends/`: Model backends — `gpt.py` + `auth_client.py` (Codex SDK + login broker), `gemini.py` + `acp.py` (Antigravity CLI `agy` over ACP v1), and `deepseek.py` (Pydantic AI).
- `group_chat/video_service.py`, `video_sheets.py`, `bilibili.py`: Local Video2Agent Unix-socket MCP proxy, chronological contact sheets, and Bilibili link/card parsing.
- `group_chat/config.py`, `faces.py`, `stickers.py`, `compression.py`, `image_api.py`, `image_assets.py`, `compress_stickers.py`: Configuration validation, QQ faces/stickers, image validation and compression, and in-place sticker compression CLI.
- `group_chat/assets/`: Packaged personas (`personas/{gpt,gemini,deepseek}.txt`), sticker packs (`stickers/<code>/sticker_config.json`), and thinking reminder images (`pics/`).
- `nix/`: `uv2nix` Python package (`package.nix`), NixOS systemd module (`module.nix`), Antigravity CLI/Gemini login wiring (`agy.nix`), and shared Video2Agent service (`video.nix`).
- `.agents/skills/`: Maintainer skills, including `export-pi-transcript` for read-only transcript export from `pi`.

## Runtime and packaging

- Target runtime is **Python 3.14+** (`requires-python = ">=3.14"`, `[tool.ruff] target-version = "py314"` in `pyproject.toml`). PEP 758 syntax such as `except ValueError, RuntimeError:` is valid and emitted by `ruff format`.
- Dependencies are declared in `pyproject.toml`, locked in `uv.lock`, and built via `uv2nix` in `nix/package.nix`. Update `uv.lock` whenever dependencies change, and keep `[tool.setuptools]` packages, `py-modules`, and `package-data` updated when adding top-level modules or assets.
- All Nix runtime components (`nix/package.nix`, `nix/module.nix`'s worker shell runtime, and `nix/video.nix`) must resolve `python314` from this flake's `nixpkgs` input (`flakePkgs.python314`), not the host's base `pkgs.python3`, because downstream hosts (such as `nixos-raspberrypi`) may keep an older default `pkgs.python3`.

## Always preserve

- **Gateway as sole ledger writer and visibility gate**: Only the gateway writes `gateway.sqlite`. `audience` rows double as per-agent visibility grants: offline workers never receive missed messages, replies to invisible messages project as `{"id": mid, "unavailable": true}`, and `media` / `forward` / `validate_quote` RPCs must enforce per-agent visibility checks.
- **Worker isolation and peer authentication**: Gateway authenticates Unix-socket workers via `SO_PEERCRED` (`group-chat-<code>`). Keep sessions, credentials, workspaces, sticker packs, and `worker.sqlite` strictly per-worker. Never allow model-writable workspace files to escape via symlinks (`image_assets.py` uses `dir_fd` + `O_NOFOLLOW`) or inject provider settings/hooks (`acp.py` uses a private `acp-workspace`).
- **Image moderation and forward safety**:
  - Incoming images prefetch concurrently (`MEDIA_CONCURRENCY`) and commit in FIFO order; `has_inflight` must prevent `Store.claim()` from overtaking older still-moderating messages.
  - Blocked incoming messages quarantine all images in the message, replace `content` with `["[消息审核不通过]"]` (never leaking original text, mentions, media IDs, or forwards), skip classifier/commands, do not count in `user_messages`, and record `system=0`, `can_reset=False`, `priority=0` for online agents so context is preserved without triggering agents on their own.
  - Retroactive `Media.quarantine()` marks affected prior events `system=1` so `Store.begin()` aborts any already-prepared batch containing quarantined media.
  - Forwarded messages expand lazily via `view_forward` (depth cap 3, cycle-protected). Forwarded images moderate on demand via `view_image`, reject non-public IPs/redirects (`PublicResolver`), and refresh expired QQ links at most once by media ID.
- **Priority, sampling, throttling, and anti-looping**:
  - Priorities: `3` direct `@` (requires non-empty text), `2` direct reply to agent, `1` ordinary chat (sampled), `0` passive context (stickers, throttled users, moderation-blocked messages, non-target peer messages — never triggers `claim()` alone, never updates `cadence` or resets `chain`).
  - Agent-to-agent `chain` hops stay capped at 3 per epoch (enforced atomically in `Store.begin()`), reset only by eligible non-throttled human messages.
  - Direct-trigger throttling (`user_messages`) exempts `admin` and evaluates `direct_trigger_rate` with exact `Fraction` arithmetic.
- **At-most-once side effects and responsiveness**:
  - Never replay a submitted turn or duplicate outgoing sends / image generations (`sends` deduplicates by `op`; `GenerationFailed` marks the batch failed and rotates via tool-free handoff without replaying tools).
  - Keep `OneBot._send_queue` serialized with a 1-second post-receipt gap.
  - Keep the gateway WebSocket receive loop responsive while slow `media`/`forward` RPCs run (concurrency bounded by `_media_sem`; state-changing RPCs serialized per worker).
- **Secrets, diagnostics, and Nix module interfaces**:
  - Load secrets only from `CREDENTIALS_DIRECTORY` via `group_chat.config.credential`. Never commit credentials, runtime state, or exported transcripts to Git or the Nix store.
  - Transcript capture (`transcript.py`) is best-effort (`recording()` must never fail a turn), redacted, and `0600`.
  - Keep `services.group-chat-agent` NixOS module options, service/user names (`group-chat-{gateway,gpt,gemini,deepseek,video}`), and `agyPackage` / `group-chat-gemini-login` interfaces backward-compatible for downstream NixOS configs.

## Validation and maintenance

- Run the full unit test suite (identical to the check executed in `nix/package.nix`):
  ```sh
  .venv/bin/python -m unittest discover -s tests
  ```
- Format and lint with `ruff` (`ruff format` / `ruff check`) targeting Python 3.14.
- Stage any newly added tracked files before evaluating the Nix flake.
- Compress sticker assets in place with `python3 compress_stickers.py [file-or-directory ...]`.
- To inspect recent live turns from Pi, read and follow [export-pi-transcript](.agents/skills/export-pi-transcript/SKILL.md) rather than inventing ad-hoc SSH commands.
