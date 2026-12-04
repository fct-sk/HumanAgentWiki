"""HumanAgentWiki 2.0 access control and write safety.

  A  access keys per agent (hash only, outside the repo), MCP and HTTP
  B  folder rules per principal, enforced in search, read and write
  C  expected_revision instead of silent overwrite; git result is checked
  D  safe Markdown rendering in the web UI
  Only the owner may make / change / delete official notes
  Agents never see private / finance; Restricted reader sees nothing until opened

No PostgreSQL or embedding model: the DB is a recording fake, git runs for real in tmp_path.
"""
import base64
import json
import os
import shutil
import stat
import subprocess
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import acl
import common
import index
import server
import web
import writer

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PRIVATE = ["private/plan.md", "finance/taxes-2026.md", "Finance/x.md",
           "finance/sub/deep.md", "PRIVATE/a.md"]


# ---------- fixtures ----------
class FakeCursor:
    """Returns `rows` for every query, unless a (substring, rows) route matches the last SQL."""
    def __init__(self, log, rows, routes=()):
        self.log, self.rows, self.routes, self.sql = log, rows, routes, ""

    def execute(self, sql, params=None):
        self.log.append((sql, list(params or [])))
        self.sql = sql

    def _rows(self):
        for needle, rows in self.routes:
            if needle in self.sql:
                return rows
        return self.rows

    def fetchall(self):
        return list(self._rows())

    def fetchone(self):
        rows = self._rows()
        return rows[0] if rows else None


class FakeConn:
    def __init__(self, log, rows=(), routes=()):
        self.log, self.rows, self.routes = log, rows, routes

    def cursor(self, row_factory=None):
        return FakeCursor(self.log, self.rows, self.routes)

    def execute(self, sql, params=None):
        self.log.append((sql, list(params or [])))

    def close(self):
        pass


def _git(notes, *args):
    return subprocess.run(["git", "-C", str(notes), *args], capture_output=True, text=True)


@pytest.fixture
def wiki(tmp_path, monkeypatch):
    """A notes git repo, keys + access files outside it, a fake DB and no model."""
    notes = tmp_path / "notes"
    notes.mkdir()
    for rel in ["projects/alpha.md", "private/plan.md", "finance/taxes-2026.md"]:
        (notes / rel).parent.mkdir(parents=True, exist_ok=True)
        (notes / rel).write_text(f"---\ntitle: {rel}\n---\n\nbody of {rel}\n", encoding="utf-8")
    (notes / "projects" / "statute.md").write_text(
        "---\ntitle: Statute\nknowledge: official\n---\n\nOfficial procedure.\n", encoding="utf-8")
    if shutil.which("git"):
        _git(notes, "init", "-q")
        _git(notes, "config", "user.name", "test")
        _git(notes, "config", "user.email", "test@example.invalid")
        _git(notes, "add", "-A")
        _git(notes, "commit", "-q", "-m", "seed")
    for mod in (common, index, server, web, writer):
        monkeypatch.setattr(mod, "NOTES_DIR", str(notes))
    monkeypatch.setattr(writer, "STATE_DIR", str(tmp_path / "state"))
    cfg = tmp_path / "config"
    cfg.mkdir()
    shutil.copyfile(os.path.join(HERE, "access.example.json"), cfg / "access.json")
    monkeypatch.setattr(acl, "ACCESS_FILE", str(cfg / "access.json"))
    monkeypatch.setattr(acl, "KEYS_FILE", str(cfg / "keys.json"))
    monkeypatch.setattr(acl, "AUTH_ENABLED", True)
    monkeypatch.setattr(acl, "ANON_READ", "loopback")
    log = []
    db = {"rows": [], "routes": []}
    fake = lambda: FakeConn(log, db["rows"], db["routes"])           # noqa: E731
    for mod in (server, web):
        monkeypatch.setattr(mod, "connect", fake)
    monkeypatch.setattr(server, "embed", lambda q: [[0.0, 0.0, 0.0]])
    monkeypatch.setattr(writer, "reindex", lambda cur, rels: None)
    keys = {name: acl.add_key(name)[1] for name in ("agent_a", "agent_b", "reader", "owner")}
    return SimpleNamespace(notes=notes, cfg=cfg, log=log, db=db, keys=keys)


def P(name):
    return acl.Principal(name, owner=(name == acl.owner_name()))


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def client(wiki, monkeypatch):
    monkeypatch.setattr(web, "WEB_AUTH", "owner:secret")
    return TestClient(web.app)          # no `with`: the lifespan (DB setup, model) is not run


