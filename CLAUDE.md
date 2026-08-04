# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

max2tg is a two-node bridge connecting Max (Russian messenger) and Telegram. It consists of:

- **max-bridge**: Runs on a Russian server, listens to Max WebSocket, packages messages, establishes SSH tunnel, and optionally deploys the relay to a foreign host
- **tg-relay**: Runs on a foreign server, manages Telegram Bot API, creates forum topics, sends messages, and queues replies from Telegram back to Max

Both roles run from the same codebase, differentiated by the `APP_ROLE` environment variable.

## Architecture

### Message Flow

**Max → Telegram**:
1. max-bridge receives event from Max WebSocket
2. Prepares Telegram-ready batch with text and attachments
3. Sends batch to tg-relay via internal HTTP API over SSH tunnel
4. tg-relay finds or creates Telegram forum topic and posts message

**Telegram → Max** (when `REPLY_ENABLED=true`):
1. tg-relay receives message in Telegram topic via bot polling
2. Uses topic_store to map topic to Max chat
3. Queues command in command_store
4. max-bridge pulls command via long-poll and sends to Max

### Key Components

- `app/config.py`: Role-aware configuration with multi-account profile support via YAML
- `app/main.py`: Entry point that branches into max-bridge or tg-relay mode
- `app/max_listener.py`, `app/max_client.py`: Max WebSocket client and message handling
- `app/max_forwarder.py`: Batches Max messages and forwards to relay
- `app/relay_client.py`: HTTP client for max-bridge to talk to tg-relay
- `app/relay_server.py`: HTTP server running on tg-relay (internal API)
- `app/relay_recovery.py`: Auto-recovery controller that monitors relay health and redeploys when needed
- `app/remote_deploy.py`: Idempotent deployment of tg-relay to foreign host via SSH
- `app/tg_handler.py`: Telegram bot message handler
- `app/tg_sender.py`: Telegram message sender
- `app/topic_router.py`: Maps Max chats to Telegram forum topics
- `app/command_store.py`, `app/message_store.py`: SQLite-based queues and mappings

### Multi-Account Support

Legacy single-account mode uses flat env vars (`MAX_TOKEN`, `MAX_DEVICE_ID`, `TG_BOT_TOKEN`, `TG_CHAT_ID`).

Multi-account mode uses `ACCOUNTS_CONFIG_FILE=/run/max2tg-secrets/accounts.yaml`:
- Each profile has an `id`, `label`, `enabled` flag
- Bridge profiles require `max` (token, device_id, chat_ids) and `telegram` (bot_token, chat_id)
- Relay profiles require only `telegram` (bot_token, chat_id)
- During remote deploy, only Telegram profiles are sent to relay; Max credentials stay on bridge

## Development Commands

### Running Tests

```bash
python -m pytest
```

Run specific test file:
```bash
python -m pytest tests/test_config.py
```

Run with verbose output:
```bash
python -m pytest -v
```

### Local Development

Install dependencies:
```bash
python -m pip install -r requirements.txt
python -m pip install -r requirements-dev.txt
```

Run the application (requires `.env` file):
```bash
python -m app.main
```

### Docker

Build and start:
```bash
docker compose up -d --build
```

View logs:
```bash
docker compose logs -f
```

Stop and remove:
```bash
docker compose down
```

### Deployment

Initial bridge setup (interactive or with flags):
```bash
bash scripts/setup_bridge.sh
```

The setup script handles:
- SSH key generation (`secrets/foreign.key`)
- Creating bridge `.env` and relay `secrets/relay.env`
- Foreign host user setup (creates `relay` user with passwordless sudo)
- SSH tunnel configuration
- Docker Compose startup

After code changes, rebuild:
```bash
docker compose up -d --build
```

The bridge automatically redeploys the relay when `REMOTE_DEPLOY_ENABLED=true`.

## Code Patterns

### Configuration Loading

Configuration is role-aware. Bridge requires Max credentials and SSH settings; relay requires only Telegram credentials. The `load_settings()` function validates env vars based on `APP_ROLE`.

When adding new config:
1. Add the env var to `.env.example` and `.env.relay.example`
2. Add field to `Settings` dataclass in `app/config.py`
3. Add validation in `load_settings()` based on role
4. Update README.md env tables

### Async/Await

The codebase is fully async using `asyncio` and `aiohttp`. Background tasks use `asyncio.create_task()` and are properly cancelled in `finally` blocks. The main event loop uses a custom `_SyncExecutor` to avoid thread pool overhead for synchronous operations.

### Error Handling

Long-running loops (Max listener, command loop, recovery watchdog) catch all exceptions, log them, and continue after a delay. This prevents single failures from bringing down the entire bridge.

### Testing

Tests use `pytest-asyncio` for async test functions. The `conftest.py` provides shared fixtures. Tests cover:
- Config validation and role-specific requirements
- Max message batching and forwarding
- Relay HTTP API endpoints
- Command queue processing with retries and dead-lettering
- Round-trip integration tests

When adding features, add corresponding tests in `tests/test_*.py`.

## Secrets Management

Secrets live in files, not in `.env`:
- `secrets/foreign.key`: SSH private key for bridge → foreign access
- `secrets/relay.env`: Full environment file for tg-relay
- `secrets/accounts.yaml`: Multi-account configuration (optional)

These are mounted read-only into the container at `/run/max2tg-secrets/`.

Legacy inline secrets (`FOREIGN_SSH_PRIVATE_KEY`, `FOREIGN_RELAY_ENV_B64`) still work but file-based is preferred.

## Relay Internal API

Endpoints (all require `X-Relay-Secret` header except `/healthz`):
- `POST /internal/telegram-batch`: Accept batched messages from bridge
- `GET /internal/max-commands/pull`: Long-poll for queued Telegram→Max commands
- `POST /internal/max-commands/{id}/ack`: Mark command as completed
- `POST /internal/max-commands/{id}/fail`: Mark command as failed (with retry/dead-letter logic)
- `POST /internal/message-mappings`: Store bidirectional message ID mappings
- `GET /healthz`: Health check endpoint

## Common Tasks

### Adding a new Max message type

1. Update `app/max_forwarder.py` to handle the new event type
2. Add corresponding batch structure in `app/relay_models.py`
3. Update `app/relay_server.py` batch processor to handle the new type
4. Update `app/tg_sender.py` to send the new type to Telegram
5. Add tests in `tests/test_max_forwarder.py` and `tests/test_dual_node_flow.py`

### Adding a new Telegram → Max command type

1. Update `app/tg_handler.py` to detect and queue the new command type
2. Update `app/command_store.py` if new fields are needed
3. Update `app/main.py` `_send_relay_command_to_max()` to handle the new type
4. Add corresponding method in `app/max_client.py` if needed
5. Add tests in `tests/test_command_store.py`

### Debugging

Enable debug mode in `.env`:
```bash
DEBUG=true
```

This enables:
- Verbose logging from all components
- Telegram library debug logs
- JSON dumps to `debug/` directory (if configured)

Check logs:
- Bridge: `docker compose logs -f` or `logs/max2tg.log`
- Relay: SSH to foreign host, `sudo docker compose logs -f` in `/home/relay/max2tg`
