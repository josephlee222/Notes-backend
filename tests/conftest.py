import os

import pytest

os.environ.setdefault("PASSWORD_MIN_LENGTH", "6")  # the tests' own accounts have short ones; read when app is imported

from app import create_app
from app.cli import ensure_admin
from app.extensions import db


@pytest.fixture
def app(tmp_path):
    app = create_app({
        "TESTING": True,
        "SQLALCHEMY_DATABASE_URI": f"sqlite:///{tmp_path}/test.db",
        "UPLOAD_FOLDER": str(tmp_path / "uploads"),
        "MODULES_DIR": str(tmp_path / "modules"),
        "ADMIN_USERNAME": "admin",
        "ADMIN_PASSWORD": "adminpass",
        "ALLOW_REGISTRATION": True,
        "THUMBS_IN_BACKGROUND": False,
        "SYNC_OVERLAP": 0,
        "PUSH_ALLOW_PRIVATE": True,
    })
    with app.app_context():
        db.create_all()
        ensure_admin()
    yield app


@pytest.fixture
def client(app):
    return app.test_client()


def login(client, username, password):
    r = client.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.get_json()
    return {"Authorization": f"Bearer {r.get_json()['token']}"}


@pytest.fixture
def admin_h(client):
    return login(client, "admin", "adminpass")


@pytest.fixture
def user_h(client):
    r = client.post("/api/auth/register", json={"username": "alice", "password": "secret1"})
    assert r.status_code == 201
    return {"Authorization": f"Bearer {r.get_json()['token']}"}
