"""Hosted Kapso onboarding. Project credentials never leave the server."""
import asyncio
from datetime import datetime, timezone
from urllib.parse import quote, urlsplit

import httpx
from fastapi import HTTPException
from sqlalchemy import func, select

from ..config import get_settings
from ..models import Client, WhatsAppCloudChannel, now_utc
from ..security import decrypt_secret, encrypt_secret


def require_configured():
    settings = get_settings()
    if not settings.kapso_api_key or not settings.kapso_webhook_secret:
        raise HTTPException(409, "Configure KAPSO_API_KEY and KAPSO_WEBHOOK_SECRET on the server first")
    return settings


async def platform_request(method, path, **kwargs):
    settings = require_configured()
    try:
        async with httpx.AsyncClient(timeout=30) as http:
            response = await http.request(method, settings.kapso_base_url.rstrip('/') + '/platform/v1/' + path,
                headers={"X-API-Key": settings.kapso_api_key}, **kwargs)
    except httpx.HTTPError as exc:
        raise HTTPException(502, "Could not reach Kapso") from exc
    if response.status_code == 404:
        raise HTTPException(404, "Kapso resource not found")
    if response.is_error:
        # Provider error bodies can contain credentials or customer details.
        raise HTTPException(502, f"Kapso rejected the operation (HTTP {response.status_code})")
    try:
        return response.json()
    except ValueError as exc:
        raise HTTPException(502, "Kapso returned an invalid response") from exc


def hosted_settings():
    settings = require_configured()
    if not settings.kapso_project_id or not settings.kapso_project_webhook_secret:
        raise HTTPException(409, "Configure the Kapso project ID and project webhook secret on the server")
    origin = urlsplit(settings.frontend_url)
    if origin.scheme != "https" or not origin.hostname or origin.username or origin.path.rstrip("/") or origin.query or origin.fragment:
        raise HTTPException(409, "Kapso requires an HTTPS FRONTEND_URL origin")
    return settings


async def lock_client(db, client_id):
    # A blocking SQL row lock would stall the event loop while another request awaits Kapso.
    key = int.from_bytes(client_id.bytes[:8], "big", signed=True)
    for _ in range(600):
        if db.scalar(select(func.pg_try_advisory_xact_lock(key))):
            return
        await asyncio.sleep(0.1)
    raise HTTPException(503, "WhatsApp setup is busy; retry shortly")


def number_id(number):
    value = str(number.get("phone_number_id") or number.get("id") or "")
    return value if value.isascii() and value.isdigit() and len(value) <= 80 else ""


async def customer_numbers(customer_id):
    params = {"customer_id": customer_id, "per_page": 100}
    result = await platform_request("GET", "whatsapp/phone_numbers", params=params)
    numbers = list(result.get("data", []))
    for page in range(2, int((result.get("meta") or {}).get("total_pages") or 1) + 1):
        result = await platform_request("GET", "whatsapp/phone_numbers", params={**params, "page": page})
        numbers.extend(result.get("data", []))
    return [item for item in numbers if item.get("customer_id") == customer_id and number_id(item)]


async def ensure_customer(db, client):
    if not client.kapso_customer_id:
        result = await platform_request("GET", "customers", params={"external_customer_id": str(client.id)})
        matches = [item for item in result.get("data", []) if item.get("external_customer_id") == str(client.id)]
        if len(matches) > 1:
            raise HTTPException(409, "Multiple Kapso customers match this business; reconcile them before setup")
        customer = matches[0] if matches else (await platform_request("POST", "customers", json={"customer": {
            "name": client.name, "external_customer_id": str(client.id)}}))["data"]
        if not customer.get("id") or customer.get("external_customer_id") != str(client.id):
            raise HTTPException(502, "Kapso did not confirm the customer association")
        client.kapso_customer_id = customer["id"]
        db.flush()
    return client.kapso_customer_id


