import asyncio
import concurrent.futures
import logging
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from logging.handlers import RotatingFileHandler
from pathlib import Path

from aiohttp import web
from telegram import Update

from app.command_store import CommandStore
from app.config import APP_ROLE_MAX_BRIDGE, APP_ROLE_TG_RELAY, DEFAULT_PROFILE_ID, AccountProfile, load_settings
from app.max_listener import create_max_client
from app.message_store import MessageStore
from app.relay_client import RelayClient, RelayStatusSender
from app.relay_recovery import RelayRecoveryController
from app.relay_server import RelayBatchProcessor, create_relay_app
from app.remote_deploy import RemoteRelayManager
from app.tg_handler import build_tg_app
from app.tg_sender import TelegramSender
from app.topic_router import TopicRouter
from app.topic_store import TopicStore

threading.stack_size(524288)

log = logging.getLogger("max2tg")
APP_ROOT_DIR = Path(__file__).resolve().parent.parent
RELAY_COMMAND_PROCESS_TIMEOUT_SECONDS = 180


class _SyncExecutor(ThreadPoolExecutor):
    """ThreadPoolExecutor that runs callables synchronously without spawning threads."""

    def submit(self, fn, /, *args, **kwargs):
        f: concurrent.futures.Future = concurrent.futures.Future()
        try:
            f.set_result(fn(*args, **kwargs))
        except Exception as exc:
            f.set_exception(exc)
        return f


