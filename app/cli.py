import os

import click
from flask import current_app

from .config import DEV_SECRET
from .extensions import db
from .models import User
from .utils import find_user


def ensure_admin(username=None, password=None):
    """Create the bootstrap admin if no admin exists yet. Returns True if created."""
    username = username or current_app.config.get("ADMIN_USERNAME")
    password = password or current_app.config.get("ADMIN_PASSWORD")
    if not username or not password:
        return False
    if User.query.filter_by(is_admin=True).first():
        return False
    user = find_user(username)
    if user is None:
        user = User(username=username)
        db.session.add(user)
    user.set_password(password)
    user.token_version = (user.token_version or 0) + 1  # sessions from before don't become an admin's
    user.is_admin = True
    user.is_active = True
    db.session.commit()
    return True


def secret_problem(cfg):
    """(stop, message) when the key that signs everyone's sessions isn't safe, else None."""
    keys = {name: str(cfg[name]) for name in ("SECRET_KEY", "JWT_SECRET_KEY")}
    for name, key in keys.items():
        if key == DEV_SECRET:
            return True, (f"{name} is not set. The key built into the source is public: with it anyone could sign in as "
                          "anyone. Set SECRET_KEY to a long random value, for example from `openssl rand -hex 32`. "
                          "(Use the old value if this server had one before, or everyone has to sign in again.)")
    short = [name for name, key in keys.items() if len(key) < 32]
    if short:
        return False, f"{short[0]} is shorter than 32 characters. A longer random value would be safer."
    return None


def register_cli(app):
    @app.cli.command("check-config")
    def check_config():
        """Stop the start of a server whose settings aren't safe (entrypoint.sh)."""
        problem = secret_problem(current_app.config)
        if problem:
            stop, message = problem
            click.echo(f"[config] {'ERROR' if stop else 'WARNING'}: {message}", err=True)
            if stop:
                raise SystemExit(1)

    @app.cli.command("search-index")
    @click.option("--no-check", is_flag=True, help="Skip the integrity check of an existing index.")
    def search_index_cmd(no_check):
        """Create or repair the full-text search index (run after `flask db upgrade heads`)."""
        from .search_index import ensure_search_index
        click.echo(f"Search index: {ensure_search_index(check=not no_check)}")

    @app.cli.command("clean-text")
    @click.option("--apply", is_flag=True, help="Change the notes. Without it, only count.")
    def clean_text_cmd(apply):
        """Take the character codes out of stored notes that the web app's editor used to write (&#x20; and others)."""
        from .services import clean_notes

        found = clean_notes.run(apply)
        skipped = found["skipped"]
        click.echo(f"{found['codes']} codes in {found['notes']} notes and marketplace templates. Changed: {found['changed']}. "
                   f"Left alone: {skipped['in_use']} in use, {skipped['locked']} locked, {skipped['erased']} erased, {skipped['failed']} failed.")
        if not apply and found["notes"]:
            click.echo("Nothing has changed yet. To take them out: flask clean-text --apply")

    @app.cli.command("read-pictures")
    @click.option("--write", is_flag=True, help="Do it. Without it, only count.")
    def read_pictures(write):
        """Read the text in the pictures of all notes again, after a change of OCR_LANG or of how they are read."""
        from .models import Image
        from .ocr import read_again

        if not current_app.config["OCR_ENABLED"]:
            raise click.ClickException("OCR_ENABLED is off: nothing reads pictures.")
        waiting = Image.query.filter_by(ocr_status="pending").count()
        found = read_again(write)
        if write:
            click.echo(f"{found + waiting} pictures wait for the slow worker now. It reads about 5 a minute, the newest first.")
        else:
            click.echo(f"{found} pictures in notes can be read again, {waiting} are waiting to be read. Nothing has changed "
                       "yet. To read them again: flask read-pictures --write")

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
        user = find_user(username)
        if user is None:
            user = User(username=username)
            db.session.add(user)
        user.set_password(password)
        user.token_version = (user.token_version or 0) + 1  # a reset ends the sessions from before it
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

    @app.cli.command("restore-backup")
    @click.argument("name", required=False)
    @click.option("--undo", is_flag=True, help="Go back to the data from before the last restore.")
    @click.option("--cancel", is_flag=True, help="Forget a restore that is prepared but hasn't happened yet.")
    def restore_backup(name, undo, cancel):
        """Prepare restoring backup NAME. It happens at the next start; without NAME, lists the backups."""
        from . import backups, restore

        if cancel:
            click.echo("Cancelled." if restore.cancel() else "There was no restore to cancel.")
            return
        if not name and not undo:
            folder = app.config["BACKUP_DIR"]
            for archive in backups.archives(folder):
                size = os.path.getsize(os.path.join(folder, archive))
                click.echo(f"{archive}  {size / 1e6:.1f} MB")
            click.echo(f"Backups in {folder}. To restore one: flask restore-backup <name>")
            if restore.prepared():
                click.echo(f"{restore.prepared()['source']} is ready and is put in place at the next start.")
            return
        try:
            found = restore.prepare_undo() if undo else restore.prepare(name)
        except restore.RestoreError as e:
            raise click.ClickException(f"{e}. Nothing has changed.") from None
        click.echo(f"{found['archive']} is fine: {found['notes']} notes, {found['users']} accounts, {found['files']} "
                   f"files, custom modules: {', '.join(found['modules']) or 'none'}.")
        if found["missing"]:
            click.echo(f"{len(found['missing'])} files are missing or incomplete in it: {', '.join(found['missing'])}")
        click.echo("Nothing has changed yet. To put it in place, stop the app and start it again within a day. (An "
                   "update that starts the new copy before the old one has stopped leaves everything as it is.) "
                   "To cancel: flask restore-backup --cancel")
        click.echo(f"The data in use until then will be kept in {found['kept']} for {restore.KEEP_DAYS} days. "
                   "To go back to it: flask restore-backup --undo")

    @app.cli.command("restore-swap")
    def restore_swap():
        """Put a prepared restore in place. Only entrypoint.sh runs this, while nothing has the database open."""
        from . import restore

        plan = restore.swap()
        if plan is None:
            click.echo("[restore] Nothing to restore.")
        elif plan.get("error"):
            click.echo(f"[restore] {plan['source']} was NOT put in place. {plan['error']} Starting with the current "
                       "data.", err=True)
        else:
            click.echo(f"[restore] {plan['source']} is in place. The data from before is in {plan['kept']}.")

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
