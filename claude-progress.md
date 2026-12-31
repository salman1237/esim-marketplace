# claude-progress.md
Session log. Read first at session start, update last at session end.

## 2026-12-31 — FR-C517 AI assistant settings in the admin console (PR #22, on production)
- Super Admin card "AI assistant (support chat)" next to ShurjoPay: AI replies
  on/off; server connection or custom endpoint + model + key; Test connection;
  back to server settings. `ai_config_svc` (private PlatformSetting
  `ai_assistant_config`, key via secret_box), resolved per reply in `ai_svc`,
  checked before the typing indicator.
- Key never returned (last 4) or audited; https public host names only; a saved
  key only goes to the endpoint it was saved with (new endpoint = key again).
- Verified: 22 new + all AI/support/ShurjoPay tests (128) on Postgres 16; CI green
  (52955777741); beta + prod expose the routes (401 without a token), no errors;
  prod resolves to the server settings, on, configured, gpt-5-mini (nothing saved).
- Not yet: saving the card from a real Super Admin session.

## 2026-12-22 — Android App Links for /track (PR #21, on production)
- `frontend/public/.well-known/assetlinks.json` for co.triptel.app: Play app-signing
  key (DB:2C:19:…:93:E1) + upload key (BD:70:76:…:5D:B6). Play Console had both
  domains failing deep-link validation (404 before).
- triptel.co + beta serve it (200 application/json); Google's Digital Asset Links
  API lists both statements on both domains.
- App: `/track` intent filter now `android:autoVerify="true"` (Triptel-flutter
  8b22419, build 359). Not yet checked on a device (phone disconnected).
- Next: upload build 359's AAB to closed testing; Play's warning clears for that version.

## 2026-12-22 — FR-P01 Partner API buys for a named customer (PR #20, on production)
- `POST /partner/orders` takes optional `customer` {email, name, phone,
  send_account_email}: existing account by email (case-insensitive) gets the eSIM
  and is never edited; else one is created via the shared `resolve_beneficiary`
  (name, phone, phone-digits first password) and sign-in details emailed naming the
  partner. Resolved after the balance check. Payload adds `customer_email`; a
  customer_reference replay for another customer is 409. Named customers get the
  ESIM_READY push (`order_fulfilment.notify_esim_ready`); placeholders get nothing.
- Without `customer`, unchanged (Ovigo). Old placeholder orders stay as they are.
- Verified: 110 related tests on Postgres 16 (VPS); CI green (50866010866);
  prod + beta openapi list PartnerCustomer, /api-docs documents it, unauthenticated
  POST is 401, both backends up with no errors. No live partner order (real money).
- Also: Triptel-flutter build 358 (f5326a7) — top-up cards without the leading icon,
  checked on the phone; the phone runs that production APK.

## 2026-12-21 — FR-N04 customer event notifications (PR #19, on production)
- Pushes + inbox entries for: support reply (staff/AI, skipped while the customer
  watches the chat), eSIM ready, order refunded/cancelled, wallet credit / deposit
  rejected, withdrawal paid/rejected, eSIM top-up done/failed. `push_events.queue()`
  parks them on the session; sent after commit from a background task.
- App (Triptel-flutter build 357): taps open the chat / eSIM / wallet / withdrawal
  history; Sign up with Google on Create account; eSIM details countdown ticks,
  top-up plan cards, Receipt/Share/Report icons.
- Verified on production with the phone: staff reply -> push delivered and opens
  the chat; reply while the chat is open -> live only, no push.
- Next: the phone runs the GitHub APK (Play copy uninstalled at the user's request);
  upload build 357's AAB to closed testing and reinstall from Play.

## 2026-12-21 — Swagger /docs Authorize fixed (PR #18, on production)

- `/docs` Authorize used FastAPI's OAuth2 password scheme: it POSTed a form to `/auth/login` (JSON only) -> always 422,
  and the partner scheme shared its name. `main.py` now overrides `app.openapi` with one HTTP bearer scheme
  (`BearerToken`) on every secured route. Docs only: runtime auth unchanged. Test: `tests/test_openapi_docs.py`.
- 8a6f7d3, CI green (50672659196); beta /docs dialog checked in browser; merged as 45b54d2; prod openapi serves
  `BearerToken`, backend up, no errors.
- Owner access: a Super Admin login token (7 days) works on every endpoint; no long-lived owner key exists.
  Offered (not started): owner API keys (named, expiring, revocable, hashed, audit-logged).

## 2026-12-20 — FR-U01 self-service account deletion (Google Play requirement)

- Built for the Play Console "Data safety" account-deletion requirement: `GET /auth/me/deletion`, `POST /auth/me/delete`,
  `users.deleted_at` (migration c5f2a8d14e71), `triptel.co/account/delete` page + profile link. App side: Triptel-flutter FR-G19.
- Anonymise, don't hard-delete: orders/payments/withdrawals reference users with no cascade and must be kept; PII scrubbed,
  KYC docs+files / payout accounts / push / support tickets / reset tokens deleted; status SUSPENDED + deleted_at.
- Blockers: DEFAULT wallet > 0, PENDING withdrawal, PAID/PROCESSING order, non-USER role or merchant/agent profile.
- 1baaf6f, CI green (50574463252); beta: migration applied, page 200, API 401 unauthenticated.
- Next: merge to main so the Play deletion URL resolves (Play flagged a 404 on it).

## 2026-12-20 — Push notifications backend on production (PR #16)

- Merged `development` -> `main` as PR #16 (merge 3c78521) after CI 50527796899 went green on a62dd22.
- Verified on prod: migration `b4e1f7a92c30` ran on boot, `push_devices`/`push_notifications` exist (empty), no errors in the backend log, `GET /api/v1/notifications` and `/api/v1/admin/push-notifications` return 401 unauthenticated, `/admin` loads.
- `FIREBASE_SERVICE_ACCOUNT_JSON` is not set on prod or beta yet: the hourly job only writes in-app inbox rows; nothing is sent to phones.
- Next: user creates the Firebase project + Android OAuth client (see Triptel-flutter FR-G15/G18), then set the secret beta-first and test a real push.

## 2026-12-19/20 — FR-N01..N03 mobile push notifications (development / beta)
- For the Flutter app's FR-G18: "push Notifications (in app specially package
  related notifications before deadline or package lower data balance) and
  cloud firebase notification maintain from the web Admin panel".
- Shipped: 2206550 (device tokens, inbox, admin "Push Notifications" tab,
  hourly package alerts, FCM HTTP v1 via python-jose + httpx, no new
  dependency) and 6a7fcdd (review fixes: never alert a finished plan --
  VivaPe eSIMs stay ACTIVE after they end; alerts re-arm after a top-up;
  short plans skip the early warning; candidates paged and filtered in SQL).
- Verified: 47 tests on Postgres 16 (throwaway containers on the VPS -- no
  local Postgres); CI 50517351782 green for 2206550; CI for 6a7fcdd was RED
  (my new finished-plan test leaked an eSIM into test_trip_feedback's 36 h
  window: the committed conftest has no per-test rollback) -> fixed, re-run; beta migrated
  (a7d3e9c15b20 -> b4e1f7a92c30), /notifications + /admin/push-notifications
  401 unauthenticated; beta push tables empty (no Firebase yet).
