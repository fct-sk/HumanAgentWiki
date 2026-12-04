"""Who is calling, and which folders may they read / write.

Two small JSON files, both OUTSIDE the repository (paths configurable by env):

  HAW_KEYS_FILE    (default ~/.config/humanagentwiki/keys.json)
      {"keys": [{"id": "k3f9a1c2", "principal": "agent_a", "sha256": "<hex>", "created": "..."}]}
      Only the SHA-256 of each token is stored. Tokens are issued with `./haw keys add <name>`
      and shown once. Several keys per principal are allowed (rotation); revoke = remove entry.

  HAW_ACCESS_FILE  (default ~/.config/humanagentwiki/access.json) — see access.example.json
      {"owner": "owner",
       "principals": {"agent_a": {"read": ["*"], "write": ["*"], "deny": ["private", "finance"]},
                      "reader": {"read": [], "write": []}, ...}}
      Prefixes are top-level-relative note paths ("projects", "infra/servers", or an exact
      "x/y.md"); "*" = everything. `deny` always wins. Matching is case-insensitive. A principal
      missing from the file gets nothing (deny by default). The owner always has full access.

Callers authenticate with `Authorization: Bearer <token>` (MCP and web). Without a token:
  - web with WEB_AUTH Basic login  -> the owner (the owner's browser login)
  - otherwise "anonymous": read-only, only when HAW_ANON_READ=loopback (default, for migration)
    and the request comes from 127.0.0.1/::1, limited by the "anonymous" entry of access.json.
    HAW_ANON_READ=off rejects requests without a token (target state).

HAW_AUTH=off switches all of this off (legacy single-user mode: everyone is the owner).
"""
import hashlib
import hmac
import json
import os
import re
import secrets
import time
import unicodedata

KEYS_FILE = os.path.expanduser(os.environ.get(
    "HAW_KEYS_FILE", "~/.config/humanagentwiki/keys.json"))
ACCESS_FILE = os.path.expanduser(os.environ.get(
    "HAW_ACCESS_FILE", "~/.config/humanagentwiki/access.json"))
AUTH_ENABLED = os.environ.get("HAW_AUTH", "on").strip().lower() not in ("off", "0", "false", "no")
ANON_READ = os.environ.get("HAW_ANON_READ", "loopback").strip().lower()   # loopback | off

ANONYMOUS = "anonymous"
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
LOOPBACK = {"127.0.0.1", "::1", "localhost"}


class Principal:
    """The authenticated caller. `owner` = may do everything (owner access)."""

    def __init__(self, name, owner=False, via="key"):
        self.name, self.owner, self.via = name, owner, via

    @property
    def anonymous(self):
        return self.name == ANONYMOUS

    def __repr__(self):
        return f"Principal({self.name!r}, owner={self.owner}, via={self.via!r})"


# ---------- config files (re-read when they change, so a revoke needs no restart) ----------
_cache = {}


def _load_json(path, default):
    try:
        st = os.stat(path)
    except OSError:
        return default
    stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
    hit = _cache.get(path)
    if hit and hit[0] == stamp:
        return hit[1]
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    _cache[path] = (stamp, data)
    return data


def load_keys(path=None):
    return _load_json(path or KEYS_FILE, {"keys": []})


def load_access(path=None):
    # Missing file = nobody but the (unknown) owner has access: fail closed.
    return _load_json(path or ACCESS_FILE, {"owner": None, "principals": {}})


def owner_name(access=None):
    return (access or load_access()).get("owner")


def owner_principal(via="basic"):
    """The owner as a Principal (used for the web Basic login and for HAW_AUTH=off)."""
    return Principal(owner_name() or "owner", owner=True, via=via)


