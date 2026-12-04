"""Local web UI for HumanAgentWiki.

Three things, wiki-style:
  • manage categories (+/-)        • write/link notes        • semantic search

Notes are saved as Markdown files under NOTES_DIR; every save is a git commit
(full history), and the saved file is re-indexed immediately. Run with:

  python cli.py web        (or: uvicorn web:app --port 8808)
"""
import os
import re
import json
import subprocess
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from psycopg.rows import dict_row
from pydantic import BaseModel

import acl
import index
import notesfs
import server
import writer
from common import connect, NOTES_DIR

HERE = os.path.dirname(os.path.abspath(__file__))

# Optional: hide body lines matching this regex when displaying a note
# (e.g. HIDE_BODY_LINES='^Patri do \\[\\[' to drop a category-footer line). Display only.
try:
    HIDE_BODY_RE = re.compile(os.environ["HIDE_BODY_LINES"]) if os.environ.get("HIDE_BODY_LINES") else None
except Exception:
    HIDE_BODY_RE = None

# Notes carrying this tag are treated as "hubs" (medium nodes). Categories are the
# largest nodes; everything else is a small leaf.
HUB_TAG = os.environ.get("HUB_TAG")


@asynccontextmanager
async def lifespan(_app):
    ensure_setup()
    # Warm the embedding model in the background so the first save/search isn't a
    # 30s "stuck" wait while the model loads on demand.
    import threading
    from common import embed
    threading.Thread(target=lambda: embed(["warmup"]), daemon=True).start()
    yield


app = FastAPI(title="HumanAgentWiki", lifespan=lifespan)


# Who is calling (acl.py). WEB_AUTH="user:password" (HTTP Basic) is the owner's browser login
# (only the owner, logged in on the web, may mark notes official). Agents writing over
# HTTP send `Authorization: Bearer <access key>`. Without WEB_AUTH and without a key the caller
# is "anonymous" (read-only, loopback, per access.json) — see README "Access keys".
WEB_AUTH = os.environ.get("WEB_AUTH", "").strip()


def _basic_ok(hdr):
    import base64
    import secrets
    if not (WEB_AUTH and hdr.startswith("Basic ")):
        return False
    try:
        return secrets.compare_digest(base64.b64decode(hdr[6:]).decode("utf-8"), WEB_AUTH)
    except Exception:
        return False


def principal_for(request):
    """Principal for a web request, or None (= 401)."""
    hdr = request.headers.get("authorization", "")
    if not acl.AUTH_ENABLED:
        return acl.owner_principal(via="legacy") if (not WEB_AUTH or _basic_ok(hdr)) else None
    if acl.bearer_token(hdr):
        return acl.principal_for_token(acl.bearer_token(hdr))
    if _basic_ok(hdr):
        return acl.owner_principal(via="basic")
    if WEB_AUTH:
        return None                    # the web stays closed without a login, as before
    return acl.resolve("", request.client.host if request.client else "")


@app.middleware("http")
async def _auth(request, call_next):
    principal = principal_for(request)
    if principal is None:
        return JSONResponse({"detail": "unauthorized"}, status_code=401,
                            headers={"WWW-Authenticate": 'Basic realm="HumanAgentWiki"'})
    request.state.principal = principal
    return await call_next(request)


def _who(request):
    return request.state.principal


def _require_owner(request):
    """Folder/category/tag administration changes many notes at once: owner only."""
    if not _who(request).owner:
        raise HTTPException(403, "only the owner may change categories, colours and tags")


def _visible(request, column="file"):
    return acl.sql_filter(_who(request), column)


def _fail(e):
    """A refused write as an HTTP error the UI can show (detail = code: message)."""
    raise HTTPException(e.status, detail={"error": e.code, "message": e.message, **e.extra})


# ---------- helpers ----------
def _git(*args):
    # Best-effort versioning: a failing commit (e.g. "nothing to commit") must not
    # break a save. If git is missing, notes are still written — just unversioned.
    subprocess.run(["git", "-C", NOTES_DIR, *args], capture_output=True)


