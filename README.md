# group-chat-agent

One NapCat OneBot v11 connection serves a single QQ group. The gateway normalizes identities, moderates incoming pictures, classifies account mentions and assigns a separate queue to each connected worker. GPT uses the Codex SDK, Gemini uses Antigravity CLI over ACP, and DeepSeek uses Pydantic AI. Provider sessions, credentials, sticker packs and workspaces belong to their respective worker.

## Deployment

The flake exports a NixOS module and a Python 3.14 package. Start with `config.example.toml`. Configure `services.group-chat-agent.configFile` and the credential paths under `services.group-chat-agent.credentials`. Systemd loads the files at runtime. The gateway needs `napcat` and `classifier`. DeepSeek uses a `model` credential. Grant `image` and `search` according to each worker's tool permissions. GPT authenticates through the Codex login broker. Edit the three UTF-8 role texts in `group_chat/assets/personas/` and redeploy to update them.

The units are `group-chat-gateway.service`, `group-chat-gpt.service`, `group-chat-gemini.service` and `group-chat-deepseek.service`. Stopping a worker disconnects its queue. A later quote of a message received during downtime exposes only its message ID. A handoff retains work files and learned memories.

### Gemini sign-in

Set `services.group-chat-agent.agyPackage` to an allowed Antigravity CLI package
(default `pkgs.antigravity-cli`, tested on 1.5.21). After switching, run this on
the server in an interactive terminal, including over SSH.

```sh
sudo group-chat-gemini-login
```

Complete the Google sign-in and paste the code only into that terminal. The
helper runs `agy acp --login` as the service user with the configured proxy and
starts the worker. Repeat to reauthenticate. The worker checks ACP before joining
the gateway and stays offline if login is required. Keep its private state in
`/var/lib/group-chat-gemini` out of Git, the Nix store and the tool workspace.
Gemini no longer needs a `model` credential. Search tools still require `search`.

On the first upgrade, back up the stopped worker's SQLite state for rollback.
The worker starts a fresh ACP conversation, retaining memory, handoff, workspace
and the unused ADK database. Set `model` and `effort` to the ACP model ID and
thinking level. The worker resumes the conversation across restarts. It keeps
completed messages and replies for isolated, tool-free summaries. Both
`/compact` and the configured context limit start a fresh session with a summary.
Only configured tools are served over MCP, including the offline terminal.

If agy reports exhausted generation attempts or finishes with an empty response,
Gemini skips JSON correction and requests one tool-free handoff using completed
turns. The failed batch stays failed so tool calls cannot be replayed. The
next batch starts a new conversation with the handoff summary. If that request
also fails or yields an invalid summary, the new conversation starts without
a handoff. Saved daily memories and workspace files survive either outcome.
Ordinary malformed replies still go through JSON correction.

### Group behavior

The QQ gateway sends one message at a time and waits one second after its receipt before sending the next. Text and ordinary images carry the configured sender name. Stickers keep their author and reply attribution in the gateway ledger. Messages blocked by image moderation stay in visible history as `[消息审核不通过]` with low priority (`priority = 0`, no chain reset) so they preserve context without triggering agents on their own.

Enable `services.group-chat-agent.video.enable` and grant the four video tools in the TOML configuration to let workers inspect Bilibili links and QQ share cards. The Video2Agent service shares one local library across workers, reads available subtitles and runs SenseVoice locally for speech recognition. Poll a pending `video_ingest` with its job ID. Once ready, it includes timestamped transcript text, scene cuts and chronological sheets of up to 12 frames each, shown once per video per turn. Short clips sample once per second. Above 96 seconds, sampling combines timeline coverage and scene changes, with up to 96 frames through three minutes and 120 for longer videos.

Use `video_read` for more transcript text, `video_digest` for a compact summary, or `video_frames` with `at` for one detailed frame. For a closer look, pass `start`, `end` (exclusive) and `fps` (1–8, default 3) for up to 120 frames per call. A daily timer releases media and sheets after 14 days (also subject to the upstream size budget) and keeps the searchable index.

Ordinary turns use per-agent sampling. Set `sampling_mode = "fixed"` and `probability = 0.1` in an agent's TOML table for a 10% chance per eligible ordinary batch, including during warmup. Fixed probabilities range from 0 to 1. Direct mentions and replies bypass sampling in both modes.

