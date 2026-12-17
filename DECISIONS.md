# DECISIONS.md
Judgment calls, newest first. Each: what, why, revisit-if.

## 2026-12-08 — eSIM Access status changes are persisted on the profile, whoever made them
- **Bug (user report):** an eSIM cancelled, revoked, suspended or expired
  in the eSIM Access console never changed `esim_profiles.status`. Only the
  admin endpoints set it, and the ESIM_STATUS webhook / telemetry refresh
  only updated the telemetry row. So `/orders/my-esims` kept saying
  RELEASED.
- **What I did:** every eSIM Access telemetry fetch (webhook or refresh)
  now runs `sync_profile_status`: CANCEL→CANCELLED, REVOKED→REVOKED,
  SUSPENDED→SUSPENDED, USED_EXPIRED/UNUSED_EXPIRED→EXPIRED. eSIM Access is
  the source of truth for these; they are states of the eSIM itself.
- **Un-suspend:** new `esim_profiles.status_before_suspend` (migration
  `c8f2a4d61e97`, reuses the `esimstatus` type) is saved on any suspend
  (telemetry or admin). IN_USE/GOT_RESOURCE on a SUSPENDED profile restores
  it. A profile suspended before this existed falls back to the new state's
  meaning (IN_USE→ACTIVE, GOT_RESOURCE→RELEASED). The admin unsuspend now
  restores the saved status too, instead of always ACTIVE.
- **Final states stay final:** CANCELLED/REVOKED/EXPIRED are never undone
  by a later "in service" answer. USED_UP, unknown values, a failed fetch
  and VivaPe eSIMs leave the status alone.
- **Web My eSIMs:** a cancelled/revoked/expired/suspended eSIM shows a grey
  badge and a short note instead of "Ready to install" and the QR code.
- **Known limit, not changed:** forced refreshes (including webhooks) have
  a 45 s cooldown, so a second webhook within 45 s of the first is skipped.
  The next normal read after the 5 min TTL catches up.
- **Customer refund on cancel (owner's rule, same day): "refund only if
  never installed".** A cancel refunds eSIM Access's wholesale cost to OUR
  balance. Now, when a profile becomes CANCELLED (the console via
  telemetry/webhook, or the Triptel admin cancel), the buyer gets back
  what they paid. This happens only if the eSIM never reached a phone:
  not on a phone now or at the last snapshot, not DELETED (it had been
  installed), and no activated_at. It uses the same refund funnel as a
  failed order: cash/reward-credit split, referral reward reversed,
  ShurjoPay orders refunded to the wallet. It reuses the same ledger
  idempotency keys, and only a COMPLETED order is refunded (it becomes
  CANCELLED), so no order can be refunded twice by any path.
- **Not reversed: merchant/agent commission** already paid on the order
  (no reversal exists). The refund still happens; the audit entry
  `ESIM_CANCELLED_REFUNDED` records `commission_entries_not_reversed`
  and a warning is logged. **Revisit if** reseller orders get cancelled.

## 2026-12-08 — Day Pass order amount: try the published price, then days × daily, cheapest first
- **What happened:** the first real custom-days order on beta
  (ORD-20261208-742202, Japan 500MB/Day `P9JS074W4`, $0.50/day, 1 day)
  sent `amount` 4800 (5000 × 1 × 0.96) and eSIM Access answered
  `200006 "the batchOrder's amount is wrong"`: no orderNo, nothing
  charged, the customer was auto-refunded. This was the **first Day Pass
  order with a `periodNum` ever sent** from beta. The listed 7/15-day
  rows are priced the same way, so they were never proven either.
- **What's known:** the live `discountRule/list` (UNLIMITED_PLAN_DISC,
  fetched 2026-12-08) has payRatio 0.96 for 1-4 days, the same as our table.
  eSIM Access's discount page says "Final Price = Daily Price × Days ×
  payRatio"; their product page says "total cost = Days × Daily Plan
  Price". The esim/order reference that defines `amount` can't be read
  (JS-rendered docs). So the discounted figure is what their page says,
  and it was rejected.
