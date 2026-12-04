#!/usr/bin/env python3
"""HumanAgentWiki — unified command line.

  python cli.py init-db            # create tables + extensions + indexes (schema.sql)
  python cli.py index [--full]     # (re)index your notes  (incremental by default)
  python cli.py search "query"     # quick hybrid search from the terminal
  python cli.py serve              # run the MCP server for your agents
  python cli.py web [--port 8808]  # web UI: manage categories, write/link notes, search
  python cli.py selftest           # health checks
  python cli.py keys add <name>    # issue an access key for an agent (shown once)
  python cli.py keys list | keys revoke <name|key-id>
  python cli.py access init        # create access.json from access.example.json (if missing)
"""
import os
import sys
import argparse

HERE = os.path.dirname(os.path.abspath(__file__))


def cmd_init_db(_):
    import psycopg
    from common import DSN, EMB_DIM
    with open(os.path.join(HERE, "schema.sql"), encoding="utf-8") as f:
        sql = f.read().replace("vector(1024)", f"vector({EMB_DIM})")
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute(sql)
    print(f"Database initialized - schema.sql applied (embedding dim {EMB_DIM}).")


def cmd_index(args):
    import index
    index.run(full=args.full)


def cmd_search(args):
    import acl
    from server import search
    rows = search(args.query, k=args.k, principal=acl.owner_principal(via="cli"))
    if not rows:
        print("(no results)"); return
    for r in rows:
        print(f"- [{r['category']}] {r['title']}\n  {r['snippet']}\n")


def cmd_serve(_):
    import server
    server.serve()


def cmd_web(args):
    import uvicorn
    from common import WEB_HOST, WEB_PORT
    port = args.port or WEB_PORT
    print(f"HumanAgentWiki web UI: http://{WEB_HOST}:{port}", flush=True)
    uvicorn.run("web:app", host=WEB_HOST, port=port)


def cmd_selftest(args):
    import selftest
    sys.exit(selftest.run(allow_empty=args.allow_empty))


def cmd_keys(args):
    import acl
    if args.action == "add":
        key_id, token = acl.add_key(args.name)
        print(f"Key {key_id} for '{args.name}' stored (hash only) in {acl.KEYS_FILE}.")
        if args.name not in (acl.load_access().get("principals") or {}) \
                and args.name != acl.owner_name():
            print(f"WARNING: '{args.name}' has no entry in {acl.ACCESS_FILE} - it can read nothing.",
                  file=sys.stderr)
        print("Give the agent this token now; it is not stored and cannot be shown again:")
        print(token)
    elif args.action == "revoke":
        n = acl.revoke(args.name)
        print(f"Removed {n} key(s) matching '{args.name}'.")
        sys.exit(0 if n else 1)
    else:
        for k in acl.list_keys():
            print(f"{k.get('id')}\t{k.get('principal')}\t{k.get('created', '')}")


def cmd_access(_):
    import shutil
    import acl
    if os.path.exists(acl.ACCESS_FILE):
        print(f"{acl.ACCESS_FILE} already exists - left unchanged."); return
    os.makedirs(os.path.dirname(acl.ACCESS_FILE), mode=0o700, exist_ok=True)
    shutil.copyfile(os.path.join(HERE, "access.example.json"), acl.ACCESS_FILE)
    os.chmod(acl.ACCESS_FILE, 0o600)
    print(f"Created {acl.ACCESS_FILE} - review owner/principals before starting the servers.")


def main():
    p = argparse.ArgumentParser(prog="humanagentwiki")
    p.add_argument('--version', action='version', version='HumanAgentWiki 1.2.4')
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init-db").set_defaults(fn=cmd_init_db)
    pi = sub.add_parser("index"); pi.add_argument("--full", action="store_true"); pi.set_defaults(fn=cmd_index)
    ps = sub.add_parser("search"); ps.add_argument("query"); ps.add_argument("-k", type=int, default=8); ps.set_defaults(fn=cmd_search)
    sub.add_parser("serve").set_defaults(fn=cmd_serve)
    pw = sub.add_parser("web"); pw.add_argument("--port", type=int, default=None); pw.set_defaults(fn=cmd_web)
    pt = sub.add_parser("selftest")
    pt.add_argument("--allow-empty", action="store_true", help="accept an intentionally empty wiki")
    pt.set_defaults(fn=cmd_selftest)
    pk = sub.add_parser("keys", help="access keys for agents (hash stored outside the repo)")
    pk.add_argument("action", choices=["add", "list", "revoke"])
    pk.add_argument("name", nargs="?", help="principal (add/revoke) or key id (revoke)")
    pk.set_defaults(fn=cmd_keys)
    pa = sub.add_parser("access", help="access rules")
    pa.add_argument("action", choices=["init"])
    pa.set_defaults(fn=cmd_access)
    args = p.parse_args()
    if args.cmd == "keys" and args.action in ("add", "revoke") and not args.name:
        p.error(f"keys {args.action} needs a name")
    args.fn(args)


if __name__ == "__main__":
    main()
