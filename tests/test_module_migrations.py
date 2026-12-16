"""Each module that has tables keeps its schema changes on its own Alembic branch (app/modules/<id>/migrations)."""
import os
import sqlite3

from alembic.script import ScriptDirectory
from flask_migrate import upgrade

from app import create_app
from app.modules import ALL_MODULES, migration_dirs


def _script(app):
    with app.app_context():
        return ScriptDirectory.from_config(app.extensions["migrate"].migrate.get_config())


def test_every_module_branch_is_found_and_named_after_its_module(app):
    script = _script(app)
    dirs = {os.path.basename(os.path.dirname(d)) for d in migration_dirs()}
    assert dirs == {"ai", "comments", "custom", "live", "marketplace", "notebooks"}
    assert dirs <= set(ALL_MODULES) | {"custom"}  # custom: the tables for installed custom modules
    labels = set()
    for rev in script.walk_revisions():
        if rev.branch_labels:
            labels |= set(rev.branch_labels)
        module = os.path.basename(os.path.dirname(os.path.dirname(rev.path)))
        if module in dirs:
            # A module's revisions live in its own folder and continue its own branch.
            assert script.get_revision(f"{module}@head") is not None
            if rev.down_revision is None:
                assert rev.branch_labels == {module} and rev.dependencies
    assert labels == dirs | {"core"}
    # One head per module branch, plus the core's.
    assert len(script.get_heads()) == len(dirs) + 1


def test_upgrade_heads_runs_core_then_every_module(tmp_path):
    db_path = tmp_path / "m.db"
    a = create_app({"SQLALCHEMY_DATABASE_URI": f"sqlite:///{db_path}", "UPLOAD_FOLDER": str(tmp_path / "u")})
    script = _script(a)
    with a.app_context():
        upgrade(revision="heads")
    c = sqlite3.connect(db_path)
    applied = {r[0] for r in c.execute("SELECT version_num FROM alembic_version")}
    tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    c.close()
    # The core head is implied by the module branches that depend on it.
    heads = set(script.get_heads())
    assert applied == heads or applied | {script.get_revision("core@head").revision} == heads
    assert {"note_comments", "notebooks", "note_live_docs", "template_listings", "mcp_grants"} <= tables