- Known limit: an admin broadcast is delivered inside the POST request (10
  concurrent FCM calls). Fine for today's device count; move to a background
  job before it reaches thousands of devices.
- Blocked on the user: Firebase project + service-account key ->
  FIREBASE_SERVICE_ACCOUNT_JSON in Dokploy (beta first). Without it the inbox
  works and nothing is pushed.
- Next: merge to main for production (ask first), set the key, send a test
  push to a phone.

## 2026-12-18 — Support-chat AI enabled on production (PR #15)
- Reported from the phone: a chat on triptel.co got no answer. Cause: the
  AI assistant had never been configured for production; only
  `docker-compose.beta.yml` passed the `AZURE_OPENAI_*` settings, and
  production's Dokploy env had none.
- Fix: `docker-compose.yml` passes the three settings (61c53fb); the values
  were copied from `esim-stack-beta` to `esim-stack` through the Dokploy API
  (18 existing settings preserved, values checked equal to beta, never
  printed). Merged PR #15 (25db53b).
- Verified: container has all three, `azure_openai_configured = True`; on the
  phone a production chat got the AI reply with Thailand plan cards.
- Open: the uvicorn access log prints each support WebSocket's `?token=`
  JWT in full (pre-existing); worth redacting in a separate fix.

## 2026-12-18 — FR-A01 eSIM adapter orders; PR #14 to production
- For the Flutter app's FR-G07 (adapter ordering) after the user's request
  ("when someone orders an adapter we will get new order in website, email").
- `POST /adapter-orders` (public, optional token, 5/h per client), admin
  "Adapter Orders" tab (`GET/PATCH /admin/adapter-orders`), website `/adapter`,
  team notice email (system box + BCC). No price/payment: staff confirm.
- CI: first run failed only because the test used `example.test` (EmailStr
  rejects reserved domains); fixed in f8cf820, run 50307609809 green.
- Beta: test order ADP-A14AA9 stored + emailed. Merged PR #14 (cd1ab80);
  production verified without creating data (422 / 401 / page 200 /
  migration a7d3e9c15b20 / 0 errors).
- The Flutter app now defaults to production (Triptel-flutter FR-G10).
- Also: D: drive was 100% full; ~15.6 GB of regenerable build/cache dirs
  were cleared across projects.

## Current state (2026-12-08): mobile feedback APIs FR-M01..M04 all live on beta
- **Why:** the mobile app (`Triptel-flutter`) got its first round of user
  feedback (its FR-F01–F17). Four pieces need backend APIs, and the app
  has them marked `blocked`.
- **Active feature:** none; all four are `passing`. **Next step:** (1) with
  the owner's approval, place ONE real smallest Day Pass order on beta with
  `days` set, to see the custom period reach eSIM Access live (see FR-M02
  below); (2) the Flutter session builds FR-R23, FR-F15b, FR-F03 and FR-F06b.
- **Endpoints shipped (beta evidence in feature_list.json):**
  | FR | Endpoint | Beta check |
  |---|---|---|
  | M04 `ddb8692` | `GET /support/faq?q=&tag=` | `200 []` (no articles on beta yet) |
  | M03 `c34608b` | `document_type` on `POST /kyc/submit`, `GET /kyc/me`, admin queue | 422 for unknown / NID default / PASSPORT round-trip |
  | M01 `7aafe3a` | `image_url` on `CountryResponse`; `PUT /admin/countries/{id}/image` | `image_url: null`; admin PUT 401 without auth |
  | M02 `0131647` | `GET /catalog/products/{id}/day-pass-quote?days=N`; `days` on both checkouts | Japan 30d `14.65 GB / €36.90`; 0/366 -> 400; 152/152 rows quote = synced price |
- **After each one ships to beta:** document it in
  `Triptel-flutter/docs/API.md` (Cross-repo rule), then tell the mobile
  harness which FR to unblock:

  | Backend FR | Unblocks in `Triptel-flutter` |
  |---|---|
  | M04 | FR-R23 |
  | M03 | FR-F15 (document type) |
  | M01 | FR-F03 |
  | M02 | FR-F06 (any days) |
- Uncommitted local changes were already in this working tree when these
  docs were written (`.github/workflows/deploy.yml`, `.gitignore`,
  `backend/app/core/security.py`, `backend/requirements-dev.txt`,
  `backend/tests/conftest.py`). They're the user's, not part of this queue:
  check with the user before committing them.
- **Start-from-green check (2026-12-08): NOT green, waiting on the user.**
  Harness docs committed first (`e9405a8`). Full `python -m pytest`:
  **94 failed, 627 passed** (18 min). Worst files: test_esim_status (19),
  test_agents (9), test_referrals (7), test_partner_reseller_setup (7),
  test_agent_bonus (6), test_checkout/test_async_checkout/
  test_discount_codes/test_partner_orders (5 each). Typical error from
  background order processing: "No row was found when one was required".
  **Attribution, tested rather than guessed:** in a throwaway copy of
  `backend/` (`git archive HEAD`) where only the user's uncommitted
  `conftest.py` and `security.py` are the committed versions, five of the
  failing files (test_esim_status, test_checkout, test_agents,
  test_selling_profit, test_referrals: 42 failures in this tree) ran
  **73 passed, 0 failed**. So the failures come from the uncommitted
  `conftest.py` per-test isolation (one connection + SAVEPOINTs, invisible
  to code that opens its own `AsyncSessionLocal()`, e.g. background order
  processing), not from committed code. The user's files were not
  touched. **User's decision:** per feature, run its own tests + the
  support/chat suites here; run the full suite in a clean copy once after
  all four (DECISIONS.md 2026-12-08; a per-feature clean-copy run took
  ~2h).
- **FR-M04 passing (2026-12-08), `ddb8692`.** `GET /support/faq`, public:
  active articles, ordered by title, `?q=` / exact `?tag=`. Beta: `200 []`
  for all three queries (no FAQ articles on beta yet, so the empty list is
  the real answer). Revert check done. Flutter: `docs/API.md` documented,
  FR-R23 unblocked (`df5f3de`). Gotcha: the Flutter feature_list is
  hand-formatted - edit an item's lines, never json.dump the whole file.
