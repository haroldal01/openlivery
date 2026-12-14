"""Regression checks for the customer-facing Kapso CRM path."""
import asyncio
import hashlib
import hmac
import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from unittest.mock import AsyncMock

import pytest
import httpx
from fastapi import HTTPException
from sqlalchemy import func, select

from conftest import TestingSession
from test_whatsapp_cloud import _setup_channel, _webhook_payload
from test_portal_roles import _open_portal, _person, _sign_in
from app.config import get_settings
from app.models import Appointment, Client, Contact, Conversation, KapsoWebhookEvent, Message, Opportunity, WhatsAppCloudChannel, now_utc
from app.schemas_crm import AppointmentIn
from app.security import decrypt_secret, encrypt_secret
from app.services import crm, kapso, kapso_worker, whatsapp_cloud, whatsapp_inbound, whatsapp_templates
from app.services.ai import Completion


def configure(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "kapso_api_key", "server-only-key")
    monkeypatch.setattr(settings, "kapso_webhook_secret", "signed-events-secret")
    monkeypatch.setattr(settings, "frontend_url", "https://crm.example.com")
    monkeypatch.setattr(settings, "kapso_project_id", "pilot-project")
    monkeypatch.setattr(settings, "kapso_project_webhook_secret", "fake-project-secret")


