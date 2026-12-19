# 🧹 Prune

<img width="6400" height="1600" alt="banner-prune" src="https://github.com/user-attachments/assets/1815585b-1171-4bf9-ac17-a228f319f15e" />

Automatic, **throttled** database and storage cleanup for your entire instance, driven by one Event function. Old chats, inactive users, orphaned records, orphaned uploads and orphaned vector collections are cleaned up in the background, throttled on purpose so a live instance never notices. A built-in admin page (default `/prune`) lets you preview and run cleanups manually.

> [!TIP]
> **🚀 [Jump to Setup](#setup)** — paste, enable, configure Valves. Deletion stays off until you flip the master switch, and the **Preview** button in the manual UI shows you exactly what any configuration would delete before you commit to anything.

<img width="2800" height="2200" alt="05-ui-options-top" src="https://github.com/user-attachments/assets/adc689c5-1877-4cc5-b697-41c02be44e09" />

<img width="2800" height="2200" alt="06-ui-options-orphaned" src="https://github.com/user-attachments/assets/6ba97621-a10e-4d06-bc46-5c93939bbaf0" />

<img width="2800" height="2200" alt="07-ui-preview-result" src="https://github.com/user-attachments/assets/81f2b31d-9c8a-4770-8422-4c620de6ef36" />

<img width="2800" height="2200" alt="08-ui-preview-expanded" src="https://github.com/user-attachments/assets/e5006a4c-718c-4973-a92d-3df70a884cb9" />

<img width="2800" height="2200" alt="09-ui-run-in-progress" src="https://github.com/user-attachments/assets/12cf35a6-e935-4e63-93a8-7ca9b938d213" />

<img width="2800" height="2200" alt="10-ui-run-finished" src="https://github.com/user-attachments/assets/f4d098b9-7ea1-4e0c-8bb3-415c0c52e02e" />

<img width="2360" height="2480" alt="01-valves-master-and-throttles" src="https://github.com/user-attachments/assets/b44d8d19-7004-4bc0-9bcf-d5e98f220142" />

<img width="2360" height="2480" alt="02-valves-age-and-inactive-users" src="https://github.com/user-attachments/assets/00b16f38-7e70-4672-bf02-064654308bfe" />

<img width="2360" height="2480" alt="03-valves-orphaned-data" src="https://github.com/user-attachments/assets/0d65c8dc-3fbc-416d-9b5b-01965fdaa2e6" />

<img width="2360" height="2480" alt="04-valves-channels-and-retention" src="https://github.com/user-attachments/assets/1f87d59e-f27c-41a7-9166-85fbb14bcfb0" />

## ✨ Features

- **Fully automatic, event-driven pruning** — no cron box, no external scripts. The instance cleans itself in reaction to its own activity (see the event table below).
- **Everything configurable from Valves** — numeric settings use `0 = disabled`; enable exactly the retention rules you want. The valve panel is organized into titled sections (general, age rules, inactive users, orphaned data, channels, retention).
- **Throttled deletion** — a `deletion_rows_per_second` throttle (default 5000) paces deletions so they do not hammer the database: every batch commits before sleeping, and all vector/filesystem work runs off the event loop. Lower it on a constrained database; the throttle applies live, even to a pass already running.
- **Fast, resource-bounded scans** — previews and orphan detection scan JSON columns as raw text with a single compiled regex instead of json-decoding every chat (an order of magnitude faster on large databases), and every row scan yields the event loop between batches so the instance stays responsive while a preview runs. An optional `scan_rows_per_second` valve additionally rate-limits the read side; both limits can also be overridden per run from the manual page.
- **Live progress** — preview and execute both run in the background and report a live progress bar in the manual page: the current stage ("Scanning chats for file references", "Sweeping orphaned files", …) plus an item counter with a percentage where the total is known. Automatic passes report the same progress through the status endpoint, so an admin can always see that a pass is working and what it is doing.
- **Multi-worker safe** — every pass is claimed atomically via Redis (`SET NX EX`), so exactly one worker prunes while the rest stay idle. A token-guarded global run lock (heartbeat-renewed for long passes) additionally guarantees no two replicas ever prune concurrently.
- **Shared data of departed users survives** — orphaned knowledge bases, models, prompts, tools, notes, skills and chat folders are **kept** when a living user, an existing group or team, or a public grant can still access them (each with its own `↳ exempt shared` toggle, all on by default). A kept folder keeps its subfolders too, since they inherit its sharing. A departed user's folder stays while it sits below a folder a living user owns, and a departed user's note stays while it sits in or below a folder that a living user owns, or that is still shared with a living user, an existing group or team, or everyone while `delete_orphaned_folders` is off or its `↳ exempt shared` toggle is on. Offboarding an employee no longer guts the team knowledge base they happened to create; kept ownerless KBs are logged each sweep as inventory.
- **Reference-based file safety** — a file is deleted only when *nothing* references it (no chat, shared chat, knowledge base, note, saved note version, canvas, folder, channel, model, saved model version, tool icon, saved tool version, connection icon or profile banner). Uploaded artifact files are kept while referenced by an artifact or a saved artifact version, and artifact previews are kept while referenced by the live artifact. Who uploaded a file is irrelevant. Files and stored upload objects younger than `orphan_file_grace_hours` (default 24) are never treated as orphaned, so a sweep can't delete an upload the user hasn't attached yet or one still being written. A file attached to a chat, knowledge base or channel while a run is in progress is kept by that run.
- **Stale knowledge base embeddings are reconciled** — each sweep compares every kept knowledge base's vector collection against the files it actually lists and deletes the chunks of files it no longer lists, so answers stop citing files that were removed from the knowledge base (through a deleted folder, a bug or a crashed removal). Files touched inside `orphan_file_grace_hours` are left alone, because a file is embedded before it is linked.
- **Model links to deleted knowledge bases are removed**: every run drops workspace model links to knowledge bases that no longer exist, including ones a cancelled or crashed run left behind.
- **Manual admin page** — a session-gated page at `/prune` (admins only, anyone else is redirected to `/`) mirroring the valve sections, with an ⓘ info popup on every option that opens on hover, focus or tap, a **Preview** that shows exactly what would be deleted — every nonzero category expands into a paginated list of the actual records (ids, owners, titles) and can be **exported as JSON** for an audit trail — and an **Execute** with typed confirmation, a progress bar and a live run log. You can save the current form configuration in the browser and reset it to defaults at any time. Both run in the background: the page can be closed and reopened mid-run and picks the run back up. VACUUM lives here as an explicit per-run maintenance switch. An option set to something dangerous turns red with a one-line reason, its section shows a red marker and the action bar counts how many dangerous options are on.
- **Complete account cleanup** — inactive-user deletion removes the account *and* its login credentials through the same path as Open WebUI's own admin delete, plus automations, account memories and stored OAuth sign-ins; memories the user added to folders stay with those folders (and go only when those folders are deleted), and the user's files follow the reference-based rule above. Of the content of users this rule deletes, chats, account memories and automations always go with the account; their notes, knowledge bases, prompts, models, folders, tools, functions, skills and channels are removed only when the matching orphan option is on. The shared exemptions still apply: anything a living user, an existing group or team, or the public can still access is kept when its "keep shared" option is on. Channels and functions have no shared exemption, see the warning below. The preview lists each of these under its orphan category when that option is on.

## ✅ How it works

### Events that trigger automatic pruning

Automatic pruning only runs while the **`enable_automatic_deletion`** master switch is on. Four groups of events trigger three kinds of passes:

| Events | Pass | What it does | Gated by |
|--------|------|--------------|----------|
| `system.startup.completed` | **Full sweep** | Everything configured: age rules, all orphan cleanup, storage + vector GC | A 10-minute boot claim (dedupes simultaneous replica boots) **and**, when `full_sweep_interval_hours > 0`, the interval claim — so a restart inside the interval does not re-sweep. `full_sweep_interval_hours = 0` means sweep on **every** startup, and only at startup. |
| `chat.created`, `chat.deleted`, `chat.all_deleted` (`chat.deleted_all` up to Open WebUI 0.13.5), `message.created` | **Targeted chats pass** (cheap, no full-database scans unless the pending full sweep runs instead) | Age-based chat deletion and age-based channel-message deletion only, or the pending full sweep in its place (see the next row) | `chat_max_age_days` or `channel_message_max_age_days` configured, `event_recheck_minutes > 0`, and the `chats` claim (cooldown = that valve) |
| `auth.logged_in` (`auth.login` up to Open WebUI 0.13.5), `user.created` | **Targeted users pass** | Inactive-user deletion (account + credentials), followed by a full sweep for what the accounts left | `inactive_user_days` configured, `event_recheck_minutes > 0`, and the `users` claim; the follow-up sweep needs the interval claim; while it is pending, the next chats or users pass runs it instead |
| `user.deleted`, `knowledge.deleted`, `file.all_deleted` (`file.deleted_all` up to Open WebUI 0.13.5) | **Full sweep** | Same as startup — these events mean orphans were just created, so a full reconciliation is warranted | `full_sweep_interval_hours > 0` and the interval claim (at most one full sweep per interval, fleet-wide); Prune's own `user.deleted` announcements never trigger it |

The intuition: chat activity is the heartbeat for "did any chats age out", logins and signups are the heartbeat for "are there dead accounts", and destruction events (a user, knowledge base or file batch being deleted) signal that orphans now exist. Anything that slips between events converges at the next startup or interval-gated sweep.

Every trigger is guarded the same way: the claim is an atomic Redis `SET NX EX` (in-process fallback without Redis) whose TTL doubles as the cooldown, so exactly one worker fleet-wide wins each trigger; a pass already running on the worker skips **without** burning the claim; and every pass executes under the global run lock, so no two passes — automatic or manual — ever overlap.

Targeted passes never scan the whole database, except when a pending full sweep runs in their place; only full sweeps rebuild the preservation set (active files/KBs/users, shared-grant exemptions) before removing orphans from the database, upload storage (local/S3/GCS/Azure) and the vector database (ChromaDB, PGVector, Milvus, Qdrant, including both multitenancy modes).

The manual page and the automatic passes share the exact same deletion engine — the UI just adds a preview table and a live log on top.

> [!WARNING]
> **Multiple replicas require Redis.** The per-node lock file cannot coordinate across pods (each pod has its own local `CACHE_DIR`, even on S3-storage deployments). With `REDIS_URL` set, claims and the global run lock make pruning exactly-once across the fleet; without it, every replica prunes independently. A single node with one worker is fine without Redis; Open WebUI's docs require `REDIS_URL` as soon as `UVICORN_WORKERS` is above 1 (see [`REDIS_URL`](https://docs.openwebui.com/reference/env-configuration/#redis_url)).

> [!NOTE]
> **Valkey works too.** Open WebUI talks to the coordination layer via the Redis protocol, so a Valkey server behind the same `REDIS_URL` (`redis://` scheme) is a drop-in replacement — no configuration difference for this plugin. Redis Sentinel and Cluster configurations are honored. (Valkey as a *vector database*, `VECTOR_DB=valkey`, is unrelated; see Limitations.)

## Components

| File | Type | Install location |
|------|------|-----------------|
| `event.py` | Event | Settings → Functions (Admin Panel → Functions on 0.13.5 and older) |

## Setup

1. Copy the contents of `event.py`.
2. In Open WebUI, go to **Settings → Functions → +** (**Admin Panel → Functions** on Open WebUI 0.13.5 and older).
3. Paste the code and click **Save**.
4. **Enable** the function.
5. Open **`/prune`** in your browser and use **Preview** to rehearse: configure the rules you're considering and see the exact per-category counts of what they would delete. Preview is always safe.
6. Open the function's **Valves**, set the retention rules you settled on (`0` = disabled), and flip **`enable_automatic_deletion`** on. From that moment automatic passes **delete for real** on the events above.

## Usage

- **Automatic** — nothing to do. Passes run on the events in the table, throttled and coordinated. All activity is visible in the server logs (`prune …` lines), including which ownerless shared knowledge bases were kept.
- **Manual** — open `https://your-instance/prune` as an admin. Configure options (every row has an ⓘ info popup that opens on hover, focus or tap), hit **Preview** for a per-category count, expand a nonzero row to inspect the exact records behind it (paginated, exportable as JSON; orphaned file records, orphaned vector collections, orphaned KB metadata embeddings, files with stale knowledge base embeddings, orphaned memories and memories in deleted folders show a count only), then **Execute** (type `DELETE` to confirm) and watch the progress bar and live run log. A **Cancel** button appears while a preview or execute is running: it stops the pass at the next batch boundary (never mid-transaction), so anything already deleted stays deleted and re-running is safe. Both run in the background with a stage-by-stage progress bar, so neither blocks the browser and a reopened page resumes watching the current run. The **Speed limits** section caps scan and deletion rates for that run only (empty = valve settings). Manual runs and automatic passes share one lock, so they can never overlap.
- **VACUUM** — turn on **Run VACUUM afterwards** in the manual page's Maintenance section before an Execute. It runs at the end of that run, under the prune lock. There is deliberately no automatic or valve-triggered VACUUM: a database-locking maintenance operation only ever runs when an admin explicitly asks for it.

> [!WARNING]
> Some options are **destructive by design** and act on live data: `inactive_user_days` deletes the **account with its chats, automations, account memories and OAuth sign-ins** (memories added to folders stay with those folders, and files follow the reference rule); `knowledge_base_max_age_days` is a retention policy that deletes knowledge bases **even when they are shared and actively in use**. `delete_orphaned_channels` deletes every channel whose creator was deleted **with all messages of every member**, including public channels, group channels and direct messages living users still use. `delete_orphaned_folders` deletes the memories filed in each deleted folder, **including other users' memories**. `delete_orphaned_functions` deletes every function whose owner was deleted **whether it is active or not**, including global filters, pipes and actions, and Prune itself when the admin who installed it is deleted. Admins and pending users are exempt from inactivity deletion by default — keep it that way unless you know why you're changing it. VACUUM locks the database while it runs; use it in a maintenance window.

## Limitations

- Vector-database cleanup covers **ChromaDB, PGVector, Milvus and Qdrant** (plus Milvus/Qdrant multitenancy). Other vector stores (Elasticsearch, OpenSearch, Pinecone, Weaviate, Valkey, …) are skipped safely — database and storage cleanup still run, only the vector GC no-ops.
- Instances sharing one vector database server must be kept apart, since Prune deletes Open WebUI collections it cannot match to its own instance: give each its own database (`PGVECTOR_DB_URL`, `MILVUS_DB`, `CHROMA_DATABASE`) or, on Qdrant and Milvus multitenancy, its own collection prefix (`QDRANT_COLLECTION_PREFIX`, `MILVUS_COLLECTION_PREFIX`) that does not start with the other's. Milvus standard mode ignores the prefix, so there only `MILVUS_DB` works.
- PGVector with `PGVECTOR_PGCRYPTO`: the orphaned-chunk reconciliation inside active KB collections is skipped (the metadata column is encrypted); per-file chunk cleanup is unaffected. The stale knowledge base embedding check falls back to reading each collection through Open WebUI's vector client instead of SQL.
- Remote Chroma (`CHROMA_HTTP_HOST`): Prune only deletes collections named the way Open WebUI names its own (`file-…`, `user-memory-…`, `web-search-…`, UUIDs and hash-based names).
- The dry-run preview reflects the database's current state: the execute run also deletes the files that only the content it deletes referenced (attachments of deleted chats, notes, channel messages and knowledge bases) and the vectors of web pages only deleted chats referred to, so it can reclaim more than the preview itemized.
- Changing `route_prefix` requires a server restart.
- Disabling or deleting the function closes the Prune page and its API right away; re-enabling it opens them again.
- External scripts calling Prune's API on Open WebUI 0.14.2 and newer cannot rely on a long-lived `POST /api/v1/auths/signin` token. Release 0.14.2 switched sign-in to refresh-token sessions (omitting `refresh_token` from sign-in JSON) and capped access tokens at `ACCESS_TOKEN_MAX_AGE` (default 15 minutes). Release 0.14.3 also caps non-renewable session rows (such as non-browser sign-ins) at `ACCESS_TOKEN_MAX_AGE`. Use an API key in `Authorization: Bearer` (`ENABLE_API_KEYS` defaults to `false`, seeding `auth.enable_api_keys`) or a renewable session created through `POST /api/v1/auths/sessions` instead. Creating or refreshing a renewable session (`POST /api/v1/auths/sessions`, `POST /api/v1/auths/sessions/refresh`) requires `ENABLE_BEARER_SESSIONS` (default `true`) and no browser headers or session cookies; creating one also requires a human session JWT (non-browser on 0.14.3) and recent auth while `ENABLE_REAUTHENTICATION` (`auth.enable_reauthentication`, default `true`) is enabled.
- On Open WebUI 0.14.0 and newer, `POST /prune/api/preview`, `POST /prune/api/execute` and `POST /prune/api/runs/{run_id}/cancel` check same-origin when `Authorization` does not start with `Bearer ` (case-insensitive). On 0.14.2 and newer, Open WebUI's middleware also checks same-origin on non-`GET`/`HEAD`/`OPTIONS` requests carrying a `token`, `refresh_token` or `mfa_challenge` cookie, even with a Bearer header. `GET /prune/api/runs/{run_id}/details` requires `Authorization` starting with `Bearer ` (case-insensitive) or exact `X-Prune-Client: browser`; with `X-Prune-Client: browser`, it skips the same-origin check only when neither `Origin` nor `Sec-Fetch-Site` is present (empty headers count as present). Same-origin rejects any non-empty `Sec-Fetch-Site` other than `same-origin` and always rejects `Origin: null`; when `Sec-Fetch-Site` is absent or empty, `Origin` must exactly match `scheme://netloc` of `webui.url` (seeded from `WEBUI_URL`, falling back to `request.base_url`). Custom API-key headers (`CUSTOM_API_KEY_HEADER`, default `x-api-key`) do not bypass these checks.

## Credits

Started as a single-file port of the standalone [prune-open-webui](https://github.com/Classic298/prune-open-webui) CLI tool (now legacy); the plugin is the actively developed successor.
