"""HomeBase web API and app shell.

Only reachable through Traefik with the Authentik forward-auth middleware. The
X-authentik-* headers are trusted because the core sits on a network that only
Traefik joins (homebase_edge).
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles

from .authentik import ROLE_GROUPS
from .config import from_env
from .manager import Manager, ManagerError

STATIC = Path(__file__).parent / "static"
ADMIN_ROLE = "admin"

app = FastAPI(title="HomeBase", docs_url=None, redoc_url=None, openapi_url=None)


@lru_cache
def manager() -> Manager:
    return from_env()


@dataclass
class User:
    name: str
    groups: list[str]
    roles: list[str]

    @property
    def is_admin(self) -> bool:
        return ADMIN_ROLE in self.roles


def current_user(request: Request, mgr: Manager = Depends(manager)) -> User:
    groups = [g for g in (request.headers.get("x-authentik-groups") or "").split("|") if g]
    name = request.headers.get("x-authentik-name") or request.headers.get("x-authentik-username")
    if not name:
        raise HTTPException(401, "not signed in")
    # Browsers cannot add a custom header cross-site without a CORS preflight, which
    # this app never answers, so requiring one on writes blocks forged requests.
    if request.method not in ("GET", "HEAD") and request.headers.get("x-requested-with") != "homebase":
        raise HTTPException(403, "missing X-Requested-With header")
    return User(name, groups, Manager.roles_from_groups(groups))


def admin(user: User = Depends(current_user)) -> User:
    if not user.is_admin:
        raise HTTPException(403, "admins only")
    return user


def _run(fn, *args, **kw):
    try:
        return fn(*args, **kw)
    except ManagerError as e:
        raise HTTPException(400, str(e)) from e


# -- open to every signed-in household member ---------------------------------------
@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/api/me")
def me(user: User = Depends(current_user), mgr: Manager = Depends(manager)):
    return {"name": user.name, "roles": user.roles, "isAdmin": user.is_admin,
            "accountUrl": f"https://auth.{mgr.domain}/if/user/",
            "usersUrl": f"https://auth.{mgr.domain}/if/admin/#/identity/users"}


@app.get("/api/apps")
def apps(user: User = Depends(current_user), mgr: Manager = Depends(manager)):
    return {"apps": mgr.launcher(user.roles)}


# -- admins ----------------------------------------------------------------------
@app.get("/api/modules")
def modules(_: User = Depends(admin), mgr: Manager = Depends(manager)):
    installed, errors = mgr.installed_info()
    return {"modules": installed, "errors": errors}


@app.get("/api/modules/{module_id}")
def module(module_id: str, _: User = Depends(admin), mgr: Manager = Depends(manager)):
    d = _run(mgr.status, module_id)
    d["backups"] = mgr.backups(module_id)
    return d


@app.post("/api/modules/{module_id}/activate")
def activate(module_id: str, _: User = Depends(admin), mgr: Manager = Depends(manager)):
    return _run(mgr.activate, module_id)


@app.post("/api/modules/{module_id}/deactivate")
def deactivate(module_id: str, _: User = Depends(admin), mgr: Manager = Depends(manager)):
    _run(mgr.deactivate, module_id)
    return {"id": module_id, "active": False}


@app.post("/api/modules/{module_id}/restart")
def restart(module_id: str, _: User = Depends(admin), mgr: Manager = Depends(manager)):
    _run(mgr.restart, module_id)
    return {"id": module_id}


@app.post("/api/modules/{module_id}/update")
def update(module_id: str, _: User = Depends(admin), mgr: Manager = Depends(manager)):
    _run(mgr.update, module_id)
    return {"id": module_id}


@app.post("/api/modules/{module_id}/backup")
def backup(module_id: str, _: User = Depends(admin), mgr: Manager = Depends(manager)):
    return _run(mgr.backup, module_id)


@app.get("/api/modules/{module_id}/logs", response_class=PlainTextResponse)
def logs(module_id: str, tail: int = 200, _: User = Depends(admin), mgr: Manager = Depends(manager)):
    return _run(mgr.logs, module_id, tail)


@app.delete("/api/modules/{module_id}")
def uninstall(module_id: str, delete_data: bool = False, _: User = Depends(admin),
              mgr: Manager = Depends(manager)):
    _run(mgr.uninstall, module_id, delete_data)
    return {"id": module_id}


@app.get("/api/catalog")
def catalog(_: User = Depends(admin), mgr: Manager = Depends(manager)):
    return {"catalog": mgr.catalog()}


@app.post("/api/catalog/{module_id}/install")
def install(module_id: str, _: User = Depends(admin), mgr: Manager = Depends(manager)):
    return _run(mgr.install_from_catalog, module_id)


@app.post("/api/modules/upload")
async def upload(request: Request, _: User = Depends(admin), mgr: Manager = Depends(manager)):
    data = await request.body()
    return _run(mgr.install_zip, data)


# -- app shell -------------------------------------------------------------------
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.get("/manifest.webmanifest", include_in_schema=False)
def webmanifest():
    return FileResponse(STATIC / "manifest.webmanifest", media_type="application/manifest+json")


@app.get("/sw.js", include_in_schema=False)
def service_worker():
    return FileResponse(STATIC / "sw.js", media_type="text/javascript",
                        headers={"Cache-Control": "no-cache"})


@app.get("/", include_in_schema=False)
def index(_: User = Depends(current_user)):
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})


__all__ = ["app", "ROLE_GROUPS"]
