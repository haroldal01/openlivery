"""Thin client for the WhatsApp Business Cloud API (Meta Graph API).

Each channel brings its own Meta app credentials; the access token is decrypted
by the caller and never logged. Errors surface as HTTPException with safe
messages (Meta's error detail, never the credentials).
"""

import httpx
from urllib.parse import urlsplit
from fastapi import HTTPException
from sqlalchemy import update

from ..config import get_settings
from ..database import new_session
from ..models import WhatsAppCloudChannel
from .whatsapp_identity import recipient_fields

MAX_MEDIA_BYTES = 20 * 1024 * 1024
# Hard limit of the Cloud API for a text message body.
MAX_TEXT_LENGTH = 4096
GRAPH_TIMEOUT = 30
META_BILLING_ERROR = "131042"


def graph_url(path: str) -> str:
    return f"{get_settings().meta_graph_base_url.rstrip('/')}/{path.lstrip('/')}"


def graph_error(response: httpx.Response) -> str:
    try:
        message = response.json().get("error", {}).get("message")
    except (ValueError, AttributeError):
        message = None
    if not isinstance(message, str):
        return f"Meta API returned status {response.status_code}"
    for secret in (get_settings().kapso_api_key, get_settings().kapso_webhook_secret, get_settings().kapso_project_webhook_secret):
        if secret:
            message = message.replace(secret, "[redacted]")
    return message


async def graph_request(method: str, url: str, access_token: str, **kwargs) -> httpx.Response:
    headers = {"Authorization": f"Bearer {access_token}"}
    kapso_send = False
    if access_token.startswith("kapso:"):
        settings = get_settings()
        if not settings.kapso_api_key:
            raise HTTPException(409, "Kapso is not configured")
        graph_root = settings.meta_graph_base_url.rstrip('/') + '/'
        if url.startswith(graph_root):
            url = settings.kapso_base_url.rstrip('/') + '/meta/whatsapp/v24.0/' + url[len(graph_root):]
        elif (urlsplit(url).scheme != "https"
                or urlsplit(url).netloc != urlsplit(settings.kapso_base_url).netloc):
            raise HTTPException(502, "Unexpected Kapso media host")
        headers = {"X-API-Key": settings.kapso_api_key}
        payload = kwargs.get("json") or {}
        if method == "POST" and urlsplit(url).path.endswith("/messages") and payload.get("type") not in (None, "reaction"):
            from .crm import reserve_kapso_message
            reserve_kapso_message(access_token.removeprefix("kapso:"))
            kapso_send = True
    try:
        async with httpx.AsyncClient(timeout=GRAPH_TIMEOUT) as client:
            response = await client.request(method, url, headers=headers, **kwargs)
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail="Could not reach the Meta API.") from exc
    if kapso_send and response.is_error:
        try:
            error = response.json().get("error") or {}
        except (ValueError, AttributeError):
            error = {}
        if isinstance(error, dict) and str(error.get("code")) == META_BILLING_ERROR:
            with new_session() as db:
                db.execute(update(WhatsAppCloudChannel).where(
                    WhatsAppCloudChannel.provider == "kapso",
                    WhatsAppCloudChannel.phone_number_id == access_token.removeprefix("kapso:"),
                    WhatsAppCloudChannel.kapso_project_id == settings.kapso_project_id,
                ).values(kapso_issue="billing", kapso_delivery_at=None))
                db.commit()
            raise HTTPException(409, "Meta rejected the payment method; review billing in WhatsApp Manager")
    return response


async def verify_phone_number(access_token: str, phone_number_id: str) -> dict:
    """Validate the credentials and return the number's public profile."""
    response = await graph_request(
        "GET",
        graph_url(f"{phone_number_id}?fields=display_phone_number,verified_name"),
        access_token,
    )
    if response.status_code >= 400:
        raise HTTPException(status_code=502, detail=f"Credential check failed: {graph_error(response)}")
    try:
        return response.json()
    except ValueError as exc:
        raise HTTPException(status_code=502, detail="Invalid response from the Meta API.") from exc


async def send_text(
    access_token: str, phone_number_id: str, to: str, body: str, context_message_id: str | None = None
) -> str | None:
    """Send a text message; returns the outbound message id (wamid).

    ``context_message_id`` makes it a quoted reply (the swipe-to-reply look)
    on the referenced message."""
    payload = {
        "messaging_product": "whatsapp",
        **recipient_fields(to),
        "type": "text",
        "text": {"body": body[:MAX_TEXT_LENGTH]},
    }
    if context_message_id:
        payload["context"] = {"message_id": context_message_id}
    response = await graph_request("POST", graph_url(f"{phone_number_id}/messages"), access_token, json=payload)
    if response.status_code >= 400:
        raise HTTPException(status_code=502, detail=f"WhatsApp could not send the message: {graph_error(response)}")
    try:
        messages = response.json().get("messages") or []
        return messages[0].get("id") if messages else None
    except ValueError:
        return None


