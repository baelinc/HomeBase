import io
import json
import shutil
import subprocess
import tarfile
import zipfile
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from homebase import api, render
from homebase.authentik import Authentik, ROLE_GROUPS
from homebase.manager import Manager, ManagerError
from homebase.manifest import ManifestError, load, parse

REPO_MODULES = Path(__file__).resolve().parents[2] / "modules"


# ---------- fakes ----------------------------------------------------------
class FakeAuthentik:
    """In-memory stand-in for the Authentik v3 API (transport level)."""

    def __init__(self):
        self.db: dict[str, list[dict]] = {}
        self.next = 1
        self.calls = []
        self.db["flows/instances/"] = [
            {"pk": "flow-az", "slug": "default-provider-authorization-implicit-consent"},
            {"pk": "flow-inv", "slug": "default-provider-invalidation-flow"}]
        self.db["crypto/certificatekeypairs/"] = [{"pk": "key1", "name": "authentik Self-signed Certificate"}]
        self.db["propertymappings/provider/scope/"] = [
            {"pk": "s1", "scope_name": "openid"}, {"pk": "s2", "scope_name": "email"},
            {"pk": "s3", "scope_name": "profile"}, {"pk": "s4", "scope_name": "offline_access"}]
        self.db["outposts/instances/"] = [{"pk": "out1", "managed": "goauthentik.io/outposts/embedded", "providers": []}]

    def __call__(self, method, path, body=None, params=None):
        self.calls.append((method, path, body, params))
        base = path.split("/")[0:2]
        coll = "/".join(base) + "/" if path.count("/") >= 2 else path
        if path.startswith("propertymappings"):
            coll = "propertymappings/provider/scope/"
        items = self.db.setdefault(coll, [])
        if method == "GET":
            res = items
            for k, v in (params or {}).items():
                res = [i for i in res if str(i.get(k)) == str(v)]
            return {"results": res}
        if method == "POST":
            item = dict(body)
            item["pk"] = self.next if "providers" in path else f"pk{self.next}"
            self.next += 1
            items.append(item)
            return item
        pk = path.rstrip("/").split("/")[-1]
        item = next((i for i in items if str(i["pk"]) == pk or i.get("slug") == pk), None)
        if method == "PATCH":
            item.update(body)
            return item
        if method == "DELETE":
            if item is None:
                from homebase.authentik import AuthentikError
                raise AuthentikError("404")
            items.remove(item)


class Runner:
    def __init__(self, rc=0):
        self.cmds = []
        self.rc = rc

    def __call__(self, cmd, cwd=None):
        self.cmds.append(cmd)
        return subprocess.CompletedProcess(cmd, self.rc, stdout="", stderr="boom" if self.rc else "")


@pytest.fixture
def env(tmp_path):
    root = tmp_path / "homebase"
    shutil.copytree(REPO_MODULES, root / "modules")
    fake = FakeAuthentik()
    runner = Runner()
    mgr = Manager(root, "home.test", Authentik("http://x", "t", transport=fake), runner)
    return mgr, fake, runner, root


# ---------- manifest ---------------------------------------------------------
def test_repo_modules_load():
    for d in REPO_MODULES.iterdir():
        assert load(d).id == d.name


@pytest.mark.parametrize("patch,msg", [
    ({"id": "Bad_ID"}, "invalid id"),
    ({"routes": []}, "at least one route"),
    ({"auth": {"mode": "magic"}}, "auth.mode"),
    ({"auth": {"mode": "oidc", "access": ["wizard"]}}, "unknown role"),
    ({"auth": {"mode": "oidc", "access": []}}, "at least one role"),
    ({"secrets": ["lower"]}, "invalid secret"),
])
def test_manifest_rejects(patch, msg):
    base = {"id": "demo", "routes": [{"host": "demo", "service": "demo", "port": 80}], "auth": {"mode": "none"}}
    base.update(patch)
    with pytest.raises(ManifestError, match=msg):
        parse(base)