def ensure_setup():
    os.makedirs(NOTES_DIR, exist_ok=True)
    # Initialise a repo only if NOTES_DIR isn't already inside one — it may be a
    # subdirectory of a larger repo, where a nested .git would split history.
    inside = subprocess.run(["git", "-C", NOTES_DIR, "rev-parse", "--is-inside-work-tree"],
                            capture_output=True, text=True)
    if inside.stdout.strip() != "true":
        _git("init")
    conn = connect()
    conn.execute("CREATE TABLE IF NOT EXISTS categories "
                 "(name text PRIMARY KEY, created_at timestamptz DEFAULT now())")
    conn.execute("CREATE TABLE IF NOT EXISTS node_tags "
                 "(tag text PRIMARY KEY, category text, created_at timestamptz DEFAULT now())")
    conn.execute("ALTER TABLE node_tags ADD COLUMN IF NOT EXISTS category text")
    conn.execute("CREATE TABLE IF NOT EXISTS category_meta "
                 "(name text PRIMARY KEY, color text, sort_order double precision, "
                 " updated_at timestamptz DEFAULT now())")
    conn.execute("ALTER TABLE category_meta ADD COLUMN IF NOT EXISTS graph_excluded boolean DEFAULT false")
    conn.close()


def slugify(t):
    s = re.sub(r"[^\w\s-]", "", t.lower(), flags=re.UNICODE).strip()
    return re.sub(r"[\s_]+", "-", s) or "note"


def safe_md_path(rel):
    """Resolve a client-supplied path to an absolute .md path strictly inside
    NOTES_DIR. Rejects absolute paths, non-.md files, `..` escapes and any symlink below
    NOTES_DIR (an alias would bypass the folder ACL; see notesfs.py)."""
    try:
        parts = notesfs.check(NOTES_DIR, rel)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return os.path.join(NOTES_DIR, *parts)


# Optional fixed colours/order for categories, e.g.
# CATEGORY_COLORS='{"Books":"#34d399","Notes":"#c084fc"}'. Pins a category's colour (and
# its legend order) regardless of how many others exist — so adding a category never
# reshuffles the palette. Empty = colours auto-assigned from the built-in palette.
try:
    CATEGORY_COLORS = json.loads(os.environ.get("CATEGORY_COLORS", "{}"))
except Exception:
    CATEGORY_COLORS = {}


def _visible_categories(request):
    """Category names the caller may see: those of notes it may read, plus top-level folders
    it may read (also empty ones). Global metadata is narrowed to this set for non-owners."""
    who = _who(request)
    w, p = _visible(request)
    conn = connect(); cur = conn.cursor()
    try:
        cur.execute(f"SELECT DISTINCT category FROM chunks WHERE TRUE{w}", p)
        names = {r[0] for r in cur.fetchall()}
        cur.execute("SELECT name FROM categories")
        names |= {r[0] for r in cur.fetchall() if acl.can(who, "read", f"{r[0]}/x.md")}
    finally:
        conn.close()
    return names


def _node_tags_sql(request):
    """node_tags rows the caller may see: owner all, others only tags carried by a readable note."""
    if _who(request).owner:
        return "SELECT tag, category FROM node_tags", []
    w, p = _visible(request)
    return ("SELECT tag, category FROM node_tags WHERE tag IN "
            f"(SELECT DISTINCT unnest(tags) FROM chunks WHERE TRUE{w})", p)


