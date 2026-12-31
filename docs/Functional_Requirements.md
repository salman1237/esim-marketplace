# Functional Requirements - Real-time Support Chat
**Read when:** building a feature. Every FR maps to one `feature_list.json`
item. **Web ships first** (A-F below); mobile (G) is built after, against
beta, from the separate `Triptel-flutter` repo.

## A. Backend - data & transport
- **FR-C101 Message rich-content columns.** Migration: `SupportMessage` gets
  `message_type` (enum, default `TEXT`), `shared_order_id`
  (FK orders, SET NULL), `shared_product_id` (FK products, SET NULL).
- **FR-C102 WS connection manager.** `app/services/ws_manager.py`: register/
  unregister a socket per ticket, per the staff queue channel; broadcast
  helpers. Pure in-process, no persistence (see Rules.md).
- **FR-C103 Ticket WebSocket endpoint.** `WS /api/v1/ws/support/tickets/{id}`,
  `?token=` auth, same ownership check as `support.py`'s REST endpoints.
  Pushes `message`/`typing`/`ticket_status` events; accepts an inbound
  `typing` event from the client.
- **FR-C104 Staff queue WebSocket endpoint.** `WS /api/v1/ws/support/queue`,
  staff-only. Pushes `ticket_updated` whenever any ticket changes.
- **FR-C105 Broadcast on send.** `support_svc.post_message` (and ticket
  creation) pushes to both the ticket channel and the queue channel after a
  successful commit - the REST response is unchanged, this is additive.
- **FR-C106 Share an order or a package in a message.** Extend
  `POST /support/tickets/{id}/messages` (and ticket creation) with optional
  `shared_order_id`/`shared_product_id`; ownership-checked per Rules.md;
  serializer returns a summary block for each.
- **FR-C107 Author avatar in the serializer.** `serialize_message` includes
  `author_avatar_url` from `User.avatar_url`.

## B. Frontend (web) - the chat widget
- **FR-C201 Floating chat button.** Global, every page except auth pages.
  Unread-count badge. Opens the slide-over panel.
- **FR-C202 Slide-over panel - ticket list / new ticket.** Reuses the
  existing ticket-list and new-ticket logic from `app/support/` where it
  already exists, inside a panel instead of a page.
- **FR-C203 Slide-over panel - live thread.** `useSupportSocket` hook;
  extends `Thread`/`ReplyBox` (`components/support/TicketThread.tsx`) with
  avatars and rich-content bubbles; auto-scrolls on new message.
- **FR-C204 Typing indicator UI.** Animated dots when the other side is
  typing; sends the local typer's own `typing` events (debounced).
- **FR-C205 Share an order/package from the chat.** A picker over the
  user's own orders / the catalog; sends `shared_order_id`/
  `shared_product_id`; the thread renders the resulting card.
- **FR-C206 Reconnect & fallback.** Exponential backoff reconnect; while
  disconnected, falls back to the existing manual-fetch behavior so the
  thread is never silently stale with no way to refresh.

## C. Admin - staff side (needed for the feature to BE real-time)
- **FR-C301 Live-updating support queue.** `app/admin` (or wherever
  `SupportTab.tsx` lives) subscribes to the queue WS; new/updated tickets
  appear without a manual refresh.
- **FR-C302 Staff reply uses the same live thread.** Same `useSupportSocket`
  component, `for_staff` mode (author label, assignment).

## D. Non-functional gates
- See `docs/Non_Functional_Requirements.md` - a feature isn't `passing`
  until it clears these.

## E. Explicitly out of scope (noted, not to be built without a new FR)
- Read receipts ("seen" ticks).
- Online/offline presence indicators.
- Multi-instance WS fan-out (Redis pub/sub) - only needed if `esim-backend`
  is ever scaled past one instance; see Architecture.md.
- Voice/video, group chat, chat with anyone other than Support.

