# HumanAgentWiki

> This is a public fork based on v1.2.4. See [FORK.md](FORK.md) for changes, compatibility and migration.

> A local, private **"second brain" your AI agents can actually read** — semantic search + [MCP](https://modelcontextprotocol.io) over your own Markdown notes.

**Status: early WIP** — being extracted and generalized from a working private system. See [ROADMAP.md](ROADMAP.md).

---

## What it is

HumanAgentWiki turns *your own notes* (plain Markdown) into a shared, searchable knowledge base that any **MCP-compatible AI agent** can plug into. Storage, indexing and retrieval run **locally on your machine**. A connected agent may send retrieved passages to its model provider; configure its permissions and data policy accordingly.

## Why

- 🧠 **LLMs don't know your context.** HumanAgentWiki gives them retrieval over what *you* actually wrote and think (RAG), so answers are grounded in your knowledge — not generic web fluff, and far fewer hallucinations.
- 🔒 **Local & private.** PostgreSQL + [pgvector](https://github.com/pgvector/pgvector) on your own machine. No cloud upload.
- 🌍 **Multilingual.** Uses [BGE-M3](https://huggingface.co/BAAI/bge-m3) embeddings — excellent for Czech and 100+ languages, not just English.
- 🔌 **Agent-native.** Exposes an MCP server, so Claude and other MCP clients connect with zero glue code. Multiple agents share one brain.

## Install

One line:

```bash
curl -fsSL https://raw.githubusercontent.com/petrludwig-collab/HumanAgentWiki/main/install.sh | bash
```

Or clone and run the installer:

```bash
git clone https://github.com/petrludwig-collab/HumanAgentWiki.git
cd HumanAgentWiki && ./install.sh
```

It checks prerequisites, creates a virtualenv, installs dependencies, brings up PostgreSQL (Docker if available, otherwise a local instance), writes `.env`, and creates the schema. With Docker it writes `.env` with a random `DB_PASSWORD` (the same value inside `DATABASE_URL`) *before* the first `docker compose up`, and stops with an error if Compose fails or the database does not accept that password. Then use the `./haw` launcher:

For updates, pull the reviewed version and re-run `./install.sh`. An existing
`.env` preserves your database, model, notes and web authentication. The installer
then stops before changing agents or services: restart **only this wiki** through
your supervisor when idle. Back up the database and configuration before upgrades.
A mismatched embedding dimension is a migration requiring explicit operator action;
the installer never deletes index tables to resolve it. `.env` values are literal
`KEY=value` data (no shell expansion or surrounding shell quotes).

```bash
./haw index     # index your notes (Markdown under ./notes)
./haw web       # web UI at http://127.0.0.1:8808
./haw serve     # MCP server for your agents
```

> Try it instantly with the bundled demo: `NOTES_DIR=./sample_notes ./haw index && ./haw web`

### Headless macOS (Homebrew, no GUI login)

Install `postgresql@17`, `pgvector` and a supported Python with Homebrew. Start your
user-owned database cluster with `pg_ctl` (see `brew info postgresql@17` for its
paths), add its `bin` directory to PATH, then run from this checkout:

```bash
HAW_DB=mywiki HAW_NOTES_DIR="$HOME/work/wiki" HAW_SEED_NOTES=N HAW_PREPARE_ONLY=1 ./install.sh
```

Preparation uses the normal installer but stops before configuring or restarting
any agent/service. It never requests `sudo -u postgres` on macOS. Index your notes
with `./haw index`. Prefetch the model with the read-only query `./haw search "warmup"`
(also works when the wiki is empty), then set `HF_HUB_OFFLINE=1` and
`TRANSFORMERS_OFFLINE=1` in `.env`. Keep `.env` mode 0600. Set `MCP_HOST=127.0.0.1`,
`WEB_HOST` to the intended private interface (or explicitly `0.0.0.0` for LAN + VPN),
and a strong `WEB_AUTH=user:password`.
The built-in web authentication is HTTP Basic; use an encrypted private network
or TLS reverse proxy. Do not expose unauthenticated Postgres on the network.

For headless boot persistence use both `@reboot` and a once-per-minute user cron
entry calling the absolute venv Python path, absolute `headless.py` path, and
`--pg-bin /absolute/postgres/bin --pg-data /absolute/cluster`. The keeper starts
PostgreSQL first, then MCP/web; it takes a process lock, checks PID identities,
and leaves running processes alone. Logs and PID files are in ignored `state/`.
It does not replace a health/selftest check or continuously index edited files:
after external Markdown edits run `./haw index`. Web edits index immediately.
Configure MCP in the intended agent only; restart that agent separately when safe.
On macOS with Application Firewall, the actual Python.app must be allowed for
inbound connections; testing loopback alone does not prove LAN/VPN access. If
changing Python versions, create a matching virtualenv (never reuse another
Python minor version's compiled dependencies).
For a deliberately empty wiki use `./haw selftest --allow-empty`; this only allows
zero chunks if there are also zero Markdown files, and still checks registry sync.

## How it works (plain English)

1. Your notes are **Markdown files**, linked like a wiki with `[[links]]`.
2. They get chunked and **embedded** — each idea gets a "meaning fingerprint" stored in pgvector.
3. Search finds things **by meaning, not keywords** — search *"how not to get dumber from AI"* and it finds your note about *"cognitive laziness"* even without those exact words.
4. **Incremental indexing** — only changed files get re-embedded (seconds, not minutes).
5. An **MCP server** (`brain_search` / `brain_get` / `brain_neighbors`) lets your agents query it live.

## Categories - no config files

You define your top-level **categories right in the app** (add/remove with +/–) — e.g. *Books, Podcast, Interviews, Notes* — and start saving into them. No YAML, no config editing. On first run you get **sample notes + a built-in guide** so you instantly see how it works.

## Quick start

```bash
# 1. Configure FIRST: docker-compose.yml takes DB_PASSWORD from .env, and DATABASE_URL must
#    contain the same password. An empty database volume keeps the password of its first start.
cp .env.example .env
python3 - <<'PY'
import pathlib, secrets
p = pathlib.Path(".env"); pw = secrets.token_hex(24); s = p.read_text()
s = s.replace("DB_PASSWORD=\n", f"DB_PASSWORD={pw}\n").replace("password=CHANGE_ME", f"password={pw}")
p.write_text(s); p.chmod(0o600)
PY

# 2. Start PostgreSQL + pgvector (fails loudly if DB_PASSWORD is missing)
docker compose up -d

# 3. Create the virtualenv used by the ./haw launcher
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt

# 4. Create the schema (also proves the password in DATABASE_URL is accepted)
./haw init-db

# 5. Index your notes  (put Markdown in ./notes — folders are categories;
#    or try the bundled demo:)
NOTES_DIR=./sample_notes ./haw index

# 6. Search from the terminal…
NOTES_DIR=./sample_notes ./haw search "how do small habits compound"

# 7. …or run the MCP server for your agents
./haw serve

# 8. …or open the web UI (manage categories, write/link notes, search)
./haw web      # then open http://127.0.0.1:8808
```

Then point any MCP client at `http://127.0.0.1:8802/mcp`. For Claude Code:

```bash
claude mcp add --transport http humanagentwiki http://127.0.0.1:8802/mcp
```

Tools exposed: `brain_search`, `brain_get`, `brain_neighbors`, `brain_write`
(each agent needs its own access key — see below).

## Access keys and permissions

Each agent has its own key. Keys and rules live **outside the repository**:

| File (environment variable) | Contents |
|---|---|
| `~/.config/humanagentwiki/keys.json` (`HAW_KEYS_FILE`) | SHA-256 key hashes only, mode `0600` |
| `~/.config/humanagentwiki/access.json` (`HAW_ACCESS_FILE`) | Folder read/write rules; see `access.example.json` |

In `access.json`, `read` / `write` are folder prefixes (`"*"` = everything). `deny`
always wins; matching is case-insensitive. Missing principals have no access. The
`owner` can access everything and is the only principal allowed to set, change or
delete **Official** notes (`knowledge: official` in frontmatter). Agents write
`working` or `proposal` notes. To propose a change to an official note, create a new
note with `knowledge='proposal'` and `proposes='<file>'`.

```bash
./haw access init            # create access.json from the example if missing; review it
./haw keys add agent_a       # print the key ONCE; store only its hash
./haw keys list              # ID, agent, creation date (no hashes)
./haw keys revoke agent_a    # revoke all agent keys (or: revoke <key ID>); effective immediately
```

Send `Authorization: Bearer <key>` with MCP requests and HTTP writes
(`POST/DELETE /api/note`). For example, with Claude Code:

```bash
claude mcp add --transport http humanagentwiki http://127.0.0.1:8802/mcp \
  --header "Authorization: Bearer $HAW_KEY"
```

To update without overwriting someone else's changes, read the `revision` returned
by `brain_get` (or `GET /api/note`), then send `file` + `expected_revision`. If the
note changed meanwhile, the response is `conflict` with `current_revision`: read
again and merge. Creating a note at an occupied path or with an existing title
fails without overwriting it. Responses include `committed`; a failed Git commit
also includes a `warning`.

Without a key, `HAW_ANON_READ=loopback` (the migration default) permits reads only
from `127.0.0.1`, limited by the `anonymous` entry in `access.json`; never writes.
Once all agents and monitoring (the `monitor` identity; see
[monitoring/README.md](monitoring/README.md)) have keys, set `HAW_ANON_READ=off`
(unauthenticated requests return 401). Follow the upgrade procedure below.
Web login with `WEB_AUTH` authenticates as the owner. `HAW_AUTH=off` disables all
key and access checks (single-user local installations only).

## Upgrading a live 1.2.x install to 2.0 and rollback

This procedure upgrades an installation without keys (1.2.x) to 2.0 (keys, folder
permissions, `expected_revision`, Official status). The installation owner performs
it during a maintenance window, **with network access blocked**: MCP and web must
listen only on `127.0.0.1` (or be blocked externally by a firewall) from step 1
until all acceptance checks pass.

### 1. Prepare and stop writes

```bash
HAW=~/HumanAgentWiki                                   # service checkout
NOTES="$(grep '^NOTES_DIR=' "$HAW/.env" | cut -d= -f2-)"
B=~/haw-backup-$(date +%Y%m%d-%H%M%S); mkdir -m 700 "$B"
```

- Block network access: set `MCP_HOST=127.0.0.1`, `WEB_HOST=127.0.0.1` in `.env` (or use a firewall).
- Pause all writing agents (Agent A, Agent C, Agent D, Agent E, Agent B in this example).
- Stop **both** the supervisor and services so they cannot restart: systemd user
  units `haw-*` (`systemctl --user stop ...`, including timers), or temporarily
  comment out the every-minute cron keeper running `headless.py`. Save the crontab
  first with `crontab -l > "$B/crontab"`.

### 2. Backup (notes + Git, database, configuration)

```bash
git -C "$NOTES" status --porcelain            # must be empty; otherwise commit as the owner first
git -C "$NOTES" bundle create "$B/notes.bundle" --all && git bundle verify "$B/notes.bundle"
tar -C "$(dirname "$NOTES")" -czf "$B/notes-files.tgz" "$(basename "$NOTES")"
# Database: native PostgreSQL
pg_dump -Fc -d "$(grep '^DATABASE_URL=' "$HAW/.env" | cut -d= -f2-)" -f "$B/haw.dump"
# Database: Docker Compose (from $HAW)
#   docker compose exec -T db pg_dump -U humanagentwiki -Fc humanagentwiki > "$B/haw.dump"
pg_restore -l "$B/haw.dump" > /dev/null && echo "dump OK"
cp -a "$HAW/.env" "$B/env"
[ -d ~/.config/humanagentwiki ] && cp -a ~/.config/humanagentwiki "$B/config-humanagentwiki"
cp -a ~/.config/systemd/user/haw-* "$B/" 2>/dev/null || true
git -C "$HAW" rev-parse HEAD > "$B/haw-commit"          # save the rollback commit
chmod -R go-rwx "$B"
```

### 3. Code and configuration

```bash
git -C "$HAW" fetch && git -C "$HAW" checkout <approved-2.0-commit>
cd "$HAW" && ./install.sh          # preserves existing .env; does not start services or agents
find "$NOTES" -type l              # 2.0 neither reads nor indexes symlinks: replace with
                                   # regular files or remove them, then:
./haw index
./haw access init                  # review owner, deny, reader and monitor in access.json
for a in agent_a agent_c agent_d agent_e agent_b monitor; do echo "== $a"; ./haw keys add "$a"; done
```

Each key is displayed once. Put it only in that agent's secret store, never in
notes, chat or Git. Store the `monitor` key as described in
[monitoring/README.md](monitoring/README.md).

**Shared environment for both services.** Web and MCP must use identical
`NOTES_DIR`, `DATABASE_URL`, `HAW_KEYS_FILE`, `HAW_ACCESS_FILE`, `HAW_STATE_DIR`
(the shared write lock), `HAW_ANON_READ` and `HAW_AUTH`. Prefer
`EnvironmentFile=$HAW/.env` for both units. Verify with
`systemctl --user show <unit> -p Environment -p EnvironmentFiles`.
For Docker Compose, `.env` must contain `DB_PASSWORD` matching `DATABASE_URL`.
An existing volume keeps its initial password; Compose refuses to start without
`DB_PASSWORD`.

### 4. Transition period (`HAW_ANON_READ=loopback`)

Set `HAW_ANON_READ=loopback` and `WEB_AUTH` in `.env`, then start the services and
supervisor. Requests without keys can only **read from 127.0.0.1**, according to
`anonymous`; writes always need a key. Upgrade clients **one at a time, checking
each before proceeding: Agent A, Agent C, Agent D, Agent E, Agent B.** For each:

1. Configure MCP with `Authorization: Bearer <key>` (example above).
2. Use revisions: `brain_get` → `revision` → `brain_write(file=..., expected_revision=...)`.
   On `conflict`, read again and merge; never retry blindly. HTTP `DELETE /api/note`
   requires `expected_revision` (`409` if missing).
3. Test search, creation, an update with the correct revision, rejection of a stale
   revision, and `git log -1 --format=%an` matching the agent's name.

### 5. Acceptance checks (all must pass)

```bash
./haw selftest
K=<agent-a-key>; J=<restricted-reader-key-if-issued>
curl -s -o /dev/null -w '%{http_code}\n' -X POST http://127.0.0.1:8802/mcp -H 'Authorization: Bearer wrong'  # 401
curl -s -H "Authorization: Bearer $K" 'http://127.0.0.1:8808/api/note?file=finance/x.md' -o /dev/null -w '%{http_code}\n'  # 404
curl -s -H "Authorization: Bearer $K" 'http://127.0.0.1:8808/api/search?q=taxes' | grep -c -i -e finance -e private   # 0
curl -s -H "Authorization: Bearer $J" http://127.0.0.1:8808/api/config      # empty colors/order
curl -s -H "Authorization: Bearer $J" http://127.0.0.1:8808/api/graph       # {"nodes":[],"links":[]}
```

- Agents cannot change or delete a `knowledge: official` note (`403 official_readonly`);
  the owner can do so through the web UI.
- `DELETE /api/note` without `expected_revision` → `409`; with a stale revision → `409`.
- A link from a readable note to a note in `finance/` appears in neither `links`,
  `brain_neighbors` nor the graph.
- Monitoring (Agentsmon) reports healthy using the `monitor` key.

### 6. Target state (`HAW_ANON_READ=off`)

Once all five clients and monitoring use keys, set `HAW_ANON_READ=off` in `.env`,
restart **both** services and repeat step 5. MCP without a key must return `401`
even from loopback; monitoring must remain healthy. Only then reopen network
access (LAN/VPN).

### Rollback

> **Warning:** returning to the previous commit **disables ACL**. The old code
> does not understand keys, `access.json` or Official status. Anyone who can reach
> MCP or web can read and write everything, including `private/` and `finance/`.
> Roll back only **with network access blocked** (loopback / firewall), and keep
> it blocked until 2.0 is deployed again.

```bash
# 1. Block network access (MCP_HOST/WEB_HOST=127.0.0.1 or firewall); stop supervisor and services
# 2. Restore the previous code and configuration
git -C "$HAW" checkout "$(cat "$B/haw-commit")"
cp -a "$B/env" "$HAW/.env"                       # original .env; check MCP_HOST/WEB_HOST!
cp -a "$B"/haw-* ~/.config/systemd/user/ 2>/dev/null; systemctl --user daemon-reload
crontab "$B/crontab"                             # if using the cron keeper
# 3. Data: notes written during 2.0 remain (Git and frontmatter are compatible).
#    Refresh the index: ./haw index
#    Only if restoring the database: pg_restore --clean --if-exists -d "<DATABASE_URL>" "$B/haw.dump"
#    Only if restoring notes: recover from "$B/notes.bundle" / "$B/notes-files.tgz"
# 4. Keep ~/.config/humanagentwiki (keys.json contains hashes only); old code ignores it
# 5. Start services, run ./haw selftest; revert clients to calls without expected_revision
```

## Web UI

`python cli.py web` opens a wiki-style interface (no build step, vanilla JS):
- **3D graph** — your notes as an interactive 3D graph (rotate / zoom / pan), nodes coloured by category, edges from `[[links]]`. Click a node to open it. This is the centerpiece.
- **Categories** — add/remove your top-level categories with +/- (left panel).
- **Note editor** — slides in on the right: pick a category, write, and link other notes with `[[...]]` (autocomplete). Saving writes a Markdown file, **commits it to git** (full history), and re-indexes it.
- **Search** — semantic search across everything.

## Development

The unit-test matrix covers Python 3.10–3.14 on Linux and macOS. It uses mocked
database calls and local HTTP fixtures; no PostgreSQL service or embedding model
is needed. Run the same checks in a clean virtual environment:

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements-ci.txt
HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 python -m pytest -q
python -m pyflakes *.py monitoring tests
bash -n install.sh haw
```

For model/database integration work, install `requirements-dev.txt` instead.
The offline unit suite does not replace a live installation or `./haw selftest`.

## On the roadmap

See [ROADMAP.md](ROADMAP.md).

## Agentsmon monitoring

An optional read-only service-card plugin checks authenticated web access, MCP,
PostgreSQL, indexed-note counts and the existing recovery keeper. It reuses
Agentsmon's uptime and 90-day history without changing its core. See
[monitoring/README.md](monitoring/README.md) for setup and evidence limits.

## License

[MIT](LICENSE)