@app.get("/api/config")
def config(request: Request):
    # Colours/order: env CATEGORY_COLORS as defaults, overridden by anything edited in the UI
    # (persisted in category_meta). Order = saved sort_order, else env key order.
    colors = dict(CATEGORY_COLORS)
    order = list(CATEGORY_COLORS.keys())
    conn = connect(); cur = conn.cursor()
    cur.execute("SELECT name, color, sort_order, graph_excluded FROM category_meta")
    rows = cur.fetchall(); conn.close()
    ordered = sorted([r for r in rows if r[2] is not None], key=lambda r: r[2])
    for name, color, _, _gx in rows:
        if color:
            colors[name] = color
    if ordered:
        order = [r[0] for r in ordered]
    graph_excluded = [r[0] for r in rows if r[3]]
    if not _who(request).owner:               # no names of categories the caller cannot read
        seen = _visible_categories(request)
        colors = {k: v for k, v in colors.items() if k in seen}
        order = [c for c in order if c in seen]
        graph_excluded = [c for c in graph_excluded if c in seen]
    return {"categoryColors": colors, "categoryOrder": order, "graphExcluded": graph_excluded}


@app.get("/api/stats")
def stats(request: Request):
    w, p = _visible(request)
    conn = connect(); cur = conn.cursor()
    cur.execute(f"SELECT count(DISTINCT file) FROM chunks WHERE TRUE{w}", p); notes = cur.fetchone()[0]
    cur.execute(f"SELECT count(DISTINCT category) FROM chunks WHERE TRUE{w}", p); cats = cur.fetchone()[0]
    # characters/words: one representative text per file (the file's chunks concatenated)
    cur.execute("SELECT coalesce(sum(char_length(text)), 0), coalesce(sum(array_length(regexp_split_to_array(btrim(text), '\\s+'), 1)), 0) "
                f"FROM chunks WHERE TRUE{w}", p)
    chars, words = cur.fetchone()
    cur.execute(f"SELECT count(DISTINCT t) FROM chunks CROSS JOIN LATERAL unnest(tags) AS t WHERE TRUE{w}", p); tags = cur.fetchone()[0]
    nt_sql, nt_params = _node_tags_sql(request)
    cur.execute(f"SELECT count(*) FROM ({nt_sql}) nt", nt_params); node_tags = cur.fetchone()[0]
    cur.execute(f"SELECT count(*) FROM (SELECT file, unnest(links) FROM chunks WHERE TRUE{w}) x", p); wikilinks = cur.fetchone()[0]
    cur.execute(f"SELECT category, count(DISTINCT file) c FROM chunks WHERE TRUE{w} GROUP BY category ORDER BY c DESC LIMIT 1", p)
    big = cur.fetchone()
    conn.close()
    return {"notes": notes, "categories": cats, "characters": int(chars), "words": int(words),
            "tags": tags, "node_tags": node_tags, "wikilinks": wikilinks,
            "pages": round(chars / 1800), "biggest": {"name": big[0], "count": big[1]} if big else None}


class CategoryMeta(BaseModel):
    name: str
    color: Optional[str] = None


@app.post("/api/category-meta")
def set_category_meta(request: Request, m: CategoryMeta):
    _require_owner(request)
    conn = connect()
    conn.execute("INSERT INTO category_meta (name, color) VALUES (%s, %s) "
                 "ON CONFLICT (name) DO UPDATE SET color = EXCLUDED.color, updated_at = now()",
                 (m.name.strip(), m.color))
    conn.close()
    return {"ok": True}


class CategoryGraph(BaseModel):
    name: str
    excluded: bool


@app.post("/api/category-graph")
def set_category_graph(request: Request, g: CategoryGraph):
    """Toggle whether a category is drawn in the 3D graph (search and MCP are unaffected)."""
    _require_owner(request)
    conn = connect()
    conn.execute("INSERT INTO category_meta (name, graph_excluded) VALUES (%s, %s) "
                 "ON CONFLICT (name) DO UPDATE SET graph_excluded = EXCLUDED.graph_excluded, updated_at = now()",
                 (g.name.strip(), bool(g.excluded)))
    conn.close()
    return {"ok": True}


class CategoryOrder(BaseModel):
    order: list[str]