async def send_reaction(access_token: str, phone_number_id: str, to: str, message_id: str, emoji: str) -> None:
    """React with an emoji to a message; an empty emoji removes the reaction.
    Raises on failure so the caller decides whether the gesture matters."""
    payload = {
        "messaging_product": "whatsapp",
        **recipient_fields(to),
        "type": "reaction",
        "reaction": {"message_id": message_id, "emoji": emoji},
    }
    response = await graph_request("POST", graph_url(f"{phone_number_id}/messages"), access_token, json=payload)
    if response.status_code >= 400:
        raise HTTPException(status_code=502, detail=f"WhatsApp could not send the reaction: {graph_error(response)}")


async def mark_read(access_token: str, phone_number_id: str, message_id: str) -> None:
    """Mark the conversation as read up to ``message_id`` (blue ticks) without
    the typing indicator. Best-effort, like the fused variant below."""
    payload = {
        "messaging_product": "whatsapp",
        "status": "read",
        "message_id": message_id,
    }
    try:
        await graph_request("POST", graph_url(f"{phone_number_id}/messages"), access_token, json=payload)
    except HTTPException:
        pass


async def mark_read_with_typing(access_token: str, phone_number_id: str, message_id: str) -> None:
    """Mark the conversation as read up to ``message_id`` (blue ticks) and show
    the typing indicator while the reply is being generated. Meta dismisses the
    indicator when a message is sent, or after ~25 seconds. Best-effort: the
    reply must never depend on this call."""
    payload = {
        "messaging_product": "whatsapp",
        "status": "read",
        "message_id": message_id,
        "typing_indicator": {"type": "text"},
    }
    try:
        await graph_request("POST", graph_url(f"{phone_number_id}/messages"), access_token, json=payload)
    except HTTPException:
        pass


async def upload_media(access_token: str, phone_number_id: str, data: bytes, mime: str, filename: str) -> str:
    """Upload a media file to Meta and return its media id (required before
    sending any outbound media message)."""
    response = await graph_request(
        "POST",
        graph_url(f"{phone_number_id}/media"),
        access_token,
        data={"messaging_product": "whatsapp", "type": mime},
        files={"file": (filename, data, mime)},
    )
    if response.status_code >= 400:
        raise HTTPException(status_code=502, detail=f"WhatsApp could not upload the file: {graph_error(response)}")
    try:
        media_id = response.json().get("id")
    except ValueError:
        media_id = None
    if not media_id:
        raise HTTPException(status_code=502, detail="Invalid media upload response from the Meta API.")
    return media_id


async def send_media(
    access_token: str,
    phone_number_id: str,
    to: str,
    kind: str,
    media_id: str,
    caption: str = "",
    filename: str | None = None,
) -> str | None:
    """Send an image/audio/document message; returns the outbound message id."""
    media_object: dict = {"id": media_id}
    if caption and kind in {"image", "video", "document"}:
        media_object["caption"] = caption[:1024]
    if filename and kind == "document":
        media_object["filename"] = filename
    payload = {"messaging_product": "whatsapp", **recipient_fields(to), "type": kind, kind: media_object}
    response = await graph_request("POST", graph_url(f"{phone_number_id}/messages"), access_token, json=payload)
    if response.status_code >= 400:
        raise HTTPException(status_code=502, detail=f"WhatsApp could not send the file: {graph_error(response)}")
    try:
        messages = response.json().get("messages") or []
        return messages[0].get("id") if messages else None
    except ValueError:
        return None


async def fetch_media(access_token: str, media_id: str) -> tuple[bytes, str]:
    """Download an inbound media file: resolve the short-lived URL, then fetch
    it with the same token. Returns (data, mime_type)."""
    params = {"phone_number_id": access_token.removeprefix("kapso:")} if access_token.startswith("kapso:") else {}
    lookup = await graph_request("GET", graph_url(media_id), access_token, params=params)
    if lookup.status_code >= 400:
        raise HTTPException(status_code=502, detail=f"Could not resolve the media file: {graph_error(lookup)}")
    try:
        info = lookup.json()
        url = info["download_url"] if access_token.startswith("kapso:") else info["url"]
        mime = info.get("mime_type") or "application/octet-stream"
    except (ValueError, KeyError) as exc:
        raise HTTPException(status_code=502, detail="Invalid media response from the Meta API.") from exc
    download = await graph_request("GET", url, access_token)
    if download.status_code >= 400 or len(download.content) > MAX_MEDIA_BYTES:
        raise HTTPException(status_code=502, detail="Could not download the media file.")
    return download.content, mime


# The names these had before they were public. Kept for one release.
_graph_url = graph_url
_graph_error = graph_error
_graph_request = graph_request