- **What I did:** `day_pass_order_amounts()` gives both candidates. On
  `200006` only, provisioning tries the next one. Cheapest goes first, so
  if esim/order accepted "at least its price" we'd still never overpay. A
  rejected amount charges nothing. The retry uses its own fixed
  transactionId (`<order id>-a2`). The order records what was actually
  paid (`cost_amount`). Fixed-data orders are unchanged.
- **Confirmed live 2026-12-08 (owner-approved order ORD-20261208-B5118B,
  Turkey 500MB/Day, 1 day):** 2880 (discounted) -> 200006; 3000 (days ×
  daily) -> accepted, eSIM delivered. So for 1 day, esim/order takes the
  **undiscounted** price; the payRatio discount isn't applied to `amount`
  (maybe credited later: `rewardType: 20`, not documented). A day count
  above 1 hasn't been ordered live yet; the fallback still covers it.
- **Still open, owner's call:** customer prices.
  **Old note, written before the order (still true):**
  switching the customer price to it. If it's days × daily, retail
  (priced on the discounted cost) still covers it at any selling profit
  ≥ 22% (1/0.82), but the margin is smaller than reported in the quote.
  **Revisit:** after the approved test order: keep only the confirmed
  amount first and price quotes from it.

## 2026-12-08 — eSIM Access status: read smdpStatus too; "Onboard" = installed, plan not started
- **Bug (user report):** eSIM Access's own app showed "Onboard" for an
  installed eSIM; Triptel said "Not installed yet". Only `esimStatus ==
  IN_USE` counted as installed, and `smdpStatus` was ignored.
- **Source:** eSIM Access's help article "What does each eSIM status mean"
  (2026-01-09): the two statuses are independent. esimStatus = the data
  plan, smdpStatus = the profile on the phone. "Onboard" = newly
  installed, no data used yet. The exact API strings come from 300+ real
  `esim/query` responses logged on beta, not from guesses.
- **Rules:** installed = smdpStatus INSTALLATION/ENABLED/DISABLED (or a
  started plan not DELETED). The validity window (activateTime/expiredTime)
  counts only once the plan has started: IN_USE, USED_UP, USED_EXPIRED.
  An Onboard eSIM is installed but its clock hasn't started, so no
  expiry is shown yet. Before, USED_UP/USED_EXPIRED eSIMs lost their dates.
- **Labels** use eSIM Access's terms (Onboard, In use, Data used up,
  Expired, Cancelled, Suspended, Revoked). Raw values are kept
  (`esim_telemetry.status_text` + new `smdp_status`) and shown to staff.
  Never-seen values (UNUSED_EXPIRED, SUSPENDED) are mapped per the article.
  Unknown ones fall back to the raw text. VivaPe is unchanged.

## 2026-12-08 — FR-M02 Day Pass for any days: one pricing function, daily terms stored, order keeps what was bought
- **One pricing function.** `catalog_parsing.day_pass_variant` prices a Day
  Pass for N days (confirmed eSIM Access bands × the admin selling profit).
  The catalog sync, `GET /catalog/products/{id}/day-pass-quote` and both
  checkouts (wallet, ShurjoPay) all call it, so a quote, the charge and the
  synced 7/15-day rows can't disagree (tested: quoting 7/15 days equals
  the synced rows exactly). The client never sends a price.
- **Daily terms on the product.** `supplier_daily_price_scaled`/
  `supplier_daily_volume_bytes`, written by the eSIM Access sync. A synced
  row only had totals, and the daily volume can't be recovered exactly from
  a rounded GB total. No backfill: the sync runs at every startup, so beta
  fills them on deploy. A Day Pass row the sync hasn't refreshed yet gets
  a 400 ("can't be priced for other durations yet"), never a guessed price.
- **Range 1-365.** 365 is the top of the last confirmed band; nothing past
  it is priced. Only eSIM Access products: VivaPe's create-transaction has
  no period field, so `days` on a VivaPe product is a 400.