async def setup_link(db, client, channel, return_path, connection_type):
    settings = hosted_settings()
    if channel.kapso_project_id and channel.kapso_project_id != settings.kapso_project_id:
        raise HTTPException(409, "This line belongs to another Kapso project")
    if channel.phone_number_id and (not channel.kapso_project_id or channel.kapso_issue != "association"):
        raise HTTPException(409, "Review this line in its existing Kapso project")
    if channel.kapso_setup_url_encrypted and channel.kapso_setup_expires_at > now_utc() and channel.kapso_issue != "setup_failed":
        if channel.kapso_connection_type != connection_type and not channel.phone_number_id:
            raise HTTPException(409, "Resume the current setup or wait for it to expire before changing connection type")
        return {"url": decrypt_secret(channel.kapso_setup_url_encrypted), "expires_at": channel.kapso_setup_expires_at.astimezone(timezone.utc),
                "channel_id": channel.id}
    if db.scalar(select(WhatsAppCloudChannel.id).where(
        WhatsAppCloudChannel.client_id == client.id, WhatsAppCloudChannel.id != channel.id,
        WhatsAppCloudChannel.kapso_setup_url_encrypted.is_not(None), WhatsAppCloudChannel.kapso_setup_expires_at > now_utc(),
        WhatsAppCloudChannel.kapso_issue.is_distinct_from("setup_failed"),
    ).limit(1)):
        raise HTTPException(409, "Resume the existing Kapso setup before opening another link")
    customer_id = await ensure_customer(db, client)
    channel.kapso_project_id = settings.kapso_project_id
    channel.kapso_customer_id = customer_id
    channel.kapso_connection_type = ("coexistence" if channel.coexistence else "dedicated") if channel.phone_number_id else connection_type
    if channel.kapso_setup_known_numbers is None:
        channel.kapso_setup_known_numbers = [number_id(item) for item in await customer_numbers(customer_id)]

    origin = settings.frontend_url.rstrip("/")
    if return_path.startswith("/portal/") and client.portal_domain and client.portal_domain_verified:
        origin = "https://" + client.portal_domain
    callback = f"{origin}{return_path}?kapso_line={channel.id}"
    options = {
        "meta_billing_mode": "customer_managed", "language": "es", "provision_phone_number": False,
        "allowed_connection_types": [channel.kapso_connection_type],
        "success_redirect_url": callback + "&kapso_return=success",
        "failure_redirect_url": callback + "&kapso_return=failure",
    }
    if channel.phone_number_id:
        digits = "".join(character for character in channel.phone_number or "" if character.isascii() and character.isdigit())
        if not digits:
            raise HTTPException(409, "Review the number's association in Kapso")
        options["reconnect_phone_number"] = "+" + digits
    path = f"customers/{quote(customer_id, safe='')}/setup_links"
    result = await platform_request("POST", path, json={"setup_link": options})
    data = result["data"]
    try:
        url = urlsplit(data["url"])
        expiry = datetime.fromisoformat(data["expires_at"].replace("Z", "+00:00"))
        if (url.scheme != "https" or url.hostname not in {"setup.kapso.ai", "app.kapso.ai", "setup.kapso.com", "app.kapso.com"}
                or url.username or url.password or expiry <= now_utc() or not data["id"]
                or data.get("meta_billing_mode", "customer_managed") != "customer_managed"):
            raise ValueError("Invalid setup link")
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(502, "Kapso returned an invalid setup link") from exc
    channel.kapso_setup_link_id = data["id"]
    channel.kapso_setup_expires_at = expiry
    channel.kapso_setup_url_encrypted = encrypt_secret(data["url"])
    if not channel.phone_number_id:
        channel.kapso_issue = None
    db.commit()
    return {"url": data["url"], "expires_at": expiry.astimezone(timezone.utc), "channel_id": channel.id}