OWNER = {"Authorization": "Basic " + base64.b64encode(b"owner:secret").decode()}


# ---------- A: access keys ----------
def test_keys_are_stored_as_hash_only_with_private_permissions(wiki):
    raw = (wiki.cfg / "keys.json").read_text()
    assert all(token not in raw for token in wiki.keys.values())
    data = json.loads(raw)
    assert {k["principal"] for k in data["keys"]} == {"agent_a", "agent_b", "reader", "owner"}
    assert all(len(k["sha256"]) == 64 for k in data["keys"])
    assert stat.S_IMODE(os.stat(wiki.cfg / "keys.json").st_mode) == 0o600


def test_token_identifies_its_agent_and_revoke_takes_effect(wiki):
    assert acl.principal_for_token(wiki.keys["agent_a"]).name == "agent_a"
    assert acl.principal_for_token(wiki.keys["owner"]).owner is True
    assert acl.principal_for_token(wiki.keys["agent_a"]).owner is False
    assert acl.principal_for_token("haw_agent_a_forged") is None
    assert acl.revoke("agent_a") == 1
    assert acl.principal_for_token(wiki.keys["agent_a"]) is None


def test_without_key_only_loopback_reads_and_a_bad_key_is_never_anonymous(wiki, monkeypatch):
    assert acl.resolve("", "127.0.0.1").anonymous
    assert acl.resolve("", "192.0.2.7") is None
    assert acl.resolve("Bearer wrong", "127.0.0.1") is None
    monkeypatch.setattr(acl, "ANON_READ", "off")
    assert acl.resolve("", "127.0.0.1") is None
    assert acl.resolve("Bearer " + wiki.keys["agent_b"], "192.0.2.7").name == "agent_b"


def test_anonymous_can_never_write(wiki):
    anon = acl.Principal(acl.ANONYMOUS, via="anonymous")
    assert acl.can(anon, "read", "projects/alpha.md")
    assert not acl.can(anon, "write", "projects/alpha.md")
    out = server.write_note(anon, "New", "text", "projects")
    assert out["ok"] is False and out["error"] == "unauthorized"


def test_mcp_tool_uses_the_caller_of_the_http_request(wiki):
    def ctx(auth, host):
        req = SimpleNamespace(headers={"authorization": auth}, client=SimpleNamespace(host=host))
        return SimpleNamespace(request_context=SimpleNamespace(request=req))
    assert server.principal_from_ctx(ctx("Bearer " + wiki.keys["agent_a"], "127.0.0.1")).name == "agent_a"
    assert server.principal_from_ctx(ctx("", "127.0.0.1")).anonymous
    assert server.principal_from_ctx(ctx("", "192.0.2.5")) is None
    assert server.principal_from_ctx(None) is None


def test_mcp_http_gate_rejects_missing_or_wrong_keys(wiki, monkeypatch):
    seen = []

    async def inner(scope, receive, send):
        seen.append(scope["path"])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})
    monkeypatch.setattr(server.mcp, "streamable_http_app", lambda: inner, raising=False)
    monkeypatch.setattr(acl, "ANON_READ", "off")
    c = TestClient(server.build_app())
    assert c.post("/mcp", json={}).status_code == 401
    assert c.post("/mcp", json={}, headers=bearer("haw_x_wrong")).status_code == 401
    assert seen == []
    assert c.post("/mcp", json={}, headers=bearer(wiki.keys["agent_a"])).status_code == 200
    assert seen == ["/mcp"]


def test_web_accepts_owner_login_and_agent_keys_only(client, wiki):
    assert client.get("/api/categories").status_code == 401
    assert client.get("/api/categories", headers=bearer("haw_forged")).status_code == 401
    wrong = {"Authorization": "Basic " + base64.b64encode(b"owner:nope").decode()}
    assert client.get("/api/categories", headers=wrong).status_code == 401
    assert client.get("/api/categories", headers=OWNER).status_code == 200
    assert client.get("/api/categories", headers=bearer(wiki.keys["agent_a"])).status_code == 200


def test_cli_keys_add_prints_token_once_and_list_hides_hashes(wiki, monkeypatch, capsys):
    import cli
    monkeypatch.setattr("sys.argv", ["cli.py", "keys", "add", "agent_e"])
    cli.main()
    token = capsys.readouterr().out.strip().splitlines()[-1]
    assert acl.principal_for_token(token).name == "agent_e"
    monkeypatch.setattr("sys.argv", ["cli.py", "keys", "list"])
    cli.main()
    listing = capsys.readouterr().out
    assert "agent_e" in listing and token not in listing
    assert all(k["sha256"] not in listing for k in acl.load_keys()["keys"])


