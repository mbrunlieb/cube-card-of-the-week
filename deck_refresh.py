"""
deck_refresh.py: keeps the matchmaking bot's meta decks current.

  python deck_refresh.py collect   (daily)   save new Magic Online results to .mtgo-cache/
  python deck_refresh.py build     (weekly)  write decks/<format>.json, 20 decks per format

Lists come from the results Wizards publishes at mtgo.com/decklists. Its pages are
flaky and old ones disappear, which is why results are collected every day and
kept for WINDOW_DAYS instead of being fetched once a week.

Similar lists are grouped, so each of the 20 slots is a different deck. A slot
keeps up to FLAVORS versions, and the bot's die roll picks one of them.

Magic Online doesn't name decks. A group takes its name from the most similar deck
in decks/names.json. A deck that's new there gets a plain name like "Izzet Murktide
Regent" and is added. To rename a deck, edit its name in names.json.

In a month with fewer than SLOTS different decks, last week's other decks fill the
gaps. If a format has too little data, or anything fails, its current file is left alone.
Old School, Middle School and Value Vintage don't have results there. Their files are
edited by hand.

Only the Python standard library is needed.
"""

import collections
import concurrent.futures
import datetime
import gzip
import json
import math
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

FORMATS     = ("standard", "modern", "legacy", "vintage", "premodern", "pauper")
WINDOW_DAYS = 31      # how far back results count
WORKERS     = 4       # pages fetched at once; the site is slow, so keep this low
TRIES       = 6
SLOTS       = 20      # decks per format
FLAVORS     = 4       # versions kept per deck
MIN_DECKS   = 100     # don't rebuild a format from fewer lists than this
SAME_DECK   = 0.45    # lists sharing this much are the same deck
SAME_NAME   = 0.45    # a group this close to a named deck takes its name
# These formats are full of shared staples, so common cards count for less.
WEIGH_RARITY = {"legacy", "vintage", "premodern", "pauper"}
# Cards that make an otherwise similar list its own deck.
KEY_CARDS   = {"modern": ["Goryo's Vengeance"]}

CACHE = Path(os.environ.get("MTGO_CACHE", ".mtgo-cache"))
DECKS = Path(__file__).resolve().parent / "decks"
SITE  = "https://www.mtgo.com"
AGENT = {"User-Agent": "deck-refresh/1.0", "Accept": "*/*"}
BASICS = {"Plains", "Island", "Swamp", "Mountain", "Forest", "Wastes"} | {
    f"Snow-Covered {n}" for n in ("Plains", "Island", "Swamp", "Mountain", "Forest")}
EVENT_RE = re.compile(r"/decklist/((%s)-[a-z0-9-]*?(20\d\d-\d\d-\d\d)\d+)" % "|".join(FORMATS))

GUILDS = {"": "Colorless", "W": "Mono-White", "U": "Mono-Blue", "B": "Mono-Black",
          "R": "Mono-Red", "G": "Mono-Green", "WU": "Azorius", "UB": "Dimir",
          "BR": "Rakdos", "RG": "Gruul", "WG": "Selesnya", "WB": "Orzhov", "UR": "Izzet",
          "BG": "Golgari", "WR": "Boros", "UG": "Simic", "WUB": "Esper", "UBR": "Grixis",
          "BRG": "Jund", "WRG": "Naya", "WUG": "Bant", "WBG": "Abzan", "WUR": "Jeskai",
          "UBG": "Sultai", "WBR": "Mardu", "URG": "Temur", "WUBRG": "Five-Color"}


def fetch(url: str, body: bytes | None = None, timeout: int = 60) -> str:
    headers = AGENT | ({"Content-Type": "application/json"} if body else {})
    with urllib.request.urlopen(
            urllib.request.Request(url, body, headers), timeout=timeout) as response:
        return response.read().decode("utf-8")


# ── Collecting ────────────────────────────────────────────────────────────────

def parse_event(page: str) -> list[dict] | None:
    """An event page's decks, or None if the site sent something else."""
    match = re.search(r"window\.MTGO\.decklists\.data = (\{.*\});", page)
    data = json.loads(match[1]) if match else {}
    if not data.get("decklists"):
        return None
    ranks = {r["loginid"]: int(r["rank"]) for r in data.get("final_rank") or []}
    decks = []
    for entry in data["decklists"]:
        deck = {"player": entry["player"], "rank": ranks.get(entry.get("loginid")),
                "main": {}, "side": {}}
        for part in ("main", "side"):
            source = "main_deck" if part == "main" else "sideboard_deck"
            for card in entry.get(source) or []:
                name = card["card_attributes"]["card_name"]
                deck[part][name] = deck[part].get(name, 0) + int(card["qty"])
        decks.append(deck)
    return decks