def test_customer_managed_setup_and_isolated_delivery(authenticated_client, monkeypatch, caplog):
    client = authenticated_client
    first, first_agent, old_line = _setup_channel(client)
    second, second_agent, _ = _setup_channel(client, phone_number_id="222")
    configure(monkeypatch)
    with TestingSession() as db:
        legacy = db.get(WhatsAppCloudChannel, uuid.UUID(old_line["id"]))
        legacy.status = "connected"
        db.commit()
    customers, links, numbers, webhooks = {}, {}, {}, {}
    created = []

    async def platform(method, path, **kwargs):
        if path == "customers" and method == "GET":
            return {"data": list(customers.values())}
        if path == "customers":
            payload = kwargs["json"]["customer"]
            external_id = payload["external_customer_id"]
            assert external_id in (first["id"], second["id"])
            assert external_id not in customers
            await asyncio.sleep(0.03)
            customers[external_id] = {"id": f"kapso-{external_id}", **payload}
            if external_id == first["id"]:
                raise HTTPException(502, "Simulated timeout after the customer was stored")
            return {"data": customers[external_id]}
        if path.endswith("/setup_links"):
            customer_id = path.split("/")[1]
            if method == "GET":
                return {"data": links.get(customer_id, [])}
            options = kwargs["json"]["setup_link"]
            expected_type = "coexistence" if customer_id == f"kapso-{first['id']}" else "dedicated"
            assert options["allowed_connection_types"] == [expected_type]
            assert options["meta_billing_mode"] == "customer_managed"
            assert options["language"] == "es" and not options["provision_phone_number"]
            assert options["success_redirect_url"].startswith("https://crm.example.com/")
            assert options["success_redirect_url"].endswith("&kapso_return=success")
            assert options["failure_redirect_url"].endswith("&kapso_return=failure")
            link_id = f"link-{len(created) + 1}"
            created.append(link_id)
            link = {"id": link_id, "url": f"https://setup.kapso.ai/s/private-{link_id}",
                    "expires_at": (now_utc() + timedelta(days=30)).isoformat(),
                    "status": "active", "whatsapp_setup_status": "pending"}
            links.setdefault(customer_id, []).insert(0, link)
            return {"data": link}
        if path == "whatsapp/phone_numbers":
            customer_id = kwargs["params"]["customer_id"]
            return {"data": [number for number in numbers.values() if number["customer_id"] == customer_id]}
        if path.endswith("/webhooks"):
            identifier = path.split("/")[2]
            if method == "GET":
                return {"data": [webhooks[identifier]] if identifier in webhooks else []}
            options = kwargs["json"]["whatsapp_webhook"]
            assert options["kind"] == "meta" and options["secret_key"] == "signed-events-secret"
            assert identifier not in webhooks
            webhooks[identifier] = {"id": f"webhook-{identifier}", **options}
            return {"data": webhooks[identifier]}
        if path.startswith("whatsapp/phone_numbers/") and method == "GET":
            identifier = path.split("/")[-1]
            if identifier not in numbers:
                raise HTTPException(404, "Kapso resource not found")
            return {"data": numbers[identifier]}
        raise AssertionError((method, path))

    monkeypatch.setattr(kapso, "platform_request", platform)
    first_base, second_base = (f"/api/clients/{item['id']}/kapso" for item in (first, second))
    request = {"agent_id": first_agent["id"], "connection_type": "coexistence"}
    assert client.post(first_base + "/setup-link", json=request).status_code == 502
    with ThreadPoolExecutor(max_workers=2) as executor:
        responses = list(executor.map(lambda _: client.post(first_base + "/setup-link", json=request), range(2)))
    assert [response.status_code for response in responses] == [200, 200]
    assert responses[0].json() == responses[1].json()
    assert len(created) == len(customers) == 1
    line_id = responses[0].json()["channel_id"]
    assert responses[0].headers["cache-control"] == "no-store"
    with TestingSession() as db:
        line = db.get(WhatsAppCloudChannel, uuid.UUID(line_id))
        assert line.kapso_setup_url_encrypted and "private-" not in line.kapso_setup_url_encrypted
        line.kapso_setup_expires_at = now_utc() - timedelta(seconds=1)
        db.commit()
    assert client.get(f"/api/whatsapp-cloud/channels/{line_id}").json()["kapso_setup_expired"] is True
    renewed = client.post(first_base + "/setup-link", json=request)
    assert renewed.status_code == 200 and renewed.json()["channel_id"] == line_id
    assert renewed.json()["url"] != responses[0].json()["url"]
    assert len(created) == 2 and len(customers) == 1
    setup = client.post(second_base + "/setup-link", json={"agent_id": second_agent["id"], "connection_type": "dedicated"})
    assert setup.status_code == 200, setup.text
    other_line_id = setup.json()["channel_id"]
    verify = first_base + f"/channels/{line_id}/refresh"
    # The redirect's inputs do not confirm ownership or select a number.
    assert client.post(verify, json={"phone_number_id": "602"}).json()["phone_number_id"] == ""
    def project_event(business, number_id, project="pilot-project", secret=b"fake-project-secret"):
        raw = json.dumps({"phone_number_id": number_id, "project": {"id": project},
                          "customer": {"id": customers[business["id"]]["id"]}}).encode()
        return client.post("/api/public/kapso/project/webhook", content=raw, headers={
            "x-webhook-event": "whatsapp.phone_number.created",
            "x-webhook-signature": hmac.new(secret, raw, hashlib.sha256).hexdigest(),
        })
    assert project_event(first, "601", secret=b"bad-secret").status_code == 401
    assert project_event(first, "601", project="another-project").status_code == 403
    assert project_event(first, "601").status_code == 200
    assert project_event(first, "601").status_code == 200
    with TestingSession() as db:
        assert db.scalar(select(func.count(KapsoWebhookEvent.id))) == 1
        asyncio.run(kapso_worker.run_due(db))
        assert db.get(WhatsAppCloudChannel, uuid.UUID(line_id)).kapso_issue == "meta"
    for business, identifier, coexistence in ((first, "601", True), (second, "602", False)):
        number = {"phone_number_id": identifier, "customer_id": customers[business["id"]]["id"],
                  "business_account_id": f"waba-{identifier}", "display_phone_number": f"+12025550{identifier}",
                  "status": "CONNECTED", "is_coexistence": coexistence, "project_id": "pilot-project"}
        numbers[identifier] = number
        links[number["customer_id"]][0]["whatsapp_setup_status"] = "completed"
    assert project_event(first, "601").status_code == 200
    assert project_event(first, "601").status_code == 200
    with TestingSession() as db:
        event = db.scalar(select(KapsoWebhookEvent))
        event.available_at = now_utc()
        db.commit()
        asyncio.run(kapso_worker.run_due(db))
        assert event.state == "done"
    second_verified = client.post(second_base + f"/channels/{other_line_id}/refresh")
    assert second_verified.json()["phone_number_id"] == "602"
    assert len(webhooks) == 2
    verified = client.post(verify).json()
    assert verified["phone_number_id"] == "601" and verified["waba_id"] == "waba-601"
    assert verified["status"] == "connected" and verified["kapso_delivery_at"] is None
    assert "private-link" not in json.dumps(verified) and "server-only-key" not in json.dumps(verified)
    with TestingSession() as db:
        assert db.get(WhatsAppCloudChannel, uuid.UUID(old_line["id"])).status == "connected"

    def line_event(channel_id, number, *, messages=(), statuses=()):
        payload = _webhook_payload(list(messages), phone_number_id=number)
        payload["entry"][0]["id"] = f"waba-{number}"
        payload["entry"][0]["changes"][0]["value"]["statuses"] = list(statuses)
        raw = json.dumps(payload).encode()
        return client.post(f"/api/public/kapso/channels/{channel_id}/webhook", content=raw, headers={
            "x-webhook-signature": hmac.new(b"signed-events-secret", raw, hashlib.sha256).hexdigest()})
    for channel_id, number in ((line_id, "601"), (other_line_id, "602")):
        message = {"id": f"in-{number}", "type": "text", "from": "12025550101", "text": {"body": "Fictional inquiry"}}
        assert line_event(channel_id, number, messages=[message]).status_code == 200
        assert line_event(channel_id, number, messages=[message]).status_code == 200
    monkeypatch.setattr(kapso_worker, "reply_delay_seconds", lambda _: 0)
    with TestingSession() as db:
        asyncio.run(kapso_worker.run_due(db, limit=1))
        # Put all due intakes before reply phases and switch the resulting threads to human.
        db.query(KapsoWebhookEvent).filter(KapsoWebhookEvent.state == "reply_due").update(
            {"available_at": now_utc() + timedelta(hours=1)})
        db.commit()
        asyncio.run(kapso_worker.run_due(db, limit=1))
        threads = {str(row.client_id): row for row in db.scalars(select(Conversation))}
        assert set(threads) == {first["id"], second["id"]}
        assert db.scalar(select(func.count(Message.id))) == 2
        for thread in threads.values():
            thread.mode = "human"
        db.commit()
        first_thread, second_thread = (str(threads[item["id"]].id) for item in (first, second))

    sends = []
    http_client_type = httpx.AsyncClient
    def fake_send(request):
        sends.append(request)
        assert request.headers["X-API-Key"] == "server-only-key"
        assert request.url.path.endswith("/601/messages")
        if len(sends) == 3:
            return httpx.Response(400, json={"error": {"code": 131042, "message": "Payment issue"}})
        return httpx.Response(200, json={"messages": [{"id": "out-601" if len(sends) == 1 else "billing-601"}]})
    monkeypatch.setattr(whatsapp_cloud.httpx, "AsyncClient", lambda **kwargs: http_client_type(transport=httpx.MockTransport(fake_send), **kwargs))
    _person(client, first, "owner@cedar.example.com")
    _person(client, first, "operator@cedar.example.com")
    _open_portal(client, first)
    _sign_in(client, first, "operator@cedar.example.com")
    portal = f"/api/portal/{first['portal_slug']}"
    assert client.post(portal + "/kapso/setup-link", json=request).status_code == 403
    assert client.post(portal + f"/kapso/channels/{line_id}/refresh").status_code == 403
    assert client.post(portal + f"/conversations/{second_thread}/reply", json={"content": "Reply"}).status_code == 404
    reply_url = portal + f"/conversations/{first_thread}/reply"
    assert client.post(reply_url, json={"content": "Reply", "phone_number_id": "602"}).status_code == 200
    receipt = {"id": "out-601", "status": "delivered"}
    assert line_event(other_line_id, "602", statuses=[receipt]).status_code == 200
    assert line_event(line_id, "601", statuses=[receipt]).status_code == 200
    with TestingSession() as db:
        asyncio.run(kapso_worker.run_due(db))
        assert db.get(WhatsAppCloudChannel, uuid.UUID(line_id)).kapso_delivery_at
        assert db.get(WhatsAppCloudChannel, uuid.UUID(other_line_id)).kapso_delivery_at is None
        assert db.scalar(select(Message).where(Message.external_message_id == "out-601")).delivery_status == "delivered"
    assert client.post(reply_url, json={"content": "Second reply"}).status_code == 200
    failure = {"id": "billing-601", "status": "failed", "errors": [{"code": 131042}]}
    assert line_event(line_id, "601", statuses=[failure]).status_code == 200
    with TestingSession() as db:
        asyncio.run(kapso_worker.run_due(db))
        assert db.scalar(select(Message).where(Message.external_message_id == "billing-601")).delivery_status == "failed"
        assert db.get(WhatsAppCloudChannel, uuid.UUID(line_id)).kapso_issue == "billing"
    assert client.post(reply_url, json={"content": "Third reply"}).status_code == 409
    assert client.post(verify).json()["kapso_issue"] == "billing"
    del numbers["601"]
    missing = client.post(verify).json()
    assert missing["kapso_issue"] == "association" and missing["phone_number_id"] == "601"
    assert "private-link" not in caplog.text and "server-only-key" not in caplog.text


