"""MCP server over your notes — hybrid semantic + keyword search via pgvector.

Runs as a local streamable-http service; the embedding model is loaded once and
kept in memory. Any MCP-compatible agent (Claude, etc.) connects to it.

Tools: brain_search, brain_get, brain_neighbors, brain_write.

Every call runs as a principal (see acl.py): agents send `Authorization: Bearer <key>`.
Reads only return notes the principal may read; writes go through writer.py
(expected_revision, write ACL, official notes reserved to the owner).
"""
import hmac
import os
import re
from datetime import datetime

from psycopg.rows import dict_row

import acl
import index
import notesfs
import writer
from common import connect, embed, MCP_HOST, MCP_PORT, NOTES_DIR

# FastMCP needs the `mcp` package < 2.0 (mcp 2.x removed `mcp.server.fastmcp`) on python >= 3.10.
# When it is unavailable — mcp 2.x already installed, or no mcp on a python 3.9 interpreter — fall
# back to a no-op so the web / search side keeps working and only serve() reports a clear error.
# requirements.txt pins mcp<2 so a normal install never hits this; the guard just protects a
# pre-existing environment from a hard crash on import.
try:
    from mcp.server.fastmcp import FastMCP, Context
    mcp = FastMCP("humanagentwiki", host=MCP_HOST, port=MCP_PORT)
    _HAS_MCP = True
except ImportError:
    _HAS_MCP = False
    Context = None

    class _NoMCP:
        """Stand-in when FastMCP is unavailable: tool() is a transparent decorator, run() explains."""
        def tool(self, *a, **k):
            return lambda fn: fn

        def run(self, *a, **k):
            raise SystemExit("The MCP server needs the 'mcp' package >=1.2,<2 on python >=3.10.\n"
                             "Install it with:  pip install 'mcp>=1.2,<2'")

    mcp = _NoMCP()

COLS = "id, file, category, node_type, title, links, text, updated_at, meta->>'knowledge' AS knowledge"


def _filters(category, node_type, principal=None):
    clauses, params = [], []
    if category:
        clauses.append("category = %s"); params.append(category)
    if node_type:
        clauses.append("node_type = %s"); params.append(node_type)
    acl_sql, acl_params = acl.sql_filter(principal)
    return ((" AND " + " AND ".join(clauses)) if clauses else "") + acl_sql, params + acl_params


def _iso_date(value):
    """A note's last-changed date as YYYY-MM-DD, so an agent can judge staleness."""
    return value.date().isoformat() if value is not None else None


def _slug(s):
    return re.sub(r"[^a-z0-9-]", "", str(s or "").lower())


class LinkFilter:
    """[[link]] targets a principal may see: only those that resolve to a note it may read.

    A link from a readable note to a private one (e.g. [[Taxes 2026]] -> finance/...) must not
    appear in `links` / `links_to` / the graph. Unresolved targets are dropped as well, so a
    forbidden target is indistinguishable from a missing one. The owner sees every link.
    Resolution matches the graph: file path, title, file name (slug) or category."""

    def __init__(self, principal):
        self.principal, self._paths, self._names, self._slugs = principal, None, None, None

    def _load(self):
        acl_sql, acl_params = acl.sql_filter(self.principal)
        conn = connect(); cur = conn.cursor()
        try:
            cur.execute(f"SELECT DISTINCT file, title, category FROM chunks WHERE TRUE{acl_sql}",
                        acl_params)
            rows = cur.fetchall()
        finally:
            conn.close()
        paths, names, slugs = set(), set(), set()
        for file, title, category in rows:
            for p in (file, (file or "")[:-3] if (file or "").endswith(".md") else None):
                if p:
                    paths.add(str(p).lower())
            stem = os.path.splitext(os.path.basename(file or ""))[0]
            for n in (file, (file or "")[:-3], title, stem, category):
                if n:
                    names.add(str(n).lower())
                    if _slug(n):
                        slugs.add(_slug(n))
        self._paths, self._names, self._slugs = paths, names, slugs

    def keep(self, target):
        if self.principal is not None and self.principal.owner:
            return True
        if self.principal is None or not target:
            return False
        if self._names is None:
            self._load()
        t = str(target)
        if "/" in t:
            # An explicit path is authorized only against the readable file paths, never
            # titles or slugs: a readable title "finance/taxes-2026" must not release the
            # private path of the same name.
            return t.lower() in self._paths
        return t.lower() in self._names or (bool(_slug(t)) and _slug(t) in self._slugs)

    def __call__(self, links):
        return [t for t in (links or []) if self.keep(t)]


