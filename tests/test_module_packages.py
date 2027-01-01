"""A module that makes modules (permission packages): what the server says about the zip it offers, and its pages' policy."""
import io

import pytest

from app.models import ModuleAudit, ModulePackage
from app.modules.custom import rpc

from .test_custom_modules import EXT, HOST, app, base_of, install, manifest, package  # noqa: F401
from .test_module_rpc import allow

SVG = b"<svg xmlns='http://www.w3.org/2000/svg'><path d='M0 0h1'/></svg>"


@pytest.fixture(autouse=True)
def _limits():
    rpc.reset_limits()


@pytest.fixture
def maker(client, admin_h, user_h):
    install(client, admin_h, package(manifest(id="maker", name="Maker", permissions=["packages"], slots=[{"type": "page"}])))
    client.put("/api/admin/modules/maker", headers=admin_h, json={"policy": "default_on"})
    allow(client, user_h, "maker")
    allow(client, admin_h, "maker")


def offer(client, h, data=None, field="file", mid="maker"):
    return client.post(f"/api/ext/{mid}/packages", headers=h, data={field: (io.BytesIO(data or package()), "x.zip")})


def test_says_what_is_in_the_zip_and_installs_nothing(app, client, user_h, maker):  # noqa: F811
    made = manifest(id="water", name="Water", name_localized={"ja": "水"}, icon="icon.svg", network=["https://api.example.com"])
    data = package(made, files={"index.html": "x", "icon.svg": SVG})
    r = offer(client, user_h, data)
    assert r.status_code == 200
    said = r.get_json()["result"]
    assert (said["id"], said["name"], said["name_localized"], said["version"]) == ("water", "Water", {"ja": "水"}, "1.0.0")
    assert said["permissions"] == ["notes.read", "network:api.example.com"]
    assert said["icon"].startswith("data:image/svg+xml;base64,")
    assert (said["files"], said["size"], said["installed"], said["code"]) == (2, len(data), None, None)
    with app.app_context():
        assert ModulePackage.query.filter_by(module_id="water").count() == 0
        assert ModuleAudit.query.filter_by(method="packages.offer", outcome="ok").count() == 1


def test_says_which_version_runs_now(client, admin_h, user_h, maker):
    install(client, admin_h, package(manifest(id="water", version="1.2.0", permissions=[])))
    for version, code in (("1.3.0", None), ("1.2.0", "same_version"), ("1.1.9", "older")):
        said = offer(client, user_h, package(manifest(id="water", version=version))).get_json()["result"]
        assert said["code"] == code, version
        assert said["installed"] == {"version": "1.2.0", "name": "Kanban", "permissions": []}


def test_says_what_is_wrong(client, user_h, maker):
    for data, why in ((b"nope", "isn't a zip"), (package(manifest(id="tasks")), "built-in"),
                      (package(files={"a.html": "x"}), "must name an .html file"), (package(raw="{"), "valid JSON")):
        r = offer(client, user_h, data)
        assert (r.status_code, r.get_json()["code"]) == (422, "bad_package") and why in r.get_json()["error"]
    assert offer(client, user_h, field="zip").status_code == 400


def test_needs_the_permission_and_an_admin_to_install(client, admin_h, user_h, maker):
    install(client, admin_h, package(manifest(permissions=["storage"])))
    client.put("/api/admin/modules/kanban", headers=admin_h, json={"policy": "default_on"})
    allow(client, user_h)
    assert offer(client, user_h, mid="kanban").get_json()["code"] == "not_declared"
    assert offer(client, None).status_code == 401
    assert install(client, user_h, package(manifest(id="water"))).status_code == 403
    assert install(client, admin_h, package(manifest(id="water"))).status_code == 201


def test_only_such_a_module_may_run_scripts_it_made(client, admin_h, user_h, maker):
    install(client, admin_h, package())
    client.put("/api/admin/modules/kanban", headers=admin_h, json={"policy": "default_on"})
    for mid, scripts in (("maker", f"script-src {EXT}/maker/1.0.0/ 'wasm-unsafe-eval' blob:;"),
                         ("kanban", f"script-src {EXT}/kanban/1.0.0/ 'wasm-unsafe-eval';")):
        csp = client.get(base_of(client, user_h, mid), headers=HOST).headers["Content-Security-Policy"]
        assert scripts in csp and "frame-src 'none'" in csp


def test_what_it_may_ask_for_later(client, admin_h, user_h, maker):
    """Optional permissions: said on their own, and pages of a module that may ask for packages can run what they make."""
    water = manifest(id="water", permissions=["storage"], optionalPermissions=["packages", "notes.read"])
    said = offer(client, user_h, package(water)).get_json()["result"]
    assert (said["permissions"], said["optional"]) == (["storage"], ["notes.read", "packages"])
    assert offer(client, user_h).get_json()["result"]["optional"] == []
    install(client, admin_h, package(water))
    client.put("/api/admin/modules/water", headers=admin_h, json={"policy": "default_on"})
    csp = client.get(base_of(client, user_h, "water"), headers=HOST).headers["Content-Security-Policy"]
    assert f"script-src {EXT}/water/1.0.0/ 'wasm-unsafe-eval' blob:;" in csp
    allow(client, user_h, "water")
    assert offer(client, user_h, mid="water").get_json()["code"] == "consent_needed"
    r = client.post("/api/modules/water/consent", headers=user_h, json={"allow": True, "optional": ["packages"]})
    assert r.status_code == 200 and offer(client, user_h, mid="water").status_code == 200