@app.post("/api/category-order")
def set_category_order(request: Request, o: CategoryOrder):
    _require_owner(request)
    conn = connect()
    for i, name in enumerate(o.order):
        conn.execute("INSERT INTO category_meta (name, sort_order) VALUES (%s, %s) "
                     "ON CONFLICT (name) DO UPDATE SET sort_order = EXCLUDED.sort_order, updated_at = now()",
                     (name.strip(), float(i)))
    conn.close()
    return {"ok": True}


# ---------- categories ----------
@app.get("/api/categories")
def categories(request: Request):
    conn = connect(); cur = conn.cursor()
    cur.execute("SELECT name FROM categories ORDER BY name")
    # a category is a top-level folder: list only folders the caller may read something in
    out = [r[0] for r in cur.fetchall() if acl.can(_who(request), "read", r[0] + "/x.md")]
    conn.close()
    return out


class CategoryIn(BaseModel):
    name: str


@app.post("/api/categories")
def add_category(request: Request, c: CategoryIn):
    _require_owner(request)
    name = c.name.strip()
    if not name:
        raise HTTPException(400, "name required")
    if "/" in name or "\\" in name or name.startswith("."):
        # the name becomes a folder under NOTES_DIR — keep it from escaping
        raise HTTPException(400, "category name cannot contain slashes or start with a dot")
    conn = connect()
    conn.execute("INSERT INTO categories (name) VALUES (%s) ON CONFLICT DO NOTHING", (name,))
    conn.close()
    os.makedirs(os.path.join(NOTES_DIR, name), exist_ok=True)
    return {"ok": True}


class CategoryRename(BaseModel):
    old: str
    new: str


@app.post("/api/categories/rename")
def rename_category(request: Request, r: CategoryRename):
    _require_owner(request)
    old = r.old.strip()
    new = r.new.strip()
    if not new:
        raise HTTPException(400, "name required")
    if "/" in new or "\\" in new or new.startswith("."):
        raise HTTPException(400, "category name cannot contain slashes or start with a dot")
    conn = connect()
    conn.execute("UPDATE chunks    SET category = %s WHERE category = %s", (new, old))
    conn.execute("UPDATE node_tags SET category = %s WHERE category = %s", (new, old))
    conn.execute("UPDATE categories SET name    = %s WHERE name     = %s", (new, old))
    conn.close()
    return {"ok": True}


@app.delete("/api/categories/{name}")
def delete_category(request: Request, name: str):
    _require_owner(request)
    # Removes the category from the list only; existing notes/files are kept.
    conn = connect()
    conn.execute("DELETE FROM categories WHERE name = %s", (name,))
    conn.close()
    return {"ok": True}


# ---------- notes ----------
@app.get("/api/notes")
def notes(request: Request):
    w, p = _visible(request)
    conn = connect(); cur = conn.cursor()
    cur.execute(f"SELECT DISTINCT title, file, category FROM chunks WHERE TRUE{w} ORDER BY category, title", p)
    out = [dict(title=r[0], file=r[1], category=r[2]) for r in cur.fetchall()]; conn.close()
    return out


@app.get("/api/titles")
def titles(request: Request):
    w, p = _visible(request)
    conn = connect(); cur = conn.cursor()
    cur.execute(f"SELECT DISTINCT title FROM chunks WHERE TRUE{w} ORDER BY title", p)
    out = [r[0] for r in cur.fetchall()]; conn.close()
    return out