def _hit(row, keep_links=None):
    text = row["text"]
    links = keep_links(row["links"]) if keep_links else row["links"]
    return dict(id=row["id"], file=row["file"], category=row["category"],
                node_type=row["node_type"], title=row["title"], links=links,
                updated=_iso_date(row.get("updated_at")),
                knowledge=writer.normalize_status(row.get("knowledge")) or writer.WORKING,
                snippet=text[:400] + ("..." if len(text) > 400 else ""))


def search(query, k=8, category="", node_type="", principal=None):
    """Hybrid semantic + keyword search with Reciprocal Rank Fusion. A plain
    function so the MCP tool, the web UI and the CLI can call it. Only notes the
    principal may read are candidates (principal None = nothing; the CLI passes the owner)."""
    k = max(1, min(int(k), 100))
    qvec = embed(query)[0]
    fcl, fparams = _filters(category, node_type, principal)
    pool = max(k * 4, 30)
    conn = connect()
    cur = conn.cursor(row_factory=dict_row)
    cur.execute(f"SELECT {COLS} FROM chunks WHERE TRUE {fcl} "
                f"ORDER BY embedding <=> %s::vector LIMIT %s", fparams + [qvec, pool])
    by_vector = cur.fetchall()
    cur.execute(f"SELECT {COLS} FROM chunks "
                f"WHERE tsv @@ websearch_to_tsquery('simple', unaccent(%s)) {fcl} "
                f"ORDER BY ts_rank(tsv, websearch_to_tsquery('simple', unaccent(%s))) DESC "
                f"LIMIT %s", [query] + fparams + [query, pool])
    by_text = cur.fetchall()
    conn.close()
    # Reciprocal Rank Fusion of the two ranked lists.
    fused = {}
    for rows in (by_vector, by_text):
        for rank, row in enumerate(rows):
            fused.setdefault(row["id"], [row, 0.0])
            fused[row["id"]][1] += 1.0 / (60 + rank)
    ranked = sorted(fused.values(), key=lambda pair: -pair[1])[:k]
    keep_links = LinkFilter(principal)
    return [_hit(row, keep_links) for row, _score in ranked]


def principal_from_ctx(ctx):
    """The caller of an MCP tool, from the HTTP request behind it (None = no access)."""
    request = None
    try:
        request = ctx.request_context.request
    except Exception:
        request = None
    if request is None:
        return acl.resolve("", "") if not acl.AUTH_ENABLED else None
    client = getattr(request, "client", None)
    return acl.resolve(request.headers.get("authorization", ""), client.host if client else "")


@mcp.tool()
def brain_search(query: str, k: int = 8, category: str = "", node_type: str = "",
                 ctx: Context = None) -> list:
    """Hybrid semantic + keyword search over the notes you may read.
    query: search text (any language). k: number of results (max 100).
    category / node_type: optional filters. Returns ranked notes with a snippet,
    `knowledge` (official | working | proposal) and `updated` (YYYY-MM-DD, the note's
    last-changed date) so you can spot stale information."""
    return search(query, k, category, node_type, principal=principal_from_ctx(ctx))


def get_notes(title_or_file, principal):
    """Notes by title or file. Text and revision always describe the same content: the file is
    read once; if its hash equals the hash the index was built from, the indexed sections are
    returned, otherwise (index stale after an outside edit) the text of that very read is
    returned as one entry with index_stale=True. Writing back with that revision is then safe."""
    acl_sql, acl_params = acl.sql_filter(principal)
    conn = connect()
    cur = conn.cursor(row_factory=dict_row)
    cur.execute("SELECT file, category, node_type, title, links, text, updated_at, "
                "meta->>'knowledge' AS knowledge, "
                "(SELECT hash FROM files WHERE files.file = chunks.file) AS indexed_hash "
                f"FROM chunks WHERE (title = %s OR file = %s){acl_sql} ORDER BY file, id LIMIT 25",
                [title_or_file, title_or_file] + acl_params)
    rows = cur.fetchall()
    conn.close()
    by_file = {}
    for row in rows:
        by_file.setdefault(row["file"], []).append(row)
    keep_links = LinkFilter(principal)
    out = []
    for rel, chunks in by_file.items():
        if not acl.can(principal, "read", rel):
            continue
        try:
            path = _safe_note_path(rel)
            text, rev = writer.read(path)
        except ValueError:
            continue                             # symlink / unsafe path: never served
        if text is None:
            continue                             # deleted since it was indexed
        indexed = chunks[0].get("indexed_hash") or ""
        if indexed and hmac.compare_digest(str(indexed), rev):
            for row in chunks:
                d = {k: v for k, v in dict(row).items() if k != "indexed_hash"}
                d["updated"] = _iso_date(d.pop("updated_at", None))
                d["knowledge"] = writer.normalize_status(d.get("knowledge")) or writer.WORKING
                d["links"] = keep_links(d.get("links"))
                d["revision"] = rev
                out.append(d)
        else:
            fm, body = index.parse_frontmatter(text)
            try:
                mtime = datetime.fromtimestamp(os.stat(path, follow_symlinks=False).st_mtime)
            except OSError:
                mtime = None
            out.append(dict(file=rel, category=chunks[0]["category"],
                            node_type="hub" if fm.get("type") == "hub" else "note",
                            title=fm.get("title") or os.path.splitext(os.path.basename(rel))[0],
                            links=keep_links(index.link_targets(body)), text=body.strip(),
                            updated=_iso_date(mtime), knowledge=writer.status_of(text),
                            revision=rev, index_stale=True))
    return out