def find_events(today: datetime.date) -> dict[str, str]:
    """Event name -> date, for this month and the last one."""
    first = today.replace(day=1)
    last_month = first - datetime.timedelta(days=1)
    events = {}
    for url in (f"{SITE}/decklists", f"{SITE}/decklists/{first:%Y/%m}",
                f"{SITE}/decklists/{last_month:%Y/%m}"):
        for _ in range(3):
            try:
                found = {m[1]: m[3] for m in EVENT_RE.finditer(fetch(url, timeout=90))}
            except OSError as exc:
                print(f"⚠️  {url}: {exc}")
                found = {}
            if found:
                events |= found
                break
            time.sleep(5)
    return events


def save_event(event: str) -> bool:
    """Fetch one event into the cache. False if the page didn't load properly."""
    try:
        decks = parse_event(fetch(f"{SITE}/decklist/{event}"))
    except (OSError, ValueError, KeyError, TypeError):
        decks = None
    if decks:
        path = CACHE / f"{event}.json.gz"
        with gzip.open(path.with_suffix(".tmp"), "wt", encoding="utf-8") as out:
            json.dump(decks, out, ensure_ascii=False)
        path.with_suffix(".tmp").replace(path)
    time.sleep(1)
    return bool(decks)


def collect(minutes: float = 40):
    today = datetime.datetime.now(datetime.timezone.utc).date()
    oldest = str(today - datetime.timedelta(days=WINDOW_DAYS))
    stop = time.time() + minutes * 60
    CACHE.mkdir(parents=True, exist_ok=True)
    for path in CACHE.glob("*.json.gz"):
        if event_date(path) < oldest:
            path.unlink()
    events = find_events(today)
    todo = [e for e, date in sorted(events.items(), key=lambda x: x[1], reverse=True)
            if date >= oldest and not (CACHE / f"{e}.json.gz").exists()]
    print(f"📥  {len(events)} events listed, {len(todo)} to fetch")
    saved = 0
    for attempt in range(TRIES):   # a page that failed often works a few minutes later
        if attempt:
            time.sleep(60)
        with concurrent.futures.ThreadPoolExecutor(WORKERS) as pool:
            done = list(pool.map(lambda event: time.time() < stop and save_event(event), todo))
        saved += sum(done)
        todo = [event for event, ok in zip(todo, done) if not ok]
        if not todo or time.time() > stop:
            break
    print(f"✅  Saved {saved} events. {len(todo)} didn't load and will be tried next time.")
    if not events:
        raise SystemExit("❌  mtgo.com didn't list any events.")


# ── Reading the cache ─────────────────────────────────────────────────────────

def event_date(path: Path) -> str:
    return re.search(r"20\d\d-\d\d-\d\d", path.name)[0]


def load_format(fmt: str) -> list[dict]:
    """Every collected list. The same player's repeat of a list counts each time."""
    oldest = str(datetime.datetime.now(datetime.timezone.utc).date()
                 - datetime.timedelta(days=WINDOW_DAYS))
    decks = []
    for path in sorted(CACHE.glob(f"{fmt}-*.json.gz")):
        if event_date(path) < oldest:
            continue
        with gzip.open(path, "rt", encoding="utf-8") as source:
            for deck in json.load(source):
                deck["event"] = path.name.removesuffix(".json.gz")
                deck["date"] = event_date(path)
                decks.append(deck)
    return decks


def front(name: str) -> str:
    return re.split(r"\s*//?\s*", name)[0]


def look_up(names: set[str]) -> dict[str, dict]:
    """Scryfall data by Magic Online name. Some cards have another name on paper."""
    cards, ordered = {}, sorted(names)
    for i in range(0, len(ordered), 75):
        batch = ordered[i:i + 75]
        body = json.dumps({"identifiers": [{"name": front(n)} for n in batch]}).encode()
        found = {}
        for card in json.loads(fetch("https://api.scryfall.com/cards/collection", body))["data"]:
            for name in [card["name"], *card["name"].split(" // ")]:
                found[name.lower()] = card
        cards |= {n: found[front(n).lower()] for n in batch if front(n).lower() in found}
        time.sleep(0.15)
    for name in names - set(cards):
        query = urllib.parse.quote(f'!"{name}" include:extras')
        try:
            cards[name] = json.loads(
                fetch(f"https://api.scryfall.com/cards/search?q={query}"))["data"][0]
        except (OSError, LookupError):
            print(f"⚠️  Scryfall doesn't know {name!r}")
        time.sleep(0.15)
    return cards


def paper_name(card: dict) -> str:
    """'Fire // Ice' stays whole; transforming cards go by their front."""
    return card["name"] if card.get("layout") == "split" else front(card["name"])


def card_colors(card: dict) -> set[str]:
    colors = card.get("colors")
    return set(colors if colors is not None else card["card_faces"][0].get("colors", []))


