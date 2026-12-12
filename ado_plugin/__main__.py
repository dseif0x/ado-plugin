"""Entry point.

    python -m ado_plugin            # run the MCP server (+ plugin if configured)
    python -m ado_plugin check      # validate the PAT: print the account and project count
"""
from __future__ import annotations

import logging
import sys


def _check() -> int:
    """Validate the Personal Access Token against Azure DevOps: read the
    authenticated account and count the projects. Handy from `kubectl exec`."""
    from .ado import AdoClient, AdoError
    from .config import Config

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    # The PAT is required; the MCP bearer token isn't needed for this check.
    cfg = Config.from_env(require_secrets=True, require_bearer=False)
    ado = AdoClient(cfg)
    print(f"Azure DevOps org: {cfg.ado_org}")
    try:
        u = ado.me()
        projects = ado.projects()
    except AdoError as e:
        print(f"check failed: {e}", file=sys.stderr)
        print("(401/203: the PAT is wrong, expired or lacks scope. 404: wrong org.)",
              file=sys.stderr)
        return 1
    account = (u.get("properties", {}) or {}).get("Account", {}) or {}
    print(f"authenticated as {u.get('providerDisplayName')} "
          f"({account.get('$value') or u.get('id')})")
    print(f"PAT OK — {len(projects)} project(s) visible.")
    for p in projects[:10]:
        print(f"  {p.get('name')} ({p.get('state')})")
    return 0


def main() -> None:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "serve"
    if cmd == "check":
        sys.exit(_check())
    if cmd in ("serve", "server"):
        from .server import main as serve
        serve()
        return
    print(f"unknown command {cmd!r}; use: serve | check", file=sys.stderr)
    sys.exit(2)


if __name__ == "__main__":
    main()