The default `sampling_mode = "adaptive"` uses the agent's share of group messages. The gateway counts messages containing text, ordinary images, Bilibili share cards or forwarded messages once per QQ message ID. For a group of N members and K configured agents, sampling starts at 100%. After 2N eligible messages, an agent with target `freq` (default `0.8`) whose proactive share exceeds `freq / (N + K - 1)` receives ordinary turns with probability `(freq / (N + K - 1))` divided by its share. Counts survive restarts and mode changes, and the gateway refreshes the group size once per day. A legacy `probability` value alone leaves the agent in adaptive mode.

Per-member direct-trigger throttling applies to every sender except `admin`. The gateway accumulates each member's eligible messages (chat content or `@`/reply to the bot account) in SQLite across restarts, starting after deployment. Once a member reaches `ceil(2 / direct_trigger_rate)` counted messages (default `direct_trigger_rate = 0.15`, i.e., 14 messages), whenever their `@`/reply-to-bot messages are at least `direct_trigger_rate` of their counted total, all of their messages are downgraded to secondary sticker-like messages (`priority = 0`, no chain reset): `@` skips the classifier without reacting, replies do not directly wake agents, and slash commands are ignored. Normal non-bot chat messages continue counting so the member recovers once their ratio drops below the threshold.

QQ forwarded messages stay collapsed in group history and expose a forward ID. `view_forward` and `view_image` are enabled for all agents by default unless overridden under `[tools]`. Calling `view_forward` expands the forwarded chat (and nested forwards up to depth 3) as JSON without auto-attaching images; agents can inspect any forwarded image via `view_image`, which still runs through the moderation pipeline on demand.

For forwarded images, the gateway tries QQ's HTTPS links on `multimedia.nt.qq.com.cn` and `multimedia.nt.qq.com` before asking NapCat for the file. If QQ rejects an expired link, the gateway reopens the visible forward once and looks up the same image ID. If your DNS proxy uses fake IPs, exempt these two hosts so the gateway sees public addresses. The downloader rejects non-public addresses and redirects.

For a local handoff, send `SIGUSR1` to the worker's main process (for example, `systemctl kill --kill-whom=main --signal=SIGUSR1 group-chat-gemini.service`). The worker finishes its current task, saves the handoff summary, and opens a fresh session on its next turn. Completion is recorded in the service journal.

Use `/help <name>` with an account mention or reply to the worker to see its commands. Configure sticker packs independently in `group_chat/assets/stickers/<code>/sticker_config.json`; a JSON null maps a mood to no attachment.

## Maintenance

Run `python3 compress_stickers.py [file-or-directory ...]` to compress images
in place. With no paths it processes all sticker packs. Multiple images use up
to four worker processes by default. Use `-j 1` for serial processing or
`-j N` to choose the worker limit. Converted filenames and pack configurations
are updated in input order.

### Export LLM transcripts from Pi

After deploying the updated workers, run this on the maintainer's machine.

```sh
python3 .agents/skills/export-pi-transcript/scripts/export_transcript.py
```

The script uses SSH host `pi` and non-interactive sudo as each worker user.
It prints the start time, status and path for each export. A new private
directory under `/tmp` contains `gpt.md`, `gemini.md` and `deepseek.md`.
Use `--output` for a new directory, or combine `--agent gemini` with
`--output` for a single new file. Use `--host` to select a different SSH alias.
If any export fails, the script keeps successful files and exits nonzero.

Each worker atomically replaces its private
`/var/lib/group-chat-<agent>/latest-transcript.json` after a chat turn that
reached the model backend. Silent replies, failures, cancellations and
timeouts count. Summaries, handoffs and compaction leave the record untouched.
Wait for each worker's first chat turn after upgrading. The old Markdown
summaries cannot supply missing model interactions.

The transcript includes application instructions, snapshots, visible session
history, prompts, tool calls and results, corrections, replies, errors and
available token counts. Codex and agy keep some context private. Older Gemini
history may contain only completed messages and replies. Images are represented
by metadata. Treat the output as sensitive even with credential filtering.
Keep it outside Git and see the [export skill](.agents/skills/export-pi-transcript/SKILL.md)
for handling instructions.