## F. Verification note
Every WS-touching FR needs **real two-socket evidence** (two connections,
one event, confirm both actually receive it), not just "the endpoint
accepts a connection." A WS handler that silently never broadcasts anything
still "works" by that weaker bar - don't let that happen.

## H. Guest (non-logged-in) chat
A visitor can chat with Support before creating an account. Same ticket
system, same WS transport, same ownership-check shape - identified by an
anonymous device token instead of a JWT.

- **FR-C401 Guest identity.** `SupportTicket.user_id` becomes nullable;
  gains `guest_token` (UUID, nullable, unique) and `guest_email` (nullable,
  settable mid-conversation). Exactly one of `user_id`/`guest_token` is set.
- **FR-C402 Guest session issuance.** `POST /support/guest/session` (no
  auth) returns a fresh `guest_token`. Frontend stores it in
  `localStorage`; it is the entire guest identity - nothing server-side
  needs a cookie.
- **FR-C403 Guest ticket + reply endpoints.** `POST /support/guest/tickets`
  and `POST /support/guest/tickets/{id}/messages` (no JWT) take
  `guest_token` in the body/header; same validation/attachment logic as the
  authed endpoints (shared helper, not a forked copy - see Rules.md).
- **FR-C404 Guest WS auth.** `WS /ws/support/tickets/{id}?token=` accepts
  either a JWT or a `guest_token` for a guest-owned ticket; same
  `ConnectionManager`, no new channel type.
- **FR-C405 Claim on sign-up/login.** `POST /support/guest/claim` (authed):
  given the caller's `guest_token`, reassigns every ticket it owns to
  `user_id = current_user.id`, clears `guest_token`. Called once by the
  frontend right after a successful login/register if a guest token exists
  in storage.
- **FR-C406 Widget works signed out.** `FloatingChatButton` no longer
  routes a logged-out visitor to login (overrides the FR-C201 behavior for
  guests specifically); it mints a guest session on first open instead.
- **FR-C407 Claim call on auth success.** Login/register success handler
  calls FR-C405's endpoint when a `guest_token` is present, then discards
  it from storage.

## I. AI assistant on support chat
An AI drafts the first replies on a ticket - recommending packages,
resolving known issues from a small FAQ table - and goes permanently silent
on that ticket the moment a staff member actually replies, or the moment it
hits something it shouldn't attempt itself.

**Simplified per explicit instruction (2026-11-29): no vector DB, no
embedding model.** Earlier drafts of this section specified a pgvector
knowledge base with embedding-based retrieval; the user explicitly said
that's more than needed - "its enough to fetch details from database &
chat with the customer." Retrieval is now plain keyword-filtered SQL
(`ILIKE`/category/country matches against existing tables), not semantic
search. This needs no new infrastructure at all - see `DECISIONS.md`.

- **FR-C501 FAQ/known-issue table.** New `faq_articles` table (title,
  body, tags, `is_active`) + admin CRUD (list/create/update/deactivate),
  reusing the existing admin shell/auth - no embedding step.
- **FR-C502 Catalog lookup helper.** `kb_svc.find_products(query, *,
  country_slug=None, limit=5)`: a plain keyword query against the
  existing `Product`/`Country` tables (title/description `ILIKE`,
  optional country filter) - the same visibility rule
  `GET /catalog/products` already uses (active, enabled supplier), not a
  new catalog read path.
- **FR-C503 FAQ lookup helper.** `kb_svc.find_faq(query, *, limit=3)`: a
  plain keyword query against `faq_articles` (title/body/tags `ILIKE`).
- **FR-C504 Ticket's own order context.** When the ticket has an
  `order_id` (FR already exists), `kb_svc.ticket_order_context(ticket)`
  returns that order's own status/product/eSIM summary (the same fields
  `GET /orders/{id}` already exposes) so the AI can answer "what's my
  order status" from data it actually has, instead of a resolved-ticket
  knowledge base - there is no cross-ticket knowledge mining in this
  simplified design.