@mcp.tool()
def brain_get(title_or_file: str, ctx: Context = None) -> list:
    """Return the full text of notes by exact title or file path.
    Each note includes `updated` (YYYY-MM-DD, its last-changed date), `knowledge`
    (official | working | proposal) and `revision` — pass that revision as
    expected_revision to brain_write when you change the note."""
    return get_notes(title_or_file, principal_from_ctx(ctx))


def neighbors(name, k, principal):
    acl_sql, acl_params = acl.sql_filter(principal)
    k = max(1, min(int(k), 200))
    keep_links = LinkFilter(principal)
    if not keep_links.keep(name):           # not a note you may read: nothing, not even backlinks
        return dict(links_to=[], linked_from=[])
    conn = connect()
    cur = conn.cursor(row_factory=dict_row)
    cur.execute("SELECT DISTINCT unnest(links) AS link FROM chunks "
                f"WHERE (title = %s OR file = %s){acl_sql}", [name, name] + acl_params)
    outgoing = keep_links([row["link"] for row in cur.fetchall()])
    cur.execute(f"SELECT title, file, category FROM chunks WHERE %s = ANY(links){acl_sql} LIMIT %s",
                [name] + acl_params + [k])
    incoming = [dict(row) for row in cur.fetchall()]
    conn.close()
    return dict(links_to=outgoing, linked_from=incoming)


@mcp.tool()
def brain_neighbors(name: str, k: int = 15, ctx: Context = None) -> dict:
    """Graph: notes this one links to ([[links]]) and notes that link back to it."""
    return neighbors(name, k, principal_from_ctx(ctx))


def _slugify(t):
    s = re.sub(r"[^\w\s-]", "", t.lower(), flags=re.UNICODE).strip()
    return re.sub(r"[\s_]+", "-", s) or "note"


def _safe_folder(name):
    """A single safe folder name for a category — no separators, no traversal."""
    return os.path.basename((name or "").strip().strip("/").replace("..", "")) or "uncategorized"


def _safe_note_path(rel):
    """Absolute .md path strictly inside NOTES_DIR, or raise ValueError: blocks traversal and
    any symlink below NOTES_DIR (an alias would bypass the folder ACL; see notesfs.py)."""
    parts = notesfs.check(NOTES_DIR, rel)
    return os.path.join(NOTES_DIR, *parts)


def write_note(principal, title, text, category="uncategorized", tags=None, links=None,
               node_type="note", file="", expected_revision="", knowledge="", proposes=""):
    """brain_write without the MCP plumbing. Returns the brain_write result dict."""
    try:
        title = writer.clean_line(title, "title")
        if not title:
            return {"ok": False, "error": "title required"}
        status = writer.normalize_status(knowledge) if (knowledge or "").strip() else ""
        if status is None:
            return {"ok": False, "error": "invalid",
                    "message": "knowledge must be working, proposal or official"}
        cat = _safe_folder(writer.clean_line(category, "category"))
        rel = (file or "").strip() or os.path.join(cat, _slugify(title) + ".md")
        try:
            path = _safe_note_path(rel)
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        rel = os.path.relpath(path, NOTES_DIR)
        clean_tags = [writer.clean_line(t, "tag") for t in (tags or []) if t and str(t).strip()]
        proposes = writer.clean_line(proposes, "proposes")
        node_type = writer.clean_line(node_type, "node_type")
        if not file and not expected_revision:
            other = _same_title_elsewhere(title, rel, principal)
            if other:
                raise writer.WriteError(
                    "exists", f"a note titled {title!r} already exists in {other}; to change it "
                    "pass file and expected_revision (from brain_get)", file=other,
                    current_revision=writer.revision(_safe_note_path(other)))
        body = (text or "").strip()
        if links:
            refs = " ".join(f"[[{l.strip()}]]" for l in links if l and l.strip())
            if refs:
                body = f"{body}\n\n{refs}".strip()
        with writer.locked():
            # empty knowledge = keep the note's current status (new notes: working)
            status = status or writer.current_status(path) or writer.WORKING
            current = writer.check(principal, rel, path, expected_revision, new_status=status)
            front = [f"title: {title}", f"category: {cat}"]
            if node_type and node_type != "note":
                front.append(f"type: {node_type}")
            if clean_tags:
                front.append("tags: [" + ", ".join(clean_tags) + "]")
            front.append(f"knowledge: {status}")
            if proposes:
                front.append(f"proposes: {proposes}")
            if not principal.owner:
                front.append(f"author: {principal.name}")
            content = "---\n" + "\n".join(front) + f"\n---\n\n{body}\n"
            if current and current == writer.content_revision(content):
                return writer.result(rel, "unchanged", path, False, None)
            writer.write_atomic(path, content)
            committed, warning = writer.git_commit(
                [rel], f"{'edit' if current else 'add'}: {title}", principal)
            conn = connect(); cur = conn.cursor()
            try:
                writer.reindex(cur, [rel])
            finally:
                conn.close()
        return writer.result(rel, "updated" if current else "created", path, committed, warning)
    except writer.WriteError as e:
        return e.as_dict()
    except ValueError as e:                    # a symlink appeared in the path mid-operation
        return {"ok": False, "error": "forbidden", "message": str(e)}


