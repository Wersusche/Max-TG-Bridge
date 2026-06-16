from __future__ import annotations

import base64
import logging
from html import escape
from typing import Any
from urllib.parse import urlencode, urlparse

from telegram.error import BadRequest

from app.config import DEFAULT_PROFILE_ID
from app.max_client import MaxClient, MaxMessage
from app.message_store import MessageStore
from app.relay_client import RelayClient
from app.relay_models import RelayOperationBuilder
from app.resolver import ContactResolver
from app.topic_router import TopicRouter

log = logging.getLogger(__name__)

PHOTO_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"}
VIDEO_EXTENSIONS = {".mp4", ".mov", ".avi", ".mkv", ".webm"}
MAX_AUDIO_DOWNLOAD_URL = "https://a.oneme.ru/audio"
MAX_AUDIO_CLIENT_TYPE = "38"
VIDEO_WS_UNAVAILABLE_CAPTION = "[видео недоступно через websocket]"


def _header(msg: MaxMessage, sender_label: str, chat_label: str, is_dm: bool) -> str:
    if is_dm:
        return f"✉ <b>{sender_label}</b>"
    return f"💬 <b>{chat_label}</b> | {sender_label}"


def _extract_photo_url(attach: dict) -> str | None:
    return attach.get("baseUrl") or attach.get("url")


def _extract_file_url(attach: dict) -> str | None:
    url = attach.get("url")
    if url and url.startswith("http"):
        return url
    return None


def _first_http_url(value: Any) -> str | None:
    if isinstance(value, str) and value.startswith("http"):
        return value

    if isinstance(value, dict):
        for key in (
            "baseUrl",
            "url",
            "downloadUrl",
            "download",
            "playback",
            "stream",
            "play",
            "ogg",
            "m4a",
            "mp3",
            "src",
        ):
            nested = value.get(key)
            if isinstance(nested, str) and nested.startswith("http"):
                return nested
        for nested in value.values():
            result = _first_http_url(nested)
            if result:
                return result

    if isinstance(value, list):
        for nested in value:
            result = _first_http_url(nested)
            if result:
                return result

    return None


def _is_audio_url(url: str) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower().rstrip(".")
    path = (parsed.path or "").lower()
    if host == "a.oneme.ru" and path == "/audio":
        return True
    return path.endswith((".ogg", ".oga", ".opus", ".mp3", ".m4a", ".aac", ".wav", ".webm"))


def _first_audio_url(value: Any) -> str | None:
    if isinstance(value, str):
        if value.startswith("http") and _is_audio_url(value):
            return value
        return None

    if isinstance(value, dict):
        for key in (
            "audioUrl",
            "audio_url",
            "voiceUrl",
            "voice_url",
            "url",
            "downloadUrl",
            "download",
            "audio",
            "voice",
            "ogg",
            "opus",
            "m4a",
            "mp3",
            "src",
            "urls",
        ):
            result = _first_audio_url(value.get(key))
            if result:
                return result
        for nested in value.values():
            result = _first_audio_url(nested)
            if result:
                return result

    if isinstance(value, list):
        for nested in value:
            result = _first_audio_url(nested)
            if result:
                return result

    return None


def _find_first_value(value: Any, keys: set[str]) -> Any:
    if isinstance(value, dict):
        for key, nested in value.items():
            if str(key).lower() in keys and nested not in (None, ""):
                return nested
        for nested in value.values():
            result = _find_first_value(nested, keys)
            if result not in (None, ""):
                return result

    if isinstance(value, list):
        for nested in value:
            result = _find_first_value(nested, keys)
            if result not in (None, ""):
                return result

    return None


def _has_audio_marker_key(value: Any) -> bool:
    if isinstance(value, dict):
        for key, nested in value.items():
            key_lower = str(key).lower()
            if "audio" in key_lower or "voice" in key_lower or "waveform" in key_lower:
                return True
            if _has_audio_marker_key(nested):
                return True

    if isinstance(value, list):
        return any(_has_audio_marker_key(nested) for nested in value)

    return False


def _base64_query_value(value: Any) -> str | None:
    if value in (None, ""):
        return None
    text = str(value).strip()
    if not text:
        return None
    if not text.isdigit():
        return text
    return base64.b64encode(text.encode("utf-8")).decode("ascii").rstrip("=")


