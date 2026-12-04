"""Regression probes for access control and filesystem hardening.

These tests cover the following security regressions:

  1 symlink alias bypasses the folder ACL (read, write, delete, index, swap mid-operation)
  2 brain_get / GET /api/note: text and revision from different reads
  3 DELETE /api/note without expected_revision deleted anyway
  4 link targets to private notes leak via links / links_to / graph "unresolved" nodes
  5 Restricted reader sees global metadata (category config, node-tags, node-tag count, tag nodes)
  6 delete_tag rewrote notes outside the shared writer lock
  (7 fresh DB start and 8 monitor identity: tests/test_install.py, tests/test_agentsmon_monitor.py;
   9 migration and rollback procedure: test_readme_* below)
"""
import hashlib
import os
import threading
import time
from pathlib import Path

import pytest

import acl
import index
import notesfs
import server
import web
import writer
import test_access
from test_access import OWNER, P, bearer

wiki = test_access.wiki            # shared fixtures (git repo, keys, fake DB)
client = test_access.client

HERE = Path(__file__).resolve().parents[1]


def sha(data):
    return hashlib.sha256(data if isinstance(data, bytes) else data.encode()).hexdigest()


@pytest.fixture
def alias(wiki):
    """finance/secret.md is private; public/secret.md is a symlink to it, inside NOTES_DIR."""
    (wiki.notes / "finance" / "secret.md").write_text("---\ntitle: Secret\n---\n\nPRIVATE CONTENT\n")
    (wiki.notes / "public").mkdir()
    os.symlink("../finance/secret.md", wiki.notes / "public" / "secret.md")
    os.symlink("finance", wiki.notes / "shared")                 # directory alias
    return wiki


# ---------- 1: symlinks ----------
def test_symlinked_alias_of_a_private_note_cannot_be_read_over_http(client, alias):
    for path in ("public/secret.md", "shared/secret.md"):
        r = client.get("/api/note", params={"file": path}, headers=bearer(alias.keys["agent_a"]))
        assert r.status_code in (400, 404), path
        assert "PRIVATE CONTENT" not in r.text


def test_symlinked_alias_is_never_returned_by_brain_get(alias):
    data = (alias.notes / "finance" / "secret.md").read_bytes()
    alias.db["rows"] = [dict(file="public/secret.md", category="Public", node_type="note",
                             title="Secret", links=[], text="PRIVATE CONTENT", updated_at=None,
                             knowledge=None, indexed_hash=sha(data))]
    assert server.get_notes("public/secret.md", P("agent_a")) == []