@pytest.mark.parametrize("status", ["connected", "disconnected"])
def test_import_rejects_an_already_linked_kapso_number(authenticated_client, monkeypatch, status):
    client = authenticated_client
    business, agent, _ = _setup_channel(client)
    configure(monkeypatch)

    async def refresh(db, line):
        line.status = status
        db.commit()

    refresh_mock = AsyncMock(side_effect=refresh)
    monkeypatch.setattr(kapso, "refresh_channel", refresh_mock)
    monkeypatch.setattr(kapso, "platform_request", AsyncMock(return_value={"data": {
        "phone_number_id": "333", "customer_id": "kapso-existing-customer",
    }}))

    route = f"/api/clients/{business['id']}/kapso/import"
    payload = {"agent_id": agent["id"], "phone_number_id": "333", "label": "Original inbox"}
    first = client.post(route, json=payload)
    assert first.status_code == 200, first.text
    repeated = client.post(route, json={**payload, "label": "Replacement inbox"})
    assert repeated.status_code == 409
    refresh_mock.assert_awaited_once()
    with TestingSession() as db:
        line = db.scalars(select(WhatsAppCloudChannel).where(WhatsAppCloudChannel.phone_number_id == "333")).one()
        assert str(line.id) == first.json()["id"]
        assert line.label == "Original inbox" and line.status == status