@app.get("/api/note")
def get_note(request: Request, file: str):
    path = safe_md_path(file)
    if not acl.can(_who(request), "read", os.path.relpath(path, NOTES_DIR)):
        raise HTTPException(404, "not found")     # same answer: don't reveal private paths
    try:
        raw, rev = writer.read(path)              # body and revision from ONE read
    except ValueError:
        raw = None
    if raw is None:
        raise HTTPException(404, "not found")
    fm, body = index.parse_frontmatter(raw)
    if HIDE_BODY_RE:
        body = "\n".join(ln for ln in body.splitlines() if not HIDE_BODY_RE.search(ln))
    title = fm.get("title", os.path.splitext(os.path.basename(file))[0])
    tags = [t.strip().strip('"').strip("'") for t in re.sub(r"[\[\]]", "", fm.get("tags", "")).split(",") if t.strip()]
    conn = connect()
    cur = conn.cursor(row_factory=dict_row)
    cur.execute("SELECT category FROM chunks WHERE file = %s LIMIT 1", (file,))
    crow = cur.fetchone()
    category = crow["category"] if crow else index.category_label(
        fm.get("category") or fm.get("project") or index.category_of(file))
    # Backlinks: brains link by slug (filename) as well as by title, so match the
    # incoming [[wikilinks]] against both forms of this note.
    slug = os.path.splitext(os.path.basename(file))[0]
    w, p = _visible(request)
    cur.execute("SELECT DISTINCT ON (file) file, title FROM chunks "
                f"WHERE links && %s AND file <> %s{w} ORDER BY file, id", [[title, slug], file] + p)
    backlinks = [{"id": r["file"], "label": r["title"]} for r in cur.fetchall()]
    conn.close()
    return {"id": file, "title": title, "category": category, "body": body.strip(),
            "tags": tags, "backlinks": backlinks, "revision": rev,
            "knowledge": writer.normalize_status(fm.get("knowledge")) or writer.WORKING,
            "can_write": acl.can(_who(request), "write", os.path.relpath(path, NOTES_DIR)),
            "is_owner": _who(request).owner}


class NoteIn(BaseModel):
    category: str
    title: str
    text: str
    file: Optional[str] = None
    tags: Optional[list[str]] = None
    expected_revision: Optional[str] = None   # revision from GET /api/note; required to change
    knowledge: Optional[str] = None           # official | working | proposal (None = keep)


@app.post("/api/note")
def save_note(request: Request, n: NoteIn):
    who = _who(request)
    try:
        title = writer.clean_line(n.title, "title")
        cat = writer.clean_line(n.category, "category") or "uncategorized"
        tags = None if n.tags is None else [writer.clean_line(t, "tag") for t in n.tags if t.strip()]
        status = None
        if n.knowledge is not None:
            status = writer.normalize_status(n.knowledge)
            if status is None:
                raise writer.WriteError("invalid", "knowledge must be working, proposal or official", 400)
    except writer.WriteError as e:
        _fail(e)
    if not title:
        raise HTTPException(400, "title required")
    rel = n.file or os.path.join(cat, slugify(title) + ".md")
    path = safe_md_path(rel)
    rel = os.path.relpath(path, NOTES_DIR)
    with writer.locked():
        # Preserve existing frontmatter (tags, dates, custom fields); only title and
        # category are edited here — never silently drop the rest of the note's metadata.
        extra = []
        try:
            old, old_rev = writer.read(path) if n.file else (None, "")
        except ValueError as e:
            raise HTTPException(400, str(e))
        if old is not None:
            if old.startswith("---"):
                end = old.find("\n---", 3)
                if end != -1:
                    for line in old[3:end].splitlines():
                        key = line.split(":", 1)[0].strip() if ":" in line else ""
                        # drop title/category (re-set below); drop tags/knowledge only if new ones were sent
                        if key and key not in ("title", "category") \
                                and not (key == "tags" and tags is not None) \
                                and not (key == "knowledge" and status is not None):
                            extra.append(line)
        try:
            new_status = status or (writer.status_of(old) if old is not None
                                    else writer.current_status(path)) or writer.WORKING
            current = writer.check(who, rel, path, n.expected_revision, new_status=new_status)
            if n.file and current != old_rev:      # changed between the two reads
                raise writer.WriteError("conflict", f"{rel} changed while saving; read it again",
                                        file=rel, current_revision=current or None)
        except writer.WriteError as e:
            _fail(e)
        except ValueError as e:                    # symlink appeared in the path
            raise HTTPException(400, str(e))
        front_lines = [f"title: {title}", f"category: {cat}"]
        if tags is not None:
            front_lines.append("tags: [" + ", ".join(tags) + "]")
        if status is not None or (not who.owner and not current):
            front_lines.append(f"knowledge: {new_status}")
        if not who.owner and not current:
            front_lines.append(f"author: {who.name}")
        front = "\n".join(front_lines + extra)
        writer.write_atomic(path, f"---\n{front}\n---\n\n{n.text.strip()}\n")
        # git versioning: every save is a commit of just this file
        committed, warning = writer.git_commit([rel], f"{'edit' if current else 'add'}: {title}", who)
        # incremental reindex of just this file (model already warm in this process)
        conn = connect(); cur = conn.cursor()
        try:
            writer.reindex(cur, [rel])
        finally:
            conn.close()
    return writer.result(rel, "updated" if current else "created", path, committed, warning)


