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