- **FR-C505 Context builder.** `kb_svc.build_context(ticket, message)`
  calls FR-C502/C503/C504 and assembles one compact text block for the
  prompt - no ranking/relevance tier beyond the plain SQL filters above
  (YAGNI: add one only if a real quality problem shows up).
- **FR-C506 AI reply service.** `ai_svc.reply(ticket, message)`: builds a
  system prompt (role, guardrails - see Rules.md) + FR-C505's context +
  recent thread, calls Azure OpenAI `gpt-5-mini` (Chat Completions,
  `reasoning_effort: "low"`, `max_completion_tokens` sized with headroom
  for the reasoning-token budget - see Architecture.md), returns plain
  text or a structured "recommend this product" action the caller renders
  as a `PRODUCT_SHARE` message (reusing FR-C106, not a new message type).
- **FR-C507 sender_type on messages.** `SupportMessage.sender_type` enum
  (`CUSTOMER`/`STAFF`/`AI`), additive alongside the existing `is_staff`
  bool (kept for backward compat, derived together). Frontend shows a
  distinct "AI Assistant" badge for `AI` messages - never rendered
  identically to a staff reply (see Rules.md, trust/disclosure).
- **FR-C508 Auto-reply trigger.** On a new `CUSTOMER` message to a ticket
  where `ai_enabled = true` and no `STAFF` message exists yet in the
  thread, a background task calls FR-C506 and posts+broadcasts its result
  like any other message (reuses FR-C105's broadcast-after-commit).
- **FR-C509 Permanent handoff on staff reply.** `SupportTicket.ai_enabled`
  (bool, default `true`). The first `STAFF` message ever posted on a
  ticket flips it to `false`, in the same transaction. No auto-resume.
- **FR-C510 Guardrail-triggered handoff.** FR-C506's prompt must refuse
  (not attempt) anything account/order-specific - refunds, cancellations,
  disputes, "where is my order" status claims. On a refusal, the service
  sets `ai_enabled = false` immediately (doesn't wait for staff to reply)
  and posts a canned "a team member will take it from here" message - see
  Rules.md for the exact scope of what counts as a refusal trigger.
- **FR-C511 Manual hand-back to AI.** Staff-only action
  (`POST /support/tickets/{id}/ai-resume`) sets `ai_enabled = true` again -
  the only way AI replying resumes once FR-C509/FR-C510 has silenced it.
- **FR-C512 Admin visibility.** Staff queue (`SupportTab.tsx`) shows
  whether a ticket is AI-handled or human-handled, and surfaces
  guardrail-triggered handoffs (FR-C510) distinctly from a normal staff
  takeover, so staff know which tickets are actually waiting on a human.

### I.2 Smarter assistant (added 2026-11-29, after live testing)
Reported live: asking for "Bangladesh packages" got a sentence, not the
package cards with Buy Now; the assistant couldn't look at the
customer's own orders ("my latest order"). FR-C502-C505's keyword
stuffing (match the raw message against titles) was the cause - it never
matched "বাংলাদেশের প্যাকেজ" or "Bangladeshi sim". Still plain SQL, no
vector DB (DECISIONS.md).

- **FR-C513 Tool-calling assistant.** The model calls kb_svc tools with
  structured arguments instead of the service guessing: `search_packages`
  (country by English name - the model normalises Bengali/demonyms/ISO
  codes; filters for budget, data, days, unlimited; sorting; includes
  regional packages covering the country), `get_my_orders` / `get_order`
  (the ticket owner's OWN orders only - status, eSIM status, data usage;
  never for a guest), `search_help` (FAQ). Up to 4 tool rounds, the last
  12 thread messages as history (earlier cards spelled out by name), the
  customer's language for the reply. One run per ticket at a time; a run
  that finds the newest message already answered stays quiet. Shows
  "Support is typing…" while it works.
- **FR-C514 PRODUCT_LIST messages.** New `MessageType.PRODUCT_LIST` +
  `support_message_products` link table (message_id, product_id,
  position): one message carries up to 20 package cards, live (current
  price/availability), not a snapshot. Serialized as `shared_products`.
  A single recommendation still uses PRODUCT_SHARE.
- **FR-C515 Buy Now from a chat card.** Every package card (PRODUCT_SHARE
  and each PRODUCT_LIST item) has a Buy Now button -> the package page
  with `?buy=1`, which starts the purchase flow immediately (login first
  if signed out, then resumes). Long lists fold to 5 with "Show all N".
- **FR-C516 AI order cards.** The AI can attach ORDER_SHARE cards (up to
  5) for orders its own tool call returned; post_message re-checks the
  order belongs to the ticket's customer (`_check_ticket_owner_order`).
  An AI answer leaves the ticket ANSWERED (waiting on the customer); a
  handoff moves it back to OPEN.
- **FR-C517 AI assistant settings in the admin console.** Super Admin
  card: AI replies on/off, and either the server's connection or a custom
  endpoint + model + API key, with "Test connection" before saving. Applies
  to the next customer message; key stored encrypted, shown only as its
  last 4 characters, never audited; a new endpoint needs the key again.

## J. Mobile (separate repo, built second)
Tracked in `Triptel-flutter/docs/Functional_Requirements.md` as its own
FR range, `blocked` until the corresponding web FR here is live on beta.
This applies to guest chat (H) and the AI assistant (I) the same way it
already applies to A-C.

---

## K. Mobile app feedback round 1: backend APIs (added 2026-12-08)
Source: the mobile app's feedback round 1 (`Triptel-flutter`
docs/Functional_Requirements.md §R, FR-F01–F17). The app builds everything
it can client-side. These FRs are the backend pieces it is **blocked** on.
Same rules as the rest of this file: real data only, EUR storage
(`settings.BASE_CURRENCY`), and the ownership rule unchanged. Mirror every
shipped endpoint into `Triptel-flutter/docs/API.md` (Cross-repo, CLAUDE.md),
then unblock the matching Flutter FR.

- **FR-M01 Country image.** Add a nullable `Country.image_url` (Alembic
  migration; no backfill). Return it on `CountryResponse`, so it appears in
  `GET /catalog/countries` and `GET /catalog/destinations/{slug}` (`country`
  object). Admins set it in the existing admin catalog editor: a URL field
  (an upload is optional, using the existing upload storage if one exists).
  Null stays null: the app shows its purple header then.
  *Unblocks Flutter FR-F03.*
- **FR-M02 Day Pass for any number of days.** Today a Day Pass is only
  buyable as the synced SKUs (`DAY_PASS_VARIANT_DAYS = (7, 15)`), but eSIM
  Access prices any `periodNum` 1–365 via
  `esimaccess_adapter.day_pass_total_price` and the confirmed bands.
  - Add a public `GET /catalog/products/{id}/day-pass-quote?days=N` →
    `{"product_id","days","total_data_gb","retail_price","currency":"EUR"}`.
    The retail price is computed the same way the sync job prices that
    product (the cost from the bands, then the same markup and rounding).
    400 when the product isn't a Day Pass, `days` is outside 1–365, or the
    supplier doesn't support it (VivaPe Day Pass products: only their own
    synced period, unless their API is confirmed to take a period).
  - Checkout (`POST /checkout`, wallet and ShurjoPay paths) accepts an
    optional `days` for a Day Pass product. The server recomputes the price
    from the quote logic and never trusts a client price. It passes
    `period_num=days` to `ESIMAccessAdapter.create_order` and stores the
    bought days and total GB on the order/eSIM.
  - Tests: band boundaries (4/5, 9/10, 19/20, 29/30, 365, 366 → 400),
    quote = checkout charge, and `period_num` reaching the adapter (mocked).
  - **Real money:** verify on beta with mocks plus the smallest real test
    order only, and ask the user first (CLAUDE.md "Still stop and ask").
  *Unblocks the arbitrary-days part of Flutter FR-F06.*