def test_signed_webhook_lead_reply_deduplication_and_handoff(authenticated_client, monkeypatch):
    client = authenticated_client
    customer, agent, channel = _setup_channel(client)
    _, _, other_channel = _setup_channel(client, phone_number_id="222")
    configure(monkeypatch)
    with TestingSession() as db:
        business = db.get(Client, uuid.UUID(customer["id"]))
        business.crm_settings = {"auto_leads": True}
        line = db.get(WhatsAppCloudChannel, uuid.UUID(channel["id"]))
        line.provider, line.status = "kapso", "connected"
        line.encrypted_access_token = encrypt_secret("kapso:111")
        second_line = db.get(WhatsAppCloudChannel, uuid.UUID(other_channel["id"]))
        second_line.provider, second_line.status = "kapso", "connected"
        db.commit()
    monkeypatch.setattr(whatsapp_inbound, "run_completion", AsyncMock(return_value=Completion("Welcome")))
    send = AsyncMock(return_value="outbound-1")
    monkeypatch.setattr(kapso_worker, "send_channel_message", send)
    monkeypatch.setattr(whatsapp_inbound, "_signal_read_and_typing", AsyncMock())
    monkeypatch.setattr(kapso_worker, "reply_delay_seconds", lambda agent: 0)
    payload = _webhook_payload([{"id": "inbound-1", "type": "text", "from": "50253094054", "text": {"body": "I need flowers"}}])
    raw = json.dumps(payload).encode()
    headers = {"x-webhook-signature": hmac.new(b"signed-events-secret", raw, hashlib.sha256).hexdigest()}
    url = f"/api/public/kapso/channels/{channel['id']}/webhook"
    assert client.post(url, content=raw).status_code == 401
    other_url = f"/api/public/kapso/channels/{other_channel['id']}/webhook"
    assert client.post(other_url, content=raw, headers=headers).status_code == 403
    assert client.post(url, content=raw, headers=headers).status_code == 200
    assert client.post(url, content=raw, headers=headers).status_code == 200
    with TestingSession() as db:
        assert db.scalar(select(func.count(KapsoWebhookEvent.id))) == 1
        for _ in range(3):
            asyncio.run(kapso_worker.run_due(db))
        assert db.scalar(select(func.count(Message.id))) == 2
        assert db.scalars(select(Opportunity.client_id)).all() == [uuid.UUID(customer["id"])]
        conversation = db.scalar(select(Conversation))
        assert str(conversation.client_id) == customer["id"]
        conversation.mode = "human"
        db.commit()
    assert send.await_count == 1
    payload["entry"][0]["changes"][0]["value"]["messages"][0]["id"] = "inbound-2"
    raw = json.dumps(payload).encode()
    headers["x-webhook-signature"] = hmac.new(b"signed-events-secret", raw, hashlib.sha256).hexdigest()
    assert client.post(url, content=raw, headers=headers).status_code == 200
    with TestingSession() as db:
        for _ in range(3):
            asyncio.run(kapso_worker.run_due(db))
        assert db.scalar(select(func.count(Message.id))) == 3
    assert send.await_count == 1
    payload["entry"][0]["changes"][0]["value"]["metadata"]["phone_number_id"] = "999"
    raw = json.dumps(payload).encode()
    headers["x-webhook-signature"] = hmac.new(b"signed-events-secret", raw, hashlib.sha256).hexdigest()
    assert client.post(url, content=raw, headers=headers).status_code == 403
    raw = json.dumps({"entry": [None]}).encode()
    headers["x-webhook-signature"] = hmac.new(b"signed-events-secret", raw, hashlib.sha256).hexdigest()
    assert client.post(url, content=raw, headers=headers).status_code == 422


