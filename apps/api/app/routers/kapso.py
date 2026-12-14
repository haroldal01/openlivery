"""Agency and business-owner access to hosted WhatsApp onboarding."""
import hashlib
import hmac
import json
import uuid
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError

from ..config import get_settings
from ..database import get_db
from ..deps import get_current_user
from ..models import Agent, Client, KapsoWebhookEvent, WhatsAppCloudChannel, new_uuid, now_utc
from ..portal_permissions import CHANNELS_MANAGE
from ..services import kapso
from .portal import _portal_client, require_permission
from .whatsapp_cloud import _client_agent, _public_channel, agency_channels_admin

router = APIRouter(tags=["Kapso"])
public_router = APIRouter(prefix="/public/kapso", tags=["Kapso public"])


class SetupIn(BaseModel):
    agent_id: uuid.UUID
    channel_id: uuid.UUID | None = None
    label: str = Field(default="", max_length=80)
    connection_type: Literal["coexistence", "dedicated"] = "coexistence"


class ImportIn(BaseModel):
    phone_number_id: str = Field(pattern=r"^[0-9]{1,80}$")
    agent_id: uuid.UUID
    label: str = Field(default="", max_length=80)


def agency_client(client_id: uuid.UUID, db=Depends(get_db), user=Depends(get_current_user)):
    client = db.scalar(select(Client).where(Client.id == client_id, Client.agency_id == user.agency_id))
    if not client:
        raise HTTPException(404, "Client not found")
    return client


@router.get("/clients/{client_id}/kapso/phone-numbers", dependencies=[Depends(agency_channels_admin)])
async def agency_numbers(page: int = Query(default=1, ge=1), client=Depends(agency_client), db=Depends(get_db)):
    result = await kapso.platform_request("GET", "whatsapp/phone_numbers", params={"page": page, "per_page": 100})
    assigned = {line.phone_number_id: line for line in db.scalars(select(WhatsAppCloudChannel)
        .where(WhatsAppCloudChannel.phone_number_id != "")).all()}
    other_customers = set(db.scalars(select(Client.kapso_customer_id).where(
        Client.id != client.id, Client.kapso_customer_id.is_not(None))))
    numbers = []
    for number in result.get("data", []):
        identifier = str(number.get("phone_number_id") or number.get("id") or "")
        if not identifier.isascii() or not identifier.isdigit() or len(identifier) > 80 or number.get("customer_id") in other_customers:
            continue
        line = assigned.get(identifier)
        if line and (line.client_id != client.id or line.agency_id != client.agency_id or line.provider != "kapso"):
            continue
        # Return display fields only, never provider credentials or raw payloads.
        numbers.append({"phone_number_id": identifier, "display_phone_number": number.get("display_phone_number"),
            "display_name": number.get("verified_name") or number.get("display_name") or number.get("name"),
            "status": number.get("status"), "linked": bool(line)})
    pages = int((result.get("meta") or {}).get("total_pages") or 1)
    return {"data": numbers, "next_page": page + 1 if page < pages else None}


@router.post("/clients/{client_id}/kapso/import", dependencies=[Depends(agency_channels_admin)])
async def agency_import(payload: ImportIn, client=Depends(agency_client), db=Depends(get_db), user=Depends(get_current_user)):
    settings = kapso.require_configured()
    if not settings.frontend_url.startswith("https://"):
        raise HTTPException(409, "Kapso webhooks require a public HTTPS FRONTEND_URL")
    if not client.is_active:
        raise HTTPException(409, "The business is inactive")
    agent = _client_agent(db, user, client.id, payload.agent_id)
    number = (await kapso.platform_request("GET", f"whatsapp/phone_numbers/{payload.phone_number_id}"))["data"]
    if str(number.get("phone_number_id") or number.get("id")) != payload.phone_number_id:
        raise HTTPException(502, "Kapso returned a different phone number")
    if number.get("customer_id") and db.scalar(select(Client.id).where(
        Client.kapso_customer_id == number["customer_id"], Client.id != client.id,
    )):
        raise HTTPException(409, "This Kapso customer belongs to another business")
    channel = db.scalar(select(WhatsAppCloudChannel).where(WhatsAppCloudChannel.phone_number_id == payload.phone_number_id))
    if channel:
        if channel.client_id != client.id or channel.agency_id != user.agency_id or channel.provider != "kapso":
            raise HTTPException(409, "This number already belongs to another line")
        raise HTTPException(409, "This number is already linked. Verify the existing line")
    # Project numbers can share a Kapso customer while belonging to different local businesses.
    channel = WhatsAppCloudChannel(agency_id=user.agency_id, client_id=client.id, agent_id=agent.id,
        provider="kapso", phone_number_id=payload.phone_number_id, label=payload.label or None,
        coexistence_sync={"kapso_import_customer_id": number.get("customer_id")})
    db.add(channel)
    try:
        # Save the stable line ID before registering a remote webhook. A failed
        # provider call can then be retried without leaving an orphan callback.
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, "This number was just linked; refresh the list before retrying") from exc
    try:
        await kapso.refresh_channel(db, channel)
    except HTTPException as exc:
        channel.status = "error"
        channel.last_error = str(exc.detail)
        db.commit()
        raise
    return _public_channel(channel)