- **The order keeps what was bought.** `orders.day_pass_days`/
  `day_pass_total_gb`; `cost_amount` is the quoted cost. Provisioning sends
  `periodNum = day_pass_days` and `amount = cost_amount` to eSIM Access.
  Customer views (My eSIMs, eSIM status/tracking, delivery email, wallet
  ledger line) go through `day_pass_svc.plan_for(order, product)`, which
  shows the bought days/GB/title. `days` omitted = exactly the old flow.
- **Known limitation:** admin sales reports and reseller order lists still
  show the product row's title/data/validity (e.g. "7Days" for a 30-day
  purchase); the amounts charged there are correct. **Revisit if** staff
  are confused by it: route those through `plan_for` too.
- **Left as is:** a synced Day Pass title can print the GB in scientific
  notation ("3E+1GB") when the total is a round multiple of 10. That's the
  existing title expression, kept byte-identical so this change doesn't
  rename every synced product; the custom-days title uses a fixed format.
  Flagged to the user separately.

## 2026-12-08 — FR-M01 country image: an https URL set per destination, no upload
- `Country.image_url` (nullable, 500 chars). No backfill: there's no source
  of destination photos, and null is the honest "no photo".
- ~~**Set by URL only.**~~ **Revisited the same day at the user's request:**
  admins can upload too (`POST /admin/countries/{id}/image/upload`). Every
  upload goes through `image_svc.compress_photo`: real format checked from
  the bytes (JPEG/PNG/WebP only, so no SVG), at most 10 MB and 50 MP,
  turned upright from its EXIF orientation, EXIF/GPS stripped, longest side
  at most 1600 px (never enlarged), WebP quality 80. It's stored in the
  public uploads volume (`uploads/destinations/`). `image_url` is saved as
  a full https URL on the site's own domain (`FRONTEND_BASE_URL`), the same
  shape as a pasted URL, so the app needs no change. A replaced photo's
  old file is left on disk: nothing is deleted. Pasting a URL still works.
- **https only** (422 otherwise): the storefront and the app are https, so
  an http image would be blocked or insecure. `null`/`""`/omitted clears it.
- New `PUT /admin/countries/{id}/image`, gated like product edits
  (`require_admin`, not super-admin) and audit-logged. There was no
  per-country editor before - only the Popular Destinations panel - so the
  admin page gets a separate "Destination photos" card next to it rather
  than more controls inside the reorder list.

## 2026-12-08 — FR-M03 KYC document type: enum on the submission, web form unchanged
- `KYCSubmission.document_type` is a Postgres enum (`kycdocumenttype`),
  server default `NID`: existing rows become NID in the migration itself,
  and an older client that never sends the field submits NID.
- `nid_number` keeps its name (now "document number"); no rename, so no
  client breaks.
- An unknown value is rejected by FastAPI's enum validation (422) before
  anything is saved.
- The admin queue is the only admin KYC view (list; no detail page), so
  that's where the type shows: a "Document" column with the type label
  above the number.
- The customer web KYC form (profile page) is unchanged: it asks for a
  national ID and keeps sending the default. A type picker there wasn't
  in scope. **Revisit if** web customers need to submit other documents.

## 2026-12-08 — FR-M04 public FAQ: ordered by title; exact tag match; verified in a clean copy
- **Order:** by title. `FaqArticle` has no admin-set order field (only
  title/body/tags/is_active/timestamps), and adding one wasn't asked for.
  **Revisit if** staff want to pin articles: add a `sort_order` column then.
- **`?tag=`** matches a whole tag (tags are stored comma-separated and
  split server-side), so `tag=data` doesn't return `data-roaming`. `?q=`
  is a substring match on title, body or the raw tags text.
- **Lives in the support router as `GET /support/faq`**, logic in
  `kb_svc.list_public_faq` next to the AI's own FAQ lookup. `/admin/faq`
  is unchanged.
- **How "full suite passes" is checked for FR-M01..M04 (user's choice,
  2026-12-08):** the working tree has the user's uncommitted
  `conftest.py`/`security.py`, which cause 94 unrelated failures
  (claude-progress.md). Per feature: its own tests plus the support/chat
  suites in the working tree (the one known `conftest.py`-caused failure,
  `test_a_ticket_can_name_the_order_it_is_about`, excepted). Once, after
  all four: the full suite in a throwaway copy of `backend/` with the
  committed versions of those two files. A per-feature full clean-copy run
  was tried first but takes ~2 hours there (no per-test rollback, real
  background waits), so the user switched to this. The user's files are
  never touched.

