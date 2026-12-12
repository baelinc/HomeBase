"""Module lifecycle: list, activate, deactivate, uninstall, status."""
from __future__ import annotations

import io
import json
import os
import re
import secrets as pysecrets
import shutil
import subprocess
import tarfile
import tempfile
import time
import zipfile
from pathlib import Path, PurePosixPath
from typing import Callable

import yaml

from . import render
from .authentik import ROLE_GROUPS, Authentik
from .manifest import ROLES, Manifest, ManifestError, load

Runner = Callable[[list[str], Path | None], subprocess.CompletedProcess]


class ManagerError(RuntimeError):
    pass


def default_runner(cmd: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=600)


def _write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)


class Manager:
    def __init__(self, root: Path, domain: str, authentik: Authentik | None = None,
                 runner: Runner = default_runner):
        self.root = Path(root)
        self.domain = domain
        self.authentik = authentik
        self.run = runner
        self.modules_dir = self.root / "modules"
        self.state_dir = self.root / "state"
        self.secrets_dir = self.root / "secrets"
        self.data_dir = self.root / "data"
        self.catalog_dir = self.root / "catalog"
        self.backup_dir = self.root / "backups"

    # -- discovery -----------------------------------------------------------
    def available(self) -> tuple[list[Manifest], dict[str, str]]:
        found, errors = [], {}
        if self.modules_dir.is_dir():
            for d in sorted(self.modules_dir.iterdir()):
                if not d.is_dir():
                    continue
                try:
                    found.append(load(d))
                except (ManifestError, OSError, yaml.YAMLError) as e:
                    errors[d.name] = str(e)
        return found, errors

    def manifest(self, module_id: str) -> Manifest:
        d = self.modules_dir / module_id
        if not d.is_dir():
            raise ManagerError(f"module '{module_id}' is not installed")
        try:
            return load(d)
        except ManifestError as e:
            raise ManagerError(str(e)) from e

    # -- state ---------------------------------------------------------------
    def _state_file(self) -> Path:
        return self.state_dir / "state.json"

    def state(self) -> dict:
        f = self._state_file()
        return json.loads(f.read_text()) if f.is_file() else {"active": {}}

    def _save_state(self, st: dict) -> None:
        _write_private(self._state_file(), json.dumps(st, indent=2))

    def is_active(self, module_id: str) -> bool:
        return module_id in self.state()["active"]

    # -- secrets -------------------------------------------------------------
    def _secrets(self, m: Manifest) -> dict:
        f = self.secrets_dir / f"{m.id}.json"
        data = json.loads(f.read_text()) if f.is_file() else {}
        changed = False
        if m.auth_mode == "oidc" and "oidc_client_secret" not in data:
            data["oidc_client_secret"] = pysecrets.token_urlsafe(48)
            changed = True
        data.setdefault("secrets", {})
        for name in m.secrets:
            if name not in data["secrets"]:
                data["secrets"][name] = pysecrets.token_urlsafe(32)
                changed = True
        if changed or not f.is_file():
            _write_private(f, json.dumps(data, indent=2))
        return data

    # -- compose -------------------------------------------------------------
    def _compose(self, m: Manifest, *args: str) -> subprocess.CompletedProcess:
        sdir = self.state_dir / m.id
        cmd = ["docker", "compose", "-p", f"homebase-{m.id}",
               "--project-directory", str(m.path),
               "--env-file", str(sdir / ".env"),
               "-f", str(m.compose_file), "-f", str(sdir / "override.yaml"), *args]
        res = self.run(cmd, m.path)
        if res.returncode != 0:
            raise ManagerError(f"docker compose {' '.join(args)} failed: {(res.stderr or res.stdout).strip()[-600:]}")
        return res

    def _write_runtime_files(self, m: Manifest, ctx: render.Context) -> None:
        sdir = self.state_dir / m.id
        _write_private(sdir / "override.yaml", render.override_yaml(m, ctx))
        _write_private(sdir / ".env", f"DATA_DIR={ctx.data_dir}\nHOME_DOMAIN={ctx.domain}\n")

    # -- lifecycle -----------------------------------------------------------
    def activate(self, module_id: str) -> dict:
        m = self.manifest(module_id)
        missing = [d for d in m.depends_on if not self.is_active(d)]
        if missing:
            raise ManagerError(f"{m.id} needs these modules active first: {', '.join(missing)}")

        sec = self._secrets(m)
        ddir = self.data_dir / m.id
        ddir.mkdir(parents=True, exist_ok=True)
        ctx = render.Context(domain=self.domain, data_dir=str(ddir),
                             secrets=sec["secrets"], oidc_client_secret=sec.get("oidc_client_secret"))
        try:
            self._write_runtime_files(m, ctx)   # also validates placeholders
        except KeyError as e:
            raise ManagerError(f"{m.id}: {e.args[0]}") from e

        if m.auth_mode in ("oidc", "forward-auth"):
            self._configure_sso(m, ctx, sec)

        self._compose(m, "up", "-d", "--remove-orphans")
        st = self.state()
        st["active"][m.id] = {"version": m.version, "activated_at": int(time.time())}
        self._save_state(st)
        return {"id": m.id, "url": f"https://{ctx.fqdn(m.primary.host)}/"}

    def _configure_sso(self, m: Manifest, ctx: render.Context, sec: dict) -> None:
        if self.authentik is None:
            raise ManagerError("Authentik is not configured (set AUTHENTIK_URL and AUTHENTIK_TOKEN)")
        url = f"https://{ctx.fqdn(m.primary.host)}/"
        groups = self.authentik.ensure_role_groups()
        if m.auth_mode == "oidc":
            app_pk = self.authentik.ensure_oidc_app(
                slug=m.id, name=m.name, client_secret=sec["oidc_client_secret"],
                redirect_regexes=render.redirect_uris(m, ctx), launch_url=url)
        else:
            app_pk = self.authentik.ensure_proxy_app(
                slug=m.id, name=m.name, external_host=url.rstrip("/"), launch_url=url)
        self.authentik.set_access(app_pk, [groups[r] for r in m.access])

    def deactivate(self, module_id: str) -> None:
        m = self.manifest(module_id)
        users = [k for k in self.state()["active"] if k != m.id and m.id in self._depends(k)]
        if users:
            raise ManagerError(f"{', '.join(users)} depend on {m.id}; deactivate them first")
        if (self.state_dir / m.id / "override.yaml").is_file():
            self._compose(m, "down")
        st = self.state()
        st["active"].pop(m.id, None)
        self._save_state(st)

    def _depends(self, module_id: str) -> list[str]:
        try:
            return self.manifest(module_id).depends_on
        except ManagerError:
            return []

    def uninstall(self, module_id: str, purge: bool = False) -> None:
        m = self.manifest(module_id)
        if self.is_active(m.id):
            self.deactivate(m.id)
        if purge:
            if self.authentik is not None and m.auth_mode in ("oidc", "forward-auth"):
                self.authentik.delete_app(m.id)
            shutil.rmtree(self.data_dir / m.id, ignore_errors=True)
            (self.secrets_dir / f"{m.id}.json").unlink(missing_ok=True)
        shutil.rmtree(self.state_dir / m.id, ignore_errors=True)
        shutil.rmtree(m.path)

    # -- runtime state ---------------------------------------------------------
    def containers(self) -> dict[str, list[dict]]:
        """Containers per compose project, from one `docker ps` call."""
        res = self.run(["docker", "ps", "-a", "--filter", "label=com.docker.compose.project", "--format",
                        '{{.Label "com.docker.compose.project"}}|{{.Names}}|{{.State}}|{{.Status}}'], None)
        out: dict[str, list[dict]] = {}
        if res.returncode != 0:
            return out
        for line in (res.stdout or "").splitlines():
            parts = line.split("|", 3)
            if len(parts) != 4 or not parts[0].startswith("homebase-"):
                continue
            health = "unhealthy" if "(unhealthy)" in parts[3] else "healthy" if "(healthy)" in parts[3] else ""
            out.setdefault(parts[0], []).append({"name": parts[1], "state": parts[2], "health": health})
        return out

    @staticmethod
    def health_of(active: bool, cs: list[dict]) -> str:
        """off | starting | running | problem"""
        if not active:
            return "off"
        if not cs:
            return "problem"
        if any(c["state"] in ("exited", "dead") or c["health"] == "unhealthy" for c in cs):
            return "problem"
        if all(c["state"] == "running" for c in cs):
            return "running"
        return "starting"

    def info(self, m: Manifest, cmap: dict[str, list[dict]] | None = None) -> dict:
        active = self.is_active(m.id)
        cs = (cmap if cmap is not None else self.containers()).get(f"homebase-{m.id}", [])
        return {"id": m.id, "name": m.name, "version": m.version, "category": m.category,
                "description": m.description, "auth": m.auth_mode, "access": m.access,
                "active": active, "health": self.health_of(active, cs), "containers": cs,
                "url": f"https://{m.primary.host}.{self.domain}/"}

    def status(self, module_id: str) -> dict:
        return self.info(self.manifest(module_id))

    def installed_info(self) -> tuple[list[dict], dict[str, str]]:
        mods, errors = self.available()
        cmap = self.containers()
        return [self.info(m, cmap) for m in mods], errors

    # -- who can see what --------------------------------------------------------
    @staticmethod
    def roles_from_groups(groups: list[str]) -> list[str]:
        return [r for r in ROLES if ROLE_GROUPS[r] in groups]

    def launcher(self, roles: list[str]) -> list[dict]:
        """Active modules this user's roles may open."""
        mods, _ = self.available()
        cmap = self.containers()
        out = []
        for m in mods:
            if self.is_active(m.id) and set(m.access) & set(roles):
                i = self.info(m, cmap)
                out.append({k: i[k] for k in ("id", "name", "description", "category", "url", "health")})
        return out

    # -- maintenance --------------------------------------------------------------
    def restart(self, module_id: str) -> None:
        m = self._active_manifest(module_id)
        self._compose(m, "restart")

    def update(self, module_id: str) -> None:
        """Pull newer images for the pinned tags, then recreate what changed."""
        m = self._active_manifest(module_id)
        self._compose(m, "pull")
        self._compose(m, "up", "-d", "--remove-orphans")

    def logs(self, module_id: str, tail: int = 200) -> str:
        m = self._active_manifest(module_id)
        tail = max(10, min(int(tail), 2000))
        res = self._compose(m, "logs", "--no-color", "--tail", str(tail))
        return res.stdout or ""

    def _active_manifest(self, module_id: str) -> Manifest:
        m = self.manifest(module_id)
        if not self.is_active(m.id):
            raise ManagerError(f"{m.id} is off; turn it on first")
        return m

    def backup(self, module_id: str) -> dict:
        """Stop, archive the module's data folder, start again."""
        m = self._active_manifest(module_id)
        src = self.data_dir / m.id
        if not src.is_dir():
            raise ManagerError(f"{m.id} has no data folder yet")
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        name = f"{m.id}-{time.strftime('%Y%m%d-%H%M%S')}.tar.gz"
        dest = self.backup_dir / name
        self._compose(m, "stop")
        try:
            with tarfile.open(dest, "w:gz") as tf:
                tf.add(src, arcname=m.id)
            os.chmod(dest, 0o600)
        finally:
            self._compose(m, "start")
        return {"file": name, "bytes": dest.stat().st_size}

    def backups(self, module_id: str) -> list[dict]:
        if not self.backup_dir.is_dir():
            return []
        files = sorted(self.backup_dir.glob(f"{module_id}-*.tar.gz"), reverse=True)
        return [{"file": f.name, "bytes": f.stat().st_size, "mtime": int(f.stat().st_mtime)} for f in files]

    # -- catalog and installing ------------------------------------------------------
    def catalog(self) -> list[dict]:
        out = []
        if self.catalog_dir.is_dir():
            for d in sorted(self.catalog_dir.iterdir()):
                if not d.is_dir():
                    continue
                try:
                    m = load(d)
                except (ManifestError, OSError, yaml.YAMLError):
                    continue
                out.append({"id": m.id, "name": m.name, "version": m.version, "category": m.category,
                            "description": m.description, "auth": m.auth_mode,
                            "installed": (self.modules_dir / m.id).is_dir()})
        return out

    def install_from_catalog(self, module_id: str) -> dict:
        if not re.fullmatch(r"[a-z][a-z0-9-]{1,30}", module_id):
            raise ManagerError("invalid module id")
        src = self.catalog_dir / module_id
        if not src.is_dir():
            raise ManagerError(f"'{module_id}' is not in the catalog")
        return self._install_dir(src)

    def _install_dir(self, src: Path) -> dict:
        try:
            m = load(src)
        except ManifestError as e:
            raise ManagerError(str(e)) from e
        dest = self.modules_dir / m.id
        if dest.exists():
            raise ManagerError(f"{m.id} is already installed")
        self.modules_dir.mkdir(parents=True, exist_ok=True)
        shutil.copytree(src, dest)
        return {"id": m.id, "name": m.name}

    MAX_ZIP_BYTES = 5 * 1024 * 1024
    MAX_ZIP_FILES = 200

    def install_zip(self, data: bytes) -> dict:
        """Install a module from a .zip holding module.yaml and compose.yaml."""
        if len(data) > self.MAX_ZIP_BYTES:
            raise ManagerError("module zip is larger than 5 MB")
        try:
            zf = zipfile.ZipFile(io.BytesIO(data))
        except zipfile.BadZipFile as e:
            raise ManagerError("that file is not a zip archive") from e
        infos = [i for i in zf.infolist() if not i.is_dir()]
        if not infos or len(infos) > self.MAX_ZIP_FILES:
            raise ManagerError("module zip is empty or has too many files")
        total = 0
        for i in infos:
            p = PurePosixPath(i.filename)
            if p.is_absolute() or ".." in p.parts or "\\" in i.filename:
                raise ManagerError(f"unsafe path in zip: {i.filename}")
            if (i.external_attr >> 16) & 0o170000 == 0o120000:
                raise ManagerError(f"symbolic links are not allowed: {i.filename}")
            total += i.file_size
        if total > 20 * 1024 * 1024:
            raise ManagerError("module is too large when unpacked")
        with tempfile.TemporaryDirectory() as tmp:
            zf.extractall(tmp)
            root = Path(tmp)
            entries = [e for e in root.iterdir()]
            if (root / "module.yaml").is_file():
                modroot = root
            elif len(entries) == 1 and entries[0].is_dir() and (entries[0] / "module.yaml").is_file():
                modroot = entries[0]
            else:
                raise ManagerError("module.yaml not found at the top of the zip")
            # load() requires folder name == id, so stage under the manifest's id
            try:
                mid = yaml.safe_load((modroot / "module.yaml").read_text()).get("id", "")
            except (yaml.YAMLError, AttributeError) as e:
                raise ManagerError("module.yaml is not valid YAML") from e
            if not re.fullmatch(r"[a-z][a-z0-9-]{1,30}", str(mid)):
                raise ManagerError("module.yaml has an invalid id")
            staged = Path(tmp) / "stage" / mid
            shutil.copytree(modroot, staged, ignore=shutil.ignore_patterns("stage"))
            return self._install_dir(staged)

    def init_identity(self) -> dict[str, str]:
        if self.authentik is None:
            raise ManagerError("Authentik is not configured (set AUTHENTIK_URL and AUTHENTIK_TOKEN)")
        groups = self.authentik.ensure_role_groups()
        # HomeBase itself sits behind the same sign-in, for every role (the app then
        # shows each person only what their role allows).
        url = f"https://homebase.{self.domain}"
        app_pk = self.authentik.ensure_proxy_app(
            slug="homebase", name="HomeBase", external_host=url, launch_url=url + "/")
        self.authentik.set_access(app_pk, list(groups.values()))
        return groups


__all__ = ["Manager", "ManagerError", "ROLE_GROUPS"]