@app.delete("/api/note")
def delete_note(request: Request, file: str, expected_revision: Optional[str] = None):
    """Delete a note. The revision you saw is required (missing = conflict, never filled in
    by the server); official notes: owner only."""
    path = safe_md_path(file)
    rel = os.path.relpath(path, NOTES_DIR)
    who = _who(request)
    with writer.locked():
        try:
            writer.check(who, rel, path, expected_revision, deleting=True)
        except writer.WriteError as e:
            _fail(e)
        writer.remove(path)
        committed, warning = writer.git_commit([rel], f"delete: {rel}", who)
        conn = connect(); cur = conn.cursor()
        try:
            writer.reindex(cur, [rel])
        finally:
            conn.close()
    out = {"ok": True, "committed": committed}
    if warning:
        out["warning"] = warning
    return out


@app.delete("/api/tag")
def delete_tag(request: Request, name: str):
    """Remove a tag from every note that carries it (rewrite frontmatter), reindex those
    files, and drop any node-tag promotion. Notes themselves are kept. Owner only.
    The whole read -> write -> git -> reindex cycle runs under the shared writer lock, so a
    concurrent save (web or MCP) can neither be overwritten nor re-add the tag unnoticed."""
    _require_owner(request)
    name = name.strip()
    tag_re = re.compile(r'^tags:\s*\[(.*)\]\s*$', re.M)
    out = {"ok": True}
    with writer.locked():
        conn = connect(); cur = conn.cursor()
        try:
            cur.execute("SELECT DISTINCT file FROM chunks WHERE %s = ANY(tags)", (name,))
            rels = [r[0] for r in cur.fetchall()]
            changed = []
            for rel in rels:
                try:
                    path = os.path.join(NOTES_DIR, *notesfs.check(NOTES_DIR, rel))
                    s, _rev = writer.read(path)
                except ValueError:
                    continue                       # symlink / unsafe path: never rewritten
                if s is None:
                    continue
                m = tag_re.search(s)
                if not m:
                    continue
                items = [x.strip() for x in m.group(1).split(",") if x.strip()]
                if name not in items:
                    continue
                items = [x for x in items if x != name]
                s2 = s[:m.start()] + "tags: [" + ", ".join(items) + "]" + s[m.end():]
                writer.write_atomic(path, s2)
                changed.append(os.path.relpath(path, NOTES_DIR))
            conn.execute("DELETE FROM node_tags WHERE tag = %s", (name,))
            out["files"] = len(changed)
            if changed:
                committed, warning = writer.git_commit(
                    changed, f"delete tag: {name} ({len(changed)} notes)", _who(request))
                writer.reindex(cur, changed)
                out["committed"] = committed
                if warning:
                    out["warning"] = warning
        finally:
            conn.close()
    return out


