"""Module manifest: parsing and validation of module.yaml."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

ROLES = ("admin", "adult", "kid", "guest")
AUTH_MODES = ("oidc", "forward-auth", "native-with-token", "none")
ID_RE = re.compile(r"^[a-z][a-z0-9-]{1,30}$")
HOST_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
SECRET_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")


class ManifestError(ValueError):
    pass


@dataclass
class Route:
    host: str       # subdomain label, becomes <host>.<home-domain>
    service: str    # service name in the module's compose.yaml
    port: int


@dataclass
class Manifest:
    id: str
    name: str
    version: str
    category: str
    description: str
    routes: list[Route]
    auth_mode: str
    access: list[str]            # HomeBase roles allowed in (oidc / forward-auth)
    env: dict[str, str]
    secrets: list[str]
    depends_on: list[str]
    backup_paths: list[str]
    healthcheck: str | None
    path: Path = field(default=Path("."))

    @property
    def primary(self) -> Route:
        return self.routes[0]

    @property
    def compose_file(self) -> Path:
        return self.path / "compose.yaml"


def _req(d: dict, key: str, typ, where: str):
    if key not in d:
        raise ManifestError(f"{where}: missing '{key}'")
    if not isinstance(d[key], typ):
        raise ManifestError(f"{where}: '{key}' must be {typ.__name__}")
    return d[key]


def parse(data: dict, path: Path = Path(".")) -> Manifest:
    if not isinstance(data, dict):
        raise ManifestError("manifest must be a mapping")
    mid = _req(data, "id", str, "manifest")
    if not ID_RE.match(mid):
        raise ManifestError(f"invalid id '{mid}' (lowercase letters, digits, dashes)")
    where = f"module {mid}"

    routes_raw = data.get("routes") or []
    if not isinstance(routes_raw, list) or not routes_raw:
        raise ManifestError(f"{where}: at least one route is required")
    routes = []
    for r in routes_raw:
        host, service, port = r.get("host"), r.get("service"), r.get("port")
        if not isinstance(host, str) or not HOST_RE.match(host):
            raise ManifestError(f"{where}: invalid route host '{host}'")
        if not isinstance(service, str) or not service:
            raise ManifestError(f"{where}: route needs a service")
        if not isinstance(port, int) or not 1 <= port <= 65535:
            raise ManifestError(f"{where}: invalid route port '{port}'")
        routes.append(Route(host, service, port))

    auth = data.get("auth") or {}
    mode = auth.get("mode", "none")
    if mode not in AUTH_MODES:
        raise ManifestError(f"{where}: auth.mode must be one of {', '.join(AUTH_MODES)}")
    access = auth.get("access", ["admin", "adult"])
    bad = [a for a in access if a not in ROLES]
    if bad:
        raise ManifestError(f"{where}: unknown role(s) in auth.access: {', '.join(bad)}")
    if mode in ("oidc", "forward-auth") and not access:
        raise ManifestError(f"{where}: auth.access must list at least one role for {mode}")

    env = data.get("env") or {}
    if not isinstance(env, dict):
        raise ManifestError(f"{where}: env must be a mapping")
    env = {str(k): str(v) for k, v in env.items()}

    secrets = data.get("secrets") or []
    for s in secrets:
        if not isinstance(s, str) or not SECRET_RE.match(s):
            raise ManifestError(f"{where}: invalid secret name '{s}'")

    backup = data.get("backup") or {}
    m = Manifest(
        id=mid,
        name=str(data.get("name", mid)),
        version=str(data.get("version", "0")),
        category=str(data.get("category", "other")),
        description=str(data.get("description", "")),
        routes=routes,
        auth_mode=mode,
        access=list(access),
        env=env,
        secrets=list(secrets),
        depends_on=list(data.get("depends_on") or []),
        backup_paths=list(backup.get("paths") or ["data"]),
        healthcheck=data.get("healthcheck"),
        path=path,
    )
    return m


def load(module_dir: Path) -> Manifest:
    mf = module_dir / "module.yaml"
    if not mf.is_file():
        raise ManifestError(f"{module_dir}: module.yaml not found")
    if not (module_dir / "compose.yaml").is_file():
        raise ManifestError(f"{module_dir}: compose.yaml not found")
    m = parse(yaml.safe_load(mf.read_text()), module_dir)
    if m.id != module_dir.name:
        raise ManifestError(f"module id '{m.id}' must match folder name '{module_dir.name}'")
    services = (yaml.safe_load((module_dir / "compose.yaml").read_text()) or {}).get("services", {})
    for r in m.routes:
        if r.service not in services:
            raise ManifestError(f"module {m.id}: route service '{r.service}' not in compose.yaml")
    return m