def test_route_service_must_exist(tmp_path):
    d = tmp_path / "demo"
    d.mkdir()
    (d / "module.yaml").write_text("id: demo\nroutes: [{host: demo, service: nope, port: 80}]\n")
    (d / "compose.yaml").write_text("services: {demo: {image: x}}\n")
    with pytest.raises(ManifestError, match="not in compose.yaml"):
        load(d)


# ---------- render -------------------------------------------------------------
def test_override_oidc_has_routing_and_resolved_env():
    m = load(REPO_MODULES / "homebox")
    ctx = render.Context("home.test", "/srv/homebase/data/homebox", {}, "s3cret")
    ov = render.override(m, ctx)
    svc = ov["services"]["homebox"]
    assert svc["labels"]["traefik.http.routers.homebox.rule"] == "Host(`homebox.home.test`)"
    assert "middlewares" not in " ".join(svc["labels"])          # OIDC apps are not forward-authed
    assert svc["environment"]["HBOX_OIDC_ISSUER_URL"] == "https://auth.home.test/application/o/homebox/"
    assert svc["environment"]["HBOX_OIDC_CLIENT_SECRET"] == "s3cret"
    assert ov["networks"]["proxy"]["name"] == "homebase_proxy"


def test_override_forward_auth_adds_middleware_and_outpost_route():
    m = parse({"id": "pihole", "routes": [{"host": "pihole", "service": "pihole", "port": 80}],
               "auth": {"mode": "forward-auth", "access": ["admin"]}})
    ctx = render.Context("home.test", "/d", {})
    lb = render.override(m, ctx)["services"]["pihole"]["labels"]
    assert lb["traefik.http.routers.pihole.middlewares"] == "authentik@docker"
    assert "PathPrefix(`/outpost.goauthentik.io`)" in lb["traefik.http.routers.pihole-outpost.rule"]


def test_unknown_placeholder_fails():
    m = parse({"id": "demo", "routes": [{"host": "demo", "service": "demo", "port": 80}],
               "env": {"X": "{{nope}}"}})
    with pytest.raises(KeyError):
        render.override(m, render.Context("d", "/d", {}))


# ---------- manager --------------------------------------------------------------
def test_activate_oidc_module(env):
    mgr, fake, runner, root = env
    res = mgr.activate("homebox")
    assert res["url"] == "https://homebox.home.test/"
    assert mgr.is_active("homebox")
    # compose invoked once with both files and a project name
    cmd = runner.cmds[-1]
    assert cmd[:4] == ["docker", "compose", "-p", "homebase-homebox"] and cmd[-3:] == ["up", "-d", "--remove-orphans"]
    # four role groups, one provider, one application, bound to admin + adult only
    assert {g["name"] for g in fake.db["core/groups/"]} == set(ROLE_GROUPS.values())
    assert len(fake.db["providers/oauth2/"]) == 1 and len(fake.db["core/applications/"]) == 1
    bound = {b["group"] for b in fake.db["policies/bindings/"]}
    names = {g["pk"]: g["name"] for g in fake.db["core/groups/"]}
    assert {names[b] for b in bound} == {"homebase-admins", "homebase-adults"}
    # the client secret given to Authentik is the one written to the override
    secret = json.loads((root / "secrets/homebox.json").read_text())["oidc_client_secret"]
    assert fake.db["providers/oauth2/"][0]["client_secret"] == secret
    assert secret in (root / "state/homebox/override.yaml").read_text()
    assert oct((root / "secrets/homebox.json").stat().st_mode & 0o777) == "0o600"
    assert oct((root / "state/homebox/override.yaml").stat().st_mode & 0o777) == "0o600"


def test_activate_is_idempotent_in_authentik(env):
    mgr, fake, *_ = env
    mgr.activate("homebox")
    mgr.activate("homebox")
    assert len(fake.db["providers/oauth2/"]) == 1
    assert len(fake.db["core/applications/"]) == 1
    assert len(fake.db["policies/bindings/"]) == 2
    assert len(fake.db["core/groups/"]) == 4