def _build_audio_download_url(attach: dict, client: MaxClient) -> str | None:
    raw_cid = _find_first_value(attach, {"cid", "audioid", "audio_id", "voiceid", "voice_id"})
    if raw_cid in (None, ""):
        raw_cid = attach.get("id") if _has_audio_marker_key(attach) else None

    raw_user_id = _find_first_value(attach, {"userid", "user_id"})
    if raw_user_id in (None, ""):
        raw_user_id = getattr(client, "_my_id", None)

    expires = _find_first_value(attach, {"expires", "expire", "expiration"})
    signature_token = _find_first_value(attach, {"signaturetoken", "signature_token", "sign", "signature"})
    if signature_token in (None, "") and _has_audio_marker_key(attach):
        signature_token = _find_first_value(attach, {"token"})

    cid = _base64_query_value(raw_cid)
    user_id = _base64_query_value(raw_user_id)
    if not cid or not user_id or expires in (None, "") or signature_token in (None, ""):
        return None

    query = urlencode(
        {
            "cid": cid,
            "userId": user_id,
            "expires": str(expires),
            "clientType": str(_find_first_value(attach, {"clienttype", "client_type"}) or MAX_AUDIO_CLIENT_TYPE),
            "signatureToken": str(signature_token),
        }
    )
    return f"{MAX_AUDIO_DOWNLOAD_URL}?{query}"


def _extract_audio_url(attach: dict, client: MaxClient) -> str | None:
    return _first_audio_url(attach) or _build_audio_download_url(attach, client)


def _is_audio_attach(attach: dict, client: MaxClient) -> bool:
    atype = str(attach.get("_type", "")).upper()
    if atype in {"AUDIO", "VOICE"}:
        return True
    if atype != "UNSUPPORTED":
        return False
    return _extract_audio_url(attach, client) is not None or _has_audio_marker_key(attach)


def _extract_attach_url(attach: dict) -> str | None:
    return _first_http_url(
        {
            "baseUrl": attach.get("baseUrl"),
            "url": attach.get("url"),
            "downloadUrl": attach.get("downloadUrl"),
            "urls": attach.get("urls"),
        }
    )


async def _download_audio_data(
    attach: dict,
    client: MaxClient,
    *,
    chat_id: Any = None,
    message_id: str | None = None,
) -> bytes | None:
    audio_id = _extract_audio_id(attach)
    download_audio_attachment = getattr(client, "download_audio_attachment", None)
    if (
        callable(download_audio_attachment)
        and audio_id not in (None, "")
        and chat_id not in (None, "")
        and message_id
    ):
        data = await download_audio_attachment(
            audio_id=audio_id,
            chat_id=chat_id,
            message_id=message_id,
            token=attach.get("token"),
        )
        if data:
            return data

    url = _extract_audio_url(attach, client) or _extract_attach_url(attach)
    result = await client.download_file_result(url) if url else None
    return result.data if result else None


def _guess_media_kind(filename: str) -> str:
    name_lower = filename.lower()
    for ext in PHOTO_EXTENSIONS:
        if name_lower.endswith(ext):
            return "photo"
    for ext in VIDEO_EXTENSIONS:
        if name_lower.endswith(ext):
            return "video"
    return "document"


def _extract_file_id(attach: dict) -> Any:
    for key in ("fileId", "id"):
        value = attach.get(key)
        if value not in (None, ""):
            return value
    return None


def _extract_video_id(attach: dict) -> Any:
    for key in ("videoId", "id"):
        value = attach.get(key)
        if value not in (None, ""):
            return value
    value = _find_first_value(attach, {"videoid", "video_id"})
    if value not in (None, ""):
        return value
    return None


def _extract_audio_id(attach: dict) -> Any:
    for key in ("audioId", "voiceId"):
        value = attach.get(key)
        if value not in (None, ""):
            return value
    value = _find_first_value(attach, {"audioid", "audio_id", "voiceid", "voice_id"})
    if value not in (None, ""):
        return value
    if _has_audio_marker_key(attach):
        return attach.get("id")
    return None


def _is_video_url(url: str) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower().rstrip(".")
    path = (parsed.path or "").lower()
    if host.endswith(".okcdn.ru") and host.startswith("maxvd"):
        return True
    return path.endswith((".mp4", ".mov", ".mkv", ".webm", ".avi"))


def _first_video_url(value: Any, *, key_hint: str = "") -> str | None:
    if isinstance(value, str):
        if value.startswith("http") and ("mp4" in key_hint.lower() or "video" in key_hint.lower() or _is_video_url(value)):
            return value
        return None

    if isinstance(value, dict):
        for key in (
            "mp4Url",
            "mp4",
            "videoUrl",
            "video_url",
            "downloadUrl",
            "download",
            "url",
            "src",
            "urls",
        ):
            result = _first_video_url(value.get(key), key_hint=f"{key_hint}.{key}" if key_hint else key)
            if result:
                return result
        for key, nested in value.items():
            result = _first_video_url(nested, key_hint=f"{key_hint}.{key}" if key_hint else str(key))
            if result:
                return result

    if isinstance(value, list):
        for nested in value:
            result = _first_video_url(nested, key_hint=key_hint)
            if result:
                return result

    return None


