# claude-chats

<img src="docs/logo.png" alt="claude-chats logo" width="200" align="right"/>

Records Claude Code conversations to PostgreSQL with vector embeddings for semantic search, exposed via an MCP server.

A hook fires on every user message and again at session end, capturing new messages. Each message is embedded so the MCP tools can do similarity search across every conversation you have ever had with Claude — across every machine you have them on.

## Standalone

Looking for the standalone installer README.md? [Click here](localhost/README.md).

That edition runs everything on one machine — no server, no broker, no cloud account — and is the one to use if you just want this on your laptop. Everything below describes the distributed system.

## Support

If you find this useful, please consider buying me a coffee:

[![Donate with PayPal](https://www.paypalobjects.com/en_GB/i/btn/btn_donate_SM.gif)](https://www.paypal.com/donate?hosted_button_id=Q3BESC73EWVNN&custom=claude-chats)

## How it works

Several client machines record into one shared database at home. Capture and delivery are deliberately split, and **every hop is outbound** — the home network accepts no inbound connections at all.

![Architecture](docs/architecture/distributed-architecture.svg)

*Source: [`docs/architecture/distributed-architecture.drawio`](docs/architecture/distributed-architecture.drawio). The SVG is regenerated on commit by `githooks/pre-commit` — enable it with `git config core.hooksPath githooks`.*

### Capture — on each client (this repository)

The hook (`hook/hook/record.py`) fires on `Stop` and `UserPromptSubmit`. It reads the session transcript, works out which messages are new, and **appends them to a local SQLite outbox**. That is all it does: no network I/O, no credentials, no daemon, nothing that can be "down".

It used to write straight to Postgres, and it failed silently — when the Docker daemon holding the database was down, the write threw and the message vanished with no signal at all. Pointing it at a database on another host would have made that worse, not better: more failure modes (network, credentials, being away from home), not fewer. So capture and delivery were split, and only capture has to be reliable. If SQLite itself is unavailable, the hook falls back to an append-only NDJSON file rather than swallowing the error.

Deduplication happens locally, because the hook re-reads the whole transcript on every `Stop` and can no longer ask Postgres what it has already seen. `INSERT OR IGNORE` against a `UNIQUE message_uuid` does it — which is why delivered rows are kept as tombstones rather than deleted.

A message sent while Claude is still working isn't written as a message at all. Claude Code records it as a `queued_command` attachment, and until HOME-411 the hook dropped it, pictures and all. It is now captured like any other message. So that rows already delivered keep their numbers, it shares the `sequence_num` of the message before it, and `created_at` settles the order. `scripts/backfill-mid-turn.py` recovers the ones missed before the fix; run it on each Mac.

Each row's `author` (`martin`, `claude` or `tool`) comes from the transcript's structure, not its text: see `classify_author`. Rows captured before that existed say `unknown`. `scripts/backfill-authors.py` sets them from whatever transcripts survive, including ones restored from Time Machine, and from `role` for assistant rows; it prints SQL to review and pipe into Postgres on Mace.

### Delivery — the ingest hop (lives in `home-infra`)

This half is **not in this repository**. It lives in [`nakomis/home-infra`](https://github.com/nakomis/home-infra), whose `docs/architecture/conversation-memory.drawio` is the authoritative topology; the diagram above shows only enough of it to make sense of the ends.

A **Rust forwarder** (`mac/conversation-memory-forwarder`) runs on each Mac, drains the outbox and posts each message to an **SQS** queue, age-encrypted to the consumer's public key. Payloads over 200 KB go to an **S3 claim-check bucket** instead, with the message carrying the reference. It authenticates with **IAM Roles Anywhere** — an mTLS certificate from the home CA, pinned by CN per machine — so there are no static access keys, and its role is send-only: it cannot read back what it enqueued. It holds no database connection at all, which is precisely what keeps Postgres off the internet.

An **embedding-consumer** on Cal polls the queue, decrypts, embeds with Ollama (Cere's, an M1, since 19 Nov 2026; Cal's own before that), and upserts into Postgres on Mace. It deletes the message only after the commit, so an at-least-once redelivery rewrites identical rows rather than losing one. Repeated failures land in a **DLQ**.

That shape is what makes the roaming case work: an expired credential, or a train with no signal, becomes a *delay* rather than a lost message.

### Storage and recall

**PostgreSQL + pgvector** on Mace holds `conversations` and `messages`, the latter carrying both a `vector(1024)` embedding (ivfflat, cosine) and a generated `tsvector` (GIN). The `host` column records which machine a conversation happened on, so search can span every machine or filter to one. It is reachable only on the LAN.

The **MCP server** (`mcp/`) runs on the client and queries that Postgres **directly**, embedding only the search query locally — which is why a client still needs an embedding provider configured even though it never embeds a message. Recall therefore works on the LAN, not while roaming.

The home portal's web UI takes a different route: it calls a `POST /search` endpoint on Cal's consumer, gated by both mTLS and a Cognito token, since that endpoint can read the full text of every session on the estate.

### Images

Images pasted into Claude live in the transcript as base64 and nowhere else that lasts. The hook stages them to a local directory with a JSON sidecar recording every id, and a `flush-images` LaunchAgent moves them to an SMB share every 15 minutes. The same split again: staging is local and cannot fail; the share is over two wireless hops and is allowed to.

### About `server/`

The `server/` directory — the ActiveMQ container, the Node STOMP worker, `server/install.sh` and the S3 backup CDK stack — is the **previous** client-server design, superseded by the SQS ingest hop above. It is kept for reference and is not what runs. The same goes for `install-client.sh`'s `CLAUDE_CHATS_MODE=remote` and `CLAUDE_CHATS_QUEUE_URL`: the current `record.py` reads neither, and always writes to the outbox.

## Repository layout

| Path | What |
|---|---|
| `hook/` | The capture hook, embedding helper (the only copy: `mcp/` depends on this package for it), backfill, image archiving, and `drain-outbox` / `replay-fallback` for the single-machine edition |
| `mcp/` | The MCP server — hybrid search, transcript retrieval, session listing, fact recall |
| `init.sql` | Source of truth for the Postgres schema, for both editions |
| `scripts/` | Backup/restore (local or S3), LaunchAgent setup, the single-machine smoke test, embedding evaluation harnesses, `cjump` (jump to a past conversation: raise its Terminal window, or `claude --resume` it), and `cresume` (after a crash or restart, resume the dead Claude session in every restored Terminal window; `-n` only lists them) |
| `facts/` | Claude Facts: durable facts extracted from each exchange by Claude Haiku (CHATS-21). **Apache-2.0**, adapted from Mem0 |
| `facts_eval/` | Scores a fact extractor (Mem0, or our own) against a hand-checked reference set: [one command](facts_eval/README.md) (CHATS-22) |
| `localhost/` | The [single-machine edition](localhost/README.md)'s installer, Docker Compose file, launchd/systemd units and docs. It runs the same `hook/`, `mcp/` and `init.sql` as everything else; `tests/test_localhost_layout.py` fails if code appears there |
| `tests/` | Schema checksum, facts and facts_eval, the `localhost/` guard, `install.sh` against a throwaway HOME, and the old-schema upgrade. CI (`.github/workflows/python.yml`) runs these and the `hook/` and `mcp/` suites on every push, against a pgvector container |
| `docs/architecture/` | The diagram above, as `.drawio` source and exported SVG |
| `server/` | **Superseded** — the previous ActiveMQ/worker design, kept for reference |
| `esp32-embedder/` | `mxbai-embed-large` running on a £6 ESP32-S3, weights streamed off an SD card; [matches Ollama to cos 0.9994](esp32-embedder/README.md) (spike, CHATS-1) |

## Installation

The distributed system is installed from two repositories, because it is built from two.

**From [`nakomis/home-infra`](https://github.com/nakomis/home-infra):** the ingest hop — the `ConversationMemoryIngestStack` (SQS queue, DLQ, S3 claim-check bucket, IAM Roles Anywhere trust anchor), the forwarder on each Mac, and the embedding-consumer on Cal. Its `docs/runbooks/conversation-memory-ingest-bootstrap.md` is the procedure, including issuing the two client certificates. Configuration for both ends is published under `/conversation-memory/<env>/` in SSM so they cannot drift apart.

**From here:** the hook and the MCP server on each client.

```bash
SERVER_HOST=mace.local ./install-client.sh
```

That installs the dependencies, registers the MCP server against Mace's Postgres (port 5432; `SERVER_PORT` overrides it), and configures the `Stop` and `UserPromptSubmit` hooks. Re-running is safe — every step is idempotent.

Without the forwarder from `home-infra`, the outbox fills and nothing drains it — this repository is capture and recall, not delivery. If you want something that works end to end from a single checkout, use the [single-machine edition](localhost/README.md).

### Prerequisites

**Each client:** [uv](https://docs.astral.sh/uv/), [Claude Code](https://claude.com/claude-code), Python 3.11+, and one of Ollama (local), AWS credentials (Bedrock) or an OpenAI API key — used only to embed search queries. No Docker: nothing runs in a container on the client.

**The database host:** Docker, for Postgres + pgvector.

**The consumer host:** Docker and Ollama. See `home-infra`.

## Embedding providers

Configured independently on the server (for message embedding) and on each client (for query embedding). They must agree: a query embedded with one model will not match messages embedded with another.

| Provider | Default model | Notes |
|---|---|---|
| `ollama` | `mxbai-embed-large` | Local; no data leaves the machine. 512-token context — input is truncated to ~800 chars. |
| `bedrock` | `amazon.titan-embed-text-v2:0` | Also supports `cohere.embed-english-v3`. Requires AWS credentials. |
| `openai` | `text-embedding-3-small` | Requires `OPENAI_API_KEY`. Supports up to 8 192 chars. |

Override the model or output dimensions:

```bash
CLAUDE_CHATS_MODEL=mxbai-embed-large \
CLAUDE_CHATS_DIMENSIONS=1024 \
CLAUDE_CHATS_PROVIDER=ollama \
./install-client.sh
```

`init.sql` declares `vector(1024)`, so a provider with a different output width needs `CLAUDE_CHATS_DIMENSIONS` set to something it supports, or a schema change.

### Search recall: `CLAUDE_CHATS_IVFFLAT_PROBES`

How many of the ivfflat index's 100 lists a vector search visits (default `20`, range 1-32768; anything else stops the MCP at startup). pgvector's own default of 1 found 0.58 of the true top 10 on Luke's 123k rows; 20 finds 0.97 at about 0.25 s (CHATS-15). Run `scripts/ann-recall-bench.py` before changing it, and check its plan column: at 5 the planner abandons the index for an 8-24 s sequential scan. Re-run it as the table grows, since that cost estimate moves with the row count.

## MCP tools

Once installed, these tools are available inside Claude Code:

| Tool | Description |
|---|---|
| `search_memory` | Hybrid semantic + full-text search across all recorded messages, fused with Reciprocal Rank Fusion. Returns the most relevant excerpts with surrounding context. Also accepts `mode` (`hybrid` / `semantic` / `fulltext`) and `since` (how far back to look — default the last 3 months; see below). |
| `get_conversation` | Fetch the full transcript for a session by ID. Supports pagination via `start_seq` / `end_seq`. |
| `list_recent_sessions` | List recent sessions, newest first. Optionally filter by project path. |
| `recall_facts` | Recall durable facts ("Mace has 32 GB of RAM") extracted from conversations, rather than the conversations themselves. Hybrid vector + full-text search fused with RRF, then weighted by age; no LLM call. Filters: `since`, `host`, `project_path`, `kind`, `limit`, `include_history`. See below. |

### Recalling facts

`recall_facts` searches the `facts` table (CHATS-21) the same way `search_memory`
searches messages: the query is embedded locally and fused with a full-text match
by Reciprocal Rank Fusion. (The full-text half uses `websearch_to_tsquery`, so
every term must match; a natural-language question is carried by the vector half.)
The fused relevance is then multiplied by
`2^(-age / half_life)`, with age counted from the fact's `last_confirmed`, so a
fact someone keeps relying on stays fresh.

| kind | half-life |
|---|---|
| `identity` | 10 years |
| `config` | 9 months |
| `situation` | 2 weeks |
| `event` | never decays |

The values live in `FACT_HALF_LIFE_DAYS` in `server.py`, the one place to
replace them with learned ones. Soft-deleted facts are never returned;
superseded ones (`valid_to` set) only with `include_history=True`, which also
shows what replaced them.

Each result carries the text, kind, subject, attribute, an age phrase (`stated
27 Sep 2026, confirmed 3 Oct 2026`), the still-true probability as a percentage
(the decay factor; 0 once superseded), `labels`, and where it came from:
`session_id` plus `first_seq` / `last_seq`, which go straight into
`get_conversation`'s `start_seq` / `end_seq`, or a `source` path for facts mined
from docs and playbooks. A temporary fact shows its `expected_until`, and is
labelled **possibly resolved** once that date has passed with nothing
superseding it.

`since` takes the same forms as in `search_memory` and applies to
`last_confirmed`, but defaults to `all`: decay already discounts old facts, and
an identity fact may be years old. `project_path` matches the fact's
conversation, so docs and playbook facts never match it.

Set `CLAUDE_CHATS_READ_DB_URL` to read facts from a different database, such as
the read replica (CHATS-29). Unset, or the replica failing in any way
(unreachable within three seconds, a query over five seconds, missing tables), the
whole query is retried on `CLAUDE_CHATS_DB_URL`; the result's `read_from` says which one
answered. Only `recall_facts` uses it.

`scripts/recall-facts-scratch-check.py` exercises the tool end to end against a
throwaway database on the server its admin DSN points at (applies `init.sql`,
inserts sample facts, drops the database again).

### The `since` window

`search_memory` searches the **last 3 months** by default. The corpus grows
without bound and a session almost always wants recent material; anything older
is asked for explicitly. `since` accepts a relative period (`3 months`, `30d`,
`last 2 weeks`, `1 year`), an ISO date or timestamp (`2026-01-15`), or `all`
for the full history. The window that was applied comes back in the result, and
an empty result inside a window says so, with the suggestion to widen it.

A date filter is not free on the vector half of the search. `messages_embedding_idx`
is `ivfflat (embedding vector_cosine_ops) WITH (lists = 100)`: the approximate
scan picks candidates by distance and the `created_at` predicate is applied
**afterwards**, so a window can discard most of the *k* results — you ask for 10
and get 2, or none, with no error and no warning. pgvector 0.8's iterative index
scans keep pulling candidates until the filter is satisfied, so the search
session sets `ivfflat.iterative_scan = relaxed_order` and reads the value back
before trusting it. Measured on Luke (118,283 messages, 65,401 of them inside
3 months), `limit=10`:

| | rows returned |
|---|---|
| no date filter, `iterative_scan = off` | 10 |
| 3-month window, `iterative_scan = off` | **0** |
| 3-month window, `iterative_scan = relaxed_order` | 10 |

The full-text half has no such problem: against the `content_tsv` GIN index the
date bound is an ordinary predicate.

## Database

PostgreSQL + pgvector runs in Docker on Mace, published on port 5432 and reachable only on the LAN — it is never exposed to the internet, which is the constraint the whole ingest design is built around.

```bash
# From anywhere on the home network
psql -h mace.local -p 5432 -U claude claude_chats
```

`init.sql` is the source of truth for the schema. It is vendored into `home-infra` for the deployed copy, and `tests/test_pg_schema.py` pins a checksum of the DDL so the two cannot silently drift.

Both editions back up the same way, from the same script: `scripts/convmem-archive.sh` (CHATS-41, from HOME-458). Each complete month of messages is exported once to a permanent archive, and the nightly dump carries the schema, every other table whole (conversations and Claude Facts) and only the messages not yet archived. The cutoff between the two is derived from what is verified present in the archive, so a failed archive makes the nightly bigger and never leaves a month in neither place. On Mace the target is S3 (`s3://nakomis-convmem-archive/` for months, `s3://nakomis-taiga-backups/conversation-memory/` for nightlies); `home-infra` vendors the script, pinned to the same checksum as `tests/test_convmem_backup.py`, and runs it from its own nightly service, which owns the alerting. The single-machine edition aims it at `~/.claude-chats/backups/` through `scripts/backup.sh`, scheduled nightly by `localhost/install.sh`. `scripts/restore.sh` restores either: the newest nightly plus every archived month before its cutoff (`--s3` reads as `nakom.is-admin`, since the backup identity cannot read objects). Each archived month is loaded by the server from a file staged in the container, not through psql's stdin: psql ends COPY data at any line that is only `\.`, even inside a quoted CSV field, which cut a month short on the 19 Nov 2026 restore. The old Mac-to-S3 LaunchAgent (`setup-backup.sh`) is retired; its `backup.sh --s3` run is now refused, and while its plist is still installed every local backup warns (in Notification Centre too) and says how to remove it.

## Possible future enhancements

### HyDE (Hypothetical Document Embeddings)

Rather than embedding the raw search query, use a local LLM to generate a *hypothetical* conversation excerpt that would answer the query, then embed that instead. Documents and hypothetical documents occupy similar regions of the embedding space, so this can improve recall significantly — especially for short or abstract queries.

`llama3.2:3b` is a good fit for this: small enough to respond in under a second on a laptop, but capable enough to produce a plausible short excerpt.

```bash
ollama pull llama3.2:3b
```

Note: HyDE is most beneficial when using a model with a long context window. With the current `mxbai-embed-large` setup (512-token / ~800 char limit), a generated excerpt would be truncated heavily. Switching to a model like `nomic-embed-text` (8 192 tokens) first would make HyDE considerably more effective.

### Longer-context embedding model

`nomic-embed-text` supports 8 192 tokens and is available locally via Ollama. Switching to it would allow full messages to be embedded rather than truncated, at the cost of re-embedding all existing messages (dimensions change from 1 024 to 768).

```bash
ollama pull nomic-embed-text
```

## Licence

CC0 (see [`LICENSE`](LICENSE)), **except [`facts/`](facts/)**, which is Apache-2.0:
its extraction prompt is adapted from [Mem0](https://github.com/mem0ai/mem0), and
the folder carries Mem0's licence.

## Support

If you find this useful, please consider buying me a coffee:

[![Donate with PayPal](https://www.paypalobjects.com/en_GB/i/btn/btn_donate_SM.gif)](https://www.paypal.com/donate?hosted_button_id=Q3BESC73EWVNN&custom=claude-chats)