def test_init_creates_groups_and_homebase_sign_in_app(env):
    mgr, fake, *_ = env
    mgr.init_identity()
    mgr.init_identity()  # safe to repeat
    assert len(fake.db["core/groups/"]) == 4
    assert len(fake.db["providers/proxy/"]) == 1
    apps = fake.db["core/applications/"]
    assert len(apps) == 1 and apps[0]["slug"] == "homebase"
    assert len(fake.db["policies/bindings/"]) == 4       # every role may open HomeBase


def test_activate_native_module_needs_no_authentik(tmp_path):
    root = tmp_path / "p"
    shutil.copytree(REPO_MODULES, root / "modules")
    mgr = Manager(root, "home.test", None, Runner())
    mgr.activate("ntfy")
    ov = yaml.safe_load((root / "state/ntfy/override.yaml").read_text())
    assert ov["services"]["ntfy"]["environment"]["NTFY_BASE_URL"] == "https://ntfy.home.test"
    assert ov["services"]["ntfy"]["environment"]["NTFY_AUTH_DEFAULT_ACCESS"] == "deny-all"


def test_oidc_module_without_authentik_is_refused(tmp_path):
    root = tmp_path / "p"
    shutil.copytree(REPO_MODULES, root / "modules")
    mgr = Manager(root, "home.test", None, Runner())
    with pytest.raises(ManagerError, match="Authentik is not configured"):
        mgr.activate("homebox")
    assert not mgr.is_active("homebox")


def test_compose_failure_leaves_module_inactive(env):
    mgr, _, runner, _ = env
    runner.rc = 1
    with pytest.raises(ManagerError, match="boom"):
        mgr.activate("ntfy")
    assert not mgr.is_active("ntfy")


def test_dependencies(env):
    mgr, _, _, root = env
    d = root / "modules" / "child"
    d.mkdir()
    (d / "module.yaml").write_text("id: child\ndepends_on: [ntfy]\nroutes: [{host: child, service: c, port: 80}]\n")
    (d / "compose.yaml").write_text("services: {c: {image: x}}\n")
    with pytest.raises(ManagerError, match="needs these modules active first"):
        mgr.activate("child")
    mgr.activate("ntfy")
    mgr.activate("child")
    with pytest.raises(ManagerError, match="depend on ntfy"):
        mgr.deactivate("ntfy")
    mgr.deactivate("child")
    mgr.deactivate("ntfy")
    assert mgr.state()["active"] == {}


def test_uninstall_purge_removes_everything(env):
    mgr, fake, _, root = env
    mgr.activate("homebox")
    mgr.uninstall("homebox", purge=True)
    assert not (root / "modules/homebox").exists()
    assert not (root / "data/homebox").exists()
    assert not (root / "secrets/homebox.json").exists()
    assert fake.db["core/applications/"] == [] and fake.db["providers/oauth2/"] == []


def test_available_reports_invalid_modules(env):
    mgr, _, _, root = env
    (root / "modules/broken").mkdir()
    mods, errors = mgr.available()
    assert {m.id for m in mods} == {"homebox", "ntfy"} and "broken" in errors


# ---------- new manager features ---------------------------------------------------
class PsRunner(Runner):
    """Runner whose `docker ps` answers with canned containers."""
    def __init__(self, ps=""):
        super().__init__()
        self.ps = ps

    def __call__(self, cmd, cwd=None):
        self.cmds.append(cmd)
        out = self.ps if cmd[:2] == ["docker", "ps"] else ""
        return subprocess.CompletedProcess(cmd, self.rc, stdout=out, stderr="")


def test_health_and_launcher_visibility(tmp_path):
    root = tmp_path / "hb"
    shutil.copytree(REPO_MODULES, root / "modules")
    runner = PsRunner("homebase-ntfy|homebase-ntfy-ntfy-1|running|Up 2 minutes\n"
                      "homebase-homebox|homebase-homebox-homebox-1|running|Up 1 minute (unhealthy)\n")
    mgr = Manager(root, "home.test", None, runner)
    mgr.activate("ntfy")
    st = mgr.state(); st["active"]["homebox"] = {"version": "x", "activated_at": 0}; mgr._save_state(st)
    infos = {i["id"]: i for i in mgr.installed_info()[0]}
    assert infos["ntfy"]["health"] == "running"
    assert infos["homebox"]["health"] == "problem"
    assert [a["id"] for a in mgr.launcher(["adult"])] == ["homebox", "ntfy"]
    assert mgr.launcher(["kid"]) == [] and mgr.launcher(["guest"]) == []
    assert Manager.roles_from_groups(["homebase-adults", "x", "homebase-admins"]) == ["admin", "adult"]


