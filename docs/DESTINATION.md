# Destination: where the Pi sends the logs

A common requirement is that logs upload to an online store that a site build, or a validation step, can scrape or pull.
Syslog-style services were considered; whole-file object storage is the better fit for rebuilding files exactly.

Constraints we keep: the Pi's `/srv/dx8-logs/<SN>/` stays the source of truth and offline buffer; uploads retry until
acknowledged, are idempotent, never duplicate; a per-file sha256 lets the puller prove a file is complete; the pulled
output goes to **mapping and validation first**, never straight to the site.

## Our volume (measured from the 11-14 sample batch)
12 files = 1.24 MB, 15,683 lines (about 103 KB and 1,300 lines per file, about 78 bytes per line). Assume "a handful" = 5 logs a day:
**about 150 files, 15.5 MB, about 196,000 lines per month**; about 0.19 GB per year. Everything below is priced at that.

## Options (prices read from the vendor pages on Dec 5, 2026; confirm at sign-up)

| Option | Monthly cost at our volume | Retention | API the build/validation can query | Fit for "rebuild files exactly" |
|---|---|---|---|---|
| **Cloudflare R2** (whole files) | **$0.00** (free tier: 10 GB-month storage, 1M Class A, 10M Class B ops; then $0.015/GB-month, $4.50/M writes, $0.36/M reads, **$0 egress**) | as long as we keep it | S3 API (list, get) with a separate read-only token | Best. Atomic whole objects, conditional PUT, ack = HTTP 200. |
| **Vercel Blob** (whole files) | **about $0.00 on Hobby** (1 GB storage, 2,000 advanced ops, 10 GB transfer included); on Pro (already $20/mo for the team) about $0.01 (storage $0.023/GB-month, uploads/lists $5/M, plus transfer) | as long as we keep it | `@vercel/blob` `list()`/`get()` in the build or in downstream tooling; same Vercel team | Good, but see "Why not Vercel Blob". |
| **Papertrail** (syslog) | **$0** on the Free plan *if* we stay under 50 MB/month; **$7/mo** for the 1 GB plan | Free: 48 h search, 7 days archive. $7 plan: 1 week search, 1 year archive | REST API + downloadable archives | Possible, awkward. See below. |
| **Better Stack Logs** (syslog) | **about $0**: free tier is 3 GB/month retained 3 days; pay-as-you-go ingestion $0.15/GB (US) and retention $0.08/GB-month, so 50 MB is under a cent (I could not confirm whether a minimum charge applies when going past the free tier) | Free: 3 days. Paid bundles: 30 days (Nano $45/mo monthly, US, per its pricing page) | HTTP/SQL query API | Possible, awkward, short retention. |
| **Grafana Cloud Loki** (syslog) | **$0** Free: 50 GB ingest/month, **14 days** retention; Pro $19/mo platform fee, 30 days | 14 d free / 30 d Pro | LogQL HTTP API | Possible, awkward, short retention. |

Sources: Cloudflare R2 pricing https://developers.cloudflare.com/r2/pricing/ ; Vercel Blob pricing
https://vercel.com/docs/vercel-blob/usage-and-pricing , Vercel plans https://vercel.com/pricing , Blob overview
https://vercel.com/docs/vercel-blob ; Papertrail https://www.papertrail.com/plans/ and
https://www.papertrail.com/solution/free-syslog/ (free plan: 48 h search, 7 days archive) and
https://www.capterra.com/p/180057/Papertrail/pricing/ (Free: 50 MB/month; 1 GB plan $7) and
https://www.papertrail.com/help/usage-and-payment/ (each message counts its length plus 50 bytes);
Better Stack https://betterstack.com/logs/pricing ; Grafana https://grafana.com/pricing/ .
Not verified: Cloudflare's sign-up requirements, any plan changes after Dec 5, 2026.

## Why a syslog service is the weaker fit (even though it is what was asked for)

