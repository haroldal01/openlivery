# Kapso Pro: hosted onboarding and CRM

One installation serves one agency. Each client has its own contacts, inbox,
opportunities, appointments, agents, WhatsApp lines and portal users. Agency
staff assign plans and record payments. Portal administrators configure
automations and connect WhatsApp; employees work their business's CRM and inbox.

## Configure the server

Set these variables in the API environment, never in browser build arguments:

```dotenv
KAPSO_API_KEY=<Kapso project API key>
KAPSO_WEBHOOK_SECRET=<secret for number webhooks>
KAPSO_PROJECT_ID=<Kapso project ID>
KAPSO_PROJECT_WEBHOOK_SECRET=<secret from the Platform webhook>
FRONTEND_URL=https://crm.example.com
FOLLOW_UP_SWEEP_SECONDS=15
COOKIE_SECURE=true
```

Use a Kapso Pro test project and its default Meta app. In Kapso, open
**Integrations → Webhooks → Platform webhooks → Add Webhook**. Set the URL to
`https://crm.example.com/api/public/kapso/project/webhook`, subscribe to
`whatsapp.phone_number.created`, and put the generated signing secret into
`KAPSO_PROJECT_WEBHOOK_SECRET`. Confirm the project ID matches the project that
issued `KAPSO_API_KEY`.

Generate a separate `KAPSO_WEBHOOK_SECRET` for the raw Meta webhooks registered
automatically on individual numbers. Store all credentials in the server's
secret store. For rotation, coordinate the new per-number secret with Kapso
and verify delivery before taking down the old configuration. Provide public
HTTPS through the reverse proxy and keep `ENCRYPTION_KEY` stable.

Use `alembic upgrade head` before starting the API locally. Docker runs it
on startup. Migration `0056_kapso_hosted_onboarding` adds nullable fields for
project, ownership, link expiry and delivery. It does not rewrite any lines or
change their billing. The message worker starts when the Kapso key is configured.

## Configure a business

1. Create the client, set its timezone to `America/Guatemala`, and create an
   active agent with a working AI provider and model.
2. Open **CRM → Automation** and enter verified hours, address, services and
   prices. Existing agent instructions, knowledge and handoff rules still apply.
3. Enable automatic leads to create an opportunity when a visitor writes.
   The bot can qualify it using the customer's stated needs.
4. Enable appointments; configure weekdays, opening/closing hours, slot duration
   and resources (for example, people, rooms or desks). Concurrent bookings
   cannot overlap for the same business and resource.
5. Create portal users before enabling the portal. Assign `admin` only to people
   who should configure the business; employees use `agent`.

The workspace shows at most 500 recent contacts/opportunities and 500 upcoming
appointments. The existing contact and inbox screens provide larger histories.

## Connect WhatsApp

### Use a number already registered in Kapso

In the agency panel, open the client's **CRM → WhatsApp → Use an existing
Kapso number** (also available when adding an API number under Channels).
The server lists numbers from the project configured by `KAPSO_API_KEY`.
Choose the number, select an answering agent of this client, optionally enter
an inbox name, then click **Link number**. Use the page controls if the project
has more than 100 numbers. Numbers assigned to another local client or a
direct Meta channel are excluded and cannot be imported.

This flow reuses the existing registration and Meta credentials in Kapso.
It does not run embedded signup, create a Kapso customer, move the remote
number, or change its funding. Each imported line pins its exact phone number
ID and Kapso customer (including project numbers without a customer), so a
portal refresh cannot select a sibling number. A change in remote ownership blocks sending and surfaces an association issue for agency review.
Only agency users can list or import project numbers; client portals can
verify their own lines.

Linking requires the server credentials above and a public HTTPS
`FRONTEND_URL`. It reconciles the existing signed Meta webhook and uses the
same inbox, agent, delivery and reminder pipeline. If webhook registration
fails, the line remains visible with its error: resolve it and use **Verify
connection**. Another application's Meta webhook is never replaced silently.
Review existing Kapso workflows before using the platform's agent to avoid
duplicate automatic replies. A disconnected number must first be restored
in Kapso; project numbers without a customer also reconnect there.

### Connect through hosted setup

From **Clients → Channels → WhatsApp API**, select **Connect my number**, an
answering agent, and either coexistence with the WhatsApp Business app or a
dedicated API number. Portal administrators can start the same flow in
**CRM → WhatsApp**. Operators can work the inbox with their existing permissions.

