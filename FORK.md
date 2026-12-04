# HumanAgentWiki public fork

This fork prepares HumanAgentWiki for a shared wiki used by an owner and multiple
agents. It adds separate identities, folder permissions and conflict-aware writes
so agents can collaborate without exposing private notes or silently overwriting
each other's work.

The base is upstream **v1.2.4**, commit **`d406f8d`**. The original author is
**Petr Ludwig**. The original **MIT license is preserved**; see [LICENSE](LICENSE).
These changes have **not yet been proposed upstream**.

## Differences from v1.2.4

- **Per-agent access keys:** bearer authentication for MCP and HTTP; only hashes
  are stored, outside the repository. Keys can be listed and revoked locally.
- **Folder ACL:** read/write prefixes with deny taking precedence, enforced before
  search ranking and on note access. Links, graph nodes and global metadata are
  filtered to avoid naming notes or categories the caller cannot read.
- **Safe writes:** `expected_revision` prevents stale updates and deletes. Web and
  MCP share a write lock, writes replace files atomically, and responses report
  the Git commit result. Commits identify the writing principal.
- **Owner-only Official status:** agents write working notes or proposals;
  only the owner may mark notes official or change/delete official notes.
- **Safe Markdown rendering:** raw HTML and unsafe URLs are escaped or rejected;
  wiki links, graph labels and UI handlers are hardened against XSS.
- **Symlink and FIFO hardening:** descriptor-based access rejects symlinked path
  components and non-regular files, including swaps during an operation.
- **Monitor identity:** a dedicated key authenticates health probes without
  granting access to note content or writes.
- **Installation and Compose hardening:** private configuration writes, explicit
  database credentials, loopback database binding, preparation-only installation
  and safer startup behavior.

Public examples use `owner`, `agent_a` through `agent_e`, `reader`, `monitor`,
`private/` and `finance/`. These are examples: review the policy before issuing keys.
The gateway CLI integration retains its original executable through the generic
`GATEWAY_CLI` variable; its display labels are generic. Runtime behavior is preserved.
Legacy serialized knowledge-status aliases remain accepted for compatibility;
all user-facing labels and documentation use English.

## Existing clients

- **`brain_write` by title no longer overwrites an existing note.** Use it to
  create a new note only when the title/path is free.
- To update, first read with `brain_get` or `GET /api/note`, then send the returned
  `file` and `revision` as `file` + `expected_revision` to the write call.
- **DELETE requires `expected_revision`.** Missing or stale revisions return a
  conflict. Read again and merge instead of retrying blindly.
- **Writes require access keys** when authentication is enabled. During migration,
  anonymous loopback reads can remain enabled; they never grant write access.
- Clients should inspect `committed` and any `warning`: a successful file write
  does not guarantee its Git commit succeeded.

## Migration and rollback

Follow [Upgrading a live 1.2.x install to 2.0 and rollback](README.md#upgrading-a-live-12x-install-to-20-and-rollback).
The procedure covers backups, shared service configuration, issuing keys, staged
client migration, acceptance checks and disabling anonymous access. Keep network
access blocked during the change. Rolling back to 1.2.x disables ACL enforcement,
so keep the installation isolated until the secured version is restored.

## Validation status

**Tested locally: 16 existing checks passed**, executed directly without pytest:
12 XSS payload cases, normal Markdown formatting, UI renderer wiring, the migration
and rollback documentation check, and monitor registration/config preservation.
Python compilation passed for all 21 Python files, `bash -n` passed for `install.sh`
and `haw`, and `node --check` passed for `static/render.js`.

The **full pytest suite has not been run on this public branch**. This environment
has no pytest/runtime test dependencies, and package installation failed because
DNS/network access was unavailable. Run `python -m pip install -r requirements-ci.txt`
and `python -m pytest -q` before publication. No live upgrade or deployment was
performed as part of this preparation.
