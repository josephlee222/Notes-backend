"""What custom modules keep on the server for a person: small JSON values by key, up to MODULE_STORAGE_KB for each
person and module. Only that module sees them, only for that person. Turning the module off keeps them; the person can
delete them (Settings > Features), and removing the module deletes everyone's.

Methods (permission "storage"):
  storage.get    {key} -> {value, updated_at}; value null and updated_at null when nothing is kept under it
  storage.set    {key, value, updated_at?} -> {updated_at, used, limit}; code storage_full when it doesn't fit. With
                 updated_at (null: nothing was kept yet), something else kept there since gives 409 code conflict with
                 the value and updated_at of now; without it the last write wins
  storage.delete {key} -> {deleted: true|false}
  storage.list   {prefix?} -> {items: [{key, size, updated_at}], used, limit}
Sizes are in bytes: the key plus the value as JSON text.
"""
import json

from flask import current_app
from sqlalchemy.exc import IntegrityError

from ...extensions import db, write_lock
from ...models import ModuleData, iso, utcnow
from .errors import RpcError

MAX_KEY = 128
MAX_KEYS = 1000


def limit_bytes():
    return current_app.config["MODULE_STORAGE_KB"] * 1024


def _rows(user_id, module_id):
    return ModuleData.query.filter_by(user_id=user_id, module_id=module_id)


def used_bytes(user_id, module_id):
    return int(db.session.query(db.func.coalesce(db.func.sum(ModuleData.size), 0))
               .filter_by(user_id=user_id, module_id=module_id).scalar())


def used_by_module(user_id):
    """{module id: bytes} for one person (sent with their modules list)."""
    return {mid: int(n) for mid, n in db.session.query(ModuleData.module_id, db.func.sum(ModuleData.size))
            .filter(ModuleData.user_id == user_id).group_by(ModuleData.module_id)}


def totals():
    """{module id: {"people", "bytes"}} (Admin > Features)."""
    return {mid: {"people": people, "bytes": int(size)} for mid, people, size in
            db.session.query(ModuleData.module_id, db.func.count(db.distinct(ModuleData.user_id)),
                             db.func.sum(ModuleData.size)).group_by(ModuleData.module_id)}


def clear(user_id, module_id):
    n = _rows(user_id, module_id).delete()
    db.session.commit()
    return n


def export(user_id):
    """{module id: {key: value}}, for the person's export."""
    out = {}
    for row in ModuleData.query.filter_by(user_id=user_id).order_by(ModuleData.module_id, ModuleData.key):
        out.setdefault(row.module_id, {})[row.key] = json.loads(row.value_json)
    return out


def _key(p, name="key", empty=False):
    k = p.get(name, "" if empty else None)
    if not isinstance(k, str) or len(k) > MAX_KEY or not (k or empty) or not k.isprintable():
        raise RpcError(f"\"{name}\" must be text of 1 to {MAX_KEY} characters")
    return k


def m_get(user, p, ctx):
    row = db.session.get(ModuleData, (user.id, ctx["module_id"], _key(p)))
    ctx["count"] = int(row is not None)
    return {"value": json.loads(row.value_json) if row else None, "updated_at": iso(row.updated_at) if row else None}


def m_set(user, p, ctx):
    key, mid = _key(p), ctx["module_id"]
    if "value" not in p:
        raise RpcError("Send a \"value\" (any JSON; use storage.delete to remove a key)")
    try:
        text = json.dumps(p["value"], ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        size = len(key.encode()) + len(text.encode())
    except (ValueError, UnicodeEncodeError):
        raise RpcError("\"value\" must be plain JSON") from None
    limit = limit_bytes()
    if "updated_at" in p:
        write_lock()  # what is read from here on is still there when this is saved
    row = db.session.get(ModuleData, (user.id, mid, key))
    if "updated_at" in p and p["updated_at"] != (iso(row.updated_at) if row else None):
        now = m_get(user, p, ctx)
        db.session.rollback()
        raise RpcError("Something else was kept here since you read it", 409, code="conflict", **now)
    used = used_bytes(user.id, mid) - (row.size if row else 0) + size
    if used > limit:
        raise RpcError(f"This doesn't fit: a module can keep {limit // 1024} KB for each person", 413,
                       code="storage_full", used=used - size + (row.size if row else 0), limit=limit)
    if row is None:
        if _rows(user.id, mid).count() >= MAX_KEYS:
            raise RpcError(f"A module can keep up to {MAX_KEYS} keys for each person", 413, code="storage_full")
        row = ModuleData(user_id=user.id, module_id=mid, key=key)
        db.session.add(row)
    row.value_json, row.size, row.updated_at = text, size, utcnow()
    try:
        db.session.commit()
    except IntegrityError:  # two pages kept the first value under this key at the same moment: the last one wins
        db.session.rollback()
        if db.session.get(ModuleData, (user.id, mid, key)) is None:
            raise
        return m_set(user, p, ctx)
    return {"updated_at": iso(row.updated_at), "used": used, "limit": limit}


def m_delete(user, p, ctx):
    n = _rows(user.id, ctx["module_id"]).filter_by(key=_key(p)).delete()
    db.session.commit()
    return {"deleted": bool(n)}


def m_list(user, p, ctx):
    prefix, mid = _key(p, "prefix", empty=True), ctx["module_id"]
    rows = (db.session.query(ModuleData.key, ModuleData.size, ModuleData.updated_at)
            .filter_by(user_id=user.id, module_id=mid).order_by(ModuleData.key).all())
    items = [{"key": k, "size": size, "updated_at": iso(at)} for k, size, at in rows if k.startswith(prefix)]
    ctx["count"] = len(items)
    return {"items": items, "used": sum(r.size for r in rows), "limit": limit_bytes()}


METHODS = {
    "storage.get": (m_get, "storage", "read"),
    "storage.list": (m_list, "storage", "read"),
    "storage.set": (m_set, "storage", "store"),
    "storage.delete": (m_delete, "storage", "store"),
}