A syslog-style service takes **lines**, not files. To rebuild a file exactly we would tag every line with
`sn=2603000001 ch=1 nnn=112 file="LiPo[Storage_112_CH1].txt" line=1384` plus a final per-file record `sha256=... lines=... bytes=...`,
and the puller would sort by line number, drop duplicates (syslog delivery is at-least-once), detect gaps and check the sha256.
That works, but:
* **Volume:** the tags add roughly 110 bytes to every 78-byte line, and Papertrail bills message length + 50 bytes. 196,000 lines x about 240 bytes is about 47 MB/month: right at the 50 MB free cap, so a busy month tips us into $7/month.
* **Retention:** 48 hours of search on Papertrail's free plan, 3 days on Better Stack's, 14 days on Grafana's. The puller would have to run inside that window or fall back to downloading archives. (The Pi archive would still have everything, but then the online copy is not something the build can rely on.)
* **Acknowledgement:** plain syslog over TCP/TLS has no per-message ack. "Retry until acknowledged" would need a custom side channel.
* **Whole-file integrity** is something we have to rebuild ourselves, instead of the store giving atomic objects.
* The rsyslog daemon on the Pi (`imfile`) tails files and cannot give us "only after the last line is complete" or the exact byte copy; our copier already does.
If a syslog service is still preferred, the archive on the Pi has everything needed to add a `dx8-syslog` sender later (tag format above); it is not built.

## Pick: Cloudflare R2 over the S3 API  (about $0.00/month at our volume)

* Free tier covers us for decades: 0.19 GB/year vs 10 GB free; about 300 writes (log + manifest per file) and a few hundred reads a month vs 1M/10M free.
* Documented, standard S3 protocol with AWS Signature V4, so the Pi needs no SDK (stdlib Python, validated against AWS's published SigV4 test vector). The same client speaks AWS S3 (virtual-hosted-style on `*.amazonaws.com`, regional endpoint and region such as `us-west-2`) and path-style R2, Backblaze B2, or MinIO. Endpoint, region, addressing, and least-privilege permissions are in `etc/upload.env.example`.
* **Scoped credentials:** the Pi gets a token limited to one bucket (read+write), the puller gets a separate read-only token. A leak of the puller token cannot alter data.
* **Idempotent and no duplicates by construction:** immutable keys `<prefix>/<SN>/<sha256>/<name>`; PUT with `If-None-Match: *`. R2 and AWS S3 both return 412 Precondition Failed when the key exists (treated as success, not retried). AWS may return 409 ConditionalRequestConflict on a race; that is retried. A retry of an identical file is a no-op.
* **Completeness proof:** the manifest object (size, lines, sha256, charger, NNN, channel, name) is written last; the puller refuses files without a manifest or whose bytes do not match it.
* Zero egress fees, so pulling every day costs nothing.

Trade-offs of R2: it is a new vendor and account (Cloudflare) for a site that otherwise lives on Vercel; it is not queried by the Next.js build directly (by design: validation runs first); no built-in log search (we have none needed; the files are the product).

## Why not Vercel Blob (the runner-up)
It fits the existing stack and costs about the same. Reasons it lost, none fatal:
* Writing from a non-JS device uses the REST endpoint `https://blob.vercel-storage.com/<pathname>` with an `x-api-version` header, whose protocol is not documented in the Blob docs I read; when a user asked how to call Blob without an SDK, Vercel staff replied that a non-SDK client (Java in that thread) is not officially supported (https://community.vercel.com/t/interacting-with-vercel-blob-from-our-java-app/1136). A silent API-version change could break the Pi, which we cannot easily update.
* The upload credential is a long-lived read-write token for the whole store (the docs call it a fallback for code outside Vercel); there is no read-only variant for the puller documented in what I read.
* Hobby is hard-limited (no access once limits are exceeded) and not meant for commercial use; plan status of the Vercel team is unknown.
If staying on Vercel is preferred, the change is a second backend in `uploader.py`/`puller.py` (about 60 lines); the manifest and key layout stay the same.

## How the build pulls and rebuilds files
`tools/dx8-pull --out DIR` (stdlib Python, read-only credentials): lists `<prefix>/`, fetches each manifest, downloads the file,
verifies size, sha256, line count and that it ends on a newline, then writes `DIR/<SN>/<original name>` plus a per-serial
`MANIFEST.sha256` and `PULL_REPORT.json` (ok / bad / incomplete / conflicts / superseded). Files without an acknowledged manifest are
reported as incomplete and not written. It is incremental (`.pull-state.json`). Its output folder, one folder per charger with original names,
is the plain-folder input a typical ingest already takes. The site build consumes only what validation publishes.
