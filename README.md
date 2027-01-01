# cube-card-of-the-week
Automated cube card of the week for discussion on discord - will include combo and winrate info

## Matchmaking by format

`match_games.py` runs inside `cube_scheduler_bot.py`, next to the Roto pickup queue (`pickup_games.py`), and doesn't change it. Run `/match-setup` in the channel where it should live, and keep the panel pinned.

Players say how long they're around and which formats they'd play. Two players who share a format are tagged together, and can then roll for a deck, choose one privately, or play their own. `/match` and `/deck` work from any channel.

| File | What it is |
|---|---|
| `decks/<format>.json` | The 20 decks for each format |
| `decks/names.json` | Names for the Magic Online decks. To rename one, edit its name here, and the next rebuild uses it |
| `deck_refresh.py` | Collects Magic Online results daily and rebuilds the six Magic Online formats on Thursdays (`.github/workflows/deck_refresh.yml`) |

Old School, Middle School and Value Vintage aren't in Magic Online's published results, so edit those three deck files by hand. Value Vintage decks are links to Moxfield lists from tournaments posted on [vvmtg.com](https://vvmtg.com/category/tournament-results/): use `link` in place of `main` and `side`. To rebuild right away, run **Deck Refresh** from the Actions tab. If a format has too few results, it keeps its current decks.

To run the tests: `pip install -r requirements.txt pytest`, then `python -m pytest tests`.