def _is_video_attach(attach: dict) -> bool:
    atype = str(attach.get("_type", "")).upper()
    if atype == "VIDEO":
        return True
    if atype != "UNSUPPORTED":
        return False
    explicit_video_id = attach.get("videoId")
    if explicit_video_id in (None, ""):
        explicit_video_id = _find_first_value(attach, {"videoid", "video_id"})
    return explicit_video_id not in (None, "") or _first_video_url(attach) is not None


def _video_filename(attach: dict, video_id: Any = None) -> str:
    if attach.get("name"):
        return str(attach["name"])
    raw_id = video_id if video_id not in (None, "") else attach.get("photoId") or attach.get("id")
    return f"video-{raw_id}.mp4" if raw_id not in (None, "") else "video.mp4"


async def _hydrate_file_attach_url(
    attach: dict,
    client: MaxClient,
    *,
    chat_id: Any,
    message_id: str | None,
) -> str | None:
    file_id = _extract_file_id(attach)
    if file_id in (None, ""):
        log.warning("FILE attach missing fileId; cannot hydrate URL")
        return None

    if chat_id in (None, ""):
        log.warning("FILE attach missing source chat_id for fileId=%s; cannot hydrate URL", file_id)
        return None

    if not message_id:
        log.warning("FILE attach missing source message_id for fileId=%s; cannot hydrate URL", file_id)
        return None

    fetch_file_download_url = getattr(client, "fetch_file_download_url", None)
    if not callable(fetch_file_download_url):
        log.warning(
            "FILE attach cannot hydrate URL for fileId=%s chat_id=%s message_id=%s: fetch_file_download_url unavailable",
            file_id,
            chat_id,
            message_id,
        )
        return None

    url = await fetch_file_download_url(
        file_id=file_id,
        chat_id=chat_id,
        message_id=message_id,
    )
    if isinstance(url, str) and url.startswith("http"):
        return url

    log.warning(
        "FILE attach fetch_file_download_url(file_id=%s, chat_id=%s, message_id=%s) returned no URL",
        file_id,
        chat_id,
        message_id,
    )
    return None


async def _hydrate_video_attach_url(
    attach: dict,
    client: MaxClient,
    *,
    chat_id: Any,
    message_id: str | None,
) -> str | None:
    video_id = _extract_video_id(attach)
    if video_id in (None, ""):
        log.warning("VIDEO attach missing videoId; cannot hydrate URL")
        return None

    if chat_id in (None, ""):
        log.warning("VIDEO attach missing source chat_id for videoId=%s; cannot hydrate URL", video_id)
        return None

    if not message_id:
        log.warning("VIDEO attach missing source message_id for videoId=%s; cannot hydrate URL", video_id)
        return None

    fetch_video_download_url = getattr(client, "fetch_video_download_url", None)
    if not callable(fetch_video_download_url):
        log.warning(
            "VIDEO attach cannot hydrate URL for videoId=%s chat_id=%s message_id=%s: fetch_video_download_url unavailable",
            video_id,
            chat_id,
            message_id,
        )
        return None

    url = await fetch_video_download_url(
        video_id=video_id,
        chat_id=chat_id,
        message_id=message_id,
        token=attach.get("token"),
    )
    if isinstance(url, str) and url.startswith("http"):
        return url

    log.warning(
        "VIDEO attach fetch_video_download_url(video_id=%s, chat_id=%s, message_id=%s) returned no URL",
        video_id,
        chat_id,
        message_id,
    )
    return None


def _extract_linked_max_chat_id(link: dict, *, default: Any = None) -> Any:
    inner = link.get("message") or {}
    inner_chat = inner.get("chat") if isinstance(inner.get("chat"), dict) else {}
    outer_chat = link.get("chat") if isinstance(link.get("chat"), dict) else {}

    for candidate in (
        inner.get("chatId"),
        inner.get("chat_id"),
        inner_chat.get("id"),
        link.get("chatId"),
        link.get("chat_id"),
        outer_chat.get("id"),
    ):
        if candidate is not None and str(candidate):
            return candidate
    return default


async def _send_downloaded_file(
    sender: Any,
    data: bytes,
    *,
    filename: str,
    header_text: str,
    message_thread_id: int | None = None,
    reply_to_message_id: int | None = None,
    raise_bad_request: bool = False,
):
    kind = _guess_media_kind(filename)
    if kind == "photo":
        return await sender.send_photo(
            data,
            caption=header_text,
            filename=filename,
            message_thread_id=message_thread_id,
            reply_to_message_id=reply_to_message_id,
            raise_bad_request=raise_bad_request,
        )
    if kind == "video":
        return await sender.send_video(
            data,
            caption=header_text,
            filename=filename,
            message_thread_id=message_thread_id,
            reply_to_message_id=reply_to_message_id,
            raise_bad_request=raise_bad_request,
        )
    return await sender.send_document(
        data,
        caption=header_text,
        filename=filename,
        message_thread_id=message_thread_id,
        reply_to_message_id=reply_to_message_id,
        raise_bad_request=raise_bad_request,
    )