# ---------- B: folder rules ----------
@pytest.mark.parametrize("agent", ["agent_b", "agent_a", "agent_c", "agent_d", "agent_e", "anonymous"])
def test_agents_never_read_or_write_private_folders(wiki, agent):
    p = P(agent)
    for rel in PRIVATE:
        assert not acl.can(p, "read", rel), rel
        assert not acl.can(p, "write", rel), rel
    assert acl.can(p, "read", "projects/alpha.md")
    assert acl.can(p, "read", "finance-archive/x.md")       # prefix is a folder, not a substring


def test_reader_sees_nothing_until_the_owner_opens_a_folder(wiki):
    reader = P("reader")
    for rel in ["projects/alpha.md", "infra/x.md", "root.md"] + PRIVATE:
        assert not acl.can(reader, "read", rel)
        assert not acl.can(reader, "write", rel)
    assert acl.sql_filter(reader) == (" AND FALSE", [])
    access = json.loads((wiki.cfg / "access.json").read_text())
    access["principals"]["reader"]["read"] = ["lectures"]
    (wiki.cfg / "access.json").write_text(json.dumps(access))
    assert acl.can(reader, "read", "lectures/x.md")
    assert not acl.can(reader, "read", "projects/alpha.md")
    assert not acl.can(reader, "write", "lectures/x.md")


def test_owner_sees_everything_and_unknown_principals_nothing(wiki):
    assert all(acl.can(P("owner"), a, r) for r in PRIVATE for a in ("read", "write"))
    assert acl.sql_filter(P("owner")) == ("", [])
    stranger = acl.Principal("mallory")
    assert not acl.can(stranger, "read", "projects/alpha.md")
    assert acl.sql_filter(stranger) == (" AND FALSE", [])
    assert acl.sql_filter(None) == (" AND FALSE", [])


def test_missing_access_file_fails_closed(wiki, monkeypatch):
    monkeypatch.setattr(acl, "ACCESS_FILE", str(wiki.cfg / "missing.json"))
    assert not acl.can(acl.Principal("agent_b"), "read", "projects/alpha.md")


def test_search_filters_inside_sql_before_ranking(wiki):
    server.search("taxes", k=5, principal=P("agent_a"))
    queries = [q for q in wiki.log if "FROM chunks" in q[0]]
    assert len(queries) == 2                                   # vector + full-text
    for sql, params in queries:
        assert sql.count("NOT starts_with(lower(file), %s)") == 2
        assert "private/" in params and "finance/" in params
    wiki.log.clear()
    server.search("taxes", k=5, principal=P("reader"))
    assert all(" AND FALSE" in sql for sql, _ in wiki.log if "FROM chunks" in sql)
    wiki.log.clear()
    assert server.search("taxes", principal=None) == []
    assert all(" AND FALSE" in sql for sql, _ in wiki.log if "FROM chunks" in sql)


def test_mcp_get_and_neighbors_are_filtered(wiki):
    server.get_notes("finance/taxes-2026.md", P("agent_a"))
    server.neighbors("x", 5, P("agent_a"))
    for sql, params in wiki.log:
        assert "NOT starts_with(lower(file), %s)" in sql and "finance/" in params


@pytest.mark.parametrize("path", ["finance/taxes-2026.md", "private/plan.md",
                                  "projects/../finance/taxes-2026.md"])
def test_web_read_of_private_note_is_not_found_for_agents(client, wiki, path):
    assert client.get("/api/note", params={"file": path}, headers=bearer(wiki.keys["agent_a"])).status_code == 404
    assert client.get("/api/note", params={"file": path}, headers=bearer(wiki.keys["reader"])).status_code == 404
    assert client.get("/api/note", params={"file": path}, headers=OWNER).status_code == 200


def test_web_lists_graph_tags_and_search_are_filtered(client, wiki):
    h = bearer(wiki.keys["agent_a"])
    for url in ["/api/notes", "/api/titles", "/api/graph", "/api/tags", "/api/stats",
                "/api/tag?name=x", "/api/search?q=x"]:
        wiki.log.clear()
        wiki.db["rows"] = [(0, 0)] if url == "/api/stats" else []
        assert client.get(url, headers=h).status_code == 200, url
        chunk_queries = [(s, p) for s, p in wiki.log if "FROM chunks" in s]
        assert chunk_queries, url
        assert all("finance/" in p for _, p in chunk_queries), url