- **FR-M03 KYC document type.** Add `KYCSubmission.document_type`, an enum:
  `PASSPORT | NID | DRIVING_LICENSE | BIRTH_CERTIFICATE | OTHER`. The
  migration defaults existing rows to `NID`.
  - `POST /kyc/submit` takes an optional `document_type` form field
    (default `NID`, so old clients keep working). `nid_number` now means
    "document number"; keep the field name for compatibility.
  - `GET /kyc/me` returns `document_type`, and the admin KYC review list and
    detail show it.
  - Tests: default, each value, invalid → 422.
  *Unblocks the document-type part of Flutter FR-F15.*
- **FR-M04 Public FAQ read endpoint.** `GET /support/faq` (public, no auth)
  returns the active `FaqArticle`s: `[{"id","title","body","tags":[...]}]`,
  sorted the way the admin orders them (or by title). It takes an optional
  `?q=` (case-insensitive title/body/tag match) and an optional `?tag=`.
  Inactive articles are never returned. Tests: active-only, search, empty
  list. *Unblocks Flutter FR-R23.*


## L. eSIM adapter orders (added 2026-12-18)
Source: the user's 2026-12-18 update list for the mobile app ("If doesn't
support he will be asked for ordering an Adapter (order place via website,
email, Whatsapp, call button)" / "When someone orders an adapter we will get
new order in (website, email)"). Mobile side: Triptel-flutter FR-G07.