async def _send_video_attach(
    attach: dict,
    client: MaxClient,
    sender: Any,
    header_text: str,
    *,
    chat_id: Any = None,
    message_id: str | None = None,
    message_thread_id: int | None = None,
    reply_to_message_id: int | None = None,
    raise_bad_request: bool = False,
):
    video_id = _extract_video_id(attach)
    preview_url = (
        _first_http_url(attach.get("thumbnail"))
        or _first_http_url(attach.get("preview"))
        or _first_http_url(attach.get("previewData"))
    )
    direct_url = _first_video_url(attach)
    url_candidate = direct_url
    data: bytes | None = None
    preview_bytes: bytes | None = None

    if (
        url_candidate is None
        and not isinstance(sender, RelayOperationBuilder)
        and video_id not in (None, "")
        and chat_id not in (None, "")
        and message_id
    ):
        url_candidate = await _hydrate_video_attach_url(
            attach,
            client,
            chat_id=chat_id,
            message_id=message_id,
        )

    if url_candidate and not isinstance(sender, RelayOperationBuilder):
        result = await sender.send_video(
            url_candidate,
            caption=header_text,
            filename=_video_filename(attach, video_id),
            message_thread_id=message_thread_id,
            reply_to_message_id=reply_to_message_id,
            raise_bad_request=raise_bad_request,
        )
        if result is not None:
            return result
        log.info("Telegram did not accept video URL, falling back to byte upload")
        data = await client.download_file(url_candidate)
    elif direct_url:
        data = await client.download_file(direct_url)

    resolve_video_attachment = getattr(client, "resolve_video_attachment", None)
    if (
        data is None
        and callable(resolve_video_attachment)
        and video_id not in (None, "")
        and chat_id not in (None, "")
        and message_id
    ):
        outcome = await resolve_video_attachment(
            video_id=video_id,
            chat_id=chat_id,
            message_id=message_id,
            token=attach.get("token"),
            preview_url=preview_url,
        )
        data = outcome.video_bytes
        preview_bytes = outcome.preview_bytes

    if data:
        return await sender.send_video(
            data,
            caption=header_text,
            filename=_video_filename(attach, video_id),
            message_thread_id=message_thread_id,
            reply_to_message_id=reply_to_message_id,
            raise_bad_request=raise_bad_request,
        )

    if preview_bytes is None and preview_url:
        preview_bytes = await client.download_file(preview_url)
    if preview_bytes:
        return await sender.send_photo(
            preview_bytes,
            caption=f"{header_text}\n<i>{escape(VIDEO_WS_UNAVAILABLE_CAPTION)}</i>",
            message_thread_id=message_thread_id,
            reply_to_message_id=reply_to_message_id,
            raise_bad_request=raise_bad_request,
        )
    return await sender.send(
        f"{header_text}\n<i>{escape(VIDEO_WS_UNAVAILABLE_CAPTION)}</i>",
        message_thread_id=message_thread_id,
        reply_to_message_id=reply_to_message_id,
        raise_bad_request=raise_bad_request,
    )