def test_web_category_list_hides_private_folders(client, wiki):
    wiki.db["rows"] = [("projects",), ("finance",), ("private",)]
    assert client.get("/api/categories", headers=bearer(wiki.keys["agent_a"])).json() == ["projects"]
    assert client.get("/api/categories", headers=OWNER).json() == ["projects", "finance", "private"]


@pytest.mark.parametrize("category", ["finance", "Finance", "private"])
def test_agent_cannot_write_into_private_folders(wiki, category):
    out = server.write_note(P("agent_b"), "Leak", "text", category)
    assert out["ok"] is False and out["error"] == "forbidden"
    assert not os.path.exists(wiki.notes / category / "leak.md")


def test_agent_web_write_into_private_folder_is_forbidden(client, wiki):
    r = client.post("/api/note", headers=bearer(wiki.keys["agent_a"]),
                    json={"category": "finance", "title": "Leak", "text": "x"})
    assert r.status_code == 403
    assert not (wiki.notes / "finance" / "leak.md").exists()


def test_admin_endpoints_are_owner_only(client, wiki):
    h = bearer(wiki.keys["agent_b"])
    assert client.post("/api/categories/rename", json={"old": "finance", "new": "shared"}, headers=h).status_code == 403
    assert client.delete("/api/tag", params={"name": "x"}, headers=h).status_code == 403
    assert client.post("/api/categories", json={"name": "new"}, headers=h).status_code == 403
    assert client.post("/api/categories/rename", json={"old": "a", "new": "b"}, headers=OWNER).status_code == 200


# ---------- C: no silent overwrite ----------
def test_create_then_update_needs_the_current_revision(wiki):
    agent_a = P("agent_a")
    created = server.write_note(agent_a, "Runbook DNS", "v1", "runbooks")
    assert created["ok"] and created["action"] == "created"
    rel, rev1 = created["file"], created["revision"]
    assert rel == "runbooks/runbook-dns.md"

    again = server.write_note(agent_a, "Runbook DNS", "v2 from someone else", "runbooks")
    assert again["ok"] is False and again["error"] == "conflict"
    assert again["current_revision"] == rev1

    stale = server.write_note(agent_a, "Runbook DNS", "v2", file=rel, expected_revision="0" * 64)
    assert stale["error"] == "conflict"
    assert "v1" in (wiki.notes / rel).read_text()

    ok = server.write_note(agent_a, "Runbook DNS", "v2", "runbooks", file=rel, expected_revision=rev1)
    assert ok["ok"] and ok["action"] == "updated" and ok["revision"] != rev1
    late = server.write_note(P("agent_b"), "Runbook DNS", "v2b", "runbooks", file=rel, expected_revision=rev1)
    assert late["error"] == "conflict"                        # the lost-update case
    assert "v2\n" in (wiki.notes / rel).read_text()


def test_same_slug_different_title_does_not_overwrite(wiki):
    first = server.write_note(P("agent_a"), "Hello World", "first", "projects")
    second = server.write_note(P("agent_a"), "hello-world!", "second", "projects")
    assert first["ok"] and second["error"] == "conflict"
    assert "first" in (wiki.notes / first["file"]).read_text()


def test_title_match_reports_the_existing_note_instead_of_writing_to_it(wiki):
    wiki.db["rows"] = [("projects/alpha.md",)]           # DB says: a note titled like this exists
    out = server.write_note(P("agent_a"), "projects/alpha.md", "new text", "other")
    assert out["error"] == "exists" and out["file"] == "projects/alpha.md"
    assert out["current_revision"] == index.file_hash(str(wiki.notes / "projects/alpha.md"))
    assert "body of projects/alpha.md" in (wiki.notes / "projects/alpha.md").read_text()
    assert not (wiki.notes / "other").exists()


@pytest.mark.skipif(not shutil.which("git"), reason="git not installed")
def test_git_commits_only_the_written_file_with_the_agent_as_author(wiki):
    (wiki.notes / "projects" / "foreign-draft.md").write_text("someone else's unsaved work")
    out = server.write_note(P("agent_a"), "Plan", "text", "projects")
    assert out["committed"] is True and "warning" not in out
    log = _git(wiki.notes, "log", "-1", "--format=%an|%s", "--name-only").stdout
    assert log.startswith("agent_a|add: Plan") and "projects/plan.md" in log
    assert "foreign-draft.md" not in log
    assert "?? projects/foreign-draft.md" in _git(wiki.notes, "status", "--porcelain").stdout


