import click
from flask import current_app

from .extensions import db
from .models import User


def ensure_admin(username=None, password=None):
    """Create the bootstrap admin if no admin exists yet. Returns True if created."""
    username = username or current_app.config.get("ADMIN_USERNAME")
    password = password or current_app.config.get("ADMIN_PASSWORD")
    if not username or not password:
        return False
    if User.query.filter_by(is_admin=True).first():
        return False
    user = User.query.filter(db.func.lower(User.username) == username.lower()).first()
    if user is None:
        user = User(username=username)
        db.session.add(user)
    user.set_password(password)
    user.is_admin = True
    user.is_active = True
    db.session.commit()
    return True


def register_cli(app):
    @app.cli.command("search-index")
    @click.option("--no-check", is_flag=True, help="Skip the integrity check of an existing index.")
    def search_index_cmd(no_check):
        """Create or repair the full-text search index (run after `flask db upgrade heads`)."""
        from .search_index import ensure_search_index
        click.echo(f"Search index: {ensure_search_index(check=not no_check)}")

    @app.cli.command("bootstrap-admin")
    def bootstrap_admin():
        """Create an admin from ADMIN_USERNAME/ADMIN_PASSWORD if none exists."""
        if ensure_admin():
            click.echo("Admin user created.")
        else:
            click.echo("Admin already exists or ADMIN_USERNAME/ADMIN_PASSWORD not set; nothing to do.")

    @app.cli.command("create-admin")
    @click.argument("username")
    @click.password_option()
    def create_admin(username, password):
        """Create or promote USERNAME to admin with the given password."""
        user = User.query.filter(db.func.lower(User.username) == username.lower()).first()
        if user is None:
            user = User(username=username)
            db.session.add(user)
        user.set_password(password)
        user.is_admin = True
        user.is_active = True
        db.session.commit()
        click.echo(f"Admin '{username}' ready.")


    @app.cli.command("worker")
    @click.argument("kind", default="main", type=click.Choice(["main", "slow"]))
    def worker(kind):
        """Run a background worker: main (reminders, trash) or slow (OCR, backups)."""
        import logging

        from .worker import run_worker

        logging.basicConfig(level=logging.INFO, format=f"[worker:{kind}] %(levelname)s %(message)s")
        run_worker(kind)

    @app.cli.command("generate-vapid")
    def generate_vapid():
        """Print a new VAPID key pair for Web Push."""
        import base64

        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec

        key = ec.generate_private_key(ec.SECP256R1())
        priv = key.private_numbers().private_value.to_bytes(32, "big")
        pub = key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        b64 = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()
        click.echo(f"VAPID_PUBLIC_KEY={b64(pub)}")
        click.echo(f"VAPID_PRIVATE_KEY={b64(priv)}")