def test_off_module_has_off_health(env):
    mgr, *_ = env
    assert {i["id"]: i["health"] for i in mgr.installed_info()[0]} == {"homebox": "off", "ntfy": "off"}


def test_catalog_install_and_zip(tmp_path):
    root = tmp_path / "hb"
    shutil.copytree(REPO_MODULES, root / "catalog")
    mgr = Manager(root, "home.test", None, Runner())
    assert [c["installed"] for c in mgr.catalog()] == [False, False]
    mgr.install_from_catalog("ntfy")
    assert (root / "modules/ntfy/module.yaml").is_file()
    with pytest.raises(ManagerError, match="already installed"):
        mgr.install_from_catalog("ntfy")
    with pytest.raises(ManagerError, match="not in the catalog"):
        mgr.install_from_catalog("nope")
    with pytest.raises(ManagerError, match="invalid module id"):
        mgr.install_from_catalog("../etc")

    def z(files):
        b = io.BytesIO()
        with zipfile.ZipFile(b, "w") as f:
            for n, c in files.items():
                f.writestr(n, c)
        return b.getvalue()

    good = {"demo/module.yaml": "id: demo\nroutes: [{host: demo, service: d, port: 80}]\n",
            "demo/compose.yaml": "services: {d: {image: x}}\n"}
    assert mgr.install_zip(z(good))["id"] == "demo"
    with pytest.raises(ManagerError, match="already installed"):
        mgr.install_zip(z(good))
    flat = {"module.yaml": "id: flat\nroutes: [{host: flat, service: d, port: 80}]\n",
            "compose.yaml": "services: {d: {image: x}}\n"}
    assert mgr.install_zip(z(flat))["id"] == "flat"
    with pytest.raises(ManagerError, match="unsafe path"):
        mgr.install_zip(z({"../evil.yaml": "x"}))
    with pytest.raises(ManagerError, match="not a zip"):
        mgr.install_zip(b"hello")
    with pytest.raises(ManagerError, match="module.yaml not found"):
        mgr.install_zip(z({"a/readme.txt": "x"}))
    with pytest.raises(ManagerError, match="larger than 5 MB"):
        mgr.install_zip(b"0" * (5 * 1024 * 1024 + 1))
    bad = {"x/module.yaml": "id: BAD\n", "x/compose.yaml": "services: {}\n"}
    with pytest.raises(ManagerError, match="invalid id"):
        mgr.install_zip(z(bad))
    assert not (root / "modules/BAD").exists()


def test_restart_update_logs_backup(env):
    mgr, _, runner, root = env
    for fn in (mgr.restart, mgr.update, mgr.backup):
        with pytest.raises(ManagerError, match="is off"):
            fn("ntfy")
    mgr.activate("ntfy")
    (root / "data/ntfy/hello.txt").write_text("hi")
    mgr.restart("ntfy")
    assert runner.cmds[-1][-1] == "restart"
    mgr.update("ntfy")
    assert [c[-1] for c in runner.cmds[-2:]] == ["pull", "--remove-orphans"]
    mgr.logs("ntfy", tail=99999)
    assert runner.cmds[-1][-2:] == ["--tail", "2000"]
    res = mgr.backup("ntfy")
    assert [c[len(c) - 1] for c in runner.cmds[-2:]] == ["stop", "start"]
    with tarfile.open(root / "backups" / res["file"]) as tf:
        assert "ntfy/hello.txt" in tf.getnames()
    assert mgr.backups("ntfy")[0]["file"] == res["file"]