def test_booking_serializes_conflicts_and_checks_tenant_and_consent(authenticated_client):
    client = authenticated_client
    customer, agent, channel = _setup_channel(client)
    other = client.post("/api/clients", json={"name": "Other business"}).json()
    with TestingSession() as db:
        business = db.get(Client, uuid.UUID(customer["id"]))
        business.timezone = "America/Guatemala"
        business.crm_settings = {"appointments_enabled": True, "weekdays": list(range(7)), "resources": ["Desk"]}
        first = Contact(client_id=business.id, name="First", phone="50253094054")
        second = Contact(client_id=business.id, name="Second", phone="50255551111")
        stranger = Contact(client_id=uuid.UUID(other["id"]), name="Another business")
        db.add_all([first, second, stranger]); db.commit()
        ids = [first.id, second.id]
        stranger_id = stranger.id
    base = f"/api/clients/{customer['id']}/crm"
    day = (now_utc() + timedelta(days=2)).date().isoformat()
    slots = client.get(base + f"/slots?day={day}&resource=Desk").json()
    assert slots
    start = slots[0]["starts_at"]
    bad = {"title": "Consultation", "contact_id": str(stranger_id), "resource": "Desk", "starts_at": start}
    assert client.post(base + "/appointments", json=bad).status_code == 404
    bad["contact_id"] = str(ids[0]); bad["reminder"] = True
    assert client.post(base + "/appointments", json=bad).status_code == 422
    def reserve(contact_id):
        with TestingSession() as db:
            business = db.get(Client, uuid.UUID(customer["id"]))
            try:
                row = crm.book(db, business, AppointmentIn(title="Consultation", contact_id=contact_id,
                    resource="Desk", starts_at=start))
                db.commit()
                return str(row.id)
            except HTTPException as exc:
                return exc.status_code
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(reserve, ids))
    assert sum(value == 409 for value in results) == 1
    with TestingSession() as db:
        assert db.scalar(select(func.count(Appointment.id))) == 1


def test_manual_billing_quota_and_reminder_consent(authenticated_client, monkeypatch):
    client = authenticated_client
    customer, agent, channel = _setup_channel(client)
    base = f"/api/clients/{customer['id']}"
    period = now_utc().strftime("%Y-%m")
    response = client.put(base + "/billing", json={"plan_name": "Pilot", "monthly_cents": 50000,
        "setup_cents": 10000, "included_messages": 1, "overage_cents": 25, "message_limit": 1, "max_users": 1})
    assert response.status_code == 200, response.text
    assert response.json()["due_cents"] == 60000
    assert client.post(base + "/billing/payments", json={"amount_cents": 60000, "period": period, "reference": "Bank transfer"}).status_code == 201
    assert client.post(base + "/billing/payments", json={"amount_cents": 60000, "period": period, "reference": "Bank transfer"}).status_code == 201
    assert client.post(base + "/billing/payments", json={"amount_cents": 1, "period": period, "reference": "Bank transfer"}).status_code == 409
    assert len(client.get(base + "/billing").json()["payments"]) == 1
    assert client.get(base + "/billing").json()["balance_cents"] == 0
    with TestingSession() as db:
        line = db.get(WhatsAppCloudChannel, uuid.UUID(channel["id"]))
        line.provider, line.status = "kapso", "connected"
        business = db.get(Client, uuid.UUID(customer["id"]))
        business.crm_settings = {"reminder_text": "Your appointment"}
        contact = Contact(client_id=business.id, name="Visitor", phone="50253094054")
        db.add(contact); db.flush()
        conversation = Conversation(client_id=business.id, agency_id=business.agency_id, agent_id=uuid.UUID(agent["id"]),
            contact_id=contact.id, channel="whatsapp_cloud", whatsapp_cloud_channel_id=line.id,
            external_chat_id=contact.phone, mode="ai")
        db.add(conversation); db.flush()
        row = Appointment(client_id=business.id, contact_id=contact.id, conversation_id=conversation.id,
            title="Appointment", resource="General", starts_at=now_utc() + timedelta(hours=2), ends_at=now_utc() + timedelta(hours=3),
            reminder_due_at=now_utc() - timedelta(seconds=1), reminder_status="pending")
        db.add(row); db.commit()
        asyncio.run(crm.run_reminders(db))
        assert row.reminder_status == "skipped"
    crm.reserve_kapso_message("111")
    with pytest.raises(HTTPException) as error:
        crm.reserve_kapso_message("111")
    assert error.value.status_code == 409


