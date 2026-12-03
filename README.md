# group-chat-agent

One NapCat OneBot v11 connection serves a single QQ group. The gateway normalizes identities, moderates incoming pictures, classifies account mentions and assigns a separate queue to each connected worker. GPT uses the Codex SDK, Gemini uses Google ADK, and DeepSeek uses Pydantic AI. Provider sessions, credentials, sticker packs and workspaces belong to their respective worker.

## Deployment

The flake exports a NixOS module and a Python 3.13 package. Start with `config.example.toml`. Configure `services.group-chat-agent.configFile` and the credential paths under `services.group-chat-agent.credentials`. Systemd loads the files at runtime. The gateway needs `napcat` and `classifier`. Workers use `model`, `image`, `search` and an optional UTF-8 `persona` text file according to their backend and tool permissions. GPT authenticates through the Codex login broker.

The units are `group-chat-gateway.service`, `group-chat-gpt.service`, `group-chat-gemini.service` and `group-chat-deepseek.service`. Stopping a worker disconnects its queue. A later quote of a message received during downtime exposes only its message ID. A handoff retains work files and learned memories.

The QQ gateway sends one message at a time and waits one second after its receipt before sending the next. Text and ordinary images carry the configured sender name. Stickers keep their author and reply attribution in the gateway ledger.

Use `/help <name>` with an account mention or reply to the worker to see its commands. Configure sticker packs independently in `group_chat/assets/stickers/<code>/sticker_config.json`; a JSON null maps a mood to no attachment.

## Migration

On the source host, run `migration/archive.py GROUP NEW_ARCHIVE` while the legacy services are quiescent. The archive keeps the group-specific SQLite rows, native provider histories, available rollout files, workspaces and a SHA-256 manifest. Paths containing private histories or credentials should never be added to a Git worktree. Run `migration/restore.py ARCHIVE NEW_STAGE` using the installed package's Python and the deployment's `GROUP_CHAT_CONFIG`. Verify the stage before installing the state directories and assigning their service users. Preserve the original directories until rollback is no longer required.