The business pays Meta directly under `customer_managed`. The business configures
its payment method in WhatsApp Manager. Nauvix does not change the funding of
registered lines. The Spanish Kapso-hosted page handles authorization with
Kapso's Meta app and does not provision a new number.

Nauvix reuses the Kapso customer matching the client's UUID. It stores the link
ID, expiry and encrypted URL for the current pending line. Reopen that line to
resume; if the link expired, generate another. Only a signed event for the
configured project and customer, or **Verify connection** using Kapso's
server-side setup status, can advance the setup. Both paths check the number's
server-side project/customer association before linking it. If the provider
returns multiple candidates or an existing assignment conflicts, review the
association in Kapso. Callback query parameters only restore the UI.

A confirmed line starts as **Connected · needs testing**. A delivery receipt
for an outbound inbox message makes it **Operational**. If Meta reports a
payment issue, check WhatsApp Manager and retry an authorized reply. If the
number is missing from the project, review its association or open a scoped
reconnection link on the same number. Legacy lines retain their existing
billing policies and funding display.

## Inbox, delivery and consent

Kapso posts signed raw Meta events to
`/api/public/kapso/channels/{channel_id}/webhook`. The API verifies the HMAC,
WABA and phone number, limits payloads to 2 MiB, and persists events before
acknowledgement. Replayed payloads and message IDs are deduplicated. The queue
reuses the existing message, attachment, reaction and delivery-status pipeline.

Taking a conversation into human mode pauses AI replies and bot reminders.
Employees answer in the existing inbox; returning to AI mode resumes automation.
Failed processing can be retried from **Events requiring review**. Interrupted
or ambiguous sends show **Check delivery**: inspect WhatsApp before sending
again. They are not automatically retried.

Record explicit WhatsApp consent and its evidence in the appointment form, or
let the bot ask separately and quote the customer's exact latest message.
An inquiry or appointment confirmation is not itself reminder consent.
Withdrawing consent stops future reminders and proactive Kapso follow-ups.

Inside the reply window, reminders use configured text. Outside it, they require
a currently approved `UTILITY` template. Configure its exact name, language and
body parameters, one value per line in template order. This form handles body
parameters; use a compatible template if header or button values are required.
Text and values support `{name}`, `{appointment}` and `{date}` in the business
timezone. The appointment list shows processing and delivery status.
Cancelled, expired, blocked and human-controlled conversations skip reminders.
Existing inactivity follow-ups stay within their permitted reply window;
approved-template follow-ups can use the existing template webhooks, with
recorded consent for Kapso sends.

## Manual plans and payments

Agency staff assign a name, `GTQ`/`USD` currency, start date, setup/monthly fees,
included outgoing messages, overage price, Kapso send cap and active-user cap.
Suspension stops messaging automation and Kapso sends. User caps prevent new
or reactivated users over the limit; they do not delete existing users.

Record payments with a unique reference and billing month. An identical repeated
reference is idempotent; conflicting details are rejected. Currency cannot
change after payments exist. No payment gateway or card charges are enabled.

Monthly charges and balances are estimates using the current plan and business
timezone. Changing the plan also changes prior estimates. The setup fee applies
in its starting month. Historical invoices are not frozen and tax invoices
are not issued. Billing counts accepted outgoing WhatsApp message IDs,
including human replies and templates. Failed/ambiguous attempts reserve send
quota conservatively; reservations are displayed separately. Reconcile Kapso,
Meta, hosting and AI costs against their invoices. Reported AI cost is in USD.

## Isolated acceptance

Use a disposable PostgreSQL database. The API fixtures recreate its tables.
From `apps/api`, with the dependencies installed:

```sh
TEST_DATABASE_URL=postgresql+psycopg://nauvix:nauvix@localhost:5432/nauvix_test \
  pytest -q tests/test_crm_kapso.py tests/test_whatsapp_cloud.py tests/test_portal_roles.py
```

Run `npm run build` from `apps/web` to validate the client UI. The Kapso tests
simulate two businesses and never call a real Kapso or Meta project. For a live
acceptance test, use an explicitly authorized test line and contact. Verify
both eligible onboarding modes, reception, a reply and its delivery receipt.

## Provider references

- [Customer onboarding](https://docs.kapso.ai/docs/platform/customer-guide)
- [Hosted setup links](https://docs.kapso.ai/docs/platform/setup-links/create-and-configure)
- [Connection detection](https://docs.kapso.ai/docs/platform/setup-links/detect-connection)
- [Kapso webhooks](https://docs.kapso.ai/docs/platform/webhooks/overview)
- [Meta message billing](https://docs.kapso.ai/docs/whatsapp/meta-message-billing)