async def _send_attach(
    attach: dict,
    client: MaxClient,
    sender: Any,
    header_text: str,
    *,
    chat_id: Any = None,
    message_id: str | None = None,
    message_thread_id: int | None = None,
    reply_to_message_id: int | None = None,
    raise_bad_request: bool = False,
):
    atype = attach.get("_type", "")
    log.info("Processing attach _type=%s keys=%s", atype, list(attach.keys()))

    if atype in {"CONTROL", "WIDGET", "INLINE_KEYBOARD"}:
        return None

    if atype == "PHOTO":
        mp4_url = _first_video_url({"mp4Url": attach.get("mp4Url")})
        if mp4_url:
            data = await client.download_file(mp4_url)
            if data:
                return await sender.send_video(
                    data,
                    caption=header_text,
                    filename=_video_filename(attach),
                    message_thread_id=message_thread_id,
                    reply_to_message_id=reply_to_message_id,
                    raise_bad_request=raise_bad_request,
                )

        url = _extract_attach_url(attach) or _extract_photo_url(attach)
        if not url:
            log.warning("PHOTO attach has no URL: %s", attach)
            return None
        data = await client.download_file(url)
        if data:
            return await sender.send_photo(
                data,
                caption=header_text,
                message_thread_id=message_thread_id,
                reply_to_message_id=reply_to_message_id,
                raise_bad_request=raise_bad_request,
            )
        return await sender.send(
            f"{header_text}\n<i>[фото — не удалось загрузить]</i>",
            message_thread_id=message_thread_id,
            reply_to_message_id=reply_to_message_id,
            raise_bad_request=raise_bad_request,
        )

    if _is_video_attach(attach):
        return await _send_video_attach(
            attach,
            client,
            sender,
            header_text,
            chat_id=chat_id,
            message_id=message_id,
            message_thread_id=message_thread_id,
            reply_to_message_id=reply_to_message_id,
            raise_bad_request=raise_bad_request,
        )

    if atype == "FILE":
        name = attach.get("name", "file")
        size = attach.get("size", 0)
        token_url = _extract_attach_url(attach) or _extract_file_url(attach)
        if not token_url:
            token_url = await _hydrate_file_attach_url(
                attach,
                client,
                chat_id=chat_id,
                message_id=message_id,
            )
        if token_url:
            data = await client.download_file(token_url)
            if data:
                return await _send_downloaded_file(
                    sender,
                    data,
                    filename=name,
                    header_text=header_text,
                    message_thread_id=message_thread_id,
                    reply_to_message_id=reply_to_message_id,
                    raise_bad_request=raise_bad_request,
                )
        size_str = f" ({_human_size(size)})" if size else ""
        return await sender.send(
            f"{header_text}\n📎 <b>{escape(name)}</b>{size_str}",
            message_thread_id=message_thread_id,
            reply_to_message_id=reply_to_message_id,
            raise_bad_request=raise_bad_request,
        )

    if _is_audio_attach(attach, client):
        data = await _download_audio_data(attach, client, chat_id=chat_id, message_id=message_id)
        if data:
            return await sender.send_voice(
                data,
                caption=header_text,
                message_thread_id=message_thread_id,
                reply_to_message_id=reply_to_message_id,
                raise_bad_request=raise_bad_request,
            )
        log.warning("Audio download unavailable; sent text fallback")
        return await sender.send(
            f"{header_text}\n<i>[аудио]</i>",
            message_thread_id=message_thread_id,
            reply_to_message_id=reply_to_message_id,
            raise_bad_request=raise_bad_request,
        )

    if atype == "STICKER":
        url = _extract_attach_url(attach)
        if url:
            data = await client.download_file(url)
            if data:
                return await sender.send_sticker(
                    data,
                    message_thread_id=message_thread_id,
                    reply_to_message_id=reply_to_message_id,
                    raise_bad_request=raise_bad_request,
                )
        return await sender.send(
            f"{header_text}\n<i>[стикер]</i>",
            message_thread_id=message_thread_id,
            reply_to_message_id=reply_to_message_id,
            raise_bad_request=raise_bad_request,
        )

    if atype == "SHARE":
        share_url = attach.get("url", "")
        title = attach.get("title", "")
        desc = attach.get("description", "")
        parts = [header_text]
        if title:
            parts.append(f"🔗 <b>{escape(title)}</b>")
        if share_url:
            parts.append(escape(share_url))
        if desc:
            parts.append(f"<i>{escape(desc[:200])}</i>")
        return await sender.send(
            "\n".join(parts),
            message_thread_id=message_thread_id,
            reply_to_message_id=reply_to_message_id,
            raise_bad_request=raise_bad_request,
        )

    if atype == "LOCATION":
        lat = attach.get("lat") or attach.get("latitude")
        lon = attach.get("lon") or attach.get("lng") or attach.get("longitude")
        if lat and lon:
            return await sender.send(
                f"{header_text}\n📍 {lat}, {lon}",
                message_thread_id=message_thread_id,
                reply_to_message_id=reply_to_message_id,
                raise_bad_request=raise_bad_request,
            )
        return await sender.send(
            f"{header_text}\n<i>[геолокация]</i>",
            message_thread_id=message_thread_id,
            reply_to_message_id=reply_to_message_id,
            raise_bad_request=raise_bad_request,
        )

    if atype == "CONTACT":
        name = attach.get("name", "")
        phone = attach.get("phone", "")
        text = f"{header_text}\n👤 {escape(name)}"
        if phone:
            text += f" — {escape(phone)}"
        return await sender.send(
            text,
            message_thread_id=message_thread_id,
            reply_to_message_id=reply_to_message_id,
            raise_bad_request=raise_bad_request,
        )

    log.info("Unknown attach type %s keys=%s, sending as info", atype, list(attach.keys()))
    return await sender.send(
        f"{header_text}\n<i>[вложение: {escape(atype or 'unknown')}]</i>",
        message_thread_id=message_thread_id,
        reply_to_message_id=reply_to_message_id,
        raise_bad_request=raise_bad_request,
    )