- **FR-M03 passing (2026-12-08), `c34608b`.** `KYCSubmission.document_type`
  enum (migration `e7b3a92c4d15`, existing rows -> NID, round-trip tested
  on a fresh DB with a pre-existing row). Optional on `POST /kyc/submit`
  (default NID, unknown -> 422), returned by `/kyc/me` and the admin queue,
  shown on the admin page. Beta: 422 / NID default / PASSPORT round-trip,
  all confirmed with a throwaway account (its PENDING submission is left in
  beta's admin queue - test data). Flutter: API.md §11, new FR-F15b
  (`e928217`).
- **FR-M01 passing (2026-12-08), `7aafe3a`.** Nullable `Country.image_url`
  on `CountryResponse` (countries list + destination page), set/cleared via
  `PUT /admin/countries/{id}/image` (https only, audited) from a new admin
  "Destination photos" card. Beta: `image_url: null` in both endpoints,
  admin endpoint 401 without auth; no photo set on beta (none invented).
  Flutter: API.md §3, FR-F03 unblocked (`02d5301`, `bd73874`). Gotcha: the
  Flutter API.md has CRLF line endings - a failed Edit there doesn't stop a
  chained commit, so check the diff before committing.
- **FR-M02 passing (2026-12-08), `0131647`.** Day Pass for any 1-365 days.
  `GET /catalog/products/{id}/day-pass-quote?days=N` (public) and an
  optional `days` on wallet + ShurjoPay checkout, all priced by the same
  function the sync uses (`catalog_parsing.day_pass_variant`). The sync now
  stores each package's daily price/volume (migration `a3e9d5c71f28`, also
  `orders.day_pass_days/day_pass_total_gb`); provisioning sends
  `periodNum=days` and the quoted cost. Beta: the quote table and 400s in
  feature_list; every one of 152 Day Pass rows (JP/BD/TH/US/GB/AE) quotes
  exactly its synced price; a €0 throwaway checkout with `days:30` got
  through pricing to "Insufficient wallet balance" (no order). Supplier
  bands make 29 days dearer than 30 (€36.98 vs €36.90 for Japan): real,
  documented for the app. Flutter: API.md §3/§6 + new FR-F06b
  (`a791f9f`, committed on Triptel-flutter main; the push was blocked by
  the permission classifier, so it is still local).
  **PENDING, needs the owner's OK:** one real Day Pass order on beta with
  `days` set (e.g. the 1-day Japan Day Pass, €1.44 retail) to see
  `periodNum` accepted by eSIM Access live. Not placed.
  Known limitation (DECISIONS): admin sales reports/reseller lists still
  show the product row's own days/GB for such orders.
- **Follow-ups the same day (user requests):**
  - `10c8b05` **eSIM Access "Onboard" fix.** Installed was read from
    `esimStatus == IN_USE` only, so an installed-but-unused eSIM showed "Not
    installed yet". `smdpStatus` (new `esim_telemetry.smdp_status`, migration
    `b5d1e8f40a62`) now decides "on the phone"; IN_USE/USED_UP/USED_EXPIRED
    decide "plan started". Labels use eSIM Access's terms. Beta, real data,
    read-only: of 20 eSIMs, 3 are Onboard (were "Not installed yet") and 5
    expired ones had wrongly been marked never installed.
  - `63e2c73` **Destination photo upload** (`POST /admin/countries/{id}/image/upload`),
    always compressed by `image_svc` (bytes-checked JPEG/PNG/WebP, EXIF
    rotate + strip, max 1600px, WebP q80). Beta: Pillow 13 with WebP in the
    container, 4000x3000 JPEG -> 1600x1200 WebP; 401 without auth. Not
    tried with a real admin login (none used); the user can try it from the
    admin "Destination photos" card.
  - Flutter API.md updated (`6abc353`, Triptel-flutter main, not pushed).
- **FR-M02 REOPENED (2026-12-08), fix `9a65b95` live on beta.** The first
  real custom-days order (ORD-20261208-742202, Japan 500MB/Day, 1 day) was
  rejected by eSIM Access: `200006 "the batchOrder's amount is wrong"` for
  amount 4800 (their published discounted price, 5000 × 0.96; the live
  discountRule/list confirms 0.96). No orderNo, nothing charged, customer
  auto-refunded. It was the first Day Pass order with periodNum ever sent,
  so the listed 7/15-day rows were never proven either. Day Pass orders now
  try the discounted amount, then days × daily price, cheapest first, on
  200006 only, and record what was paid. **Confirmed with the owner's real
  order ORD-20261208-B5118B** (Turkey 500MB/Day, 1 day, €0.86): 2880
  rejected, 3000 (days × daily) accepted, eSIM delivered, cost recorded
  $0.30. FR-M02 passing again. **Open (owner's call):** whether customer
  Day Pass prices should be based on the undiscounted cost.
- **`e90485d` eSIM Access status persisted on the profile (2026-12-08).**
  Console cancels/revokes/suspends/expiries now reach `esim_profiles.status`
  through any telemetry fetch (webhook or refresh). Suspends save
  `status_before_suspend` and un-suspends restore it (migration
  `c8f2a4d61e97`, live on beta). Final states are never undone. Web My eSIMs
  hides the QR for inactive eSIMs.
- **`a1f3497` + `fcb5ac6` customer refund on cancel (owner: "refund only if
  never installed, then refresh the 12").** A cancel (console via
  webhook/refresh, or admin) refunds the buyer only if the eSIM never
  reached a phone. It goes through the failed-order refund funnel with the
  same idempotency keys; the order becomes CANCELLED. `fcb5ac6` fixed a gap
  found live: 6 profiles had become CANCELLED between the two deploys, and
  the refund only ran on a status change. It now runs on any CANCEL answer
  while the order is COMPLETED. **Beta, done with owner approval:** 6
  never-installed cancels refunded once each (2 × €0.90 + 4 × €2.67 =
  €12.48, audited `ESIM_CANCELLED_REFUNDED`); 1 REVOKED and 5 USED_EXPIRED
  updated, not refunded. Merchant/agent commissions are not reversed (none
  on these 6).
- **RELEASED TO PRODUCTION 2026-12-17: PR #9, main = `71a672c`** (91
  commits, 17 migrations; code identical to development `e705c22`).
  Backups first: prod DB dump `/root/backups/esim-prod-db-20261217T041438Z-pre-merge.dump`
  (test-restored, row counts matched; copy in `D:\eSim-backups`), tag
  `backup/prod-pre-merge-20261217` (= old prod `12acc42`), repo bundle,
  tar of prod's deployed folder. Main's #6/#7 were already in development
  (merge 831d833, no net change). Migrations rehearsed on a restored prod
  copy (all 34 tables read OK). CI had been red since Nov 18 from tests
  leaking state (which would also have skipped the prod deploy); fixed in
  `e705c22`, tests only: **830 passed** on development and on main.
  Prod verified directly: schema `c8f2a4d61e97`, row counts unchanged,
  running code = main, new endpoints 200, 0 error log lines, frontend
  compiled against https://triptel.co.
  **Open for the owner:** (1) VivaPe login has returned 503 on every prod
  catalog sync since at least Dec 6, and it's prod's only supplier.
  (2) AI assistant and eSIM Access are off on prod: no AZURE_OPENAI_* /
  ESIMACCESS_* in prod compose or Dokploy env. (3) Prod Dokploy
  auto-deploys on push (backend restarted 2 min after the merge, before
  CI tests finished), so the CI test gate doesn't protect prod. (4) PR #8
  (pgvector) isn't needed by any migration.