- **FR-A01 Adapter orders.** `POST /adapter-orders` (public; a valid user
  bearer token links the order to the account) takes name, phone, optional
  email, delivery address, quantity 1-10, optional note and `source`
  (`APP`/`WEB`). It stores an `adapter_orders` row (`ADP-XXXXXX`, status
  `NEW`) and emails the team (the system notice box, BCC'd as always). A
  signed-in customer also gets a confirmation at their account email; a
  guest's typed-in address is never emailed (public endpoint, no mail relay).
  Rate limit 5/hour per client, in memory (single-instance containers).
  Staff see and update orders (`NEW` → `CONFIRMED` → `SHIPPED` →
  `DELIVERED`, or `CANCELLED`, plus a staff note) in the admin console's
  "Adapter Orders" tab via `GET/PATCH /admin/adapter-orders`. The website's
  `/adapter` page has the same order form plus WhatsApp / Call / Email
  links. **No price or payment**: none exists for the adapter in the
  system, so staff confirm it with the customer by phone.

## M. Mobile push notifications (added 2026-12-19)

The user's ask: "push Notifications (in app specially package related
notifications before deadline or package lower data balance) and cloud
firebase notification maintain from the web Admin panel". Firebase Cloud
Messaging HTTP v1, no Firebase SDK on the server (python-jose + httpx, both
already dependencies). Every notification is stored first (the app's inbox),
then pushed; with no `FIREBASE_SERVICE_ACCOUNT_JSON` it is stored only.

- **FR-N01 Device tokens + inbox.** `POST /notifications/devices` (upsert by
  token; the last signed-in user owns it), `DELETE /notifications/devices/{token}`
  (own only), `GET /notifications` (own + broadcasts since signup). Dead
  tokens reported by FCM are deleted.
- **FR-N02 Admin panel.** "Push Notifications" tab: send to everyone or one
  customer by email (confirm dialog), history with delivered/failed counts,
  a warning when Firebase isn't configured. `GET/POST /admin/push-notifications`.
- **FR-N03 Package alerts.** Hourly job: an activated plan with <= 3 days /
  <= 1 day left, or <= 20 % data left, gets one push each (unique
  `dedupe_key` per eSIM per threshold, so overlapping runs can't double-send);
  data payload `{"type": "esim", "esim_id": ...}` opens that eSIM in the app.