def _configure_logging(debug: bool) -> None:
    level = logging.DEBUG if debug else logging.INFO
    fmt = logging.Formatter("%(asctime)s [%(name)s] %(levelname)s: %(message)s")

    console_handler = logging.StreamHandler()
    console_handler.setFormatter(fmt)

    log_dir = os.environ.get("LOG_DIR", "logs")
    os.makedirs(log_dir, exist_ok=True)
    file_handler = RotatingFileHandler(
        filename=os.path.join(log_dir, "max2tg.log"),
        maxBytes=10 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    file_handler.setFormatter(fmt)

    logging.basicConfig(level=level, handlers=[console_handler, file_handler], force=True)
    logging.getLogger("aiohttp").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("telegram").setLevel(logging.WARNING if not debug else logging.DEBUG)


def _parse_max_chat_id(value: str):
    try:
        return int(value)
    except (TypeError, ValueError):
        return value


def _command_failure_reason(error: BaseException | str) -> str:
    if isinstance(error, BaseException):
        return f"{error.__class__.__name__}: {error}"
    return str(error)


def _failure_log_suffix(result: dict | None) -> str:
    if not result:
        return ""

    attempt_count = result.get("attempt_count")
    dead_lettered = result.get("dead_lettered")
    if attempt_count is None:
        return ""
    if dead_lettered:
        return f" after attempt {attempt_count} (dead-lettered)"
    return f" after attempt {attempt_count}"


async def _send_relay_command_to_max(max_client, command, max_chat_id):
    if command.kind == "photo":
        return await max_client.send_photo(
            max_chat_id,
            command.attachment or b"",
            caption=command.text,
            elements=command.elements,
            filename=command.filename or "photo.jpg",
            reply_to_max_message_id=command.reply_to_max_message_id,
        )
    if command.kind == "document":
        return await max_client.send_document(
            max_chat_id,
            command.attachment or b"",
            caption=command.text,
            elements=command.elements,
            filename=command.filename or "file",
            reply_to_max_message_id=command.reply_to_max_message_id,
        )
    if command.kind == "video":
        return await max_client.send_video(
            max_chat_id,
            command.attachment or b"",
            caption=command.text,
            elements=command.elements,
            filename=command.filename or "video.mp4",
            reply_to_max_message_id=command.reply_to_max_message_id,
        )
    return await max_client.send_message(
        max_chat_id,
        command.text,
        command.elements,
        reply_to_max_message_id=command.reply_to_max_message_id,
    )


async def _mark_relay_command_failed(
    relay_client: RelayClient,
    command,
    *,
    reason: str,
) -> dict | None:
    try:
        return await relay_client.fail_command(command.id, error=reason)
    except Exception:
        log.exception(
            "Failed to mark queued Telegram->Max command id=%s kind=%s chat=%s as failed",
            command.id,
            command.kind,
            command.max_chat_id,
        )
        return None


async def _relay_command_loop(
    relay_client: RelayClient,
    max_client,
    *,
    profile_id: str = DEFAULT_PROFILE_ID,
) -> None:
    profile_id = str(profile_id or DEFAULT_PROFILE_ID)
    while True:
        try:
            command = await relay_client.pull_command(timeout_seconds=30, profile_id=profile_id)
            if command is None:
                continue
            log.info(
                "Pulled queued Telegram->Max command id=%s kind=%s chat=%s attempt=%s",
                command.id,
                command.kind,
                command.max_chat_id,
                command.attempt_count,
            )
            max_chat_id = _parse_max_chat_id(command.max_chat_id)
            try:
                log.info(
                    "Sending queued Telegram->Max command id=%s kind=%s chat=%s to Max",
                    command.id,
                    command.kind,
                    command.max_chat_id,
                )
                response = await asyncio.wait_for(
                    _send_relay_command_to_max(max_client, command, max_chat_id),
                    timeout=RELAY_COMMAND_PROCESS_TIMEOUT_SECONDS,
                )
                log.info(
                    "Finished queued Telegram->Max command id=%s kind=%s chat=%s ok=%s",
                    command.id,
                    command.kind,
                    command.max_chat_id,
                    bool(response),
                )
            except asyncio.TimeoutError:
                reason = (
                    f"Timed out while processing queued Telegram->Max command after "
                    f"{RELAY_COMMAND_PROCESS_TIMEOUT_SECONDS}s"
                )
                result = await _mark_relay_command_failed(
                    relay_client,
                    command,
                    reason=reason,
                )
                log.warning(
                    "Timed out queued Telegram->Max command id=%s kind=%s chat=%s%s",
                    command.id,
                    command.kind,
                    command.max_chat_id,
                    _failure_log_suffix(result),
                )
                await asyncio.sleep(2)
                continue
            except Exception as exc:
                result = await _mark_relay_command_failed(
                    relay_client,
                    command,
                    reason=_command_failure_reason(exc),
                )
                log.exception(
                    "Failed while sending queued Telegram->Max command id=%s kind=%s chat=%s%s",
                    command.id,
                    command.kind,
                    command.max_chat_id,
                    _failure_log_suffix(result),
                )
                await asyncio.sleep(5)
                continue
            if response:
                if command.tg_chat_id is not None and command.tg_message_id is not None:
                    max_message_id = max_client.extract_sent_message_id(response)
                    if max_message_id:
                        try:
                            await relay_client.upsert_message_mapping(
                                profile_id=profile_id,
                                tg_chat_id=command.tg_chat_id,
                                tg_message_id=command.tg_message_id,
                                max_chat_id=command.max_chat_id,
                                max_message_id=max_message_id,
                                message_thread_id=command.message_thread_id,
                                direction="tg_to_max",
                                source="telegram",
                            )
                        except Exception:
                            log.exception(
                                "Failed to store Telegram->Max mapping for tg_message_id=%s max_message_id=%s",
                                command.tg_message_id,
                                max_message_id,
                            )
                await relay_client.ack_command(command.id)
                log.info(
                    "Acked queued Telegram->Max command id=%s kind=%s chat=%s",
                    command.id,
                    command.kind,
                    command.max_chat_id,
                )
            else:
                result = await _mark_relay_command_failed(
                    relay_client,
                    command,
                    reason="Max rejected queued Telegram->Max command",
                )
                log.warning(
                    "Max rejected queued Telegram->Max command id=%s kind=%s chat=%s%s",
                    command.id,
                    command.kind,
                    command.max_chat_id,
                    _failure_log_suffix(result),
                )
                await asyncio.sleep(2)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Relay command loop failed")
            await asyncio.sleep(5)


async def _command_lease_maintenance_loop(
    command_store: CommandStore,
    *,
    interval_seconds: float = 5.0,
    lease_timeout_seconds: int = 60,
) -> None:
    while True:
        try:
            await asyncio.sleep(interval_seconds)
            requeued = command_store.reap_expired_leases(lease_timeout_seconds=lease_timeout_seconds)
            if requeued:
                log.warning("Requeued %d expired Telegram -> Max commands", requeued)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Command lease maintenance loop failed")
            await asyncio.sleep(interval_seconds)


async def _start_relay_http_server(
    settings,
    processor: RelayBatchProcessor | dict[str, RelayBatchProcessor],
    command_store: CommandStore,
    message_store: MessageStore,
) -> web.AppRunner:
    app = create_relay_app(processor, command_store, message_store, settings.relay_shared_secret)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host=settings.relay_bind_host, port=settings.relay_bind_port)
    await site.start()
    log.info(
        "Relay HTTP server started on %s:%s",
        settings.relay_bind_host,
        settings.relay_bind_port,
    )
    return runner


