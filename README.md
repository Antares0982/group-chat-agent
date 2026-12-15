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

The QQ gateway sends one message at a time and waits one second after its receipt before sending the next. Text and ordinary images carry the configured sender name. Stickers keep their author and reply attribution in the gateway ledger.

Enable `services.group-chat-agent.video.enable` and grant the four video tools in the TOML configuration to let workers inspect Bilibili links and QQ share cards. The Video2Agent service shares one local library across workers, reads available subtitles and runs SenseVoice locally for speech recognition. Poll a pending ingest with its job ID, then read the transcript, request a contact sheet, or inspect a timestamp. A daily timer releases media after 14 days (also subject to the upstream size budget) and keeps the searchable index.

Ordinary turns use per-agent sampling. Set `sampling_mode = "fixed"` and `probability = 0.1` in an agent's TOML table for a 10% chance per eligible ordinary batch, including during warmup. Fixed probabilities range from 0 to 1. Direct mentions and replies bypass sampling in both modes.

The default `sampling_mode = "adaptive"` uses the agent's share of group messages. The gateway counts messages containing text, ordinary images, Bilibili share cards or forwarded messages once per QQ message ID. For a group of N members and K configured agents, sampling starts at 100%. After 2N eligible messages, an agent with target `freq` (default `0.8`) whose proactive share exceeds `freq / (N + K - 1)` receives ordinary turns with probability `(freq / (N + K - 1))` divided by its share. Counts survive restarts and mode changes, and the gateway refreshes the group size once per day. A legacy `probability` value alone leaves the agent in adaptive mode.

Per-member direct-trigger throttling applies to every sender except `admin`. The gateway accumulates each member's eligible messages (chat content or `@`/reply to the bot account) in SQLite across restarts, starting after deployment. Once a member reaches `ceil(2 / direct_trigger_rate)` counted messages (default `direct_trigger_rate = 0.15`, i.e., 14 messages), whenever their `@`/reply-to-bot messages are at least `direct_trigger_rate` of their counted total, all of their messages are downgraded to secondary sticker-like messages (`priority = 0`, no chain reset): `@` skips the classifier without reacting, replies do not directly wake agents, and slash commands are ignored. Normal non-bot chat messages continue counting so the member recovers once their ratio drops below the threshold.

QQ forwarded messages stay collapsed in group history and expose a forward ID. `view_forward` and `view_image` are enabled for all agents by default unless overridden under `[tools]`. Calling `view_forward` expands the forwarded chat (and nested forwards up to depth 3) as JSON without auto-attaching images; agents can inspect any forwarded image via `view_image`, which still runs through the moderation pipeline on demand.

For a local handoff, send `SIGUSR1` to the worker's main process (for example, `systemctl kill --kill-whom=main --signal=SIGUSR1 group-chat-gemini.service`). The worker finishes its current task, saves the handoff summary, and opens a fresh session on its next turn. Completion is recorded in the service journal.

Use `/help <name>` with an account mention or reply to the worker to see its commands. Configure sticker packs independently in `group_chat/assets/stickers/<code>/sticker_config.json`; a JSON null maps a mood to no attachment.

## Maintenance

Run `python3 compress_stickers.py [file-or-directory ...]` to compress images
in place. With no paths it processes all sticker packs. Multiple images use up
to four worker processes by default. Use `-j 1` for serial processing or
`-j N` to choose the worker limit. Converted filenames and pack configurations
are updated in input order.

To copy the latest completed batch and final JSON reply from Pi, run
`python3 .agents/skills/export-pi-transcript/scripts/export_transcript.py --agent gemini`.
The [export-pi-transcript skill](.agents/skills/export-pi-transcript/SKILL.md)
also supports `gpt` (default) and `deepseek`. Keep the private Markdown file
outside Git. It omits failed turns, full model context and token usage.