async def _handle_linked_message(
    link: dict,
    link_type: str,
    header_text: str,
    client: MaxClient,
    sender: Any,
    resolver: ContactResolver,
    *,
    source_chat_id: Any = None,
    message_thread_id: int | None = None,
    raise_bad_request: bool = False,
) -> int | None:
    inner = link.get("message") or link
    linked_message_id = _extract_linked_max_message_id(link)
    linked_chat_id = _extract_linked_max_chat_id(link, default=source_chat_id)
    fwd_sender_id = inner.get("sender") or link.get("sender")
    fwd_text = inner.get("text", "") or link.get("text", "")
    fwd_attaches = inner.get("attaches") or link.get("attaches") or []

    fwd_sender_label = ""
    if fwd_sender_id:
        fwd_sender_label = escape(await resolver.resolve_user(fwd_sender_id))

    if link_type == "FORWARD":
        prefix = "↩️ <b>Переслано</b>"
        if fwd_sender_label:
            prefix = f"↩️ <b>Переслано от {fwd_sender_label}</b>"
    else:
        prefix = "↩ <b>Ответ</b>"
        if fwd_sender_label:
            prefix = f"↩ <b>Ответ на {fwd_sender_label}</b>"

    full_header = f"{header_text}\n{prefix}"
    fwd_meaningful = [
        a
        for a in fwd_attaches
        if isinstance(a, dict) and a.get("_type") not in {"CONTROL", "WIDGET", "INLINE_KEYBOARD", None}
    ]

    first_message_id: int | None = None

    if fwd_meaningful:
        text_sent = False
        for index, attach in enumerate(fwd_meaningful):
            if index == 0 and fwd_text:
                cap = f"{full_header}\n{escape(fwd_text)}"
                text_sent = True
            else:
                cap = full_header
            result = await _send_attach(
                attach,
                client,
                sender,
                cap,
                chat_id=linked_chat_id,
                message_id=linked_message_id,
                message_thread_id=message_thread_id,
                raise_bad_request=raise_bad_request,
            )
            if first_message_id is None:
                first_message_id = _extract_message_id(result)

        if fwd_text and not text_sent:
            result = await sender.send(
                f"{full_header}\n{escape(fwd_text)}",
                message_thread_id=message_thread_id,
                raise_bad_request=raise_bad_request,
            )
            if first_message_id is None:
                first_message_id = _extract_message_id(result)
        return first_message_id

    if fwd_text:
        result = await sender.send(
            f"{full_header}\n{escape(fwd_text)}",
            message_thread_id=message_thread_id,
            raise_bad_request=raise_bad_request,
        )
        return _extract_message_id(result)

    result = await sender.send(
        f"{full_header}\n<i>[без содержимого]</i>",
        message_thread_id=message_thread_id,
        raise_bad_request=raise_bad_request,
    )
    return _extract_message_id(result)


def _human_size(n: int) -> str:
    for unit in ("Б", "КБ", "МБ", "ГБ"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "Б" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} ТБ"


def _is_missing_topic_error(exc: BadRequest) -> bool:
    text = str(exc).lower()
    return (
        "message thread" in text
        and ("not found" in text or "invalid" in text or "topic" in text)
    ) or ("topic" in text and ("not found" in text or "deleted" in text))


def _extract_message_id(result) -> int | None:
    if result is None:
        return None
    raw_message_id = getattr(result, "message_id", None)
    if raw_message_id is None and isinstance(result, dict):
        raw_message_id = result.get("message_id")
    if raw_message_id is None:
        return None
    try:
        return int(raw_message_id)
    except (TypeError, ValueError):
        return None


def _extract_linked_max_message_id(link: dict) -> str | None:
    inner = link.get("message") or {}
    for candidate in (
        inner.get("id"),
        inner.get("mid"),
        link.get("id"),
        link.get("mid"),
        link.get("messageId"),
    ):
        if candidate is not None and str(candidate):
            return str(candidate)
    return None


async def _resolve_reply_to_message_id(
    *,
    msg: MaxMessage,
    profile_id: str,
    message_store: MessageStore | None,
    relay_client: RelayClient | None,
) -> int | None:
    link = msg.link if isinstance(msg.link, dict) else {}
    if link.get("type") != "REPLY":
        return None

    linked_max_message_id = _extract_linked_max_message_id(link)
    if linked_max_message_id is None:
        return None

    if relay_client is not None:
        return await relay_client.lookup_message_mapping(
            profile_id=profile_id,
            max_chat_id=msg.chat_id,
            max_message_id=linked_max_message_id,
        )

    if message_store is None:
        return None

    mapping = message_store.get_by_max_message(
        profile_id=profile_id,
        max_chat_id=msg.chat_id,
        max_message_id=linked_max_message_id,
        direction=None,
    )
    if mapping is None:
        return None
    return mapping.tg_message_id