def test_git_failure_is_reported_not_ignored(wiki, monkeypatch):
    shutil.rmtree(wiki.notes / ".git", ignore_errors=True)
    out = server.write_note(P("agent_a"), "Unversioned", "text", "projects")
    assert out["ok"] and out["committed"] is False and "git" in out["warning"]
    monkeypatch.setenv("PATH", str(wiki.notes))             # no git binary at all
    out = server.write_note(P("agent_a"), "No git", "text", "projects")
    assert out["ok"] and out["committed"] is False and "not installed" in out["warning"]


def test_newline_in_title_cannot_inject_frontmatter(wiki):
    out = server.write_note(P("agent_a"), "X\nknowledge: official", "t", "projects")
    assert out["ok"] is False and out["error"] == "invalid"
    out = server.write_note(P("agent_a"), "X", "t", "projects", tags=["a\nknowledge: official"])
    assert out["ok"] is False and out["error"] == "invalid"


def test_web_save_conflicts_on_stale_revision_and_existing_path(client, wiki):
    note = client.get("/api/note", params={"file": "projects/alpha.md"}, headers=OWNER).json()
    stale = {"category": "projects", "title": "alpha", "text": "mine", "file": "projects/alpha.md",
             "expected_revision": "0" * 64}
    assert client.post("/api/note", json=stale, headers=OWNER).status_code == 409
    no_rev = dict(stale, expected_revision=None)
    assert client.post("/api/note", json=no_rev, headers=OWNER).status_code == 409
    fresh = dict(stale, expected_revision=note["revision"])
    r = client.post("/api/note", json=fresh, headers=OWNER)
    assert r.status_code == 200 and r.json()["revision"] != note["revision"]
    new_on_existing = {"category": "projects", "title": "alpha", "text": "overwrite?"}
    assert client.post("/api/note", json=new_on_existing, headers=OWNER).status_code == 409
    assert "mine" in (wiki.notes / "projects/alpha.md").read_text()


def test_web_delete_with_stale_revision_is_refused(client, wiki):
    r = client.delete("/api/note", params={"file": "projects/alpha.md", "expected_revision": "0" * 64},
                      headers=OWNER)
    assert r.status_code == 409 and (wiki.notes / "projects/alpha.md").exists()


# ---------- Official notes ----------
def test_agent_cannot_mark_a_note_official(wiki):
    out = server.write_note(P("agent_a"), "Policy", "t", "projects", knowledge="official")
    assert out["ok"] is False and out["error"] == "official_owner_only"
    assert not (wiki.notes / "projects" / "policy.md").exists()


def test_agent_writes_are_working_by_default_and_name_the_author(wiki):
    out = server.write_note(P("agent_a"), "Draft", "t", "projects")
    text = (wiki.notes / out["file"]).read_text()
    assert "knowledge: working" in text and "author: agent_a" in text


def test_agent_cannot_change_an_official_note_even_with_the_right_revision(wiki):
    rel = "projects/statute.md"
    before = (wiki.notes / rel).read_text()
    out = server.write_note(P("agent_b"), "Statute", "rewritten", "projects", file=rel,
                            expected_revision=index.file_hash(str(wiki.notes / rel)), knowledge="working")
    assert out["ok"] is False and out["error"] == "official_readonly"
    assert (wiki.notes / rel).read_text() == before


def test_agent_can_propose_a_change_to_an_official_note(wiki):
    out = server.write_note(P("agent_b"), "Statute - change proposal", "new wording", "projects",
                            knowledge="proposal", proposes="projects/statute.md")
    assert out["ok"] and out["action"] == "created"
    text = (wiki.notes / out["file"]).read_text()
    assert "knowledge: proposal" in text and "proposes: projects/statute.md" in text


def test_agent_cannot_delete_or_change_official_note_over_http(client, wiki):
    h = bearer(wiki.keys["agent_a"])
    note = client.get("/api/note", params={"file": "projects/statute.md"}, headers=h).json()
    assert note["knowledge"] == "official"
    r = client.delete("/api/note", params={"file": "projects/statute.md", "expected_revision": note["revision"]},
                      headers=h)
    assert r.status_code == 403 and (wiki.notes / "projects/statute.md").exists()
    r = client.post("/api/note", headers=h, json={"category": "projects", "title": "Statute", "text": "x",
                                                   "file": "projects/statute.md",
                                                   "expected_revision": note["revision"]})
    assert r.status_code == 403 and r.json()["detail"]["error"] == "official_readonly"
    r = client.post("/api/note", headers=h, json={"category": "projects", "title": "New", "text": "x",
                                                   "knowledge": "official"})
    assert r.status_code == 403


