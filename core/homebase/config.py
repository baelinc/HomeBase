"""Build a Manager from environment variables."""
from __future__ import annotations

import os
from pathlib import Path

from .authentik import Authentik
from .manager import Manager


def from_env() -> Manager:
    root = Path(os.environ.get("HOMEBASE_ROOT", "/srv/homebase"))
    domain = os.environ.get("HOME_DOMAIN", "").strip()
    if not domain:
        raise SystemExit("HOME_DOMAIN is not set")
    url, token = os.environ.get("AUTHENTIK_URL"), os.environ.get("AUTHENTIK_TOKEN")
    ak = Authentik(url, token) if url and token else None
    return Manager(root, domain, ak)
