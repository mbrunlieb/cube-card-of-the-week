"""Checks the deck refresh without touching the network. Usage: python -m pytest tests/test_deck_refresh.py"""

import gzip
import json
import random

import pytest

import deck_refresh as dr


def page(decks):
    def cards(part):
        return [{"qty": str(n), "card_attributes": {"card_name": c}} for c, n in part.items()]
    data = {"decklists": [{"player": f"p{i}", "loginid": str(i), "main_deck": cards(d),
                           "sideboard_deck": []} for i, d in enumerate(decks)],
            "final_rank": [{"loginid": "0", "rank": "1"}]}
    return f"x\nwindow.MTGO.decklists.data = {json.dumps(data)};\n"


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(dr, "CACHE", tmp_path / "cache")
    monkeypatch.setattr(dr, "DECKS", tmp_path / "decks")
    monkeypatch.setattr(dr, "FORMATS", ("modern", "legacy"))
    (tmp_path / "cache").mkdir()
    (tmp_path / "decks").mkdir()
    (tmp_path / "decks/names.json").write_text(json.dumps(
        {"modern": {"Old Favorite": [f"4 m0 card{i}" for i in range(9)]}}))
    (tmp_path / "decks/legacy.json").write_text("last week")
    (tmp_path / "decks/modern.json").write_text(json.dumps(
        [{"name": n, "source": "", "main": [f"60 {n} card"], "side": []}
         for n in ["Banned deck", *(f"Spare {i}" for i in range(9))]]))
    monkeypatch.setattr(dr, "look_up", lambda names: {
        n: {"name": n, "colors": ["R"], "type_line": "Instant",
            "legalities": {"modern": "banned" if n.startswith("Banned") else "legal"}} for n in names})
    return tmp_path


def fill(path, families=22, today=None):
    rng = random.Random(1)
    decks = []
    for f in range(families):
        for _ in range(4 + families - f):
            main = {f"m{f} card{i}": 4 for i in rng.sample(range(12), 9)} | {"Mountain": 24}
            decks.append({"player": "p", "rank": None, "main": main, "side": {}})
    decks.append({"player": "x", "rank": 1, "main": {"Banned": 60}, "side": {}})
    day = today or dr.datetime.datetime.now(dr.datetime.timezone.utc).date()
    with gzip.open(path / f"cache/modern-challenge-32-{day}123.json.gz", "wt") as out:
        json.dump(decks, out)


def test_parse_event():
    decks = dr.parse_event(page([{"Shock": 4}, {"Opt": 3}]))
    assert decks[0] == {"player": "p0", "rank": 1, "main": {"Shock": 4}, "side": {}}
    assert decks[1]["rank"] is None
    assert dr.parse_event("<html>the front page again</html>") is None
    assert dr.parse_event("window.MTGO.decklists.data = {};") is None


def test_build_names_slots_and_keeps_failed_formats(setup):
    fill(setup)
    dr.build()
    result = json.loads((setup / "decks/modern.json").read_text())
    names = [d["name"] for d in result["decks"]]
    assert len(names) == len(set(names)) == 20
    assert names[0] == "Old Favorite" and names[1].startswith("Mono-Red m1 ")
    assert all(1 <= len(d["lists"]) <= dr.FLAVORS for d in result["decks"])
    assert "Banned" not in json.dumps(result)
    assert (setup / "decks/legacy.json").read_text() == "last week"
    # Names stick the next week.
    dr.build()
    assert [d["name"] for d in json.loads((setup / "decks/modern.json").read_text())["decks"]] == names


def test_too_few_decks_changes_nothing(setup):
    fill(setup, families=5)
    before = (setup / "decks/modern.json").read_text()
    with pytest.raises(SystemExit):
        dr.build()
    assert (setup / "decks/modern.json").read_text() == before


def test_last_weeks_decks_fill_the_gaps(setup):
    fill(setup, families=15)
    dr.build()
    names = [d["name"] for d in json.loads((setup / "decks/modern.json").read_text())["decks"]]
    assert len(names) == 20 and names[15:] == [f"Spare {i}" for i in range(5)]


def test_old_results_are_ignored(setup):
    fill(setup, today=dr.datetime.date(2020, 1, 1))
    assert dr.load_format("modern") == []


def test_collect_fetches_only_new_events(setup, monkeypatch):
    today = dr.datetime.datetime.now(dr.datetime.timezone.utc).date()
    have, new, bad = (f"modern-challenge-32-{today}{n}" for n in (1, 2, 3))
    (setup / f"cache/{have}.json.gz").write_bytes(b"")
    fetched = []

    def fetch(url, *_, **__):
        fetched.append(url.rsplit("/", 1)[-1])
        if "/decklists" in url:
            return " ".join(f'href="/decklist/{e}"' for e in (have, new, bad))
        return page([{"Shock": 4}]) if url.endswith(new) else "front page"
    monkeypatch.setattr(dr, "fetch", fetch)
    monkeypatch.setattr(dr.time, "sleep", lambda _: None)
    dr.collect()
    assert have not in fetched and fetched.count(new) == 1 and fetched.count(bad) == dr.TRIES
    assert (setup / f"cache/{new}.json.gz").exists() and not (setup / f"cache/{bad}.json.gz").exists()