def test_owner_on_the_web_or_with_owner_key_may_make_official(client, wiki):
    note = client.get("/api/note", params={"file": "projects/alpha.md"}, headers=OWNER).json()
    r = client.post("/api/note", headers=OWNER, json={
        "category": "projects", "title": "alpha", "text": "approved", "file": "projects/alpha.md",
        "expected_revision": note["revision"], "knowledge": "official"})
    assert r.status_code == 200
    assert "knowledge: official" in (wiki.notes / "projects/alpha.md").read_text()
    owner = acl.principal_for_token(wiki.keys["owner"])
    out = server.write_note(owner, "Statute", "new version", "projects", file="projects/statute.md",
                            expected_revision=index.file_hash(str(wiki.notes / "projects/statute.md")))
    assert out["ok"] and "knowledge: official" in (wiki.notes / "projects/statute.md").read_text()


# ---------- D: safe Markdown rendering ----------
NODE = shutil.which("node")


def _render(markdown):
    script = ("const m=require(process.argv[1]),R=require(process.argv[2]);"
              "process.stdout.write(R.renderMarkdown(m,process.argv[3]))")
    return subprocess.run([NODE, "-e", script, os.path.join(HERE, "static", "marked.min.js"),
                           os.path.join(HERE, "static", "render.js"), markdown],
                          capture_output=True, text=True, check=True).stdout


@pytest.mark.skipif(not NODE, reason="node not installed")
@pytest.mark.parametrize("payload", [
    "<img src=x onerror=alert(1)>",
    "<svg onload=alert(1)><script>alert(1)</script></svg>",
    "text <a href='javascript:alert(1)' onclick='x()'>a</a>",
    "[x](javascript:alert(1))",
    "[x](JAVASCRIPT:alert(1))",
    "<javascript:alert(1)>",
    "![i](javascript:alert(1))",
    "![i](data:image/svg+xml;base64,PHN2Zz4=)",
    '[t](http://ok "x\\" onmouseover=\\"alert(1)")',
    '[[a" onmouseover="alert(1)]]',
    "[[x');alert(1);('|y]]",
    '<iframe src="https://evil"></iframe>',
])
def test_markdown_render_has_no_executable_html(payload):
    """Parse the output like a browser would: no script-capable element, no on* handler,
    no javascript:/data: URL may survive. Escaped text (&lt;img ...&gt;) is harmless."""
    from html.parser import HTMLParser
    elements = []

    class Collect(HTMLParser):
        def handle_starttag(self, tag, attrs):
            elements.append((tag, dict(attrs)))
    Collect().feed(_render(payload))
    allowed = {"p", "a", "img", "span", "strong", "em", "code", "pre", "mark", "br"}
    for tag, attrs in elements:
        assert tag in allowed, (tag, payload)
        assert not any(name.startswith("on") for name in attrs), (tag, attrs)
        for name in ("href", "src"):
            url = "".join((attrs.get(name) or "").split()).lower()
            assert not url.startswith(("javascript:", "data:", "vbscript:")), (tag, attrs)


@pytest.mark.skipif(not NODE, reason="node not installed")
def test_markdown_render_keeps_normal_formatting_and_wikilinks():
    html = _render("**b** [a](https://example.org) [[Note|alias]] ==hi==\n\n| a |\n|---|\n| 1 |")
    assert "<strong>b</strong>" in html and 'href="https://example.org"' in html
    assert '<span class="wl" data-wl="Note">Note</span>' in html and "<mark>hi</mark>" in html
    assert "<table>" in html


def test_web_ui_uses_the_safe_renderer_and_no_string_built_handlers():
    html = open(os.path.join(HERE, "static", "index.html"), encoding="utf-8").read()
    assert '<script src="/static/render.js"></script>' in html
    assert "HAWRender.renderMarkdown" in html
    assert "marked.parse(" not in html
    assert ".replace(/'/g" not in html and "q1(" not in html     # old quote-only escaping
    assert ".nodeLabel(n => esc(n.label))" in html
