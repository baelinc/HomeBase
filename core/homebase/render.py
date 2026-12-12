"""Turn a manifest into the compose override HomeBase runs."""
from __future__ import annotations

import re
from dataclasses import dataclass

import yaml

from .manifest import Manifest

PLACEHOLDER = re.compile(r"\{\{\s*([a-zA-Z0-9_.]+)\s*\}\}")


@dataclass
class Context:
    domain: str
    data_dir: str
    secrets: dict[str, str]          # manifest-declared secrets
    oidc_client_secret: str | None = None

    def fqdn(self, label: str) -> str:
        return f"{label}.{self.domain}"

    def issuer(self, module_id: str) -> str:
        return f"https://{self.fqdn('auth')}/application/o/{module_id}/"


def resolve(value: str, m: Manifest, ctx: Context) -> str:
    def sub(match: re.Match) -> str:
        key = match.group(1)
        if key == "domain":
            return ctx.domain
        if key == "host":
            return ctx.fqdn(m.primary.host)
        if key == "data":
            return ctx.data_dir
        if key == "issuer":
            return ctx.issuer(m.id)
        if key == "oidc.client_id":
            return m.id
        if key == "oidc.client_secret":
            if ctx.oidc_client_secret is None:
                raise KeyError("{{oidc.client_secret}} used but module is not auth.mode=oidc")
            return ctx.oidc_client_secret
        if key.startswith("secret."):
            name = key[len("secret."):]
            if name not in ctx.secrets:
                raise KeyError(f"unknown secret '{name}' (declare it under secrets:)")
            return ctx.secrets[name]
        raise KeyError(f"unknown placeholder '{{{{{key}}}}}'")

    return PLACEHOLDER.sub(sub, value)


def redirect_uris(m: Manifest, ctx: Context) -> list[str]:
    """OIDC redirect URIs; modules can override with env-independent defaults here."""
    host = re.escape(ctx.fqdn(m.primary.host))
    return [f"https://{host}/.*"]


def labels(m: Manifest, ctx: Context) -> dict[str, dict[str, str]]:
    """Traefik labels per service name."""
    out: dict[str, dict[str, str]] = {}
    for i, r in enumerate(m.routes):
        key = m.id if i == 0 else f"{m.id}-{r.host}"
        host = ctx.fqdn(r.host)
        lb = {
            "traefik.enable": "true",
            "traefik.docker.network": "homebase_proxy",
            f"traefik.http.routers.{key}.rule": f"Host(`{host}`)",
            f"traefik.http.routers.{key}.entrypoints": "websecure",
            f"traefik.http.routers.{key}.tls": "true",
            f"traefik.http.services.{key}.loadbalancer.server.port": str(r.port),
        }
        if m.auth_mode == "forward-auth":
            lb[f"traefik.http.routers.{key}.middlewares"] = "authentik@docker"
            # authentik's outpost endpoints must be reachable on the app's own host
            lb[f"traefik.http.routers.{key}-outpost.rule"] = (
                f"Host(`{host}`) && PathPrefix(`/outpost.goauthentik.io`)"
            )
            lb[f"traefik.http.routers.{key}-outpost.entrypoints"] = "websecure"
            lb[f"traefik.http.routers.{key}-outpost.tls"] = "true"
            lb[f"traefik.http.routers.{key}-outpost.service"] = "authentik@docker"
            lb[f"traefik.http.routers.{key}-outpost.priority"] = "1000"
        out.setdefault(r.service, {}).update(lb)
    return out


def override(m: Manifest, ctx: Context) -> dict:
    """Compose override: routing labels, proxy network, resolved env."""
    services: dict[str, dict] = {}
    for svc, lb in labels(m, ctx).items():
        services[svc] = {"labels": lb, "networks": ["default", "proxy"], "restart": "unless-stopped"}
    if m.env:
        services[m.primary.service]["environment"] = {
            k: resolve(v, m, ctx) for k, v in m.env.items()
        }
    return {
        "services": services,
        "networks": {"proxy": {"name": "homebase_proxy", "external": True}},
    }


def override_yaml(m: Manifest, ctx: Context) -> str:
    return yaml.safe_dump(override(m, ctx), sort_keys=False)