def is_land(card: dict) -> bool:
    return "Land" in front(card["type_line"])


# ── Grouping ──────────────────────────────────────────────────────────────────

def overlap(a: dict, b: dict) -> float:
    if len(a) > len(b):
        a, b = b, a
    shared = sum(min(n, b[c]) for c, n in a.items() if c in b)
    return shared / max(1e-9, min(sum(a.values()), sum(b.values())))


def average(vectors: list[dict]) -> dict:
    total = collections.Counter()
    for vector in vectors:
        total.update(vector)
    return {c: n / len(vectors) for c, n in total.items() if n / len(vectors) > 0.15}


def group(vectors: list[dict]) -> list[list[int]]:
    """Group similar decks; returns lists of positions, biggest group first."""
    def assign():
        groups = collections.defaultdict(list)
        for i, v in enumerate(vectors):
            groups[max(range(len(centers)), key=lambda k: overlap(v, centers[k]))].append(i)
        return list(groups.values())

    centers: list[dict] = []
    for v in vectors:
        if not centers or max(overlap(v, c) for c in centers) < SAME_DECK:
            centers.append(v)
    for _ in range(5):
        centers = [average([vectors[i] for i in g]) for g in assign()]
        merged = []
        for center in centers:
            if all(overlap(center, c) < SAME_DECK + 0.1 for c in merged):
                merged.append(center)
        centers = merged
    return sorted(assign(), key=len, reverse=True)


def split_on(card: str, groups: list[list[int]], decks: list[dict]) -> list[list[int]]:
    """Give lists with this card their own group where both sides are big enough."""
    result = []
    for members in groups:
        have = [i for i in members if card in decks[i]["main"]]
        rest = [i for i in members if card not in decks[i]["main"]]
        enough = max(3, 0.1 * len(members))
        result += [have, rest] if min(len(have), len(rest)) >= enough else [members]
    return sorted(result, key=len, reverse=True)


def pick_lists(members: list[int], decks: list[dict], vectors: list[dict]) -> list[int]:
    """The most typical good finish first, then versions that differ from it."""
    center = average([vectors[i] for i in members])
    top = [i for i in members if (decks[i]["rank"] or 99) <= 8]
    ordered = (sorted(top, key=lambda i: -overlap(vectors[i], center))
               + sorted(set(members) - set(top), key=lambda i: -overlap(vectors[i], center)))
    picked = ordered[:1]
    for i in ordered[1:]:
        if len(picked) == FLAVORS:
            break
        if (overlap(vectors[i], center) >= SAME_DECK
                and all(overlap(vectors[i], vectors[j]) < 0.85 for j in picked)):
            picked.append(i)
    return picked


# ── Building ──────────────────────────────────────────────────────────────────

def as_lines(cards: dict[str, int]) -> list[str]:
    return [f"{n} {card}" for card, n in cards.items()]


def as_cards(lines: list[str]) -> dict[str, int]:
    return {name: int(n) for n, _, name in (line.partition(" ") for line in lines)}


def read_slots(fmt: str) -> list[dict]:
    """The format's current decks."""
    data = json.loads((DECKS / f"{fmt}.json").read_text(encoding="utf-8"))
    decks = data["decks"] if isinstance(data, dict) else data
    return [{"name": d["name"], "share": None,
             "lists": d.get("lists") or [{k: d[k] for k in ("source", "main", "side")}]}
            for d in decks]


def slot_cards(slot: dict) -> set[str]:
    return {c for v in slot["lists"] for c in as_cards(v["main"] + v["side"])}