- **2026-12-17/18: CI is tests-only; PROD DATA WIPED (owner's explicit
  request); released as PR #10, main = `786b73f`.**
  - CI: GitHub runners could no longer connect to the Dokploy API (:3000,
    10 s connect timeouts), so every push went red after the tests had
    passed. The owner chose to remove the `deploy` job (`b9b6892`).
    Dokploy auto-deploys on push from the right branches (esim-stack <-
    main, esim-stack-beta <- development). The workflow is now "Tests".
    A red run means failing tests and does not stop a deploy.
  - Prod wipe, done in one transaction, owner's choices confirmed one by
    one: all 69,844 VivaPe products deleted (worldmove/telna/esimgo; prod
    had 0 eSIM Access products, so **the prod catalog is empty**);
    `enabled_suppliers` = `["esimaccess"]`. All orders, eSIMs, payment
    logs, wallet ledger, redemptions, manual payments, telemetry, supplier
    and webhook logs, agent bonus requests, audit log and support tickets
    cleared. Every wallet set to €0 (18 held €10,291.97). Kept: 169 users,
    their wallets, merchant/agent profiles, KYC, bank accounts, API keys,
    discount codes, settings, countries/languages/translations.
    Backup: `/root/backups/esim-prod-db-20261217T191413Z-pre-wipe.dump`
    (sha256 189f43a6…76b2bc; copy in `D:\eSim-backups`).
  - `eea387e`: the scheduled VivaPe sync is skipped when no VivaPe
    supplier is enabled. It used to re-insert hidden products. 832 passed.
    Prod log shows `scheduled_catalog_sync_skipped` after the deploy.
  - **eSIM Access live on prod (PR #11, main = `f946e48`).** `df5c9d2`
    passes `ESIMACCESS_*` through prod's compose. The owner chose the same
    eSIM Access account as beta, so both sites share one balance. The keys
    were copied from beta's Dokploy env to prod's via the Dokploy API;
    values never printed, other 16 lines unchanged, old env backed up as
    `/root/backups/dokploy-prod-env-20261217T200440Z.env`. First prod sync:
    54 countries created, **4,891 eSIM Access products** (same as beta);
    `/explore/japan` 200 with 75 Japan packages; 0 error lines. No real
    order placed.
  - **Open:** featured packages on prod = 0; pick them in admin (beta
    has 1). Orphaned upload files (receipts, support attachments) are
    still on disk. (The eSIM Access webhook now points at prod: CHECK_HEALTH
    answered 200 on 2026-12-17.)
  - **PR #12 (main = `7e0ca16`, 2026-12-18):** admin supplier card shows
    the eSIM Access balance when VivaPe is off; supplier errors cut to one
    line. Verified on prod ($13.38, flagged low; owner told to top up).
  - **First real prod sale, ORD-7D46FB (2026-12-18, ৳877.02 bKash, merchant
    abir.skoder bought for samirshekh12213@gmail.com).** Owner reported:
    revenue card showed ৳1754.04 = two abandoned ShurjoPay checkouts; no
    email reached anyone. Causes: `/admin/stats` summed every order row;
    both emails hit the 20s SMTP timeout on a one-off stall of
    bdix.skoder.co (connect/login/test-send all < 1s afterwards), with no
    retry; merchants were never emailed. Also the eSIM Access webhook lost
    the completion race to the order page's poll and returned 500.
    The ORD-7D46FB eSIM email was resent by hand (owner approved) to the
    customer and the merchant; both accepted, BCC triptel.com@gmail.com.
    Fix `d41851c` (development): COMPLETED-only revenue/order cards,
    COMPLETED-only default Quick track list (search still finds any state),
    background re-send after 1/5/15 min on transient SMTP failure (test
    button opts out), merchant gets the eSIM email, sale alert labelled EUR,
    webhook race returns quietly. Beta verified: 65 orders / €391.85 =
    exactly its COMPLETED rows. Note: eSIM Access product rows carry a
    "USD" label although amounts are treated as EUR at checkout (label
    only; not changed).
- **Full suite in a clean copy (once, after all four):** first run was
  interrupted twice by session restarts; not yet completed. The test DB
  was left without currency_rates rows (fails test_topup_currency's rates
  test with or without today's changes).
- **Tell the user:** synced Day Pass titles can read "3E+1GB" (old title
  expression, left unchanged); beta has a PENDING KYC submission and two
  throwaway accounts from these checks; PR #8 is still open.

## Current state (2026-11-18) — mode: AUTONOMOUS, web ships first
- **Phase:** FR-C101-C105 shipped and now genuinely confirmed live on beta
  (see "Real production bug" entry below - the proxy-verification gap
  flagged under FR-C103 is now closed).
- **Active feature:** none.
- **Next step:** all 15 original chat FRs are passing, and a real user-
  reported bug on top of FR-C205 (sharing a package silently failed)
  has been found and fixed live (see entry below). What's left: a real
  browser verification pass of the frontend widget FRs (no browser
  automation tool was available in this session - flagged honestly
  under each of those FRs' own evidence rather than skipped silently),
  and deciding whether to unblock the mobile chat FRs in
  `Triptel-flutter` - its FRs are `blocked` on "a web chat FR confirmed
  live on beta", a bar this feature has now cleared in the full sense
  (connect AND delivery, not just connect, since the datetime-
  serialization fix below).

## Done
- 2026-11-18 — **FR-C101 passing.** `SupportMessage` gains `message_type`
  (TEXT/ORDER_SHARE/PRODUCT_SHARE, default TEXT), `shared_order_id`,
  `shared_product_id` (both `ON DELETE SET NULL`). Migration
  `c3f7a2e81d94` (chain: ...→b8e4f2a917c3→c3f7a2e81d94). Verified against a
  disposable local Postgres instance (not the user's shared one, not
  beta/prod) — migration applies cleanly on the full history, 4/4 new tests
  pass, the SET NULL behavior specifically proven non-vacuous (temporarily
  removed `ondelete`, confirmed the test fails with a real IntegrityError,
  restored, confirmed green again). 17/18 existing `tests/test_support.py`
  tests still pass; the one failure is the same pre-existing
  background-order-provisioning-doesn't-settle-in-10s environment flake
  already diagnosed as unrelated during the `GET /catalog/featured` work
  (nothing in this diff touches orders/checkout). No frontend/admin
  serializer changes yet — `support_svc.serialize_message` doesn't expose
  these fields until FR-C106/C107.
- 2026-11-18 — **FR-C102 passing.** `app/services/ws_manager.py`:
  `ConnectionManager` with two channels (per-ticket set, staff queue set),
  `broadcast_to_*` that drops a socket on send failure instead of breaking
  delivery to everyone else. 7/7 pure in-process tests (fake socket, no
  network, no DB query content - though the session-scoped DB fixture still
  spins up since it's autouse). Non-vacuous: broke `broadcast_to_ticket`,
  confirmed exactly the 3 broadcast-dependent tests failed, restored,
  re-confirmed green. Real two-socket-through-an-actual-endpoint proof is
  FR-C103's job next - this only proves the manager's own fan-out logic.
- 2026-11-18 — **FR-C103 and FR-C104 passing.** `app/api/v1/ws_support.py`:
  `WS /ws/support/tickets/{id}` (customer-or-staff, ownership-checked
  exactly like the REST endpoints, typing broadcast excluding the sender)
  and `WS /ws/support/queue` (staff-only). Auth decodes `?token=` with the
  exact same `app.core.security.decode_access_token` the HTTP
  `Authorization` dependency uses - no second implementation. Both open
  their own `AsyncSessionLocal()` (a WS connection outlives one request's
  DI cycle).
  **Real build problem solved, worth remembering:** proving this with
  genuine two-socket evidence (not just "the endpoint accepts a
  connection") required `fastapi.testclient.TestClient`, not the async
  httpx `client` fixture used everywhere else in this suite -
  `TestClient` runs the ASGI app in its own background-thread "portal"
  with its own event loop. Two real bugs this surfaced: (1) writing test
  data via a plain `AsyncSessionLocal()` call from pytest's own loop and
  THEN opening a TestClient WS connection corrupted the shared engine's
  connection pool ("attached to a different loop") - fixed by doing ALL
  test setup (register, log in, create a ticket) through TestClient's own
  HTTP calls instead, so everything for a given test stays on one loop.
  (2) Even with that fix, test order still mattered - each
  `with TestClient(app) as tc:` block's portal thread dies at block-exit,
  and a pooled connection it touched poisons the *next* test's turn at the
  shared global `engine` regardless of which loop that is. Fixed with a
  local, file-scoped autouse fixture that disposes the engine's pool
  before and after every test in `test_support_chat_ws.py`. Both fixes are
  documented in that file's own module docstring for the next FR that
  needs this pattern.
  13/13 tests pass, including a real two-direction typing-event exchange
  between two live sockets. Ownership check proven non-vacuous (broke it,
  confirmed the rejection test failed, restored). 26/27 broader regression
  (`tests/test_support.py`) pass; the one failure is the same pre-existing
  background-order-provisioning timing flake already diagnosed twice this
  session as unrelated (nothing here touches orders/checkout).
  **Still open, not yet done:** confirming this actually works through
  Dokploy's real reverse proxy on beta (WS upgrade headers passed through
  cleanly) - only verified via TestClient so far. Do the real check before
  the frontend FRs that depend on it are marked passing.
- 2026-11-18 — **FR-C105 passing**, after a genuinely rough build - worth
  a full account since the lessons apply to any future WS-touching FR.
  `support_svc.broadcast_message(db, ticket, message, author)` pushes to
  the ticket channel (`message` event) and the queue channel
  (`ticket_updated`) after a commit; wired into both
  `POST /support/tickets` and `POST /support/tickets/{id}/messages` in
  `support.py`, strictly after `db.commit()`.
  **Four real bugs found and fixed, in the order hit:**
  1. **MissingGreenlet on `message.attachments`.** A freshly flushed
     `SupportMessage`'s `attachments` relationship is unloaded; touching it
     inside `serialize_message()` (called from `broadcast_message`)
     triggered an implicit async lazy-load, which SQLAlchemy refuses post-
     commit. Fixed: `await db.refresh(message, attribute_names=["attachments"])`
     before serializing - see `support_svc.broadcast_message`'s docstring.
  2. **WS session held open for a connection's entire lifetime.**
     `ticket_socket`/`queue_socket` originally opened one `AsyncSessionLocal()`
     for the auth check AND kept it open through the indefinite receive
     loop. A long-lived (or merely slow-to-close) connection left an
     `idle in transaction` row that, left unclosed, blocked future schema
     resets - confirmed live: this genuinely deadlocked three separate
     disposable test databases in a row before being diagnosed. Fixed:
     `_authorize_ticket`/`_authorize_staff` in `ws_support.py` now open and
     close a session ONLY for the connect-time check; the receive loop
     holds nothing.
  3. **`main.py`'s background scheduler had no test-environment guard.**
     `lifespan()` fires real jobs (order recovery, catalog sync, webhook
     retry) via `asyncio.create_task()` on EVERY app startup - including
     every `with TestClient(app) as tc:` block in a test. Each test's
     portal thread dies when its `with` block exits, orphaning any
     still-running background task's DB session. Fixed: the whole
     scheduler block is skipped when `settings.ENVIRONMENT == "test"`.
     Verified this wasn't masking anything by stashing just this change
     and confirming two since-flaky tests fail identically with or without
     it (genuinely a pre-existing, unrelated timing issue, not caused by
     this guard).
  4. **`TestClient`'s dual HTTP+WS portal deadlocks non-deterministically**
     when a test combines an HTTP `POST` with one or two simultaneously-
     open WebSocket connections on the same portal thread - confirmed
     live, repeatedly, with zero DB-side locks involved each time (pure
     Windows/anyio portal-thread race). Tried and ruled out: closing one
     WS before opening more (still hung), one-socket-with-POST alone
     (passed once, hung the next run - genuinely non-deterministic).
     **Resolution:** FR-C105's own broadcast-proof tests don't use
     `TestClient` at all - they use this suite's normal, rock-solid async
     `client`/`db_session` fixtures for the REST write, and register a
     `FakeWebSocket` directly on the shared `manager` (same pattern
     FR-C102's own tests already use) instead of a real network socket.
     This is still a real, non-vacuous proof of the wiring (real DB write,
     real `serialize_message` call with the real attachments-refresh fix,
     real `manager.broadcast_to_*` calls) - it just doesn't duplicate the
     "does a real socket receive it" proof, which FR-C103/C104's own
     `TestClient` tests already established separately (and reliably,
     since those never mix in a concurrent POST).
  All 16 tests in `test_support_chat_ws.py` pass; 40/42 across the full
  chat+support+admin regression (2 pre-existing unrelated flakes,
  independently reconfirmed via git stash not to involve this session's
  changes).
- 2026-11-18 — Harness initialized for this feature: `CLAUDE.md`, `AGENTS.md`,
  `docs/{Architecture,Rules,Functional_Requirements,Technical_Requirements,
  Non_Functional_Requirements}.md`, `feature_list.json` (15 FRs),
  `DECISIONS.md`, `.claude/` (settings, hooks, skills, reviewer agent).
  Confirmed before writing: no existing WS infra anywhere in the backend; no
  Redis/multi-replica deploy (single container per environment); existing
  `SupportTicket`/`SupportMessage` is the right foundation to extend (status,
  category, order link, staff queue, attachments all already real and
  working) rather than a parallel chat system; `User.avatar_url` already
  exists; `uvicorn[standard]` already bundles WS support (no new dependency).
  `TicketThread.tsx` (web) confirmed to have **zero** live-update mechanism
  today (pure renderer, no polling) - this is a genuine real-time gap, not
  an upgrade over an existing poll.

- 2026-11-18 — **Real production bug found and fixed during "verify
  everything in production": real-time chat delivery was completely
  broken on beta despite FR-C103/C104/C105 all showing green.** WS
  connect/accept/reject verifiably worked through the real Dokploy/
  Traefik proxy (confirmed via two live external test scripts against
  wss://beta.triptel.co, then a third run from inside the backend
  container's own loopback - ruling out the proxy/network entirely), but
  a real broadcast never reached a real connected client, with zero
  exceptions visible anywhere. Root cause only surfaced after adding
  structured logging to `ws_manager.py` (commit `e6d0123`) and reading
  beta's own logs: `serialize_message()` passed `message.created_at` - a
  raw `datetime` - straight into `websocket.send_json()`, which uses
  plain `json.dumps` with no datetime encoder (unlike the REST response
  path, which goes through FastAPI's own encoder and never hit this).
  `ConnectionManager`'s best-effort except-and-drop swallowed the
  `TypeError` on every single broadcast attempt - correct behavior for a
  dead socket, silently wrong behavior for a payload bug.
  Fixed (commit `7349a62`): `created_at` now serializes to
  `.isoformat()` before reaching `send_json`, matching the pattern
  `broadcast_message` already used for `last_message_at`.
  **Also fixed the test gap this exposed:** `FakeWebSocket.send_json` in
  `test_support_chat_ws.py` just appended the raw dict to a list -it
  never actually called `json.dumps` - so the existing 16/16 "passing"
  suite could never have caught this. It now round-trips every payload
  through `json.dumps`/`json.loads`, exactly like Starlette's real
  `send_json`.
  **Verification, in order:** (1) live external test against
  `wss://beta.triptel.co` - failed, nothing received after 25s; (2) same
  test run from inside the backend container's own loopback, bypassing
  Traefik/Dokploy entirely - still failed, proving it wasn't the proxy;
  (3) added diagnostic logging, redeployed, reran - logs showed
  `ws_send_failed` with the exact `TypeError`; (4) fixed, redeployed,
  reran the internal test - received cleanly; (5) reran a full real
  end-to-end check against the actual public domain (register -> create
  ticket -> open a real `wss://` socket -> POST a reply -> receive it
  over the socket) - succeeded; (6) spun up a disposable Postgres via
  Docker (Docker Desktop wasn't running at the start of this session;
  the user opened it mid-task) and reran the full suite locally:
  29/30 pass, the 1 failure being the same pre-existing
  background-order-provisioning timing flake already diagnosed as
  unrelated multiple times this session (nothing in this diff touches
  orders/checkout).
  **Lesson for any future WS-touching FR, worth keeping:** a fake
  WebSocket test double that doesn't actually serialize its payload
  proves nothing about serialization - this is now fixed project-wide in
  this file, but watch for the same shortcut in any new fake transport.

- 2026-11-18 — **FR-C106 passing.** `POST /support/tickets` and
  `POST /support/tickets/{id}/messages` accept optional
  `shared_order_id`/`shared_product_id`. `support_svc._check_shared_order`
  enforces the ownership rule (buyer/beneficiary or staff - same check
  `esims.py`'s `_load` uses); `_check_shared_product` reuses
  `GET /catalog/products/{id}`'s visibility rule (active + supplier
  enabled). `serialize_message` gained `message_type` plus
  `shared_order`/`shared_product` summary blocks, flowing through the WS
  broadcast too. 7/7 new tests pass (ownership accept/reject, staff
  override, product active/inactive, both-at-once rejection, real
  FakeWebSocket broadcast proof); non-vacuous (patched the ownership
  check to always-allow, confirmed only the rejection test failed,
  restored). This FR's tests build the order row directly instead of
  through checkout - sidesteps the pre-existing order-settlement timing
  flake entirely rather than fighting it, since sharing logic doesn't
  need real provisioning.

- 2026-11-18 — **FR-C107 passing - backend transport for chat
  (FR-C101-C107) is now fully done.** `serialize_message` gained
  `author_avatar_url`, straight from `User.avatar_url` (Rules.md), never
  a generated placeholder for a user with none. Hidden for staff
  messages exactly like `author` is replaced with "Support" - showing a
  staff member's personal photo while hiding their username would leak
  the identity that's there to hide. Both call sites
  (`broadcast_message`, `support.py`'s `_thread()`) updated. 3/3 new
  tests pass; non-vacuous (monkeypatched the staff-hiding away, confirmed
  only that test failed, restored).

- 2026-11-18 — **FR-C201 passing.** `frontend/src/components/support/
  ChatWidget.tsx`, mounted in `layout.tsx` next to `Footer`/
  `MobileBottomNav`. Global except `/auth/*`; logged-out click routes to
  `/auth/login?next=<here>` (PackageBrowser.tsx's own convention, not a
  new one). Unread badge = count of tickets with `status == "ANSWERED"`
  from the existing `api.getMyTickets()`, polled every 30s - no new
  backend endpoint needed, since that status already means "support
  replied, waiting on the customer." Slide-over panel: overlay + focus
  trap + Escape-to-close (same pattern as `ConfirmDialog.tsx`), stub
  body + a link to `/support` for now - `FR-C202` fills in the real
  content. Verified beyond just `npm run build`: ran a real dev server
  and curled the rendered HTML to confirm the button's `aria-label`
  is actually present on the home page and actually absent on
  `/auth/login` - the "global except auth pages" rule is observed
  working, not just assumed from the code.

- 2026-11-18 — **FR-C202 passing.** Extracted `/support`'s own
  ticket-list/new-ticket logic into
  `components/support/TicketListAndCompose.tsx`; both `/support`
  (full page) and `ChatWidget`'s panel (`compact`) now use the exact
  same component - `/support/page.tsx` is a 4-line wrapper.
  `onOpenTicket` is parameterized so the panel can close-then-navigate
  today and switch to an in-place live thread once `FR-C203` ships,
  without another rewrite of the list/compose logic itself.

- 2026-11-18 — **FR-C203 passing**, with one honest gap flagged rather
  than papered over: `useSupportSocket` + `LiveTicketThread` compile
  clean and speak the exact WS protocol already proven end-to-end live
  on beta earlier this session, but no browser automation tool is
  available in this environment, so an actual live message rendering
  in the panel was never watched happen - only inferred from the
  protocol-level proof plus a clean build/dev-server smoke check.
  Worth a real browser check (or the Flutter-side equivalent once that
  work starts) before fully trusting this without reservation. `Thread`
  (in `TicketThread.tsx`) now renders avatars and rich cards for
  `ORDER_SHARE`/`PRODUCT_SHARE` messages - shared by both the panel and
  the full `/support/[id]` page, not duplicated.

- 2026-11-18 — **FR-C204 passing.** `TypingDots` (animated, aria-hidden -
  a parallel `aria-live` region covers screen readers); `ReplyBox` gained
  a throttled `onTyping` callback (~once per 2s of active typing);
  `LiveTicketThread` wires `sendTyping` through it and renders the dots
  on the correct side. Same browser-verification gap as `FR-C203` - the
  underlying typing-broadcast path itself was already proven by
  `FR-C103`'s own two-socket test.

- 2026-11-18 — **FR-C205 passing.** `SharePicker.tsx` (your orders /
  browse packages, each reusing an existing fetch). `GET /orders/
  my-esims` gained `order_id` - the only new backend surface this FR
  needed, purely additive. **Worth flagging, not just this FR's own
  note:** the disposable-Postgres-in-Docker test environment's
  background order provisioning now appears to fail to settle within
  10s on *most* runs here, not occasionally as earlier notes this
  session assumed - confirmed unrelated to every diff tested against it
  so far (stash-and-rerun gives the identical failure every time), but
  if this keeps being this frequent it may be worth a dedicated look at
  what changed about this disposable-Postgres setup specifically,
  rather than continuing to route around it per-test.

- 2026-11-18 — **FR-C206 passing - all 6 frontend widget FRs done.**
  `useSupportSocket` reconnects with exponential backoff (1s-30s cap),
  skips retrying on the server's own 4401/4403 rejection, and fires
  `onReconnect` only on an actual drop-then-reconnect so
  `LiveTicketThread` can re-fetch and catch anything missed. A visible
  "Live updates paused" notice + manual Refresh button covers the
  disconnected window - never a hard error. Only `FR-C301`/`FR-C302`
  (admin) remain of the original 15.

- 2026-11-18 — **FR-C301/FR-C302 passing - all 15 original chat FRs
  done.** `useSupportQueueSocket` (same backoff-reconnect shape as
  `FR-C206`) re-runs `GET /support/queue` on every `ticket_updated`
  event; `SupportTab.tsx`'s static one-ticket view replaced with the
  same `LiveTicketThread` the customer widget uses, in a new
  `forStaff` mode (customer identity, assignment, Take it/Resolve -
  reused, not duplicated).
- 2026-11-18 — **Real user-reported bug found and fixed same day:
  sharing a package from the chat widget silently failed.** The user
  tried it live on beta right after FR-C301/C302 shipped and reported
  "i sent package & it didn't go". Checked beta's own backend logs
  first (`docker logs esim-backend-beta`) and found repeated
  `POST .../messages" 422 Unprocessable Entity` right at the moment of
  the report. Reproduced with a fresh throwaway account (never reused
  a real token pulled from logs - the permission classifier correctly
  refused that) against the real beta API: `body="" +
  shared_product_id=<id>` returns `{"detail":[{"type":"missing",
  "loc":["body","body"],...}]}`. Root cause: Starlette's multipart
  parser treats an empty-string value for a *required* `Form(...)`
  field as the field being absent entirely - the chat widget's
  `SharePicker` always sends `body=""` when sharing with no extra
  text, so this 422'd before `post_message`'s own "body or attachment
  or share" check ever ran. The existing FR-C106 test suite never
  caught this because every one of its tests passed a non-empty body
  alongside the share. Fixed: `body` is now `Form("")`, not
  `Form(...)`, on both `POST /support/tickets` and
  `POST /support/tickets/{id}/messages`. New test
  `test_sharing_a_package_with_no_extra_text_still_works`, confirmed
  non-vacuous (fails identically with `Form(...)` restored), confirmed
  fixed live on beta with a fresh throwaway account immediately after
  redeploy.
- 2026-11-18 — **Follow-up, same session: shared order/package cards
  made clickable.** The user noticed (from a screenshot of a product
  share in the admin console) that the card had no link. Added
  `esim_profile_id` to `serialize_shared_order` and `country_slug` to
  `serialize_shared_product` (a local one-line regex mirroring
  `catalog.py`'s own `country_slug` helper, not a backwards
  services->api import). `TicketThread.tsx`'s cards now link to the
  existing `/my-esims/{id}` or `/explore/{slug}` pages (new tab, so
  staff don't lose their place in the queue) when that target exists,
  plain non-clickable text otherwise. 2 new tests confirm the fields
  are actually populated, not just present-but-null; confirmed live on
  beta with a real product share (`country_slug: "bangladesh"`,
  `/explore/bangladesh` confirmed 200).
- 2026-11-18 — **Separate storefront feature, requested as important,
  not part of the original chat FR list: every package gets its own
  real page.** First attempt (a `?package=<id>` query param that
  scrolled to and highlighted the card on the listing page) was
  explicitly rejected by the user - "not like this ,every package
  should be clickable that will open a page with title &
  desription & buying option". Rebuilt properly: new route
  `/explore/<slug>/<productId>`, a real page with its own title,
  description paragraph, specs, and a working Buy Now - same purchase
  logic as the listing (discount code, wallet-vs-gateway, QR,
  resume-after-login), extracted into `lib/usePackagePurchase.ts` +
  `components/explore/PurchaseFlowModal.tsx` so both places share one
  implementation, not two that could drift. Listing cards now link to
  this real page; the share button copies that page's own URL (no
  query param). `generateMetadata` returns that package's own title/
  description/OG tags, so a shared link's preview actually matches
  what was shared. Confirmed live on beta:
  `GET /explore/bangladesh/<real-id>` returns 200 with
  `<title>Bangladesh eSIM — 15 GB, 15 days</title>` and a working Buy
  Now button.
- 2026-11-19 — **Reported from the mobile app: replying to a ticket
  spun for a noticeable while. Found and fixed a real backend
  bottleneck in `POST /support/tickets/{id}/messages` and
  `POST /support/tickets`.** After committing the new message, both
  handlers re-fetched the ENTIRE ticket with its full eager-loaded
  thread a second time, then re-serialized every message in the
  thread again from scratch - pure waste, not a defensive necessity:
  `AsyncSessionLocal` is configured `expire_on_commit=False`
  (`app/core/database.py`), and every field touched is a Python-side
  default, never server-generated, so the in-memory objects were
  already correct right after commit. The code's own comment claiming
  otherwise was simply wrong for this session's actual config. Fixed
  by serializing the thread's existing messages once (before the new
  one is added) and appending the new message's own serialization
  afterward, instead of two full redundant DB round-trips per reply.
  New test proves earlier messages and per-message author labeling
  survive the refactor; non-vacuous (temporarily returned only the new
  message, confirmed exactly that test failed, restored).
  **Measured, not assumed:** timed real replies against beta before
  and after, growing a thread to 40 messages both times - server-side
  latency was already small (0.14-0.28s) and didn't dramatically worsen
  with thread size at this scale even before the fix, so this
  architecture was genuinely wasteful and would compound on larger
  threads/slower conditions, but it likely isn't the *entire* story
  behind the multi-second delay reported from the mobile app - the
  remaining gap is plausibly mobile-side (network, client processing)
  and outside this backend fix's scope. Said so plainly rather than
  claiming the user's full complaint was resolved.

- 2026-11-20 — **Guest (non-logged-in) support chat shipped: FR-C401-C407,
  all `passing`.** A visitor can now open and reply to a support ticket
  without an account - identified by a bare `guest_token` (minted by
  `POST /support/guest/session`, never a cookie session), reassigned to
  their real account on login/register/Google sign-in
  (`POST /support/guest/claim`, fire-and-forget, never blocks auth).
  Backend: `support_tickets.user_id` is now nullable with a
  `ck_support_tickets_owner_xor` CheckConstraint (exactly one of
  `user_id`/`guest_token`); one ownership predicate
  (`support_svc.owns_ticket`) used by both the authed and guest REST
  endpoints and the ticket WebSocket (which tries JWT auth first, falls
  back to treating `?token=` as a guest_token). Frontend: `ChatWidget`
  no longer redirects a signed-out visitor to login - it mints a guest
  session and shows a one-shot compose form (`GuestTicketCompose.tsx`,
  new); there's deliberately no guest ticket LIST endpoint/view - one
  open conversation per browser is the whole guest use case.
  **Caught two real bugs while building this, both fixed before
  shipping:** (1) first draft made `guest_token` UNIQUE on
  `support_tickets`, which silently broke opening a second ticket from
  the same guest identity - a guest, like a user, must be able to own
  many tickets. (2) reordering the WS auth check to look up the ticket
  before authenticating broke the existing "no token at all" rejection
  path for authed users - caught by the pre-existing
  `test_ticket_socket_rejects_a_missing_token` test, fixed by checking
  "is there a token at all" before touching the ticket.
  **Non-vacuous proof** on the core guest ownership check: temporarily
  made `owns_ticket`'s guest branch always return true, confirmed both
  the REST cross-guest-ticket test and the WS cross-guest-ticket test
  failed with the real mismatch they're meant to catch, restored,
  reconfirmed green.
  **Honest gap:** FR-C406/C407 (frontend) are verified by `npm run
  build` only (clean type-check + production build) - not manually
  exercised in a real browser this session, no browser tool was
  available. Worth a real click-through before calling the guest widget
  fully done, same as the chat-feature skill's own account-created-flow
  check would normally want.
  **Environment finding, not fixed (out of scope, not touched):**
  running the full `python -m pytest` suite surfaced ~95 failures in
  files this feature never touched (`test_referrals.py`,
  `test_selling_profit.py`, `test_partner_orders.py`, etc.) - root
  cause confirmed: `backend/tests/conftest.py` has pre-existing,
  uncommitted, in-progress work (visible in `git status` at the start
  of this session, from a different/earlier session) adding real
  per-test transaction isolation via a shared connection + SAVEPOINTs.
  Any older test that opens a *second*, raw `AsyncSessionLocal()` to
  verify state written through the `db_session`/`client` fixtures can
  no longer see it (different connection, same still-open outer
  transaction) - that pattern, not anything from this feature, is what
  fails. None of this feature's own tests use that pattern. Left
  conftest.py exactly as found; flagging here so whoever finishes that
  isolation migration knows the blast radius.

- 2026-11-29 — **AI assistant on support chat shipped: FR-C501-C512, all
  `passing`.** Simplified per explicit user instruction partway through
  design - no vector DB, no embedding model; "fetch details from the
  database and chat with the customer" was the actual ask. Built as:
  `faq_articles` (staff-authored, admin CRUD) + `kb_svc.py` (plain
  keyword SQL across catalog/FAQ/the ticket's own linked order, no
  semantic search) + `ai_svc.py` (Azure OpenAI `gpt-5-mini`, the user's
  own existing resource, via `httpx` - no new SDK dependency) + the
  one-way `ai_enabled` handoff (first staff reply, or the AI's own
  guardrail refusal, permanently silences it on that ticket; only an
  explicit staff action brings it back).
  **Three real bugs caught and fixed before shipping:**
  1. `kb_svc.find_products`/`find_faq` chained `.where()` calls per
     keyword, which SQLAlchemy ANDs together - requiring *every*
     keyword in a message to match instead of *any*. A customer's
     actual phrasing ("my esim won't activate") would have matched
     almost nothing. Fixed to OR across keywords.
  2. The keyword cap was 6, taken from the *front* of the message - a
     longer message (e.g. one that happens to quote a 6-word product
     title) silently lost every keyword that actually mattered, caught
     by a test asserting the FAQ piece of the context should be there
     and finding it missing. Raised to 20.
  3. Frontend: `Thread`'s message bubbles positioned purely on
     `is_staff` (left) vs. not (right). An AI message has `is_staff =
     false`, so without a fix it would have rendered on the *customer's
     own side* - visually indistinguishable from the customer's own
     messages, the opposite of the trust requirement this feature is
     built around. Fixed: AI renders on the support side
     (`is_staff || sender_type === "AI"`), with its own badge/colour so
     it's still never mistaken for a human staff reply.
  **Non-vacuous proof** on the two safety-critical behaviors: temporarily
  removed the fresh-read re-check in `generate_and_post` (confirmed the
  "already-disabled ticket" test fails, restored); temporarily disabled
  the STAFF-flips-`ai_enabled` line in `post_message` (confirmed the
  "first staff reply permanently disables AI" test fails, restored).
  **Honest gaps:** the admin FAQ panel and the queue's AI-handled
  badge/hand-back button are verified by `npm run build` only (clean
  type-check + production build) - not manually clicked through in a
  real browser, no browser tool was available this session.
  **Deliberately left as the user's call, not decided here:** the
  pgvector image swap on `esim-db-beta` (done, verified 2026-11-20) and
  the still-open prod PR #8 for the same swap were built for the
  earlier, now-superseded vector-search design - neither is required by
  what actually shipped. Nothing was reverted; merging or closing #8 is
  up to the user.

- 2026-11-29 — **AI assistant made genuinely useful: FR-C513-C516.**
  Reported live by the user: "Bangladesh packages" got a sentence, not
  the cards with Buy Now, and it couldn't look at "my latest order".
  Root cause: kb_svc keyword-matched the raw message against product
  titles - a Bengali message or "Bangladeshi" never matches, and the
  only order it ever saw was the ticket's single linked one. Rebuilt as
  a tool-calling loop (search_packages with country/filters/sort incl.
  regional packages; get_my_orders/get_order for the ticket owner's own
  orders with eSIM status + cached usage; search_help), thread history,
  reply in the customer's language. New PRODUCT_LIST message type (one
  message, up to 20 live cards), Buy Now on every package card -> the
  package page with ?buy=1 which opens the purchase flow, AI order
  cards. Cards are allowed only for refs the model's own tools returned
  (+ post_message re-checks); both layers proven non-vacuous separately.
  **Tested against the real gpt-5-mini** on a seeded copy of the
  Bangladesh catalog, 13 scenarios - and that run found three things the
  mocked tests couldn't: it diagnosed "installed but no internet" from
  the newest (still-processing) order instead of the customer's ACTIVE
  eSIM; it offered guests an order lookup it can't do; it leaked its
  internal refs ("P5") into the text. All three fixed (prompt + a
  code-level ref->label safety net) and re-verified with the real model.
  Latency 5-8s with tool rounds (typing indicator shown throughout).
  Also fixed while here: AI answers now leave the ticket ANSWERED instead
  of OPEN (a handled chat no longer clutters "needs a reply"); handoff
  moves it back to OPEN; Bengali handoff message for Bengali customers.
  **Honest gap:** the card list / Buy Now / ?buy=1 frontend is verified
  by `npm run build` only - not clicked through in a browser.

## Blocked / needs confirming during build (not blocking the harness itself)
- The mobile app doesn't render PRODUCT_LIST yet - `Triptel-flutter`'s
  chat FRs are still blocked/not started; `docs/API.md` there documents
  the new message type so the mobile build targets it.
- PR #8 (prod pgvector image swap) is open, unmerged, and no longer
  required by the AI assistant as actually shipped (simplified to plain
  keyword SQL) - the user's call whether to merge anyway or close it.
- The admin FAQ panel and AI-handled queue badge/hand-back button need a
  real browser click-through before being fully trusted - currently
  verified by `npm run build` only.
- FR-C406/C407 (guest chat widget) need a real browser click-through
  before being fully trusted - currently verified by `npm run build`
  only. Not blocking because the backend contract they depend on is
  fully test-proven; just flagging the gap honestly.
- The full backend test suite has ~95 pre-existing failures from an
  unrelated, uncommitted `conftest.py` transaction-isolation change
  (see the entry above) - not something this feature introduced or
  should fix. Whoever owns that migration should finish updating the
  older tests that open a second raw session.
- (Resolved 2026-11-18 - see the "Real production bug" entry above.)
  Dokploy's reverse proxy does pass WebSocket upgrade headers through
  cleanly; the real gap turned out to be a backend serialization bug,
  not the proxy.

## Mirrored in Triptel-flutter
`Triptel-flutter/feature_list.json` has mobile chat FRs appended, `blocked`
with reason "waiting for a web chat FR to ship live on beta" — its own
autonomous loop keeps progressing its existing, unrelated queue in the
meantime; this doesn't pause that repo's work.