# ---------- graph ----------
@app.get("/api/graph")
def graph(request: Request):
    """Nodes (one per note file) and links (from [[wikilinks]]) for the 3D view."""
    w, p = _visible(request)
    conn = connect()
    cur = conn.cursor(row_factory=dict_row)
    cur.execute("SELECT DISTINCT ON (file) file, title, category, node_type, tags FROM chunks "
                f"WHERE TRUE{w} ORDER BY file, id", p)
    base = cur.fetchall()
    cur.execute("SELECT file, array_agg(DISTINCT l) AS links "
                f"FROM chunks CROSS JOIN LATERAL unnest(links) AS l WHERE TRUE{w} GROUP BY file", p)
    links_by_file = {r["file"]: r["links"] for r in cur.fetchall()}
    nt_sql, nt_params = _node_tags_sql(request)
    cur.execute(nt_sql, nt_params)
    node_tag_cats = {r["tag"]: r["category"] for r in cur.fetchall()}
    owner = _who(request).owner
    # Categories flagged graph_excluded are NOT drawn in the 3D graph (they stay in search and
    # MCP) — keeps the graph fast for very large folders. The graph is built in full first and
    # these are pruned at the very end, so links between excluded notes still resolve and don't
    # leave false "unresolved" nodes behind.
    try:
        cur.execute("SELECT name FROM category_meta WHERE graph_excluded")
        _gx = {r["name"] for r in cur.fetchall()}
    except Exception:
        _gx = set()
    conn.close()
    title_to_file = {r["title"]: r["file"] for r in base}

    def slug(s):
        return re.sub(r"[^a-z0-9-]", "", s.lower())

    # brains link by slug (filename), not by title - so resolve [[X]] against both.
    slug_to_file = {slug(os.path.splitext(os.path.basename(r["file"]))[0]): r["file"] for r in base}
    # Level 1 leaves = 0.7; notes flagged `type: hub` in frontmatter become Level 2
    # hubs (16) — labeled, same size as node-tags. Categories=54, node-tags=16.
    nodes = {r["file"]: {"id": r["file"], "label": r["title"], "group": r["category"],
                         "tags": r["tags"] or [], "val": 16 if r["node_type"] == "hub" else 0.7}
             for r in base}
    # categories are nodes too. If a note is titled EXACTLY like a category (a hub note for it),
    # that note BECOMES the category node — one "Books"/"Projects"/… node instead of a separate
    # cat: node. A note with any other title stays its own node and never hijacks the category.
    cats = sorted({r["category"] for r in base})

    def cat_node(c):
        return title_to_file.get(c) or ("cat:" + c)

    for c in cats:
        cn = cat_node(c)
        if cn.startswith("cat:"):
            nodes[cn] = {"id": cn, "label": c, "group": c, "val": 54, "is_cat": True}
        elif cn in nodes:
            nodes[cn]["val"] = 54            # a hub note titled like the category serves as its node
            nodes[cn]["is_cat"] = True
    # A wikilink to a category (its label, its raw folder name, or a slug of either) should point
    # at that category node (the hub note or the synthetic cat:) — not spawn a duplicate empty node.
    cat_key = {}
    for c in cats:
        cat_key[c] = cat_node(c); cat_key[slug(c)] = cat_node(c)
    for raw, label in getattr(index, "CATEGORY_LABELS", {}).items():
        cn = cat_node(label)
        if cn in nodes:
            for k in (raw, label, slug(raw), slug(label)):
                cat_key[k] = cn
    links = []
    for r in base:
        cn = cat_node(r["category"])
        if r["file"] != cn:                  # don't link a hub note to itself
            links.append({"source": r["file"], "target": cn})
    for src, targets in links_by_file.items():
        for t in targets:
            dst = title_to_file.get(t) or slug_to_file.get(slug(t)) or cat_key.get(t) or cat_key.get(slug(t))
            if dst is None:                       # link to a note that doesn't exist (yet)
                if not owner:
                    # ...or to one the caller may not read: for non-owners both are dropped, so a
                    # private target is never shown, not even as a named "unresolved" node.
                    continue
                dst = "ext:" + t
                nodes.setdefault(dst, {"id": dst, "label": t, "group": "(unresolved)", "val": 0.7})
            links.append({"source": src, "target": dst})
    # node-tags: a tag promoted to a node links every note carrying it to that node
    # (an existing note with the same title, otherwise a synthetic tag node).
    for tagname, tcat in node_tag_cats.items():
        carriers = [r["file"] for r in base if tagname in (r["tags"] or [])]
        if not owner:
            if not carriers:
                continue                          # no readable note carries it: not drawn
            if tcat not in cats:
                tcat = None                       # don't reveal a private category name
        target = title_to_file.get(tagname)
        if target is None:
            target = "tag:" + tagname
            nodes[target] = {"id": target, "label": tagname, "group": tcat or tagname,
                             "val": 16, "tags": []}
        elif target in nodes:
            nodes[target]["val"] = 16            # Level 2: an existing record used as a node-tag
        for f in carriers:
            links.append({"source": f, "target": target})
    # sizes: category node = 54 (largest), HUB_TAG/hub note = 16 (medium), everything else = 2.
    # Now that the full graph is built and every link is resolved, drop the nodes and links of
    # any graph_excluded category. Search and MCP are unaffected.
    if _gx:
        _excl = {nid for nid, n in nodes.items() if n.get("group") in _gx}
        if _excl:
            nodes = {k: v for k, v in nodes.items() if k not in _excl}
            links = [l for l in links if l["source"] not in _excl and l["target"] not in _excl]
    return {"nodes": list(nodes.values()), "links": links}


