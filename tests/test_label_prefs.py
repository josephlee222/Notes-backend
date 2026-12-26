"""Label preferences (pins, colours, sort) and label colours on public notebooks."""
from .test_social import _note


def test_label_prefs_roundtrip_and_validation(client, user_h):
    assert client.get("/api/me/label-prefs?extra=1", headers=user_h).get_json() == {"pinned": [], "colors": {}, "sort": "az", "extra": []}
    assert client.get("/api/me/label-prefs").status_code == 401
    body = {"pinned": ["travel/Japan 2027", "Travel/japan 2027", " Work "],
            "colors": {"Travel/Japan 2027": "amber", "work": "blue"}, "sort": "used"}
    r = client.put("/api/me/label-prefs", headers=user_h, json=body)
    assert r.status_code == 200
    want = {"pinned": ["travel/Japan 2027", "Work"], "colors": {"travel/japan 2027": "amber", "work": "blue"},
            "sort": "used", "extra": []}
    assert r.get_json() == want
    assert client.get("/api/me/label-prefs?extra=1", headers=user_h).get_json() == want
    # PUT replaces everything; missing keys reset to defaults.
    assert client.put("/api/me/label-prefs", headers=user_h, json={"pinned": ["a"]}).get_json() == \
        {"pinned": ["a"], "colors": {}, "sort": "az", "extra": []}
    for bad in ({"colors": {"a": "mauve"}}, {"sort": "zz"}, {"pinned": "a"}, {"pinned": [1]}, {"colors": []},
                {"pinned": [f"l{i}" for i in range(501)]}, [1]):
        assert client.put("/api/me/label-prefs", headers=user_h, json=bad).status_code == 400, bad


def test_rename_moves_pins_and_colours(client, user_h):
    _note(client, user_h, title="x", content="x", tags=["Trips/Japan"])
    client.put("/api/me/label-prefs", headers=user_h, json={
        "pinned": ["Trips", "Trips/Japan", "Home"], "colors": {"trips": "teal", "trips/japan": "red", "home": "grey"}})
    r = client.post("/api/tags/rename", headers=user_h, json={"from": "trips", "to": "Travel"})
    assert r.status_code == 200, r.get_json()
    prefs = client.get("/api/me/label-prefs", headers=user_h).get_json()
    assert prefs["pinned"] == ["Travel", "Travel/Japan", "Home"]
    assert prefs["colors"] == {"travel": "teal", "travel/japan": "red", "home": "grey"}


def test_public_notebook_label_colors(client, user_h):
    n = _note(client, user_h, title="Pad thai", content="noodles", tags=["Recipes/Asian"])
    client.post("/api/notebooks", headers=user_h, json={"label": "Recipes"})
    client.put("/api/me/label-prefs", headers=user_h, json={
        "colors": {"recipes": "green", "recipes/asian": "orange", "recipesx": "red", "work": "blue"}})
    listing = client.get("/api/public/u/alice/recipes").get_json()
    assert listing["label_colors"] == {"recipes": "green", "recipes/asian": "orange"}
    note = client.get(f"/api/public/u/alice/recipes/notes/{n['id']}").get_json()
    assert note["label_colors"] == {"recipes": "green", "recipes/asian": "orange"}
