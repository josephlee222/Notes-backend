"""Who can read a note: anyone, when it has a public link or a label that is published as a notebook.

Putting a note there takes notes:share. With it, the app is told the address, and has to ask the user first when only
they (and the people they share it with) could read the note until then."""
from collections import namedtuple

from app.labels import has_label, renamed
from app.models import Note
from app.services import notes as svc
from app.social import _in_notebook, hidden, own_notebook, public_places

from .guard import Refused, not_allowed

# url: of the notebook or the public link. page: of the note itself.
Place = namedtuple("Place", "title url page")
# places: the ones a note wasn't in before. private: it was in none at all.
Published = namedtuple("Published", "note places private")


def places(note, notebooks, tags=None, **then):
    """Where anyone can read a note, {id: Place}: its public link and the ones of its owner's notebooks (public_places) it
    is in. tags, and archived, is_template or deleted in then: what they are going to be."""
    found = {}
    if note.share_id and not note.encrypted and not then.get("deleted", note.deleted_at):
        url = svc.share_url(note.share_id)
        found["link"] = Place(None, url, url)
    if not hidden(note, **then):
        tags = note.tags if tags is None else tags
        found.update((nb["id"], Place(nb["title"], nb["url"], f"{nb['url']}/{note.id}"))
                     for nb in notebooks if has_label(tags, nb["label"]))
    return found


def is_public(note):
    return bool(places(note, public_places(note.user)))


def refuse(url, label=None):
    why = f" (its label \"{label}\" is a public notebook)" if label else ""
    return Refused(f"Nothing was done: it would put a note where anyone can read it, at {url}{why}. "
                   + not_allowed("notes:share"), log="missing notes:share")


def check_labels(call, tags):
    """Refuse to make a note with these labels when one is published and this connection may not share. That goes for a
    template too: the notes made from it get its labels."""
    if not call.allows("notes:share"):
        for nb in public_places(call.user, tags):
            raise refuse(nb["url"], nb["label"])


def newly_public(call, changes, notebooks=None):
    """What a change puts where anyone can read it: [Published]. changes: [(note, its labels then, {archived, is_template,
    deleted: what else is different then})], the user's own notes only. notebooks: the public ones then, when the change
    renames their labels.

    A connection that may not share is refused. For a published label also while something hides the note: it would be
    public the day the user takes it out of the archive."""
    before = public_places(call.user)
    after = before if notebooks is None else notebooks
    published = []
    for note, tags, then in changes:
        was = places(note, before)
        new = {key: p for key, p in places(note, after, tags, **then).items() if key not in was}
        if not call.allows("notes:share"):
            had = {nb["id"] for nb in before if has_label(note.tags, nb["label"])}
            for nb in after:
                if has_label(tags, nb["label"]) and (nb["id"] in new or nb["id"] not in had):
                    raise refuse(nb["url"], nb["label"])
            if new:
                raise refuse(new["link"].url)
        if new:
            published.append(Published(note, list(new.values()), not was))
    return published


def by_address(published):
    """{the address of a notebook or link: the notes that are new there}"""
    out = {}
    for note, found, _ in published:
        for p in found:
            out.setdefault(p.url, []).append(note)
    return out


def one_way(call, changes):
    """The notes a change (as in newly_public) takes off a public page and this connection can't put back there, because it
    may not share."""
    if call.allows("notes:share"):
        return []
    notebooks = public_places(call.user)
    return [note for note, tags, then in changes if places(note, notebooks).keys() - places(note, notebooks, tags, **then).keys()]


def _sees(limit, tags):
    return any(has_label(tags, label) for label in limit)


def rename_effects(call, plan):
    """What renaming a label (plan_rename) does besides: {"published": see newly_public, "notebooks": titles of the public
    notebooks that go by the new name then, "leaving": [(title of a notebook, how many of its notes won't be in it any
    more, whether that is all of them)], "apps": names of the AI connections whose limit goes along, "apps_more",
    "apps_fewer": [(name, how many notes)] of those that start or stop seeing some}."""
    from app.label_uses import uses
    merges = bool(plan.others)

    def then(label):  # as rename_label() has them follow
        return label if merges else renamed(label, plan.old, plan.new)

    notebooks = public_places(call.user)
    own = [(target, tags, {}) for target, tags in plan.changes if isinstance(target, Note)]
    published = newly_public(call, own, [{**nb, "label": then(nb["label"])} for nb in notebooks])
    shown = [(note.tags, tags) for note, tags, _ in own if not hidden(note)]
    leaving = []
    for nb in notebooks:
        n = sum(has_label(was, nb["label"]) and not has_label(tags, then(nb["label"])) for was, tags in shown)
        if n:
            leaving.append((nb["title"], n, n == _in_notebook(own_notebook(call.user, nb["id"])).count()))
    apps, more, fewer = [], [], []
    for app in uses(call.user)["apps"]:
        limit = [then(label) for label in app["labels"]]
        name = "this connection" if app["id"] == call.grant.id else app["name"]
        if limit != app["labels"]:
            apps.append(name)
        seen = [(_sees(app["labels"], target.tags), _sees(limit, tags)) for target, tags in plan.changes]  # (now, then)
        more.append((name, seen.count((False, True))))
        fewer.append((name, seen.count((True, False))))
    return {"published": published, "leaving": leaving, "apps": apps, "apps_more": [a for a in more if a[1]],
            "apps_fewer": [a for a in fewer if a[1]],
            "notebooks": [nb["title"] for nb in notebooks if then(nb["label"]) != nb["label"]]}
