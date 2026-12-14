# InstaFoods Food Vendors synchronization

The Food Vendors section at https://lonestarhalalfest.com/#food-vendors reads the same public catalog represented by https://instafoods.us/api/foods/catalog/public. The complete public payload is retained at `/data/instafoods-catalog.json`; menu links open the canonical InstaFoods store using the exact source ID.

The `Hourly InstaFoods catalog sync` GitHub Actions workflow checks the canonical URL at minute17 of every hour in UTC, and when manually dispatched. GitHub may start scheduled work later during congestion. A successful sync records its source revision, counts, completion time and run URL at `/data/instafoods-sync-status.json`. The last168 outcomes are retained at `/data/instafoods-sync-log.json`.

The updater checks duplicate store/menu IDs, complete counts, prices, image URL formats and public ordering gates before writing. It retains every public store and menu field without changing prices, photos, modifiers or claim status. Removed IDs disappear through full-snapshot reconciliation. Request timestamps alone do not cause catalog changes. Only the bounded Food Vendors section is generated; everything outside it is byte-preserved, including marketplace, portal, festival, donation and other current site features.

Each run rebuilds against the latest main branch and uses normal fast-forward pushes. Concurrent changes cause a bounded re-read/retry rather than an overwrite. The workflow explicitly requests the existing GitHub Pages build because automatic-token commits do not themselves trigger a Pages build.

To pause automatic catalog updates, set `enabled` to `false` in `food-vendors-sync.json`. The workflow then records `paused`, makes no source request and preserves the last verified catalog. Re-enable the flag to resume. Disabling the workflow in GitHub Actions also stops its hourly trigger.

Transient network failures and eligible HTTP errors receive up to3 attempts. HTTP401/403 and other access denials are terminal; no alternate host, credentials or access-control workaround is used. Failed fetches keep the last verified snapshot and record a failure. A second complete canonical read verifies that the source revision has not advanced before an update is confirmed; changing revisions are retried within a bounded window. There is no automatic fallback or alternate feed. An owner-authorized, hash-verified snapshot refresh can be published once from `data/verified-snapshot/manifest.json` while source access is blocked. This records `sourceMode=explicit_verified_snapshot` and does not set a canonical-fetch success time. The manifest, part hashes, compressed hash and complete original-source hash are checked before the bounded render.

The public business policy remains0% commission and a flat$4.99 US customer service fee. Setup-pending stores remain unavailable for ordering; the updater has no order, claim, payment or vendor-activation endpoint.


## Current source-access state

The hourly GitHub workflow remains configured at minute 17 UTC. Ordinary runner GETs were denied by Cloudflare Error 1010 (`browser_signature_banned`, nonretryable) on 2026-12-14 at 09:17:50 UTC, request ID `a69c1e23d819388e-IAD`. `enabled=false` and `hourlySourceState=blocked` suppress further source requests. Scheduled jobs record the blocked state without fetching. The owner-authorized static snapshot publication is separate from an operational hourly sync. Re-enable only after the upstream owner fixes the supported server-fetch policy, then verify a real canonical read and live publication.
