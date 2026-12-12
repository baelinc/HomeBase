"""homebase command line."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .config import from_env
from .manager import ManagerError
from .manifest import ManifestError, load


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="homebase")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init", help="create the role groups in Authentik")
    sub.add_parser("list", help="list installed modules")
    sub.add_parser("catalog", help="list modules available to install")
    for name in ("install", "activate", "deactivate", "status"):
        sub.add_parser(name).add_argument("module")
    u = sub.add_parser("uninstall")
    u.add_argument("module")
    u.add_argument("--purge", action="store_true", help="also delete data, secrets and the Authentik app")
    v = sub.add_parser("validate", help="validate a module folder")
    v.add_argument("path", type=Path)
    a = p.parse_args(argv)

    try:
        if a.cmd == "validate":
            m = load(a.path.resolve())
            print(f"ok: {m.id} {m.version} ({m.auth_mode})")
            return 0
        mgr = from_env()
        if a.cmd == "init":
            print(json.dumps(mgr.init_identity(), indent=2))
        elif a.cmd == "list":
            mods, errors = mgr.available()
            for m in mods:
                flag = "active" if mgr.is_active(m.id) else "off"
                print(f"{m.id:16} {m.version:10} {m.auth_mode:18} {flag}")
            for k, e in errors.items():
                print(f"{k:16} INVALID: {e}", file=sys.stderr)
        elif a.cmd == "catalog":
            for c in mgr.catalog():
                print(f"{c['id']:16} {c['version']:10} {'installed' if c['installed'] else ''}")
        elif a.cmd == "install":
            print(json.dumps(mgr.install_from_catalog(a.module), indent=2))
        elif a.cmd == "activate":
            print(json.dumps(mgr.activate(a.module), indent=2))
        elif a.cmd == "deactivate":
            mgr.deactivate(a.module)
            print(f"{a.module} deactivated (data kept)")
        elif a.cmd == "status":
            print(json.dumps(mgr.status(a.module), indent=2))
        elif a.cmd == "uninstall":
            mgr.uninstall(a.module, purge=a.purge)
            print(f"{a.module} uninstalled")
    except (ManagerError, ManifestError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