# ---------- search ----------
@app.get("/api/search")
def api_search(request: Request, q: str, k: int = 10):
    return server.search(q, k=k, principal=_who(request))


# ---------- tags ----------
@app.get("/api/tags")
def tags_list(request: Request):
    w, p = _visible(request)
    conn = connect(); cur = conn.cursor()
    cur.execute("SELECT t, count(DISTINCT file) AS c FROM chunks, unnest(tags) AS t "
                f"WHERE TRUE{w} GROUP BY t ORDER BY c DESC", p)
    out = [{"tag": r[0], "count": r[1]} for r in cur.fetchall()]
    conn.close()
    return out


@app.get("/api/tag")
def tag_notes(request: Request, name: str):
    w, p = _visible(request)
    conn = connect(); cur = conn.cursor(row_factory=dict_row)
    cur.execute("SELECT file, title FROM (SELECT DISTINCT ON (file) file, title FROM chunks "
                f"WHERE %s = ANY(tags){w} ORDER BY file, id) s ORDER BY title", [name] + p)
    out = [{"id": r["file"], "label": r["title"]} for r in cur.fetchall()]
    conn.close()
    return out


# ---------- node-tags (tags promoted to graph nodes) ----------
@app.get("/api/node-tags")
def node_tags_list(request: Request):
    sql, params = _node_tags_sql(request)
    conn = connect(); cur = conn.cursor()
    cur.execute(f"SELECT tag, category FROM ({sql}) nt ORDER BY tag", params)
    rows = cur.fetchall()
    conn.close()
    seen = None if _who(request).owner else _visible_categories(request)
    return [{"tag": r[0], "category": r[1] if seen is None or r[1] in seen else None}
            for r in rows]


class TagIn(BaseModel):
    tag: str
    category: Optional[str] = None


@app.post("/api/node-tags")
def node_tag_add(request: Request, t: TagIn):
    _require_owner(request)
    name = t.tag.strip()
    if not name:
        raise HTTPException(400, "tag required")
    conn = connect()
    conn.execute("INSERT INTO node_tags (tag, category) VALUES (%s, %s) "
                 "ON CONFLICT (tag) DO UPDATE SET category = EXCLUDED.category", (name, t.category))
    conn.close()
    return {"ok": True}


@app.delete("/api/node-tags/{tag}")
def node_tag_del(request: Request, tag: str):
    _require_owner(request)
    conn = connect()
    conn.execute("DELETE FROM node_tags WHERE tag = %s", (tag,))
    conn.close()
    return {"ok": True}


@app.get("/")
def root():
    return RedirectResponse("/static/index.html")


app.mount("/static", StaticFiles(directory=os.path.join(HERE, "static"), html=True), name="static")
