"""One safe write path for the web UI and the MCP server.

  - expected_revision: a write may only replace the exact content the caller has seen.
    The revision is the SHA-256 of the file (the same value as `files.hash`); a mismatch is a
    conflict, never a silent overwrite. Creating a note requires that the path is still free.
  - knowledge status in frontmatter (`knowledge: official | working | proposal`):
    only the owner may write `official`, or change/delete a note that is official. Notes
    without the field are treated as `working`.
  - one lock across processes (web + MCP) around check -> write -> git -> reindex.
  - no symlinks anywhere below NOTES_DIR (notesfs.py): reads, writes and deletes go through
    directory descriptors, so an alias cannot redirect them into a private folder.
  - atomic file replace, and git commits only the touched paths with the caller as author;
    a failed commit is reported (committed: false + warning), not ignored.
"""
import contextlib
import os
import subprocess

import index
import notesfs
from common import NOTES_DIR

try:
    import fcntl
except ImportError:          # non-POSIX: fall back to an in-process lock only
    fcntl = None
import threading

OFFICIAL, WORKING, PROPOSAL = "official", "working", "proposal"
# Legacy serialized values stay accepted for existing notes and clients.
_STATUS_ALIASES = {"official": OFFICIAL, "oficialne": OFFICIAL, "oficiálne": OFFICIAL,
                   "working": WORKING, "pracovne": WORKING, "pracovné": WORKING,
                   "proposal": PROPOSAL, "navrh": PROPOSAL, "návrh": PROPOSAL}
STATE_DIR = os.path.expanduser(os.environ.get("HAW_STATE_DIR", "~/.local/state/humanagentwiki"))
_thread_lock = threading.Lock()


class WriteError(Exception):
    """A refused write. `code` is stable for clients; `status` is the HTTP status."""

    def __init__(self, code, message, status=409, **extra):
        super().__init__(message)
        self.code, self.message, self.status, self.extra = code, message, status, extra

    def as_dict(self):
        return {"ok": False, "error": self.code, "message": self.message, **self.extra}


def normalize_status(value):
    """Canonical knowledge status, or None for an unknown value."""
    if value is None or str(value).strip() == "":
        return WORKING
    return _STATUS_ALIASES.get(str(value).strip().lower())


def content_revision(content):
    """The revision a file would have with this text content."""
    import hashlib
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def read(path):
    """(text, revision) of a note from ONE read, or (None, '') when it does not exist.
    Anything returned to a client together with a revision must come from this snapshot."""
    data = notesfs.read_bytes(NOTES_DIR, notesfs.rel_of(NOTES_DIR, path))
    if data is None:
        return None, ""
    return data.decode("utf-8"), notesfs.digest(data)


def revision(path):
    """SHA-256 of the file content, or '' when the file does not exist."""
    return read(path)[1]


def status_of(text):
    fm, _ = index.parse_frontmatter(text)
    return normalize_status(fm.get("knowledge")) or WORKING


def current_status(path):
    text, _ = read(path)
    return None if text is None else status_of(text)


def clean_line(value, what):
    """Frontmatter values are single lines; a newline would inject extra keys (e.g. knowledge)."""
    value = str(value or "").strip()
    if "\n" in value or "\r" in value:
        raise WriteError("invalid", f"{what} must be a single line", status=400)
    return value


@contextlib.contextmanager
def locked():
    """Serialize writers across the web and MCP processes."""
    with _thread_lock:
        if fcntl is None:
            yield
            return
        os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
        with open(os.path.join(STATE_DIR, "write.lock"), "a") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)


def check(principal, rel, path, expected_revision, new_status=None, deleting=False):
    """Raise WriteError unless `principal` may replace/create/delete `rel` now.

    Must be called inside `locked()`. Returns the current revision ('' = new file)."""
    import acl
    if principal is None or principal.anonymous:
        raise WriteError("unauthorized", "writing needs an access key", status=401)
    if not acl.can(principal, "write", rel):
        raise WriteError("forbidden", f"no write access to {rel}", status=403)
    try:
        text, current = read(path)
    except ValueError as e:                 # symlink in the path (notesfs.UnsafePath)
        raise WriteError("forbidden", f"{rel}: {e}", status=403)
    expected = (expected_revision or "").strip()
    if current and not expected:
        raise WriteError("conflict", f"{rel} already exists; read it and send its revision as "
                         f"expected_revision to {'delete' if deleting else 'change'} it",
                         file=rel, current_revision=current)
    if expected and expected != current:
        raise WriteError("conflict", f"{rel} was changed by someone else (or deleted) since "
                         "you read it; read it again and merge", file=rel,
                         current_revision=current or None)
    if deleting and not current:
        raise WriteError("not_found", f"{rel} does not exist", status=404, file=rel)
    if not principal.owner:
        if current and status_of(text) == OFFICIAL:
            raise WriteError("official_readonly", f"{rel} is official; only the owner may "
                             "change or delete it. Propose the change as a new note with "
                             "knowledge='proposal' and proposes='" + rel + "'",
                             status=403, file=rel)
        if new_status == OFFICIAL:
            raise WriteError("official_owner_only", "only the owner may mark a note official",
                             status=403)
    return current


def write_atomic(path, content):
    """Atomic replace below NOTES_DIR; never writes through a symlink (notesfs)."""
    notesfs.write_atomic(NOTES_DIR, notesfs.rel_of(NOTES_DIR, path), content)


def remove(path):
    notesfs.remove(NOTES_DIR, notesfs.rel_of(NOTES_DIR, path))


def git_commit(rels, message, principal=None):
    """Commit only `rels` (add, change or delete). Returns (committed, warning or None)."""
    rels = list(rels)
    env = None
    if principal is not None:
        name = principal.name
        env = dict(os.environ, GIT_AUTHOR_NAME=name,
                   GIT_AUTHOR_EMAIL=f"{name}@humanagentwiki.local")
    try:
        add = subprocess.run(["git", "-C", NOTES_DIR, "add", "-A", "--", *rels],
                             capture_output=True, text=True, env=env)
        if add.returncode != 0:
            return False, "git add failed: " + (add.stderr or add.stdout).strip()[:300]
        commit = subprocess.run(["git", "-C", NOTES_DIR, "commit", "-q", "-m", message,
                                 "--", *rels], capture_output=True, text=True, env=env)
    except FileNotFoundError:
        return False, "git is not installed; the note is saved but not versioned"
    if commit.returncode != 0:
        return False, "git commit failed: " + (commit.stderr or commit.stdout).strip()[:300]
    return True, None


def reindex(cur, rels):
    """Re-index just these files and record their hashes (deleted files: drop them)."""
    paths = [os.path.join(NOTES_DIR, r) for r in rels]
    present = [p for p in paths if revision(p)]
    indexed = {}
    if present:
        index.reindex_files(cur, present, indexed)
    for rel, path in zip(rels, paths):
        if path in present:
            if rel not in indexed:
                continue
            # hash of exactly the bytes that were indexed: brain_get pairs text and revision
            cur.execute("INSERT INTO files (file, hash, updated_at) VALUES (%s, %s, now()) "
                        "ON CONFLICT (file) DO UPDATE SET hash = EXCLUDED.hash, updated_at = now()",
                        (rel, indexed[rel]))
        else:
            cur.execute("DELETE FROM chunks WHERE file = %s", (rel,))
            cur.execute("DELETE FROM files WHERE file = %s", (rel,))


def result(rel, action, path, committed, warning):
    out = {"ok": True, "file": rel, "action": action, "revision": revision(path),
           "committed": committed}
    if warning:
        out["warning"] = warning
    return out
