"""Thin, idempotent client for the parts of the Authentik API HomeBase needs.

NOTE: written against the Authentik v3 REST API from documentation knowledge and
tested only against a fake transport. Verify on a live instance (see README).
"""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable

from .manifest import ROLES

ROLE_GROUPS = {r: f"homebase-{r}s" for r in ROLES}   # admin -> homebase-admins
AUTHZ_FLOW = "default-provider-authorization-implicit-consent"
INVALIDATION_FLOW = "default-provider-invalidation-flow"
SIGNING_KEY_NAME = "authentik Self-signed Certificate"
EMBEDDED_OUTPOST = "goauthentik.io/outposts/embedded"


class AuthentikError(RuntimeError):
    pass


Transport = Callable[[str, str, dict | None, dict | None], dict | None]


class Authentik:
    def __init__(self, base_url: str, token: str, transport: Transport | None = None):
        self.base = base_url.rstrip("/")
        self.token = token
        self._transport = transport or self._http

    # -- transport ---------------------------------------------------------
    def _http(self, method: str, path: str, body: dict | None, params: dict | None):
        url = f"{self.base}/api/v3/{path.lstrip('/')}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers={
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        })
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as e:
            raise AuthentikError(f"{method} {path}: {e.code} {e.read().decode(errors='replace')[:300]}") from e
        except urllib.error.URLError as e:
            raise AuthentikError(f"{method} {path}: {e.reason}") from e
        return json.loads(raw) if raw else None

    def call(self, method: str, path: str, body: dict | None = None, params: dict | None = None):
        return self._transport(method, path, body, params)

    def _first(self, path: str, **params) -> dict | None:
        res = self.call("GET", path, params=params) or {}
        results = res.get("results", [])
        return results[0] if results else None

    # -- groups ------------------------------------------------------------
    def ensure_group(self, name: str) -> str:
        g = self._first("core/groups/", name=name)
        if g:
            return g["pk"]
        return self.call("POST", "core/groups/", {"name": name})["pk"]

    def ensure_role_groups(self) -> dict[str, str]:
        return {role: self.ensure_group(name) for role, name in ROLE_GROUPS.items()}

    # -- shared lookups ------------------------------------------------------
    def _flow(self, slug: str) -> str:
        f = self._first("flows/instances/", slug=slug)
        if not f:
            raise AuthentikError(f"flow '{slug}' not found")
        return f["pk"]

    # -- OIDC applications ---------------------------------------------------
    def ensure_oidc_app(self, *, slug: str, name: str, client_secret: str,
                        redirect_regexes: list[str], launch_url: str) -> str:
        key = self._first("crypto/certificatekeypairs/", name=SIGNING_KEY_NAME)
        scopes = (self.call("GET", "propertymappings/provider/scope/") or {}).get("results", [])
        mapping_pks = [s["pk"] for s in scopes if s.get("scope_name") in ("openid", "email", "profile")]
        body = {
            "name": f"{name} OIDC",
            "authorization_flow": self._flow(AUTHZ_FLOW),
            "invalidation_flow": self._flow(INVALIDATION_FLOW),
            "client_type": "confidential",
            "client_id": slug,
            "client_secret": client_secret,
            "redirect_uris": [{"matching_mode": "regex", "url": u} for u in redirect_regexes],
            "property_mappings": mapping_pks,
        }
        if key:
            body["signing_key"] = key["pk"]
        existing = self._first("providers/oauth2/", name=body["name"])
        if existing:
            provider_pk = existing["pk"]
            self.call("PATCH", f"providers/oauth2/{provider_pk}/", body)
        else:
            provider_pk = self.call("POST", "providers/oauth2/", body)["pk"]
        return self._ensure_app(slug, name, provider_pk, launch_url)

    # -- forward-auth (proxy) applications -----------------------------------
    def ensure_proxy_app(self, *, slug: str, name: str, external_host: str, launch_url: str) -> str:
        body = {
            "name": f"{name} proxy",
            "authorization_flow": self._flow(AUTHZ_FLOW),
            "invalidation_flow": self._flow(INVALIDATION_FLOW),
            "mode": "forward_single",
            "external_host": external_host,
        }
        existing = self._first("providers/proxy/", name=body["name"])
        if existing:
            provider_pk = existing["pk"]
            self.call("PATCH", f"providers/proxy/{provider_pk}/", body)
        else:
            provider_pk = self.call("POST", "providers/proxy/", body)["pk"]
        app_pk = self._ensure_app(slug, name, provider_pk, launch_url)
        self._attach_to_embedded_outpost(provider_pk)
        return app_pk

    def _attach_to_embedded_outpost(self, provider_pk: int) -> None:
        out = self._first("outposts/instances/", managed=EMBEDDED_OUTPOST)
        if not out:
            raise AuthentikError("embedded outpost not found")
        providers = list(out.get("providers", []))
        if provider_pk not in providers:
            providers.append(provider_pk)
            self.call("PATCH", f"outposts/instances/{out['pk']}/", {"providers": providers})

    def _ensure_app(self, slug: str, name: str, provider_pk: int, launch_url: str) -> str:
        body = {"name": name, "slug": slug, "provider": provider_pk, "meta_launch_url": launch_url}
        existing = self._first("core/applications/", slug=slug)
        if existing:
            self.call("PATCH", f"core/applications/{slug}/", body)
            return existing["pk"]
        return self.call("POST", "core/applications/", body)["pk"]

    # -- access control ----------------------------------------------------
    def set_access(self, app_pk: str, group_pks: list[str]) -> None:
        """Make the application visible to exactly these groups."""
        current = (self.call("GET", "policies/bindings/", params={"target": app_pk}) or {}).get("results", [])
        have = {b["group"]: b["pk"] for b in current if b.get("group")}
        for gpk, bpk in have.items():
            if gpk not in group_pks:
                self.call("DELETE", f"policies/bindings/{bpk}/")
        for order, gpk in enumerate(group_pks):
            if gpk not in have:
                self.call("POST", "policies/bindings/", {
                    "target": app_pk, "group": gpk, "order": order,
                    "enabled": True, "negate": False, "timeout": 30,
                })

    def delete_app(self, slug: str) -> None:
        app = self._first("core/applications/", slug=slug)
        if not app:
            return
        provider = app.get("provider")
        self.call("DELETE", f"core/applications/{slug}/")
        if provider is not None:
            for kind in ("oauth2", "proxy"):
                try:
                    self.call("DELETE", f"providers/{kind}/{provider}/")
                    break
                except AuthentikError:
                    continue