async def create_setup(db, client, payload, return_path):
    kapso.hosted_settings()
    await kapso.lock_client(db, client.id)
    db.refresh(client)
    if not client.is_active:
        raise HTTPException(409, "The business is inactive")
    agent = db.scalar(select(Agent).where(Agent.id == payload.agent_id, Agent.client_id == client.id,
        Agent.agency_id == client.agency_id, Agent.deleted_at.is_(None)))
    if not agent:
        raise HTTPException(422, "Choose an agent of this business")
    owned = select(WhatsAppCloudChannel).where(
        WhatsAppCloudChannel.client_id == client.id, WhatsAppCloudChannel.provider == "kapso")
    if payload.channel_id:
        channel = db.scalar(owned.where(WhatsAppCloudChannel.id == payload.channel_id))
        if not channel:
            raise HTTPException(404, "Kapso line not found")
    else:
        channel = db.scalar(owned.where(WhatsAppCloudChannel.phone_number_id == "",
            WhatsAppCloudChannel.kapso_project_id.is_not(None)).order_by(WhatsAppCloudChannel.created_at).limit(1))
    if not channel:
        channel = WhatsAppCloudChannel(agency_id=client.agency_id, client_id=client.id,
            agent_id=agent.id, provider="kapso", label=payload.label or None)
        db.add(channel)
        db.flush()
    return await kapso.setup_link(db, client, channel, return_path, payload.connection_type)