def _get_existing_max_mapping(
    message_store: MessageStore | None,
    *,
    profile_id: str,
    max_chat_id: Any,
    max_message_id: str,
):
    if message_store is None or not max_message_id:
        return None
    return message_store.get_by_max_message(
        profile_id=profile_id,
        max_chat_id=max_chat_id,
        max_message_id=max_message_id,
    )


def _store_message_mapping(
    message_store: MessageStore | None,
    *,
    profile_id: str,
    tg_chat_id: int | None,
    msg: MaxMessage,
    message_thread_id: int | None,
    tg_message_id: int | None,
) -> None:
    if message_store is None or tg_chat_id is None or tg_message_id is None or not msg.message_id:
        return
    message_store.upsert_mapping(
        profile_id=profile_id,
        tg_chat_id=tg_chat_id,
        max_chat_id=msg.chat_id,
        max_message_id=msg.message_id,
        tg_message_id=tg_message_id,
        message_thread_id=message_thread_id,
        direction="max_to_tg",
        source="max",
    )


def _resolve_tg_chat_id(sender: Any, topic_router: TopicRouter | None) -> int | None:
    router_chat_id = getattr(topic_router, "tg_chat_id", None)
    if router_chat_id is not None:
        try:
            return int(router_chat_id)
        except (TypeError, ValueError):
            pass

    sender_chat_id = getattr(sender, "chat_id", None)
    if sender_chat_id is None:
        return None
    try:
        return int(sender_chat_id)
    except (TypeError, ValueError):
        return None


async def _send_current_message_content(
    msg: MaxMessage,
    *,
    client: MaxClient,
    sender: Any,
    header_text: str,
    message_thread_id: int | None,
    reply_to_message_id: int | None,
    raise_bad_request: bool,
) -> int | None:
    meaningful_attaches = [
        a
        for a in msg.attaches
        if isinstance(a, dict) and a.get("_type") not in {"CONTROL", "WIDGET", "INLINE_KEYBOARD", None}
    ]

    first_message_id: int | None = None

    if meaningful_attaches:
        text_sent = False
        for index, attach in enumerate(meaningful_attaches):
            if index == 0 and msg.text:
                cap = f"{header_text}\n{escape(msg.text)}"
                text_sent = True
            else:
                cap = header_text
            result = await _send_attach(
                attach,
                client,
                sender,
                cap,
                chat_id=msg.chat_id,
                message_id=msg.message_id or None,
                message_thread_id=message_thread_id,
                reply_to_message_id=reply_to_message_id,
                raise_bad_request=raise_bad_request,
            )
            if first_message_id is None:
                first_message_id = _extract_message_id(result)

        if msg.text and not text_sent:
            result = await sender.send(
                f"{header_text}\n{escape(msg.text)}",
                message_thread_id=message_thread_id,
                reply_to_message_id=reply_to_message_id,
                raise_bad_request=raise_bad_request,
            )
            if first_message_id is None:
                first_message_id = _extract_message_id(result)
        return first_message_id

    body = escape(msg.text) if msg.text else "<i>[нетекстовое сообщение]</i>"
    result = await sender.send(
        f"{header_text}\n{body}",
        message_thread_id=message_thread_id,
        reply_to_message_id=reply_to_message_id,
        raise_bad_request=raise_bad_request,
    )
    return _extract_message_id(result)