def _profile_max(profile: AccountProfile):
    if profile.max is None:
        raise RuntimeError(f"Profile {profile.id!r} has no Max settings")
    return profile.max


def _profile_telegram(profile: AccountProfile):
    if profile.telegram is None:
        raise RuntimeError(f"Profile {profile.id!r} has no Telegram settings")
    return profile.telegram


async def _run_max_bridge(settings) -> None:
    relay_client = RelayClient(settings.relay_base_url, settings.relay_shared_secret)
    await relay_client.start()

    remote_manager = RemoteRelayManager(
        host=settings.foreign_ssh_host,
        port=settings.foreign_ssh_port,
        user=settings.foreign_ssh_user,
        private_key=settings.foreign_ssh_private_key,
        remote_app_dir=settings.foreign_app_dir,
        relay_host_port=settings.foreign_relay_host_port,
        local_tunnel_port=settings.relay_tunnel_local_port,
        remote_env_text=settings.foreign_relay_env_text,
        workspace_dir=str(APP_ROOT_DIR),
        remote_deploy_enabled=settings.remote_deploy_enabled,
    )
    recovery_controller = RelayRecoveryController(
        relay_client=relay_client,
        remote_manager=remote_manager,
        enabled=settings.relay_recovery_enabled,
        health_interval_seconds=settings.relay_recovery_health_interval_seconds,
        redeploy_after_failures=settings.relay_recovery_redeploy_after_failures,
        redeploy_cooldown_seconds=settings.relay_recovery_redeploy_cooldown_seconds,
        max_wait_seconds=settings.relay_recovery_max_wait_seconds,
        remote_deploy_enabled=settings.remote_deploy_enabled,
    )
    if settings.relay_recovery_enabled:
        relay_client.set_recovery_hook(recovery_controller.recover)

    command_tasks: list[asyncio.Task] = []
    max_tasks: list[asyncio.Task] = []
    recovery_task = None
    try:
        if settings.remote_deploy_enabled:
            log.info("Deploying tg-relay to %s ...", settings.foreign_ssh_host)
            await remote_manager.deploy()
        await remote_manager.ensure_tunnel()
        await relay_client.wait_until_healthy()
        recovery_task = asyncio.create_task(recovery_controller.run_watchdog())

        for profile in settings.enabled_profiles:
            max_settings = _profile_max(profile)
            sender = RelayStatusSender(relay_client, profile_id=profile.id)
            client = create_max_client(
                max_settings.token,
                max_settings.device_id,
                sender=sender,
                max_chat_ids=max_settings.chat_ids,
                debug=settings.debug,
                reply_enabled=settings.reply_enabled,
                relay_client=relay_client,
                profile_id=profile.id,
            )
            if settings.reply_enabled:
                command_tasks.append(
                    asyncio.create_task(
                        _relay_command_loop(relay_client, client, profile_id=profile.id)
                    )
                )
            max_tasks.append(asyncio.create_task(client.run()))

        log.info(
            "Starting %d Max listener(s) in APP_ROLE=max-bridge ...",
            len(max_tasks),
        )
        await asyncio.gather(*max_tasks)
    finally:
        for task in max_tasks:
            task.cancel()
        for task in max_tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass
        if recovery_task is not None:
            recovery_task.cancel()
            try:
                await recovery_task
            except asyncio.CancelledError:
                pass
        for task in command_tasks:
            task.cancel()
        for task in command_tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass
        await relay_client.stop()
        await remote_manager.close()