def test_consent_tool_and_closed_window_reminder(authenticated_client, monkeypatch):
    customer, agent, channel = _setup_channel(authenticated_client)
    template = whatsapp_templates.normalize({"name": "appointment_reminder", "language": "es",
        "category": "UTILITY", "status": "APPROVED", "components": [{"type": "BODY", "text": "Reminder for {{1}}."}]})
    monkeypatch.setattr(whatsapp_templates, "list_templates", AsyncMock(return_value=[template]))
    send = AsyncMock(return_value="wamid.reminder")
    monkeypatch.setattr(whatsapp_templates, "send_template", send)
    with TestingSession() as db:
        business = db.get(Client, uuid.UUID(customer["id"]))
        business.crm_settings = {"appointments_enabled": True, "reminder_text": "Inside window only",
            "reminder_template": "appointment_reminder", "reminder_parameters": ["{name}"]}
        line = db.get(WhatsAppCloudChannel, uuid.UUID(channel["id"]))
        line.provider, line.status = "kapso", "connected"
        line.encrypted_access_token = encrypt_secret("kapso:111")
        contact = Contact(client_id=business.id, name="Visitor", phone="50253094054")
        db.add(contact); db.flush()
        conversation = Conversation(client_id=business.id, agency_id=business.agency_id, agent_id=uuid.UUID(agent["id"]),
            contact_id=contact.id, channel="whatsapp_cloud", whatsapp_cloud_channel_id=line.id,
            external_chat_id=contact.phone, mode="ai")
        db.add(conversation); db.flush()
        visitor = Message(conversation_id=conversation.id, role="user", sender_type="visitor",
            content="Yes, send me WhatsApp reminders.", created_at=now_utc() - timedelta(hours=25))
        db.add(visitor); db.commit()
        consent = next(spec for spec in crm.build_crm_specs(db, business, conversation) if spec.name == "record_whatsapp_consent")
        assert consent.handler({"consent": True, "quote": "Invented agreement"})[1] is True
        assert not contact.whatsapp_opt_in_at
        assert consent.handler({"consent": True, "quote": visitor.content})[1] is False
        assert contact.whatsapp_opt_in_at
        row = Appointment(client_id=business.id, contact_id=contact.id, conversation_id=conversation.id,
            title="Appointment", resource="General", starts_at=now_utc() + timedelta(hours=2), ends_at=now_utc() + timedelta(hours=3),
            reminder_due_at=now_utc() - timedelta(seconds=1), reminder_status="pending")
        db.add(row); db.commit()
        asyncio.run(crm.run_reminders(db))
        assert row.reminder_status == "sent"
        assert row.reminder_due_at > now_utc()
        assert db.get(Message, row.reminder_message_id).external_message_id == "wamid.reminder"
        assert send.await_args.kwargs["components"][0]["parameters"][0]["text"] == "Visitor"
        conversation.mode = "human"; db.commit()
        assert consent.handler({"consent": False, "quote": visitor.content})[1] is True