def test_agent_cannot_write_through_a_directory_symlink(client, alias, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    os.symlink(str(outside), alias.notes / "outside")
    before = sorted(os.listdir(alias.notes / "finance"))
    for cat in ("shared", "outside"):
        out = server.write_note(P("agent_a"), "Leak", "x", cat)
        assert out["ok"] is False, cat
        r = client.post("/api/note", headers=bearer(alias.keys["agent_a"]),
                        json={"category": cat, "title": "Leak2", "text": "x"})
        assert r.status_code in (400, 403), cat
    assert sorted(os.listdir(alias.notes / "finance")) == before
    assert os.listdir(outside) == []


def test_agent_cannot_delete_a_private_note_through_its_alias(client, alias):
    rev = sha((alias.notes / "finance" / "secret.md").read_bytes())
    r = client.delete("/api/note", params={"file": "public/secret.md", "expected_revision": rev},
                      headers=bearer(alias.keys["agent_a"]))
    assert r.status_code in (400, 403)
    assert (alias.notes / "finance" / "secret.md").exists()


def test_indexer_skips_symlinked_files_and_directories(alias):
    rels = {os.path.relpath(p, alias.notes) for p in index.list_files()}
    assert "finance/secret.md" in rels
    assert not any(r.startswith(("public/", "shared/")) for r in rels)
    with pytest.raises(ValueError):
        index.file_hash(str(alias.notes / "public" / "secret.md"))


def test_directory_swapped_for_a_symlink_mid_operation_is_not_followed(wiki):
    """The path was validated while `projects` was a real directory; it is then replaced by a
    symlink to the private folder before the write/read/delete happens."""
    path = server._safe_note_path("projects/alpha.md")
    os.rename(wiki.notes / "projects", wiki.notes / "projects-real")
    os.symlink("finance", wiki.notes / "projects")
    (wiki.notes / "finance" / "alpha.md").write_text("private alpha")
    with pytest.raises(ValueError):
        writer.write_atomic(path, "overwritten")
    with pytest.raises(ValueError):
        writer.read(path)
    with pytest.raises(ValueError):
        writer.remove(path)
    assert (wiki.notes / "finance" / "alpha.md").read_text() == "private alpha"


def test_final_component_swapped_for_a_symlink_is_not_read(wiki):
    path = server._safe_note_path("projects/alpha.md")
    os.remove(path)
    os.symlink("../finance/taxes-2026.md", path)
    with pytest.raises(ValueError):
        writer.read(path)
    with pytest.raises(ValueError):
        notesfs.read_bytes(str(wiki.notes), "projects/alpha.md")


# ---------- 2: text and revision from the same snapshot ----------
def _alpha_row(wiki, text="body of projects/alpha.md"):
    return dict(file="projects/alpha.md", category="Projects", node_type="note", title="alpha",
                links=[], text=text, updated_at=None, knowledge=None,
                indexed_hash=sha((wiki.notes / "projects/alpha.md").read_bytes()))


def test_brain_get_returns_current_text_when_the_index_is_stale(wiki):
    wiki.db["rows"] = [_alpha_row(wiki)]                       # index built from the seed text
    (wiki.notes / "projects/alpha.md").write_text("---\ntitle: alpha\n---\n\nforeign change\n")
    notes = server.get_notes("projects/alpha.md", P("agent_a"))
    assert notes
    current = sha((wiki.notes / "projects/alpha.md").read_bytes())
    for n in notes:
        assert n["revision"] == current
        assert "foreign change" in n["text"]          # never the old indexed text with the new hash
        assert "body of projects/alpha.md" not in n["text"]


def test_brain_get_uses_indexed_sections_when_the_index_is_current(wiki):
    wiki.db["rows"] = [_alpha_row(wiki)]
    notes = server.get_notes("projects/alpha.md", P("agent_a"))
    assert len(notes) == 1 and notes[0]["text"] == "body of projects/alpha.md"
    assert notes[0]["revision"] == sha((wiki.notes / "projects/alpha.md").read_bytes())
    assert "index_stale" not in notes[0] and "indexed_hash" not in notes[0]


def test_web_note_body_and_revision_come_from_one_read(client, wiki, monkeypatch):
    path = wiki.notes / "projects/alpha.md"
    old = path.read_bytes()
    real = web.connect

    def connect_after_foreign_edit():
        path.write_text("---\ntitle: alpha\n---\n\nchanged meanwhile\n")
        return real()
    monkeypatch.setattr(web, "connect", connect_after_foreign_edit)
    note = client.get("/api/note", params={"file": "projects/alpha.md"}, headers=OWNER).json()
    assert "body of projects/alpha.md" in note["body"]
    assert note["revision"] == sha(old)


# ---------- 3: delete needs the client's revision ----------
def test_delete_without_expected_revision_is_a_conflict(client, wiki):
    for headers in (OWNER, bearer(wiki.keys["agent_a"])):
        r = client.delete("/api/note", params={"file": "projects/alpha.md"}, headers=headers)
        assert r.status_code == 409
        assert r.json()["detail"]["error"] == "conflict"
        assert r.json()["detail"]["current_revision"]
        assert (wiki.notes / "projects/alpha.md").exists()
    rev = sha((wiki.notes / "projects/alpha.md").read_bytes())
    r = client.delete("/api/note", params={"file": "projects/alpha.md", "expected_revision": rev},
                      headers=OWNER)
    assert r.status_code == 200 and not (wiki.notes / "projects/alpha.md").exists()


# ---------- 4: link targets ----------
READABLE = [("projects/alpha.md", "alpha", "Projects"), ("projects/beta.md", "Beta", "Projects")]
LINKS = ["Taxes 2026", "finance/taxes-2026", "Beta", "missing"]


def test_search_hits_do_not_name_private_link_targets(wiki):
    row = dict(_alpha_row(wiki), id=1, links=list(LINKS))
    wiki.db["routes"] = [("SELECT DISTINCT file, title, category FROM chunks", READABLE)]
    wiki.db["rows"] = [row]
    hits = server.search("x", principal=P("agent_a"))
    assert hits and hits[0]["links"] == ["Beta"]
    assert server.search("x", principal=P("owner"))[0]["links"] == LINKS     # owner unchanged


def test_brain_get_and_neighbors_do_not_name_private_link_targets(wiki):
    wiki.db["routes"] = [("SELECT DISTINCT file, title, category FROM chunks", READABLE),
                         ("SELECT DISTINCT unnest(links)", [{"link": t} for t in LINKS]),
                         ("= ANY(links)", [])]
    wiki.db["rows"] = [_alpha_row(wiki) | {"links": list(LINKS)}]
    notes = server.get_notes("projects/alpha.md", P("agent_a"))
    assert notes[0]["links"] == ["Beta"]
    assert server.neighbors("alpha", 5, P("agent_a"))["links_to"] == ["Beta"]
    assert server.neighbors("Taxes 2026", 5, P("agent_a")) == {"links_to": [], "linked_from": []}


def _graph_routes(wiki, node_tags=()):
    wiki.db["routes"] = [
        ("node_tags", list(node_tags)),
        ("category_meta", []),
        ("array_agg(DISTINCT l)", [{"file": "projects/alpha.md", "links": list(LINKS)}]),
        ("DISTINCT ON (file) file, title, category, node_type, tags",
         [{"file": f, "title": t, "category": c, "node_type": "note", "tags": ["x"]}
          for f, t, c in READABLE]),
    ]


def test_graph_shows_no_named_node_for_private_or_missing_targets(client, wiki):
    _graph_routes(wiki)
    g = client.get("/api/graph", headers=bearer(wiki.keys["agent_a"])).json()
    labels = {n["label"] for n in g["nodes"]}
    assert not labels & {"Taxes 2026", "finance/taxes-2026", "missing"}
    assert not any(n["id"].startswith("ext:") for n in g["nodes"])
    assert {"source": "projects/alpha.md", "target": "projects/beta.md"} in g["links"]
    owner = client.get("/api/graph", headers=OWNER).json()            # owner unchanged
    assert any(n["id"] == "ext:Taxes 2026" for n in owner["nodes"])


# ---------- 5: Restricted reader and global metadata ----------
def test_reader_gets_no_category_config(client, wiki, monkeypatch):
    monkeypatch.setattr(web, "CATEGORY_COLORS", {"Finance": "#123456"})
    wiki.db["routes"] = [("FROM category_meta", [("Finance", "#ff0000", 1.0, True),
                                                 ("Projects", "#00ff00", 0.0, False)]),
                         ("SELECT name FROM categories", [("finance",), ("projects",)]),
                         ("SELECT DISTINCT category FROM chunks", [])]
    cfg = client.get("/api/config", headers=bearer(wiki.keys["reader"])).json()
    assert cfg == {"categoryColors": {}, "categoryOrder": [], "graphExcluded": []}
    wiki.db["routes"][2] = ("SELECT DISTINCT category FROM chunks", [("Projects",)])
    cfg = client.get("/api/config", headers=bearer(wiki.keys["agent_a"])).json()
    assert cfg["categoryColors"] == {"Projects": "#00ff00"} and "Finance" not in cfg["categoryOrder"]
    cfg = client.get("/api/config", headers=OWNER).json()
    assert cfg["categoryColors"]["Finance"] == "#ff0000"


def test_node_tag_list_and_count_are_limited_to_readable_notes(client, wiki):
    wiki.db["routes"] = [("node_tags", [("taxes", "Finance")]),
                         ("SELECT name FROM categories", [("finance",), ("projects",)]),
                         ("SELECT DISTINCT category FROM chunks", [("Projects",)])]
    wiki.log.clear()
    r = client.get("/api/node-tags", headers=bearer(wiki.keys["reader"]))
    assert r.status_code == 200
    nt = [(s, p) for s, p in wiki.log if "node_tags" in s]
    assert nt and all(" AND FALSE" in s for s, _ in nt)           # Restricted reader reads nothing
    # a visible tag never carries the name of a category the caller cannot read
    assert client.get("/api/node-tags", headers=bearer(wiki.keys["agent_a"])).json() == [
        {"tag": "taxes", "category": None}]
    wiki.db["routes"] = [("node_tags", [(0,)])]
    wiki.db["rows"] = [(0, 0)]
    wiki.log.clear()
    assert client.get("/api/stats", headers=bearer(wiki.keys["reader"])).status_code == 200
    nt = [s for s, _ in wiki.log if "node_tags" in s]
    assert nt and all(" AND FALSE" in s for s in nt)


def test_graph_has_no_tag_nodes_without_readable_notes(client, wiki):
    _graph_routes(wiki, node_tags=[{"tag": "taxes", "category": "Finance"}])
    wiki.db["routes"][-1] = ("DISTINCT ON (file) file, title, category, node_type, tags", [])
    wiki.db["routes"][2] = ("array_agg(DISTINCT l)", [])
    g = client.get("/api/graph", headers=bearer(wiki.keys["reader"])).json()
    assert g == {"nodes": [], "links": []}
    _graph_routes(wiki, node_tags=[{"tag": "x", "category": "Finance"}])
    g = client.get("/api/graph", headers=bearer(wiki.keys["agent_a"])).json()
    tag = [n for n in g["nodes"] if n["id"] == "tag:x"]
    assert tag and tag[0]["group"] != "Finance"


# ---------- 6: delete_tag under the shared lock ----------
def test_delete_tag_waits_for_the_writer_lock(client, wiki):
    path = wiki.notes / "projects/alpha.md"
    path.write_text("---\ntitle: alpha\ntags: [x, y]\n---\n\nbody\n")
    wiki.db["routes"] = [("= ANY(tags)", [("projects/alpha.md",)])]
    done = {}
    with writer.locked():
        t = threading.Thread(target=lambda: done.setdefault(
            "r", client.delete("/api/tag", params={"name": "x"}, headers=OWNER)))
        t.start()
        time.sleep(0.4)
        assert "tags: [x, y]" in path.read_text()      # nothing rewritten while someone writes
        assert "r" not in done
    t.join(5)
    assert done["r"].status_code == 200 and done["r"].json()["files"] == 1
    assert "tags: [y]" in path.read_text()


# ---------- 8: monitor identity (server side) ----------
def test_monitor_identity_passes_the_key_gate_but_reads_and_writes_nothing(wiki):
    key = acl.add_key("monitor")[1]
    mon = acl.resolve("Bearer " + key, "127.0.0.1")
    assert mon is not None and mon.name == "monitor" and not mon.owner
    for rel in ("projects/alpha.md", "root.md", "finance/taxes-2026.md"):
        assert not acl.can(mon, "read", rel) and not acl.can(mon, "write", rel)
    assert acl.sql_filter(mon) == (" AND FALSE", [])
    assert server.write_note(mon, "X", "y", "projects")["error"] == "forbidden"


# ---------- 9: migration and rollback procedure ----------
def test_readme_has_cutover_and_rollback_procedure():
    text = (HERE / "README.md").read_text(encoding="utf-8")
    start = text.index("## Upgrading a live 1.2.x install to 2.0 and rollback")
    section = text[start:text.index("## Web UI", start)]
    for needle in ("bundle create", "pg_dump", ".env", "~/.config/humanagentwiki",
                   "HAW_ANON_READ=loopback", "HAW_ANON_READ=off", "HAW_STATE_DIR",
                   "expected_revision", "Acceptance checks", "monitor",
                   "Agent A, Agent C, Agent D, Agent E, Agent B",
                   "disables ACL", "network access blocked", 'checkout "$(cat "$B/haw-commit")"'):
        assert needle in section, needle
    assert section.index("Backup") < section.index("Code and configuration") \
        < section.index("Transition period") < section.index("Target state") < section.index("Rollback")


# ---------- security regression (2nd cross-review): explicit paths and FIFOs ----------
def test_readable_title_does_not_release_a_private_explicit_path(wiki):
    """Title `financetaxes-2026` has the same slug as the path finance/taxes-2026."""
    wiki.db["routes"] = [("SELECT DISTINCT file, title, category FROM chunks",
                          READABLE + [("projects/slug.md", "financetaxes-2026", "Projects")])]
    keep = server.LinkFilter(P("agent_a"))
    assert keep(["finance/taxes-2026", "financetaxes-2026", "Beta", "projects/beta.md"]) == [
        "financetaxes-2026", "Beta", "projects/beta.md"]


def test_readable_title_equal_to_a_private_path_does_not_release_it(wiki):
    """Readable projects/slug.md titled `finance/taxes-2026` must not release that private path."""
    wiki.db["routes"] = [("SELECT DISTINCT file, title, category FROM chunks",
                          READABLE + [("projects/slug.md", "finance/taxes-2026", "Projects")])]
    keep = server.LinkFilter(P("agent_a"))
    assert keep(["finance/taxes-2026", "finance/taxes-2026.md", "projects/slug", "projects/slug.md"]) == [
        "projects/slug", "projects/slug.md"]


def test_readable_path_as_private_title_is_not_a_path_authorization(wiki):
    """Reverse: a private page titled like a readable path gets no path from it, and
    a readable path still resolves (with and without .md)."""
    wiki.db["routes"] = [("SELECT DISTINCT file, title, category FROM chunks",
                          READABLE + [("projects/slug.md", "Slug", "Projects")])]
    keep = server.LinkFilter(P("agent_a"))
    assert keep(["projects/slug", "projects/slug.md", "PROJEKTY/Slug.md", "projects/other"]) == [
        "projects/slug", "projects/slug.md", "PROJEKTY/Slug.md"]
    assert keep(["Slug"]) == ["Slug"]


def _bounded(fn, *args, timeout=3):
    """Run fn in a daemon thread; returns (finished, result-or-exception). Never hangs."""
    box = {}

    def run():
        try:
            box["r"] = fn(*args)
        except BaseException as e:           # noqa: BLE001 - reported to the test
            box["r"] = e
    t = threading.Thread(target=run, daemon=True)
    t.start(); t.join(timeout)
    return not t.is_alive(), box.get("r")


def _release(path):
    """Unblock a reader stuck in open(FIFO) so a failing test leaves no thread behind."""
    fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
    os.close(fd)


def test_notesfs_read_bytes_rejects_a_fifo_without_blocking(wiki):
    fifo = wiki.notes / "projects" / "pipe.md"
    os.mkfifo(fifo)
    try:
        done, result = _bounded(notesfs.read_bytes, str(wiki.notes), "projects/pipe.md")
    finally:
        _release(fifo)
    assert done, "read_bytes blocked on a FIFO"
    assert isinstance(result, notesfs.UnsafePath)


def test_agentsmon_read_key_rejects_a_fifo_without_blocking(tmp_path):
    import importlib.util
    spec = importlib.util.spec_from_file_location("agentsmon_fifo", HERE / "monitoring" / "agentsmon.py")
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    fifo = tmp_path / "key"
    os.mkfifo(fifo, 0o600)
    try:
        done, result = _bounded(mod.read_key, str(fifo))
    finally:
        _release(fifo)
    assert done, "read_key blocked on a FIFO"
    assert isinstance(result, ValueError)