async def ensure_number_webhook(channel, identifier):
    settings = require_configured()
    callback = settings.frontend_url.rstrip("/") + f"/api/public/kapso/channels/{channel.id}/webhook"
    if not callback.startswith("https://"):
        raise HTTPException(409, "Kapso webhooks require a public HTTPS FRONTEND_URL")
    path = f"whatsapp/phone_numbers/{identifier}/webhooks"
    webhooks = (await platform_request("GET", path)).get("data", [])
    if any(item.get("kind") == "meta" and item.get("url") != callback for item in webhooks):
        raise HTTPException(409, "This number already forwards Meta events to another application")
    webhook = next((item for item in webhooks if item.get("kind") == "meta" and item.get("url") == callback), None)
    config = {"active": True, "secret_key": settings.kapso_webhook_secret}
    if webhook is None:
        webhook = (await platform_request("POST", path, json={"whatsapp_webhook": {
            **config, "url": callback, "kind": "meta"}}))["data"]
    elif not channel.kapso_project_id or not webhook.get("active", True):
        await platform_request("PATCH", f"{path}/{quote(webhook['id'], safe='')}", json={"whatsapp_webhook": config})
    return webhook["id"]


async def confirm_hosted_line(db, channel, identifier=None):
    settings = hosted_settings()
    if channel.kapso_project_id != settings.kapso_project_id:
        channel.kapso_issue = "association"
        db.commit()
        return channel
    identifier = identifier or channel.phone_number_id
    if not identifier:
        path = f"customers/{quote(channel.kapso_customer_id, safe='')}/setup_links"
        result = await platform_request("GET", path)
        link = next((item for item in result.get("data", []) if item.get("id") == channel.kapso_setup_link_id), None)
        if link and (link.get("whatsapp_setup_status") == "failed" or link.get("status") == "revoked"):
            channel.kapso_issue = "setup_failed"
            db.commit()
        elif link and link.get("status") == "expired":
            channel.kapso_setup_expires_at = now_utc()
            db.commit()
        if not link or link.get("whatsapp_setup_status") != "completed":
            return channel
        candidates = await customer_numbers(channel.kapso_customer_id)
        known = set(channel.kapso_setup_known_numbers or ())
        assigned = set(db.scalars(select(WhatsAppCloudChannel.phone_number_id).where(WhatsAppCloudChannel.phone_number_id != "")))
        candidates = [number_id(item) for item in candidates if number_id(item) not in known | assigned
                      and bool(item.get("is_coexistence")) == (channel.kapso_connection_type == "coexistence")]
        if len(candidates) != 1:
            if len(candidates) > 1:
                channel.kapso_issue = "association"
                db.commit()
            return channel
        identifier = candidates[0]
    try:
        number = (await platform_request("GET", f"whatsapp/phone_numbers/{identifier}"))["data"]
    except HTTPException as exc:
        if exc.status_code != 404:
            raise
        channel.kapso_issue = "association" if channel.phone_number_id else "meta"
        db.commit()
        return channel
    if (number_id(number) != identifier or number.get("customer_id") != channel.kapso_customer_id
            or (number.get("project_id") and number["project_id"] != channel.kapso_project_id)
            or (channel.phone_number_id and channel.phone_number_id != identifier)
            or (not channel.phone_number_id and identifier in (channel.kapso_setup_known_numbers or ()))
            or bool(number.get("is_coexistence")) != (channel.kapso_connection_type == "coexistence")):
        channel.kapso_issue = "association"
        db.commit()
        return channel
    duplicate = db.scalar(select(WhatsAppCloudChannel.id).where(
        WhatsAppCloudChannel.phone_number_id == identifier, WhatsAppCloudChannel.id != channel.id))
    if duplicate:
        raise HTTPException(409, "This number is already assigned; review the association in Kapso")
    if number.get("status") != "CONNECTED" or not number.get("inbound_processing_enabled", True) or not number.get("business_account_id"):
        channel.kapso_issue = "meta"
        db.commit()
        return channel
    channel.kapso_webhook_id = await ensure_number_webhook(channel, identifier)
    channel.phone_number_id = identifier
    channel.phone_number = number.get("display_phone_number")
    channel.waba_id = number["business_account_id"]
    channel.display_name = number.get("verified_name") or number.get("display_name")
    channel.coexistence = bool(number.get("is_coexistence"))
    channel.encrypted_access_token = encrypt_secret("kapso:" + identifier)
    channel.status = "connected"
    channel.last_error = None
    channel.last_connected_at = channel.last_connected_at or now_utc()
    channel.kapso_setup_url_encrypted = None
    if channel.kapso_issue != "billing":
        channel.kapso_issue = None
    db.commit()
    return channel