def test_backup_restarts_even_if_archive_fails(env, monkeypatch):
    mgr, _, runner, _ = env
    mgr.activate("ntfy")
    monkeypatch.setattr(tarfile, "open", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        mgr.backup("ntfy")
    assert runner.cmds[-1][-1] == "start"


# ---------- api ------------------------------------------------------------------------
ADMIN = {"x-authentik-name": "Sam", "x-authentik-groups": "homebase-adults|homebase-admins", "x-requested-with": "homebase"}
ADULT = {"x-authentik-name": "Kai", "x-authentik-groups": "homebase-adults", "x-requested-with": "homebase"}
KID = {"x-authentik-name": "Pip", "x-authentik-groups": "homebase-kids", "x-requested-with": "homebase"}


@pytest.fixture
def client(env):
    mgr, fake, runner, root = env
    shutil.copytree(REPO_MODULES, root / "catalog")
    api.app.dependency_overrides[api.manager] = lambda: mgr
    yield TestClient(api.app), mgr
    api.app.dependency_overrides.clear()


def test_api_identity_and_roles(client):
    c, _ = client
    assert c.get("/api/me").status_code == 401                       # no Authentik headers
    me = c.get("/api/me", headers=ADMIN).json()
    assert me["isAdmin"] and me["roles"] == ["admin", "adult"] and me["accountUrl"].startswith("https://auth.")
    assert not c.get("/api/me", headers=KID).json()["isAdmin"]
    assert c.get("/healthz").status_code == 200


def test_api_admin_only_routes(client):
    c, _ = client
    for path in ("/api/modules", "/api/catalog", "/api/modules/ntfy", "/api/modules/ntfy/logs"):
        assert c.get(path, headers=ADULT).status_code == 403, path
        assert c.get(path, headers=KID).status_code == 403, path
    assert c.post("/api/modules/ntfy/activate", headers=ADULT).status_code == 403
    assert c.delete("/api/modules/ntfy", headers=ADULT).status_code == 403
    assert c.post("/api/modules/upload", headers=ADULT, content=b"x").status_code == 403


def test_api_blocks_writes_without_csrf_header(client):
    c, _ = client
    h = {k: v for k, v in ADMIN.items() if k != "x-requested-with"}
    assert c.post("/api/modules/ntfy/activate", headers=h).status_code == 403
    assert c.get("/api/modules", headers=h).status_code == 200      # reads are fine


def test_api_flow_install_activate_launch_remove(client):
    c, mgr = client
    assert c.get("/api/catalog", headers=ADMIN).json()["catalog"][0]["installed"] in (True, False)
    # ntfy is already in modules/ from the fixture; remove then reinstall from catalog
    assert c.delete("/api/modules/ntfy?delete_data=true", headers=ADMIN).status_code == 200
    assert c.post("/api/catalog/ntfy/install", headers=ADMIN).status_code == 200
    assert c.post("/api/catalog/ntfy/install", headers=ADMIN).status_code == 400
    assert c.post("/api/modules/ntfy/activate", headers=ADMIN).status_code == 200
    apps = lambda h: [a["id"] for a in c.get("/api/apps", headers=h).json()["apps"]]
    assert apps(ADMIN) == ["ntfy"] and apps(ADULT) == ["ntfy"] and apps(KID) == []
    d = c.get("/api/modules/ntfy", headers=ADMIN).json()
    assert d["active"] and d["backups"] == []
    assert c.post("/api/modules/ntfy/restart", headers=ADMIN).status_code == 200
    assert c.get("/api/modules/ntfy/logs?tail=50", headers=ADMIN).status_code == 200
    assert c.post("/api/modules/ghost/activate", headers=ADMIN).status_code == 400
    assert c.post("/api/modules/ntfy/deactivate", headers=ADMIN).status_code == 200
    assert apps(ADMIN) == []


def test_api_serves_app_shell(client):
    c, _ = client
    r = c.get("/", headers=KID)
    assert r.status_code == 200 and "<title>HomeBase</title>" in r.text
    assert c.get("/", headers={}).status_code == 401
    assert c.get("/manifest.webmanifest").json()["name"] == "HomeBase"
    assert c.get("/static/app.css").status_code == 200
    assert c.get("/static/fonts/atkinson-hyperlegible-latin-400-normal.woff2").status_code == 200
    assert c.get("/sw.js").headers["cache-control"] == "no-cache"