@router.post("/clients/{client_id}/kapso/setup-link", dependencies=[Depends(agency_channels_admin)])
async def agency_setup(payload: SetupIn, response: Response, client=Depends(agency_client), db=Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    return await create_setup(db, client, payload, f"/clients/{client.id}/channels/whatsapp-cloud")


@router.post("/portal/{slug}/kapso/setup-link", dependencies=[Depends(require_permission(CHANNELS_MANAGE))])
async def portal_setup(slug: str, payload: SetupIn, response: Response, client=Depends(_portal_client), db=Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    return await create_setup(db, client, payload, f"/portal/{slug}/crm")


async def refresh_owned(db, client, channel_id):
    channel = db.scalar(select(WhatsAppCloudChannel).where(WhatsAppCloudChannel.id == channel_id,
        WhatsAppCloudChannel.client_id == client.id, WhatsAppCloudChannel.provider == "kapso"))
    if not channel:
        raise HTTPException(404, "Kapso line not found")
    await kapso.refresh_channel(db, channel)
    return _public_channel(channel)


@router.post("/clients/{client_id}/kapso/channels/{channel_id}/refresh", dependencies=[Depends(agency_channels_admin)])
async def agency_refresh(channel_id: uuid.UUID, client=Depends(agency_client), db=Depends(get_db)):
    return await refresh_owned(db, client, channel_id)


@router.post("/portal/{slug}/kapso/channels/{channel_id}/refresh", dependencies=[Depends(require_permission(CHANNELS_MANAGE))])
async def portal_refresh(channel_id: uuid.UUID, client=Depends(_portal_client), db=Depends(get_db)):
    return await refresh_owned(db, client, channel_id)


async def signed_body(request: Request, secret: str):
    if not secret:
        raise HTTPException(503, "Kapso webhooks are not configured")
    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw) > 2 * 1024 * 1024:
            raise HTTPException(413, "Webhook too large")
    expected = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    signature = request.headers.get("x-webhook-signature", "")
    if not signature.isascii() or not hmac.compare_digest(signature, expected):
        raise HTTPException(401, "Invalid webhook signature")
    try:
        return raw, json.loads(raw)
    except ValueError as exc:
        raise HTTPException(400, "Invalid JSON") from exc


@public_router.post("/project/webhook")
async def project_webhook(request: Request, db=Depends(get_db)):
    settings = kapso.hosted_settings()
    _, payload = await signed_body(request, settings.kapso_project_webhook_secret)
    if request.headers.get("x-webhook-event") != "whatsapp.phone_number.created":
        return {"status": "ignored"}
    if not isinstance(payload, dict) or not isinstance(payload.get("project"), dict) or not isinstance(payload.get("customer"), dict):
        raise HTTPException(422, "Invalid Kapso project event")
    if payload["project"].get("id") != settings.kapso_project_id:
        raise HTTPException(403, "Webhook does not match the configured project")
    customer_id = payload["customer"].get("id")
    identifier = kapso.number_id({"phone_number_id": payload.get("phone_number_id")})
    if not isinstance(customer_id, str) or not customer_id or not identifier:
        raise HTTPException(422, "Missing Kapso customer or number ID")
    client = db.scalar(select(Client).where(Client.kapso_customer_id == customer_id, Client.is_active.is_(True)))
    if not client:
        return {"status": "ignored"}
    owned = select(WhatsAppCloudChannel).where(WhatsAppCloudChannel.client_id == client.id,
        WhatsAppCloudChannel.kapso_project_id == settings.kapso_project_id, WhatsAppCloudChannel.kapso_customer_id == customer_id)
    channel = db.scalar(owned.where(WhatsAppCloudChannel.phone_number_id == identifier))
    if channel and channel.kapso_issue != "association":
        return {"status": "accepted"}
    if not channel:
        channel = db.scalar(owned.where(WhatsAppCloudChannel.phone_number_id == "",
            WhatsAppCloudChannel.kapso_setup_link_id.is_not(None)).limit(1))
    if channel:
        key = hashlib.sha256(f"setup:{channel.kapso_setup_link_id}:{identifier}".encode()).hexdigest()
        db.execute(insert(KapsoWebhookEvent).values(id=new_uuid(), channel_id=channel.id, event_key=key,
            payload={"phone_number_id": identifier, "setup_link_id": channel.kapso_setup_link_id}, state="setup_due",
            attempts=0, available_at=now_utc(), created_at=now_utc()).on_conflict_do_nothing(constraint="uq_kapso_event"))
        db.commit()
    return {"status": "accepted" if channel else "ignored"}


@public_router.post("/channels/{channel_id}/webhook")
async def webhook(channel_id: uuid.UUID, request: Request, db=Depends(get_db)):
    settings = get_settings()
    raw, payload = await signed_body(request, settings.kapso_webhook_secret)
    channel = db.get(WhatsAppCloudChannel, channel_id)
    if not channel or channel.provider != "kapso":
        raise HTTPException(404, "Kapso line not found")
    if channel.kapso_project_id and (channel.kapso_project_id != settings.kapso_project_id
            or not channel.phone_number_id or not channel.kapso_webhook_id):
        raise HTTPException(503, "Kapso line is not verified")
    if not isinstance(payload, dict) or not isinstance(payload.get("entry"), list):
        raise HTTPException(422, "Expected a raw Meta webhook")
    # Phone-number webhooks are bound to exactly one line. Never use the
    # legacy Meta sibling routing for a Kapso customer.
    for entry in payload["entry"]:
        if not isinstance(entry, dict) or not isinstance(entry.get("changes"), list):
            raise HTTPException(422, "Invalid webhook entry")
        if channel.waba_id and str(entry.get("id") or "") != channel.waba_id:
            raise HTTPException(403, "Webhook account does not match this line")
        for change in entry.get("changes", []):
            if not isinstance(change, dict) or not isinstance(change.get("value"), dict):
                raise HTTPException(422, "Invalid webhook change")
            value = change["value"]
            metadata = value.get("metadata") or {}
            if not isinstance(metadata, dict):
                raise HTTPException(422, "Invalid webhook metadata")
            for collection in ("messages", "statuses", "contacts"):
                items = value.get(collection, [])
                if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
                    raise HTTPException(422, "Invalid webhook collection")
            number = metadata.get("phone_number_id")
            if change.get("field") == "messages" and number != channel.phone_number_id:
                raise HTTPException(403, "Webhook number does not match this line")
    db.execute(insert(KapsoWebhookEvent).values(id=new_uuid(), channel_id=channel.id,
        event_key=hashlib.sha256(raw).hexdigest(), payload=payload, state="pending", attempts=0,
        available_at=now_utc(), created_at=now_utc()).on_conflict_do_nothing(constraint="uq_kapso_event"))
    db.commit()
    return {"status": "accepted"}