def build_format(fmt: str, decks: list[dict], known: dict[str, list[str]],
                 cards: dict[str, dict], current: list[dict]) -> dict:
    """One format's file. Adds new decks to `known` and updates the rest."""
    for deck in decks:
        for part in ("main", "side"):
            renamed = collections.Counter()
            for name, n in deck[part].items():
                renamed[paper_name(cards[name]) if name in cards else name] += n
            deck[part] = dict(renamed)
    info = {paper_name(c): c for c in cards.values()}

    def is_legal(names) -> bool:
        return all(info[c]["legalities"].get(fmt) in ("legal", "restricted")
                   for c in names if c in info)

    legal = [d for d in decks if 60 <= sum(d["main"].values())
             and sum(d["side"].values()) <= 15 and is_legal(d["main"] | d["side"])]
    print(f"{fmt}: {len(legal)} of {len(decks)} lists are legal")
    decks = legal
    if len(decks) < MIN_DECKS:
        raise ValueError(f"only {len(decks)} lists, need {MIN_DECKS}")

    seen_in = collections.Counter(c for d in decks for c in d["main"])

    def vector(main: dict[str, int]) -> dict[str, float]:
        result = {}
        for card, n in main.items():
            if card in BASICS:
                continue
            weight = 0.3 if card in info and is_land(info[card]) else 1.0
            if fmt in WEIGH_RARITY:
                weight *= 1 - math.log(max(1, seen_in[card])) / math.log(len(decks))
            result[card] = n * weight
        return result

    vectors = [vector(d["main"]) for d in decks]
    groups = group(vectors)
    for card in KEY_CARDS.get(fmt, []):
        groups = split_on(card, groups, decks)
    best = lambda g: min(decks[i]["rank"] or 99 for i in g)
    groups = sorted(groups, key=lambda g: (-len(g), best(g)))[:SLOTS]

    centers = [average([vectors[i] for i in g]) for g in groups]
    names = name_groups(centers, {n: vector(as_cards(m)) for n, m in known.items()},
                        KEY_CARDS.get(fmt, []))
    slots = []
    for k, members in enumerate(groups):
        picked = pick_lists(members, decks, vectors)
        if k not in names:
            taken = set(known) | set(names.values())
            names[k] = new_name(centers[k], decks[picked[0]]["main"], info, seen_in, taken)
            print(f"🆕  {fmt}: new deck {names[k]!r}")
        known[names[k]] = as_lines(decks[picked[0]]["main"])
        slots.append({
            "name": names[k],
            "share": round(100 * len(members) / len(decks), 1),
            "lists": [{"player": d["player"], "date": d["date"], "rank": d["rank"],
                       "source": f"{SITE}/decklist/{d['event']}",
                       "main": as_lines(d["main"]), "side": as_lines(d["side"])}
                      for d in (decks[i] for i in picked)],
        })
    used = {s["name"] for s in slots}
    spare = [s for s in current if s["name"] not in used and is_legal(slot_cards(s))]
    slots += spare[:SLOTS - len(slots)]
    if len(slots) < SLOTS:
        raise ValueError(f"only {len(slots)} different decks")
    return {"format": fmt, "updated": max(d["date"] for d in decks),
            "lists_seen": len(decks), "decks": slots}


def name_groups(centers: list[dict], known: dict[str, dict],
                key_cards: list[str]) -> dict[int, str]:
    """Match groups to named decks, closest pairs first, each name used once."""
    pairs = []
    for k, center in enumerate(centers):
        for name, main in known.items():
            score = overlap(center, main)
            if score >= SAME_NAME and all((c in center) == (c in main) for c in key_cards):
                pairs.append((score, k, name))
    names: dict[int, str] = {}
    for _, k, name in sorted(pairs, reverse=True):
        if k not in names and name not in names.values():
            names[k] = name
    return names


def new_name(center: dict, main: dict, info: dict, seen_in: dict, taken: set[str]) -> str:
    """Colors plus the card that most sets this deck apart."""
    spells = [c for c in center if c in main and c in info and not is_land(info[c])]
    amounts = collections.Counter()
    for card in spells:
        for color in card_colors(info[card]):
            amounts[color] += main[card]
    colors = "".join(c for c in "WUBRG" if amounts[c] >= 4)
    prefix = GUILDS.get(colors, "Four-Color")
    ordered = sorted(spells, key=lambda c: -center[c] / math.sqrt(seen_in[c])) or ["Deck"]
    return next((n for n in (f"{prefix} {c.split(',')[0]}" for c in ordered) if n not in taken),
                f"{prefix} {ordered[0]} 2")


def write_json(path: Path, data):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    temporary.replace(path)


def build():
    names_path = DECKS / "names.json"
    known = json.loads(names_path.read_text(encoding="utf-8"))
    failed = []
    for fmt in FORMATS:
        try:
            decks = load_format(fmt)
            if len(decks) < MIN_DECKS:
                raise ValueError(f"only {len(decks)} lists collected, need {MIN_DECKS}")
            current = read_slots(fmt)
            cards = look_up({c for d in decks for c in d["main"] | d["side"]}
                            | {c for s in current for c in slot_cards(s)})
            named = dict(known.get(fmt, {}))
            result = build_format(fmt, decks, named, cards, current)
        except Exception as exc:   # one bad format shouldn't stop the others
            print(f"⚠️  {fmt}: kept the current decks ({exc!r})")
            failed.append(fmt)
            continue
        write_json(DECKS / f"{fmt}.json", result)
        known[fmt] = named
        write_json(names_path, known)
        print(f"✅  {fmt}: " + ", ".join(f"{d['name']} {d['share'] or 0}%" for d in result["decks"]))
    if len(failed) == len(FORMATS):
        raise SystemExit("❌  No format could be rebuilt.")


if __name__ == "__main__":
    command = sys.argv[1] if len(sys.argv) == 2 else ""
    if command not in ("collect", "build"):
        raise SystemExit("Usage: python deck_refresh.py collect|build")
    {"collect": collect, "build": build}[command]()