def test_portal_employee_scope_and_owner_controls(authenticated_client, monkeypatch):
    client = authenticated_client
    customer, agent, channel = _setup_channel(client)
    other = client.post("/api/clients", json={"name": "Another business"}).json()
    stranger = client.post(f"/api/clients/{other['id']}/crm/opportunities", json={"title": "Private sale"}).json()
    assert client.post(f"/api/clients/{customer['id']}/portal-users", json={"name": "Employee", "email": "employee@example.com", "password": "secure-portal", "role": "agent"}).status_code == 201
    assert client.patch(f"/api/clients/{customer['id']}/portal", json={"portal_enabled": True}).status_code == 200
    base = f"/api/portal/{customer['portal_slug']}"
    assert client.post(base + "/login", json={"email": "employee@example.com", "password": "secure-portal"}).status_code == 200
    assert client.get(base + "/crm").status_code == 200
    assert client.patch(base + f"/crm/opportunities/{stranger['id']}", json={"stage": "won"}).status_code == 404
    assert client.put(base + "/crm/settings", json={"auto_leads": True}).status_code == 403
    configure(monkeypatch)
    assert client.post(base + "/kapso/setup-link", json={"agent_id": agent["id"]}).status_code == 403
    # Existing authenticated sessions cannot reopen an inactive business.
    client.patch(f"/api/clients/{customer['id']}", json={"is_active": False})
    assert client.get(base + "/crm").status_code == 401


def test_kapso_media_uses_signed_download_and_blocks_other_hosts(authenticated_client, monkeypatch):
    configure(monkeypatch)
    requests = []
    async def request(method, url, token, **kwargs):
        requests.append((url, kwargs))
        return httpx.Response(200, json={"download_url": "https://api.kapso.ai/meta/whatsapp/media_download?token=signed",
            "url": "https://lookaside.fbsbx.com/private", "mime_type": "image/png"}) if len(requests) == 1 else httpx.Response(200, content=b"image")
    real_request = whatsapp_cloud.graph_request
    monkeypatch.setattr(whatsapp_cloud, "graph_request", request)
    assert asyncio.run(whatsapp_cloud.fetch_media("kapso:111", "media-1")) == (b"image", "image/png")
    assert requests[0][1]["params"] == {"phone_number_id": "111"}
    assert requests[1][0].startswith("https://api.kapso.ai/")
    with pytest.raises(HTTPException):
        asyncio.run(real_request("GET", "https://attacker.example.com/file", "kapso:111"))
    with pytest.raises(HTTPException):
        asyncio.run(real_request("GET", "http://api.kapso.ai/file", "kapso:111"))
    _, agent, channel = _setup_channel(authenticated_client)
    assert authenticated_client.put("/api/whatsapp-cloud/channels/" + channel["id"],
        json={"agent_id": agent["id"], "access_token": "kapso:111"}).status_code == 422


def test_parallel_workers_claim_a_recovered_reply_once(authenticated_client, monkeypatch):
    customer, agent, channel = _setup_channel(authenticated_client)
    entered, release = Event(), Event()
    async def accept(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return "wamid.once"
    send = AsyncMock(side_effect=accept)
    monkeypatch.setattr(kapso_worker, "send_channel_message", send)
    with TestingSession() as db:
        conversation = Conversation(client_id=uuid.UUID(customer["id"]),
            agency_id=db.get(Client, uuid.UUID(customer["id"])).agency_id,
            agent_id=uuid.UUID(agent["id"]), channel="whatsapp_cloud", whatsapp_cloud_channel_id=uuid.UUID(channel["id"]),
            external_chat_id="50253094054", mode="ai")
        db.add(conversation); db.flush()
        message = Message(conversation_id=conversation.id, role="assistant", sender_type="ai", content="Welcome")
        db.add(message); db.flush()
        rows = [KapsoWebhookEvent(channel_id=uuid.UUID(channel["id"]), event_key=str(uuid.uuid4()),
            payload={"messages": [str(message.id)]}, state="send_due") for _ in range(2)]
        db.add_all(rows); db.commit()
        ids = [row.id for row in rows]
        message_id = message.id
    def deliver(identifier):
        with TestingSession() as db:
            asyncio.run(kapso_worker.deliver(db, db.get(KapsoWebhookEvent, identifier)))
    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(deliver, ids[0])
        try:
            assert entered.wait(5)
            executor.submit(deliver, ids[1]).result(timeout=5)
        finally:
            release.set()
        first.result(timeout=5)
    assert send.await_count == 1
    with TestingSession() as db:
        assert db.get(Message, message_id).external_message_id == "wamid.once"