async def _run_tg_relay(settings) -> None:
    topic_store = TopicStore(settings.topic_db_path)
    command_store = CommandStore(settings.command_db_path)
    message_store = MessageStore(settings.message_db_path)
    senders: list[TelegramSender] = []
    processors: dict[str, RelayBatchProcessor] = {}
    tg_apps = []

    for profile in settings.enabled_profiles:
        telegram = _profile_telegram(profile)
        sender = TelegramSender(telegram.bot_token, telegram.chat_id)
        await sender.start()
        senders.append(sender)
        topic_router = TopicRouter(topic_store, sender, profile_id=profile.id)
        processors[profile.id] = RelayBatchProcessor(
            sender,
            topic_router,
            message_store,
            profile_id=profile.id,
        )

    http_runner = await _start_relay_http_server(settings, processors, command_store, message_store)
    lease_maintenance_task = asyncio.create_task(_command_lease_maintenance_loop(command_store))

    if settings.reply_enabled:
        for profile in settings.enabled_profiles:
            telegram = _profile_telegram(profile)
            tg_app = build_tg_app(
                telegram.bot_token,
                telegram.chat_id,
                topic_store,
                profile_id=profile.id,
                command_store=command_store,
                message_store=message_store,
            )
            await tg_app.initialize()
            await tg_app.start()
            await tg_app.updater.start_polling(
                drop_pending_updates=True,
                allowed_updates=Update.ALL_TYPES,
            )
            tg_apps.append(tg_app)
        log.info("Telegram polling started for %d profile(s) on tg-relay", len(tg_apps))
    else:
        log.info("Reply to Max disabled (REPLY_ENABLED=false)")

    try:
        await asyncio.Future()
    finally:
        lease_maintenance_task.cancel()
        try:
            await lease_maintenance_task
        except asyncio.CancelledError:
            pass
        for tg_app in tg_apps:
            await tg_app.updater.stop()
            await tg_app.stop()
            await tg_app.shutdown()
        await http_runner.cleanup()
        command_store.close()
        topic_store.close()
        message_store.close()
        for sender in senders:
            await sender.stop()


async def main():
    loop = asyncio.get_running_loop()
    loop.set_default_executor(_SyncExecutor())

    settings = load_settings()
    _configure_logging(settings.debug)

    log.info("APP_ROLE=%s | Debug=%s", settings.app_role, "ON" if settings.debug else "OFF")

    if settings.app_role == APP_ROLE_MAX_BRIDGE:
        await _run_max_bridge(settings)
        return
    if settings.app_role == APP_ROLE_TG_RELAY:
        await _run_tg_relay(settings)
        return
    raise RuntimeError(f"Unsupported APP_ROLE: {settings.app_role}")


if __name__ == "__main__":
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        loop.run_until_complete(main())
    except KeyboardInterrupt:
        log.info("Stopped.")
    finally:
        try:
            loop.run_until_complete(loop.shutdown_asyncgens())
        except Exception:
            pass
        loop.close()