def hash_token(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def principal_for_token(token, keys=None, access=None):
    """Principal for a bearer token, or None if the token is unknown/revoked."""
    if not token:
        return None
    digest = hash_token(token.strip())
    match = None
    for entry in (keys or load_keys()).get("keys", []):
        if hmac.compare_digest(str(entry.get("sha256", "")), digest):
            match = entry.get("principal")
    if not match:
        return None
    access = access or load_access()
    return Principal(match, owner=(match == access.get("owner")), via="key")


def bearer_token(authorization_header):
    hdr = (authorization_header or "").strip()
    return hdr[7:].strip() if hdr[:7].lower() == "bearer " else ""


def resolve(authorization_header, client_host):
    """Principal for a request, or None = reject with 401.

    A bearer token must be valid (a wrong token is never downgraded to anonymous)."""
    if not AUTH_ENABLED:
        return owner_principal(via="legacy")
    token = bearer_token(authorization_header)
    if token:
        return principal_for_token(token)
    if ANON_READ == "loopback" and (client_host or "") in LOOPBACK:
        return Principal(ANONYMOUS, via="anonymous")
    return None


# ---------- path rules ----------
def norm_path(rel):
    rel = unicodedata.normalize("NFC", str(rel or "")).replace("\\", "/").strip("/")
    while rel.startswith("./"):
        rel = rel[2:]
    return rel.lower()   # same folding as SQL lower()


def _norm_prefix(prefix):
    p = norm_path(prefix)
    if p in ("*", ""):
        return "*" if p == "*" else None
    return p if p.endswith(".md") else p + "/"


def _prefixes(rule, key):
    out = []
    for p in rule.get(key, []) or []:
        n = _norm_prefix(p)
        if n:
            out.append(n)
    return out


def _matches(path, prefixes):
    return any(p == "*" or path == p or path.startswith(p) for p in prefixes)


def rules_for(principal, access=None):
    """The principal's entry in access.json ({} = nothing allowed)."""
    access = access or load_access()
    return (access.get("principals") or {}).get(principal.name) or {}


def can(principal, action, rel, access=None):
    """May `principal` do `action` ('read' | 'write') on note path `rel`?"""
    if principal is None:
        return False
    if principal.owner:
        return True
    if action == "write" and principal.anonymous:
        return False                       # never write without a key
    rule = rules_for(principal, access)
    path = norm_path(rel)
    if _matches(path, _prefixes(rule, "deny")):
        return False
    allowed = _prefixes(rule, action)
    if action == "write":                  # writing a path you cannot read makes no sense
        return _matches(path, allowed) and _matches(path, _prefixes(rule, "read"))
    return _matches(path, allowed)


def sql_filter(principal, column="file", access=None):
    """SQL clause (starting with ' AND ') + params limiting rows to readable paths.

    Applied INSIDE the search queries (before top-k), not as a post-filter."""
    if principal is not None and principal.owner:
        return "", []
    if principal is None:
        return " AND FALSE", []
    rule = rules_for(principal, access)
    allowed, denied = _prefixes(rule, "read"), _prefixes(rule, "deny")
    if not allowed:
        return " AND FALSE", []
    col = f"lower({column})"
    clauses, params = [], []
    if "*" not in allowed:
        ors = []
        for p in allowed:
            ors.append(f"({col} = %s OR starts_with({col}, %s))" if not p.endswith(".md")
                       else f"{col} = %s")
            params.extend([p.rstrip("/"), p] if not p.endswith(".md") else [p])
        clauses.append("(" + " OR ".join(ors) + ")")
    if "*" in denied:
        return " AND FALSE", []
    for p in denied:
        if p.endswith(".md"):
            clauses.append(f"{col} <> %s"); params.append(p)
        else:
            clauses.append(f"NOT starts_with({col}, %s)"); params.append(p)
    return ((" AND " + " AND ".join(clauses)) if clauses else ""), params


# ---------- key administration (used by `./haw keys ...`) ----------
def _write_private_json(path, data):
    os.makedirs(os.path.dirname(path) or ".", mode=0o700, exist_ok=True)
    tmp = f"{path}.tmp{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, path)


def add_key(principal, path=None):
    """Create a new token for `principal`; store only its hash. Returns (key_id, token)."""
    if not NAME_RE.match(principal or "") or principal == ANONYMOUS:
        raise ValueError("principal must be lowercase letters/digits/-/_ (and not 'anonymous')")
    path = path or KEYS_FILE
    data = _load_json(path, {"keys": []})
    data = {"keys": list(data.get("keys", []))}
    token = f"haw_{principal}_{secrets.token_urlsafe(32)}"
    key_id = "k" + secrets.token_hex(4)
    data["keys"].append({"id": key_id, "principal": principal, "sha256": hash_token(token),
                         "created": time.strftime("%Y-%m-%dT%H:%M:%S%z")})
    _write_private_json(path, data)
    return key_id, token


def revoke(principal_or_id, path=None):
    """Remove all keys of a principal (or one key by id). Returns how many were removed."""
    path = path or KEYS_FILE
    data = _load_json(path, {"keys": []})
    keep = [k for k in data.get("keys", [])
            if principal_or_id not in (k.get("principal"), k.get("id"))]
    removed = len(data.get("keys", [])) - len(keep)
    if removed:
        _write_private_json(path, {"keys": keep})
    return removed


def list_keys(path=None):
    return [{k: v for k, v in e.items() if k != "sha256"}
            for e in load_keys(path).get("keys", [])]