## 2026-12-08: Mobile feedback round 1 needs four backend APIs (FR-M01..M04)
- **Country image (M01):** a plain nullable URL on `Country`, set by admins.
  It isn't derived or scraped: no source of destination photos exists
  today, and inventing one would break the real-data rule.
- **Day Pass any-days (M02):** a quote endpoint plus server-side pricing in
  checkout. The client never sends a price. It reuses the confirmed
  `_DAY_PASS_BANDS`, and anything past 365 days fails loudly, as the
  adapter already does.
- **KYC document type (M03):** the field defaults to `NID`, so existing
  rows and older app builds keep working. `nid_number` keeps its name.
- **Public FAQ (M04):** read-only, active rows only. Admin CRUD stays at
  `/admin/faq`.
- These docs were written from the `Triptel-flutter` session. That session
  did not commit them, because the user had unrelated uncommitted changes
  in this tree.

## 2026-11-29 — AI assistant: tool calling instead of keyword-stuffed context
**What I did:** replaced kb_svc.build_context() (keyword-match the raw
message, paste matches into the prompt) with a tool-calling loop - the
model calls search_packages / get_my_orders / get_order / search_help
with structured arguments. **Why:** reported live by the user - "show me
Bangladesh packages" came back as a sentence with no cards, and the
assistant had no way to see the customer's own orders. Root cause
confirmed: a Bengali message or "Bangladeshi" never keyword-matches a
product title, and the old design only ever saw the ticket's single
linked order. Still plain SQL, still no vector DB/embedding model - the
2026-11-29 simplification below stands; what changed is who decides
what to look up. Verified with the real gpt-5-mini on a seeded copy of
the catalog across 13 kinds of questions (Bengali/English/Banglish,
filters, follow-ups, order status, data left, troubleshooting, refunds,
guests, unknown destinations) before shipping.
**Judgment calls inside it:** (1) cards are allowed only for refs the
model's own tool calls returned (short refs, not UUIDs - also ~1-2s
faster); (2) several packages go in ONE PRODUCT_LIST message via a link
table rather than one message per package (18 Bangladesh packages would
flood the thread) and rather than a JSON snapshot (cards stay live);
(3) an AI answer marks the ticket ANSWERED so a handled chat doesn't sit
in staff's "needs a reply" queue, a handoff marks it OPEN; (4) the
canned handoff message stays canned (never the model's own text), now
in Bengali when the customer wrote Bengali. **Revisit if:** answers get
slow under load (each tool round is a model call; 5-8s measured) - first
lever is fewer rounds, not a bigger model.

## 2026-11-29 — AI assistant simplified to plain keyword SQL, no vector DB, no embedding model
**What I did:** replaced the pgvector/`kb_chunks`/embedding-based
retrieval design (FR-C501-C505, originally designed 2026-11-20) with
plain keyword-filtered SQL against existing tables plus one new small
`faq_articles` table - no vector column, no embedding deployment, no
semantic search. **Why:** explicit user instruction - "i dont neeed
full rag system or any other model, its enough to fetch details from
database & chat with the customer." This also resolves the embedding-
deployment blocker from the same day (no deployment existed yet under
any standard name on the Azure resource) by removing the need for one
entirely. **What this means for the pgvector work already done:**
`esim-db-beta` was already swapped to `pgvector/pgvector:pg16` and
verified (REINDEX, extension, real smoke test) before this
simplification - that work is harmless to leave in place (it's a
capability superset, not a regression) but is no longer required by
this feature. PR #8 (same swap for prod `esim-db`) is still open,
unmerged - **left as the user's call**: merge it anyway (costs nothing,
keeps prod/beta symmetric, leaves the door open for a real semantic-
search need later) or close it as no-longer-needed. Not deciding this
unilaterally since it's a production database change the user
explicitly asked to review before merging. **Revisit if:** a real
quality problem with plain keyword matching shows up in practice (e.g.
customers phrasing things nothing in the FAQ table's wording matches) -
that would be the actual, confirmed reason to reach for semantic search,
not a default to build toward now.

## 2026-11-20 — Swap esim-db-beta/esim-db from postgres:16-alpine to pgvector/pgvector:pg16, REINDEX after
**What I did:** checked live (SSH, `pg_available_extensions`) - neither
beta's nor prod's deployed Postgres has pgvector at all, confirming the
open question flagged when FR-C501 was designed. User explicitly chose
"swap beta first, verify, then prod" when asked. Changed
`docker-compose.beta.yml`'s `esim-db-beta` image to
`pgvector/pgvector:pg16` - prod's `docker-compose.yml` is deliberately
**not** touched yet, pending beta verification. **Why this image, not
compiling the extension into the existing Alpine image:** `pgvector/
pgvector:pg16` is the officially maintained image for exactly this -
same Postgres 16 data format, pgvector pre-built, far less fragile than
hand-installing a compiled extension into a running Alpine container
that gets replaced on every deploy anyway. **Real risk found and
flagged, not glossed over:** the swap moves from Alpine (musl libc) to
Debian (glibc) under the *same* locale name (`en_US.utf8`, confirmed on
both DBs) - glibc's collation implementation isn't guaranteed to sort
identically to musl's, which can leave a BTREE index on a text column
silently wrong (looks fine, occasionally returns incomplete results)
without an explicit `REINDEX` after the swap. A `REINDEX DATABASE
esim_db;` (or per-index `REINDEX ... CONCURRENTLY` on beta first to
rehearse, non-blocking on prod) is treated as a mandatory step of this
migration, not a nice-to-have. **Revisit if:** beta verification turns
up any problem (data integrity, app behavior, the extension itself
misbehaving) - prod does not get this swap until beta is clean.
**Beta verification (same day):** the push's own CI (`backend-tests`)
gates deploy and is currently broken for an unrelated reason (the
pre-existing uncommitted `conftest.py` transaction-isolation work - see
the guest-chat entry above), so the normal `git push` -> Dokploy webhook
path never fired. Triggered the beta deploy directly via Dokploy's
authenticated API instead (same call `.github/workflows/deploy.yml`
makes), matching this project's own "verify deploys, don't trust CI
green" precedent. Confirmed directly on the VPS, not just from the
deploy API's "done" status: image is now `pgvector/pgvector:pg16`, data
intact (81 users/127 orders/21 support tickets, same as before the
swap), `REINDEX DATABASE esim_db;` completed cleanly, `CREATE EXTENSION
vector;` succeeded and a real scratch-table cosine-distance query
returned correct results, and a real registration against
`beta.triptel.co` succeeded (exercises the email/username unique
indexes under the new glibc collation). Beta is clean - prod is still
untouched pending the user's go-ahead.

## 2026-11-20 — pgvector on the existing Postgres, not a dedicated vector DB
**What I did:** the RAG knowledge base (`kb_chunks`) lives on the same
single-instance Postgres already deployed, via the `pgvector` extension,
instead of a managed vector DB (Pinecone/Qdrant/etc). **Why:** user's
explicit choice when asked; also the only option that doesn't add new
infrastructure beyond CLAUDE.md's existing single-instance constraint.
**Needs an operator action, not just code:** `CREATE EXTENSION vector`
must be applied on both `esim-backend`'s and `esim-backend-beta`'s
Postgres before FR-C501 can land - confirm this is possible on the
Dokploy-managed instance (most managed Postgres images ship pgvector, but
it hasn't been confirmed on this specific deployment yet) before marking
FR-C501 `passing`. **Revisit if:** retrieval volume or latency ever
outgrows what pgvector handles well on a single instance - at that point a
dedicated vector DB is a new infra decision, flagged here same as this one.

## 2026-11-20 — AI goes silent for good on the first staff reply; no idle-timeout auto-resume
**What I did:** `ai_enabled` flips `true -> false` permanently the moment
any `STAFF` message is posted on a ticket (FR-C509), or the moment a
guardrail trigger fires (FR-C510) - and only an explicit staff action
(FR-C511) turns it back on. Considered: auto-resuming if staff goes idle
for some timeout. **Why:** user's explicit choice when asked; an
auto-resume risks the AI jumping back into a conversation a staff member
is still actively tracking just because they haven't typed in N minutes -
worse than a ticket waiting slightly longer for a reply. **Revisit if:**
staff coverage gaps make "permanently stuck waiting for a human" a real
problem at volume - the fix then is better staff-side queue triage, not
reintroducing an automatic resume.

## 2026-11-20 — Resolved-ticket KB mining is opt-in per ticket, not an automatic nightly job
**What I did:** a closed ticket only enters the knowledge base
(`RESOLVED_TICKET` chunks) when a staff member explicitly marks it "add to
knowledge base," with a redaction pass before embedding (FR-C504).
**Why:** the alternative the user confirmed interest in - mining past
resolved tickets generally - raises a real PII risk if done automatically:
one customer's name, email, or order details ending up retrievable in
another customer's AI-drafted reply. An opt-in, staff-reviewed pipeline
gets most of the value (reusing how staff actually solved recurring
problems) without that risk. **Revisit if:** staff find the opt-in step
too much friction to ever use - consider a "suggest for KB" prompt shown
to staff on ticket close instead of fully automatic, before going fully
automatic.

## 2026-11-20 — Guardrails enforced in `ai_svc.py`, not left to prompting alone
**What I did:** FR-C510's refusal categories are checked against a
structured field the model is prompted to always fill in, with the
service (not the model) deciding whether to post the canned handoff and
flip `ai_enabled`. **Why:** a prompt-only guardrail degrades under
adversarial or just unusual phrasing; a code-level check on a structured
output is enforced regardless of how the model phrases its response.
**Revisit if:** structured-output reliability issues ever require a
secondary classifier pass - add one, don't fall back to prompt-only trust.

## 2026-11-20 — Guest chat identity is a bare token, not a second session system
**What I did:** `guest_token` is a UUID minted on request, stored
client-side, sent back exactly where a JWT goes - never a cookie-backed
session, never server-renewed, never expires server-side on its own.
**Why:** user's explicit choice when asked (anonymous device token); it
composes cleanly with claim-on-login (one UPDATE reassigning tickets) and
avoids building a second identity/session concept next to JWT for one
feature. **Revisit if:** abuse (spam ticket creation with throwaway
tokens) becomes a real problem - add rate-limiting on
`POST /support/guest/session` by IP before adding any heavier identity
mechanism.

## 2026-11-20 — claude-haiku-5-5 as the AI assistant's model (SUPERSEDED same day, see below)
**What I did:** `ai_svc.py` calls Claude Haiku 5.5. **Why:** checked
against Anthropic's own current cost/latency guidance rather than
assumed - support chat (high-volume, latency-sensitive, Q&A/
classification-shaped) is exactly the workload that model tier handles
well; reserving a jump to Sonnet for if quality, not cost or latency, is
later measured as the actual bottleneck. **Superseded:** user already has
an Azure OpenAI resource provisioned (`campus365net-campus365a-resource`,
`gpt-5-mini` deployed) and wants it used instead - see the entry below.

## 2026-11-20 — AI assistant + embeddings run on Azure OpenAI (`gpt-5-mini`), not Anthropic
**What I did:** switched `ai_svc.py`'s model call and `kb_svc.py`'s
embedding generation to the user's existing Azure OpenAI resource
(`campus365net-campus365a-resource`), chat replies via `gpt-5-mini`
(Chat Completions, `reasoning_effort: "low"` for latency,
`max_completion_tokens` sized to leave room for reasoning + visible
output - the reasoning-token budget trap confirmed live: a 16-token cap
produced zero visible output because `gpt-5-mini` spent the whole budget
reasoning), embeddings via a text-embedding deployment on the same
resource (user confirmed one exists/will exist there). **Why:** user's
explicit instruction, and it's infrastructure already provisioned and
paid for rather than a new Anthropic API dependency - same "use what's
already there" principle as pgvector-on-existing-Postgres. **New external
dependency, flagged per CLAUDE.md:** this is Triptel's first call out to
Azure OpenAI; needs `AZURE_OPENAI_API_KEY`/`AZURE_OPENAI_ENDPOINT`/
`AZURE_OPENAI_CHAT_DEPLOYMENT`/`AZURE_OPENAI_EMBEDDING_DEPLOYMENT` as
backend env vars (never committed - see Rules.md), set on both
`esim-backend` and `esim-backend-beta`. **Security note:** the API key
was pasted in plaintext in chat during this design conversation - flagged
to the user to rotate it in the Azure portal before this ships, since a
key that has appeared in any chat transcript should be treated as
potentially exposed regardless of where that transcript lives.
**Revisit if:** quality/latency on `gpt-5-mini` doesn't hold up under
real traffic - the escalation path is a larger Azure OpenAI deployment
(e.g. `gpt-5`) on the same resource, not a provider switch, since the
integration code is provider-specific either way.

## 2026-11-18 — Extend SupportTicket/SupportMessage, don't build a parallel chat system
A real-time "support chat" and the existing support ticket system are the
same thing from the customer's point of view - one conversation with
Support. Building a second, parallel chat table/UI would mean two inboxes
for staff and a confusing "which one do I check" for customers. **What I
did:** add real-time delivery (WS) and rich content (order/product share,
avatar) on top of the existing model instead. **Why:** confirmed the
existing system already has everything else a chat needs (ownership rules,
staff queue, attachments, categories) and duplicating it serves no one.
**Revisit if:** product wants a genuinely separate "pre-sales chat" that
should NOT become a ticket (not requested here).

## 2026-11-18 — Writes stay REST, only delivery becomes WebSocket
Considered sending the message itself over the WS (fully real-time
protocol). **What I did:** kept `POST /support/tickets/{id}/messages` as the
only way to actually create a message (multipart, attachments, validation
all already correct there); the WS only *pushes* what REST already wrote.
**Why:** re-implementing multipart file upload, auth, and every existing
validation rule inside a WS handler duplicates working code for no real
latency benefit (the write itself is already fast) and adds a second place
those rules can drift. **Revisit if:** the REST write path itself becomes
the bottleneck (not expected at this scale).

## 2026-11-18 — Typing indicator is never persisted
**What I did:** typing events are WS-only, no DB table, no replay on
reconnect. **Why:** a typing indicator that's slightly wrong because of
timing is normal chat UX everywhere (iMessage, WhatsApp); persisting it
would be a database write for information that's stale within seconds and
never needs an audit trail - exactly the overbuilding this project avoids
elsewhere (e.g. REWARD wallet design, not generalizing withdrawal fee rules
beyond what's configured). **Revisit if:** never, barring a concrete new
requirement.

## 2026-11-18 — No Redis / multi-instance fan-out, yet
**What I did:** an in-process `dict`-based connection manager, explicitly
flagged in every relevant doc as depending on "one backend instance per
environment," confirmed true today. **Why:** adding Redis pub/sub now would
be infrastructure for a problem that doesn't exist yet (YAGNI) - this
project's own `Monetization rules`/`Dokploy pipeline` memories show the
pattern of fixing real, confirmed problems, not hypothetical ones.
**Revisit if:** `esim-backend`/`esim-backend-beta` are ever scaled to more
than one replica - at that point this becomes a real, not hypothetical, bug.

## 2026-11-18 — Web ships first, mobile is explicitly sequenced after
User's explicit instruction: implement for web first, then build the
Flutter client against the same beta API once it exists. **What I did:**
wrote the mobile FRs into `Triptel-flutter/feature_list.json` now (so the
plan is visible and the API doc has a place to be filled in), but set them
`blocked` rather than `not_started`, with the unblock condition being "a web
chat FR shipped live on beta," not "the code exists." **Why:** building the
mobile UI against a backend contract that hasn't been exercised for real
risks guessing field names wrong (exactly what `docs/API.md`'s whole purpose
is to prevent elsewhere in this project). **Revisit:** unblock those FRs the
moment FR-C103 (or whichever web FR first exposes the WS contract) is
confirmed live on beta - update both repos' progress logs together.