async def refresh_channel(db, channel):
    if channel.kapso_project_id:
        await lock_client(db, channel.client_id)
        db.refresh(channel)
        return await confirm_hosted_line(db, channel)
    client = db.get(Client, channel.client_id)
    if channel.phone_number_id:
        try:
            detail = (await platform_request("GET", f"whatsapp/phone_numbers/{channel.phone_number_id}"))["data"]
        except HTTPException as exc:
            if exc.status_code != 404:
                raise
            channel.kapso_issue = "association"
            db.commit()
            return channel
        expected = (channel.coexistence_sync or {}).get("kapso_import_customer_id", client.kapso_customer_id)
        if number_id(detail) != channel.phone_number_id or detail.get("customer_id") != expected:
            channel.kapso_issue = "association"
            db.commit()
            return channel
        channel.kapso_issue = None
        numbers = [detail]
    else:
        if not client.kapso_customer_id:
            raise HTTPException(409, "Create a WhatsApp setup link first")
        params = {"customer_id": client.kapso_customer_id, "per_page": 100}
        result = await platform_request("GET", "whatsapp/phone_numbers", params=params)
        numbers = [number for number in result.get("data", []) if number.get("customer_id") == client.kapso_customer_id]
    if not numbers:
        channel.status = "disconnected"
        db.commit()
        return channel
    if len(numbers) != 1:
        raise HTTPException(409, "Choose the phone number returned by the setup link")
    number = numbers[0]
    number_id = str(number.get("phone_number_id") or number["id"])
    if not number_id.isdigit():
        raise HTTPException(502, "Kapso returned an invalid phone number ID")
    duplicate = db.scalar(select(WhatsAppCloudChannel.id).where(
        WhatsAppCloudChannel.phone_number_id == number_id, WhatsAppCloudChannel.id != channel.id))
    if duplicate:
        raise HTTPException(409, "This number already belongs to another line")
    if channel.phone_number_id != number_id:
        channel.kapso_webhook_id = None
    channel.phone_number_id = number_id
    channel.waba_id = number.get("business_account_id")
    channel.phone_number = number.get("display_phone_number")
    channel.display_name = number.get("verified_name") or number.get("display_name")
    channel.coexistence = bool(number.get("is_coexistence"))
    channel.quality_rating = number.get("quality_rating")
    channel.messaging_limit = str(number.get("whatsapp_business_manager_messaging_limit") or "") or None
    connected = number.get("status") == "CONNECTED" and number.get("inbound_processing_enabled", True)
    # Messaging is enabled only after the signed webhook is reconciled.
    channel.status = "disconnected"
    # An encrypted routing marker reuses the Graph client without duplicating
    # the project key in customer rows or sending it through the browser.
    channel.encrypted_access_token = encrypt_secret("kapso:" + number_id)
    channel.updated_at = now_utc()
    channel.last_error = None
    if connected:
        channel.kapso_webhook_id = await ensure_number_webhook(channel, number_id)
        channel.status = "connected"
        channel.last_connected_at = now_utc()
    db.commit()
    if channel.waba_id:
        try:
            funding = (await platform_request("GET", f"whatsapp/accounts/{quote(channel.waba_id, safe='')}/funding"))["data"]
            snapshot = {"status": funding.get("status", "unknown"), "reason": funding.get("reason"),
                "paid_messages_paused": (funding.get("paid_messages") or {}).get("paused"),
                "last_checked_at": funding.get("last_checked_at")}
        except HTTPException:
            snapshot = {"status": "unknown"}
        channel.coexistence_sync = {**(channel.coexistence_sync or {}), "kapso_funding": snapshot}
        db.commit()
    return channel