def _same_title_elsewhere(title, rel, principal):
    """Another readable note whose document title is `title` (not a section heading)."""
    acl_sql, acl_params = acl.sql_filter(principal)
    conn = connect(); cur = conn.cursor()
    try:
        cur.execute("SELECT DISTINCT file FROM chunks WHERE lower(meta->>'title') = lower(%s) "
                    f"AND file <> %s{acl_sql} ORDER BY file LIMIT 1", [title, rel] + acl_params)
        row = cur.fetchone()
    finally:
        conn.close()
    return row[0] if row else None


@mcp.tool()
def brain_write(title: str, text: str, category: str = "uncategorized",
                tags: list = None, links: list = None, node_type: str = "note",
                file: str = "", expected_revision: str = "", knowledge: str = "",
                proposes: str = "", ctx: Context = None) -> dict:
    """Create or change a note (Markdown file + git commit + re-index). Needs an access key.

    New note: give title/text/category; it is created as category/<kebab-title>.md and fails
    with error 'conflict' or 'exists' if that path or a note with the same title exists.
    Change a note: pass `file` and `expected_revision` (both from brain_get). If someone
    changed the note meanwhile you get error 'conflict' with current_revision — re-read and
    merge, never retry blindly. The whole file is replaced (frontmatter is rebuilt).

    knowledge: 'working' or 'proposal' (empty = keep the note's status; new notes: working). Official notes can only be changed by the
    owner: write a new note with knowledge='proposal' and proposes='<file of official note>'.
    tags / links: optional lists (links become [[wikilinks]]). node_type: 'note' or 'hub'.
    Returns {ok, file, action: created|updated|unchanged, revision, committed[, warning]}
    or {ok: false, error, message, ...}."""
    return write_note(principal_from_ctx(ctx), title, text, category, tags, links, node_type,
                      file, expected_revision, knowledge, proposes)


def build_app():
    """The MCP streamable-http ASGI app behind the access-key gate."""
    from starlette.responses import JSONResponse
    inner = mcp.streamable_http_app()

    async def app(scope, receive, send):
        if scope["type"] == "http":
            client = scope.get("client") or ("", 0)
            headers = {k.decode("latin-1").lower(): v.decode("latin-1")
                       for k, v in scope.get("headers", [])}
            if acl.resolve(headers.get("authorization", ""), client[0]) is None:
                resp = JSONResponse({"error": "unauthorized",
                                     "message": "send Authorization: Bearer <access key>"},
                                    status_code=401,
                                    headers={"WWW-Authenticate": 'Bearer realm="HumanAgentWiki"'})
                await resp(scope, receive, send)
                return
        await inner(scope, receive, send)
    return app


def serve():
    embed("warmup")  # load the model into memory before accepting requests
    if not _HAS_MCP:
        mcp.run()                     # explains the missing dependency and exits
    import uvicorn
    mode = "on" if acl.AUTH_ENABLED else "OFF (HAW_AUTH=off, everyone is the owner)"
    print(f"HumanAgentWiki MCP server: {MCP_HOST}:{MCP_PORT} (streamable-http, /mcp), "
          f"access keys {mode}, anonymous read: {acl.ANON_READ}", flush=True)
    uvicorn.run(build_app(), host=MCP_HOST, port=MCP_PORT, log_level="info")


if __name__ == "__main__":
    serve()
