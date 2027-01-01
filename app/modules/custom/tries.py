"""Trying a module without installing it. The package is unpacked to MODULES_DIR/_try/<token>/ and ext_host.py serves it from
there, with a stricter policy than an installed one; the web app shows it with made-up notes, and nothing it does reaches
the server. The token is worked out from the zip and the server's secret, so the same zip has the same address for every
admin and nobody can guess it. Whoever has the address gets the package's files, which hold nothing of anyone's here.

There is no table: a folder goes KEEP_SECONDS after someone last started a try, or when MOST newer ones are there.
"""
import hashlib
import hmac
import os
import shutil

from flask import Blueprint, current_app, jsonify, request

from ...utils import APIError, admin_required
from . import asked
from .errors import RpcError

bp = Blueprint("module_tries", __name__, url_prefix="/api")

FOLDER = "_try"  # no module's id starts with _
KEEP_SECONDS = 7200
MOST = 10


def folder():
    return os.path.join(current_app.config["MODULES_DIR"], FOLDER)


def unpack(data, builtin_ids):
    """Put the package in its folder, unless it is there. Returns (its manifest, the address, None when no address is set up
    for modules). PackageError says what is wrong with it."""
    from . import _in_place, _one_at_a_time, installed, read_package

    sha = hashlib.sha256(data).hexdigest()
    token = hmac.new(current_app.config["SECRET_KEY"].encode(), f"try:{sha}".encode(), "sha256").hexdigest()[:32]
    place = os.path.join(folder(), token)
    with _one_at_a_time():
        if not installed(place):
            manifest, files = read_package(data, builtin_ids)
            with _in_place(place, files, manifest):
                pass
        os.utime(place)
        _clear()
        manifest = installed(place)
    origin = current_app.config.get("MODULES_EXT_ORIGIN")
    return manifest, f"{origin}/{FOLDER}/{token}/" if origin else None


def _clear():
    from . import by_age

    for n, (age, path) in enumerate(reversed(by_age(folder()))):
        if age > KEEP_SECONDS or n >= MOST:
            shutil.rmtree(path, ignore_errors=True)


def tidy():
    """Once an hour."""
    from . import _one_at_a_time

    if os.path.isdir(folder()):
        with _one_at_a_time():  # nobody starts trying one that is being deleted
            _clear()


@bp.post("/admin/module-tries")
@admin_required
def admin_try(admin):
    """What the web app needs to open a package without installing it: {"info": custom of the modules list, and its id}. The
    zip in the multipart field "file", or {"asked": id} for one that someone asked for (asked.py)."""
    from .. import ALL_MODULES
    from . import PackageError, info_of

    upload = request.files.get("file")
    ask_id = None if upload else (request.get_json(silent=True) or {}).get("asked")
    if upload:
        data = upload.read()
    elif isinstance(ask_id, str):
        data = asked.zip_of(ask_id)[1]
    else:
        raise APIError("Send the module's zip file")
    try:
        manifest, base = unpack(data, set(ALL_MODULES))
    except PackageError as e:
        raise RpcError(str(e), 422, code="bad_package") from None
    return jsonify({"info": {"id": manifest["id"], **info_of(manifest, base)}}), 201