async def forward_max_message(
    msg: MaxMessage,
    *,
    client: MaxClient,
    sender: Any,
    resolver: ContactResolver,
    profile_id: str = DEFAULT_PROFILE_ID,
    topic_router: TopicRouter | None = None,
    relay_client: RelayClient | None = None,
    message_store: MessageStore | None = None,
) -> None:
    log.info(
        "New message: chat=%s sender=%s is_self=%s text=%r attaches=%d",
        msg.chat_id,
        msg.sender_id,
        msg.is_self,
        (msg.text[:80] + "…") if len(msg.text) > 80 else msg.text,
        len(msg.attaches),
    )

    if msg.is_self:
        return

    existing_mapping = _get_existing_max_mapping(
        message_store,
        profile_id=profile_id,
        max_chat_id=msg.chat_id,
        max_message_id=msg.message_id,
    )
    if existing_mapping is not None:
        log.info(
            "Skipping duplicate Max message chat=%s message_id=%s existing_tg_message_id=%s",
            msg.chat_id,
            msg.message_id,
            existing_mapping.tg_message_id,
        )
        return

    sender_name = await resolver.resolve_user(msg.sender_id)
    is_dm = resolver.is_dm(msg.chat_id)
    chat_name = resolver.chat_name(msg.chat_id)
    sender_label = escape(sender_name)
    chat_label = escape(chat_name)
    header_text = _header(msg, sender_label, chat_label, is_dm)
    topic_name = sender_name if is_dm else chat_name
    raise_topic_errors = topic_router is not None
    operation_builder = RelayOperationBuilder() if relay_client is not None else None
    dispatch_sender = operation_builder if operation_builder is not None else sender

    native_reply_to_message_id = await _resolve_reply_to_message_id(
        msg=msg,
        profile_id=profile_id,
        message_store=message_store,
        relay_client=relay_client,
    )

    async def forward_to_telegram(message_thread_id: int | None) -> tuple[int | None, int | None]:
        link = msg.link if isinstance(msg.link, dict) else {}
        link_type = link.get("type") if isinstance(link, dict) else None
        mapping_operation_index: int | None = 0

        if link_type == "REPLY" and native_reply_to_message_id is None:
            quote_count_before = len(getattr(operation_builder, "operations", [])) if operation_builder is not None else 0
            await _handle_linked_message(
                link,
                link_type,
                header_text,
                client,
                dispatch_sender,
                resolver,
                source_chat_id=msg.chat_id,
                message_thread_id=message_thread_id,
                raise_bad_request=raise_topic_errors,
            )
            quote_count_after = len(getattr(operation_builder, "operations", [])) if operation_builder is not None else 0
            current_first_message_id = await _send_current_message_content(
                msg,
                client=client,
                sender=dispatch_sender,
                header_text=header_text,
                message_thread_id=message_thread_id,
                reply_to_message_id=None,
                raise_bad_request=raise_topic_errors,
            )
            if operation_builder is not None:
                mapping_operation_index = quote_count_after if quote_count_after > quote_count_before else 0
            log.info("Forwarded reply fallback with quoted context → TG")
            return current_first_message_id, mapping_operation_index

        if link_type == "FORWARD":
            forwarded_first_message_id = await _handle_linked_message(
                link,
                link_type,
                header_text,
                client,
                dispatch_sender,
                resolver,
                source_chat_id=msg.chat_id,
                message_thread_id=message_thread_id,
                raise_bad_request=raise_topic_errors,
            )
            if msg.text:
                await dispatch_sender.send(
                    f"{header_text}\n{escape(msg.text)}",
                    message_thread_id=message_thread_id,
                    raise_bad_request=raise_topic_errors,
                )
            log.info("Forwarded link type=%s → TG", link_type)
            return forwarded_first_message_id, 0

        current_first_message_id = await _send_current_message_content(
            msg,
            client=client,
            sender=dispatch_sender,
            header_text=header_text,
            message_thread_id=message_thread_id,
            reply_to_message_id=native_reply_to_message_id,
            raise_bad_request=raise_topic_errors,
        )
        if link_type == "REPLY" and native_reply_to_message_id is not None:
            log.info("Forwarded reply with native Telegram reply target=%s", native_reply_to_message_id)
        else:
            log.info("Forwarded message → TG")
        return current_first_message_id, 0

    if relay_client is not None:
        _current_first_message_id, mapping_operation_index = await forward_to_telegram(None)
        if operation_builder is None or operation_builder.is_empty:
            return
        await relay_client.send_batch(
            operation_builder.build_batch(
                msg.chat_id,
                topic_name,
                profile_id=profile_id,
                max_message_id=msg.message_id or None,
                reply_to_message_id=native_reply_to_message_id,
                mapping_operation_index=mapping_operation_index,
            ),
            operation_builder.attachments,
        )
        return

    if topic_router is None:
        current_first_message_id, _mapping_operation_index = await forward_to_telegram(None)
        tg_chat_id = _resolve_tg_chat_id(sender, topic_router)
        _store_message_mapping(
            message_store,
            profile_id=profile_id,
            tg_chat_id=tg_chat_id,
            msg=msg,
            message_thread_id=None,
            tg_message_id=current_first_message_id,
        )
        return

    thread_id = await topic_router.ensure_topic(msg.chat_id, topic_name)
    try:
        current_first_message_id, _mapping_operation_index = await forward_to_telegram(thread_id)
    except BadRequest as exc:
        if not _is_missing_topic_error(exc):
            raise
        log.warning(
            "Telegram topic thread=%s for Max chat %s looks stale, recreating",
            thread_id,
            msg.chat_id,
        )
        topic_router.forget_max_chat(msg.chat_id)
        new_thread_id = await topic_router.ensure_topic(msg.chat_id, topic_name)
        current_first_message_id, _mapping_operation_index = await forward_to_telegram(new_thread_id)
        thread_id = new_thread_id

    tg_chat_id = _resolve_tg_chat_id(sender, topic_router)
    _store_message_mapping(
        message_store,
        profile_id=profile_id,
        tg_chat_id=tg_chat_id,
        msg=msg,
        message_thread_id=thread_id,
        tg_message_id=current_first_message_id,
    )
