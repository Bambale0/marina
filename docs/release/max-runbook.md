# MAX: release candidate / activation

MAX is a second private-chat transport for the existing Marina backend. It does not
replace Telegram or duplicate the content, SQLite database, published tariffs, CRM
or payment ledger. No live token or production subscription was used in development.

## Identity compatibility

Telegram account routes remain positive integers. MAX account routes are the distinct
namespace `max:<positive int64>` stored in the legacy unique `accounts.telegram_id`
column (SQLite retains nonnumeric text). Existing rows, account IDs, object ownership,
sessions and receipts are unchanged. Only authenticated private MAX webhooks can
introduce MAX users. Equal numbers on different platforms never link accounts.
Separate MAX_ADMIN_IDS controls MAX operator privileges. This compatibility bridge
avoids a destructive migration; renaming the legacy field is a separate project.

## Deployment prerequisites

- MAX bot registered and moderated in business.max.ru.
- HTTPS public origin already configured for Marina; endpoint /api/webhooks/max.
- Configure `MAX_CA_FILE` to an operator-installed PEM bundle from the official
  [Gosuslugi certificate page](https://www.gosuslugi.ru/crt). The bundle is loaded
  only into MAX API TLS requests, in addition to default system trust. Keep it
  outside the repository, with restricted write access and readable by the service.
  On neuron the default trust failed; the official root/sub bundle established TLS
  and GET /me returned HTTP 401 without a token on 2026-12-05.
  Do not disable TLS verification.
- Set secret values only in the existing protected environment file; never Git/chat/log.
  `MAX_BOT_TOKEN`, `MAX_WEBHOOK_SECRET` (generate at least 32 random URL-safe characters),
  `MAX_BOT_USERNAME`, `MAX_ADMIN_IDS` (numeric IDs from /id).
- Keep `MAX_BOT_ENABLED=0` and `MAX_SALES_ENABLED=0` until the release is approved.
  After deploying a verified build, set MAX_BOT_ENABLED=1 and restart the web and
  dedicated MAX worker through the existing runbook. Leave Telegram polling unchanged.
- Have the specialist approve and publish a new privacy-policy revision covering MAX,
  with `max_processing_approved: true`, separate consent text, marketing text,
  and explicit marketing choice. No clinical or legal text is fabricated in code.
- Published operations policy may set `max_group_url` and
  `max_specialist_contact_url` (HTTPS max.ru links). Telegram links remain untouched.
- Enable sales only after verifying the existing provider's terms for MAX, reviewing
  the offer, published products (RUB; web_sales_approved) and operations policy
  `max_sales_approved: true`; then set MAX_SALES_ENABLED=1. Stars are never used in MAX.

## Activation and verification

Run the following using the same protected environment as the deployed service:

    python -m marina.cli max-subscribe
    python -m marina.cli max-status

The first command verifies the token via GET /me, refuses unrelated subscriptions,
registers the three update types with the configured secret, then checks the result.
The second checks authentication and subscription without printing token or secret.
Do not start a parallel long-polling consumer. Verify /id, /start, /menu and /admin
from an actual MAX account. Use a test client account for the complete paid video
scenario and verify the provider's independently confirmed receipt, private upload,
one CRM task, specialist notification, and delivery to the same MAX client.
Check normal Telegram actions before and after. Use the existing rollback runbook.

Webhook request bodies are stored only while pending or processing; completed
events retain a hashed deduplication key for seven days. Ambiguous failures become
uncertain rather than replaying a potentially committed business operation; the
admin operations endpoint exposes counts. Inspect those before any manual retry.
Existing payment ledger guarantees and outbox checkpoints stay authoritative.
MAX may remove a webhook after eight hours without successful responses: monitor
max-status and the inbox. File transfer is bounded to Marina's 20 MB policy and
only approved HTTPS CDN suffixes (default okcdn.ru, max.ru, mycdn.me). No bot token
is sent to CDN servers. No automatic replay of ambiguous API POST; explicit
attachment.not.ready is retried with bounded backoff.

## Official contracts checked 2026-12-05

- https://dev.max.ru/docs-api/changelog-api/
- https://dev.max.ru/docs-api/methods/POST/subscriptions/
- https://dev.max.ru/docs-api/objects/Update/
- https://dev.max.ru/docs-api/methods/POST/messages/
- https://dev.max.ru/docs-api/methods/PUT/messages/
- https://dev.max.ru/docs-api/methods/POST/uploads/
- https://dev.max.ru/docs-api/methods/GET/videos/-videoToken-/
- https://dev.max.ru/docs-api/use-cases/sending-messages/media/
- https://dev.max.ru/docs/legal/rules

Live moderation, CDN response shapes, the signed webhook, real payment return and
end-to-end parity are acceptance gates, not claimed by unit tests.


## Platform-specific catalogue PDFs

Telegram retains its original SQLite assets byte for byte. MAX's media boundary
selects a separately reviewed version by SHA-256 of the original material blob.
For a catalogue material without an approved matching variant, delivery fails closed.
Personal reports are not rewritten.

Place approved PDF files under a private directory readable by Marina, with names
`<original asset_id>.pdf`. Set MAX_PDF_MANIFEST to the manifest.json in the same
directory. Each entry contains asset_id, sha256 (original), max_sha256 (edited),
and status "approved". Keep drafts separate; review every edited page and link
before marking approved. Do not copy document bytes into Git. The stable routes
/bot/max/group and /bot/max/contact resolve only the published MAX operations
policy URLs; /bot/max resolves the configured bot. Missing or disabled
destinations return 503 rather than redirecting to Telegram or invented MAX accounts.

## Existing Telegram content parity

Use the shared current catalog, tariffs, T-Bank/Lava selection and bank webhook.
Outbound MAX messages translate known legacy channel/contact links from the
published funnel configuration into the stable public MAX redirects, keeping
bank links and underlying snapshots intact. Telegram output is unchanged.

Publish a separate privacy policy with type "privacy", scope "max" and
max_processing_approved=true only after specialist review. The Telegram policy
and its existing consents remain current for Telegram. Public paths are
/privacy/max and /privacy/max/consent. Publish a separate offer template with
type "offer", scope "max", source_offer_id equal to the current unscoped offer
ID. MAX guide and consultation quotes retain the shared price/policy and store
the separate offer snapshot. If the underlying offer changes, review its MAX
copy before accepting new orders. Public offer path: /offer/max.

The production candidate documents can be staged as drafts from the published
source versions; do not copy approval metadata or approve on the specialist's
behalf. Do not mark PDF variants approved before reviewing the edited pages and
their link destinations. Keep MAX_BOT_ENABLED=0 until deployment and approval
gates are satisfied; MAX_SALES_ENABLED is the separate operator feature flag.

## Dedicated MAX worker (latency fix)

The deploy script installs and enables marina-max-worker.service and stops the
previous consumer before switching releases. The ordinary worker handles outbox
and deadlines only. Use one systemd MAX service; two threads claim events
atomically, with at most one processing event per route. Never start a second
manual consumer alongside it. Pending rows survive a restart; ambiguous expired
claims are still marked uncertain, not replayed. A live local claim is not
expired even after its lease deadline.

Inspect journalctl -u marina-max-worker for JSON max_inbox_processed records
(queue_wait_ms, processing_ms, status) and max_api_request records (duration_ms,
method, status). No client content, token, or route is logged. Aggregate these
records into latency percentiles in the monitoring system. The callback ACK uses
a shorter timeout; no new retries or changes to payment semantics are introduced.
TLS contexts are reused until the CA file timestamp changes; HTTP connections
are not pooled in this change. Check both workers, health and actual MAX buttons
after deployment. Rollback must restore the previous worker units and stop the
new MAX worker if the older release consumed MAX inside its ordinary worker.
