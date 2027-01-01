"""
match_games.py: year-round matchmaking by Magic format, for the cube bot.

Loaded by cube_scheduler_bot.py (it is not run on its own). It is separate from
pickup_games.py, the Roto queue, and both can run at once in different channels.

  /match-setup    (admin) posts the matchmaking panel in the channel you run it in
  /match          find a match, from any channel
  /deck [format]  roll or choose a deck at any time

A player says how long they're around, then picks one or more formats. Two players
who share a format are matched, and the bot tags both. Each can then roll for a top
deck, privately choose one from the list, or say they have their own.

Decks are in decks/<format>.json. deck_refresh.py updates the Magic Online formats
every week. Old School, Middle School and Value Vintage are edited by hand. The bot
reads the newest copy from GitHub, and falls back on the files it was deployed with.

The queue is stored in the panel post itself, so it survives restarts. On startup
the bot finds its panels by looking at pinned messages, so keep the panel pinned.
"""

import asyncio
import io
import json
import os
import random
import re
import time
from pathlib import Path

import aiohttp
import discord
from discord import app_commands
from discord.ext import tasks

# Key -> name, in the order players see them. Each needs a decks/<key>.json file.
FORMATS = {
    "vintage":       "Vintage",
    "legacy":        "Legacy",
    "modern":        "Modern",
    "standard":      "Standard",
    "premodern":     "Premodern",
    "pauper":        "Pauper",
    "value-vintage": "Value Vintage",
    "middle-school": "Middle School",
    "old-school":    "Old School",
}
ANY_FORMAT    = "Any format"
HOUR_CHOICES  = (1, 2, 4, 8)
PING_COOLDOWN = 60 * 60          # seconds between pings of the notify role
BUMP_AFTER    = 10               # repost once this many messages bury the panel...
BUMP_EVERY    = 60 * 60          # ...but at most once per this many seconds
ROLE_NAME     = "Match Finder"
PANEL_TITLE   = "⚔️  Find a Match"

DECK_DIR   = Path(__file__).resolve().parent / "decks"
DECK_URL   = os.environ.get(
    "MATCH_DECKS_URL",
    "https://raw.githubusercontent.com/mbrunlieb/cube-card-of-the-week/main/decks")
DECK_CACHE = 6 * 60 * 60         # seconds before checking for newer decks
DECK_HOLD  = 2 * 60 * 60         # don't roll a deck someone else just got
MATCH_OPEN = 12 * 60 * 60        # deck choices show on a match post for this long

MIC = {"on": ("🎙️", "On mic"), "off": ("🔇", "Off mic")}

# One waiting player per line; this is also how the queue is read back.
ENTRY_RE = re.compile(r"<@(\d+)> · ([^·\n]+) · since <t:(\d+):R> · until <t:(\d+):t>"
                      r"(?: · (🎙️|🔇))?")


def mic_text(choice: str | None) -> str:
    return " · {} {}".format(*MIC[choice]) if choice else ""


def format_text(formats: list[str]) -> str:
    return ANY_FORMAT if len(formats) == len(FORMATS) else ", ".join(
        FORMATS[f] for f in formats)


def parse_formats(text: str) -> list[str]:
    names = text.strip().split(", ")
    return [key for key, name in FORMATS.items() if name in names or ANY_FORMAT in names]


class Entry:
    """One waiting player."""

    def __init__(self, formats: list[str], since: int, until: int, mic: str | None = None):
        self.formats = formats
        self.since = since
        self.until = until
        self.mic = mic

    def line(self, user_id: int) -> str:
        return (f"<@{user_id}> · {format_text(self.formats)} · since <t:{self.since}:R> "
                f"· until <t:{self.until}:t>{mic_text(self.mic)}")

    def looking(self, user_id: int) -> str:
        what = ("a match in **any format**" if len(self.formats) == len(FORMATS) else
                "a match: **" + "**, **".join(FORMATS[f] for f in self.formats) + "**")
        return (f"⚔️ <@{user_id}> is looking for {what}, until <t:{self.until}:t>"
                f"{mic_text(self.mic)}. Anyone in?")


class Match:
    """A match post, kept so players' mic and deck choices can be added to it."""

    def __init__(self, players: tuple[int, int], fmt: str, shared: list[str],
                 mic: dict[int, str]):
        self.players = players
        self.fmt = fmt
        self.others = [f for f in shared if f != fmt]
        self.mic = mic
        self.decks: dict[int, str] = {}   # user id -> what the post says about their deck
        self.message: discord.Message | None = None
        self.made_at = time.time()

    def text(self) -> str:
        first, second = self.players
        name = FORMATS[self.fmt]
        status = "".join(
            f"\n<@{u}>{mic_text(self.mic.get(u))}"
            + (f" · {self.decks[u]}" if u in self.decks else "")
            for u in self.players if u in self.mic or u in self.decks)
        also = (f"\nYou both also picked {format_text(self.others)}. To play that instead, "
                "get decks with `/deck`." if self.others else "")
        return (f"⚔️ **{name} match!** <@{first}> and <@{second}>, you're both up for "
                f"{name}. Work out the details here, and have fun!{also}{status}\n\n"
                "**Need a deck?** Roll for a random one, choose from the list, or play "
                "your own.\n-# Fell through? Hit Requeue to get back in line.")


class Panel:
    """One channel's panel post and its queue."""

    def __init__(self, message: discord.Message):
        self.message = message
        self.copy: discord.Message | None = None   # newest repost, if any
        self.buried = 0                            # messages since the newest one
        self.queue: dict[int, Entry] = {}
        self.lock = asyncio.Lock()
        self.last_ping = 0.0
        self.announcements: dict[int, discord.Message] = {}   # user id -> post

    @property
    def newest(self) -> discord.Message:
        return self.copy or self.message

    def load(self):
        self.queue = {
            int(user): Entry(parse_formats(formats), int(since), int(until),
                             next((c for c, (emoji, _) in MIC.items() if emoji == icon), None))
            for user, formats, since, until, icon
            in ENTRY_RE.findall(self.message.embeds[0].description or "")
            if parse_formats(formats)
        }

    def embed(self) -> discord.Embed:
        waiting = "\n".join(e.line(u) for u, e in self.queue.items())
        embed = discord.Embed(
            title=PANEL_TITLE,
            description="**Looking for a match right now**\n"
                        + (waiting or "*Nobody's waiting right now.*"),
            color=discord.Color.green() if self.queue else discord.Color.dark_grey(),
        )
        embed.add_field(
            name="How it works",
            value=(
                "**⚔️ Find a match**: pick how long you're around and what you'd play\n"
                "**🚪 Leave queue**: gotta go\n"
                "**🔔 Notify me**: get pinged when someone wants a match "
                "(click again to turn off)\n\n"
                "When two people share a format, I'll tag you both. No deck? Roll for one "
                "or choose from the list. `/match` and `/deck` work from any channel."
            ),
            inline=False,
        )
        embed.add_field(name="Formats", value=" · ".join(FORMATS.values()), inline=False)
        return embed


# ── Decks ─────────────────────────────────────────────────────────────────────

def read_decks(text: str) -> list[dict]:
    """A deck file as [{name, share, lists: [{main, side, ...}]}].

    A version can have a "link" to its decklist instead of the cards themselves.

    Weekly files hold several versions of each deck. Hand-kept files are a plain
    list with one version each.
    """
    data = json.loads(text)
    decks = [{"name": d["name"], "share": d.get("share"), "lists": d.get("lists") or [d]}
             for d in (data["decks"] if isinstance(data, dict) else data)]
    if not decks or not all(version.get("main") or version.get("link") for d in decks for version in d["lists"]):
        raise ValueError("no decks in the file")
    return decks


def deck_file(name: str, version: dict) -> discord.File:
    text = "\n".join(version["main"]) + "\n"
    if version.get("side"):
        text += "\nSideboard\n" + "\n".join(version["side"]) + "\n"
    filename = re.sub(r"\W+", "_", name).strip("_") or "deck"
    return discord.File(io.BytesIO(text.encode("utf-8")), filename=f"{filename}.txt")


def credit(version: dict) -> str:
    """Who played this list, and where."""
    where = version.get("event") or version.get("date")
    if version.get("date") and not version.get("event"):
        where = f"Magic Online, {version['date']}"
        if version.get("rank"):
            where += f", finished #{version['rank']}"
    parts = [discord.utils.escape_markdown(p) for p in (version.get("player"), where) if p]
    text = "List: " + ", ".join(parts) if parts else ""
    if text and str(version.get("source", "")).startswith("http"):
        text += f" ([source](<{version['source']}>))"
    return f"\n-# {text}" if text else ""


# ── Buttons and menus ─────────────────────────────────────────────────────────
# What each one does is in its custom_id, so old posts keep working after restarts.

class Action(discord.ui.DynamicItem[discord.ui.Button],
             template=r"mm:(?P<action>[a-z]+)(?::(?P<arg>[\w.-]+))?"):
    def __init__(self, label: str, emoji: str | None, action: str, arg: object = "",
                 style: discord.ButtonStyle = discord.ButtonStyle.secondary,
                 row: int | None = None):
        super().__init__(discord.ui.Button(
            label=label, emoji=emoji, style=style, row=row,
            custom_id=f"mm:{action}:{arg}" if arg != "" else f"mm:{action}"))
        self.action = action
        self.arg = str(arg)

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(item.label or "", None, match["action"], match["arg"] or "")

    async def callback(self, interaction: discord.Interaction):
        await interaction.client.match_games.run(interaction, self.action, self.arg)


class Menu(discord.ui.DynamicItem[discord.ui.Select],
           template=r"mmenu:(?P<action>[a-z]+):(?P<arg>[\w.-]+)"):
    def __init__(self, action: str, arg: object, placeholder: str = "",
                 options: list[discord.SelectOption] | None = None, most: int = 1):
        options = options or [discord.SelectOption(label="…")]
        super().__init__(discord.ui.Select(
            custom_id=f"mmenu:{action}:{arg}", placeholder=placeholder, options=options,
            min_values=1, max_values=min(most, len(options))))
        self.action = action
        self.arg = str(arg)

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(match["action"], match["arg"])

    async def callback(self, interaction: discord.Interaction):
        await interaction.client.match_games.run(
            interaction, self.action, self.arg, interaction.data.get("values", []))


def make_view(*items: discord.ui.Item) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    for item in items:
        view.add_item(item)
    return view


GREEN, BLUE = discord.ButtonStyle.success, discord.ButtonStyle.primary


def panel_view() -> discord.ui.View:
    return make_view(Action("Find a match", "⚔️", "find", style=GREEN),
                     Action("Leave queue", "🚪", "leave"),
                     Action("Notify me", "🔔", "notify", style=BLUE))


def hours_view() -> discord.ui.View:
    return make_view(*(Action(f"{h} hour{'s' if h != 1 else ''}", None, "hours", h, BLUE)
                       for h in HOUR_CHOICES))


def formats_view(hours: str) -> discord.ui.View:
    options = [discord.SelectOption(label=name, value=key) for key, name in FORMATS.items()]
    return make_view(
        Menu("join", hours, "Pick one or more formats", options, len(options)),
        Action(ANY_FORMAT, "🌀", "any", hours, GREEN))


def deck_buttons(fmt: str, row: int | None = None) -> list[Action]:
    return [Action("Roll a deck", "🎲", "roll", fmt, BLUE, row),
            Action("Choose from the list", "📜", "list", fmt, BLUE, row),
            Action("I have a deck", "👍", "own", fmt, row=row)]


def mic_buttons(selected: str | None) -> list[Action]:
    return [Action(label, emoji, "mic", choice, row=0,
                   style=GREEN if choice == selected else discord.ButtonStyle.secondary)
            for choice, (emoji, label) in MIC.items()]


def confirm_view(mic: str | None, match: Match | None) -> discord.ui.View:
    """Buttons on the private "you're in the queue" / "you're matched" reply."""
    return make_view(*mic_buttons(mic), *(deck_buttons(match.fmt, 1) if match else []))


NO_PINGS = discord.AllowedMentions.none()
MIC_QUESTION = "\n\n🎙️ **On mic or off?** Tap one below to let people know."
DECK_QUESTION = ("\n\n🎲 **Need a deck?** Roll for a random one, choose from the list, "
                 "or play your own.")


# ── Queue logic ───────────────────────────────────────────────────────────────

class MatchGames:

    def __init__(self, bot: discord.Client, guild_id: int):
        self.bot = bot
        self.guild_id = guild_id
        self.panels: dict[int, Panel] = {}             # channel id -> Panel
        self.recovered = asyncio.Event()
        self.matches: dict[int, Match] = {}            # user id -> latest match
        self.rolls: dict[tuple[int, str], tuple[str, float]] = {}  # (user, format) -> deck
        self.decks: dict[str, tuple[list[dict], float]] = {}       # format -> (decks, read at)
        bot.match_games = self   # how buttons find their way back here

    def register(self):
        """Call from setup_hook: adds the buttons, commands and expiry timer."""
        self.bot.add_dynamic_items(Action, Menu)
        guild = discord.Object(id=self.guild_id)
        choices = [app_commands.Choice(name=n, value=k) for k, n in FORMATS.items()]

        @self.bot.tree.command(name="match", guild=guild,
                               description="Find someone to play a match with right now")
        async def match(interaction: discord.Interaction):
            await self.run(interaction, "find")

        @self.bot.tree.command(name="deck", guild=guild,
                               description="Roll for a top deck, or choose one from the list")
        @app_commands.rename(fmt="format")
        @app_commands.describe(fmt="Which format you're playing")
        @app_commands.choices(fmt=choices)
        async def deck(interaction: discord.Interaction, fmt: app_commands.Choice[str]):
            await interaction.response.send_message(
                f"🎲 **{fmt.name}**: roll for a random deck, or choose one from the list?",
                view=make_view(*deck_buttons(fmt.value)[:2]), ephemeral=True)

        @self.bot.tree.command(name="match-setup", guild=guild,
                               description="Post the matchmaking panel in this channel (admin)")
        @app_commands.default_permissions(administrator=True)
        @app_commands.checks.has_permissions(administrator=True)
        async def match_setup(interaction: discord.Interaction):
            await self.run(interaction, "setup")

        self.bot.add_listener(self.count_message, "on_message")
        self.expire_loop.start()

    async def run(self, interaction: discord.Interaction, action: str, arg: str = "",
                  values: list[str] | None = None):
        """Every button, menu and command ends up here."""
        handlers = {
            "find":   lambda: self.handle_find(interaction),
            "hours":  lambda: self.handle_hours(interaction, arg),
            "any":    lambda: self.handle_join(interaction, arg, list(FORMATS)),
            "join":   lambda: self.handle_join(interaction, arg, values or []),
            "in":     lambda: self.handle_in(interaction, int(arg)),
            "accept": lambda: self.handle_in(interaction, int(arg), values or []),
            "leave":  lambda: self.handle_leave(interaction),
            "notify": lambda: self.handle_notify(interaction),
            "mic":    lambda: self.handle_mic(interaction, arg),
            "roll":   lambda: self.handle_roll(interaction, arg),
            "list":   lambda: self.handle_list(interaction, arg),
            "deck":   lambda: self.handle_choose(interaction, arg, (values or [""])[0]),
            "own":    lambda: self.handle_own(interaction),
            "setup":  lambda: self.handle_setup(interaction),
        }
        try:
            await handlers[action]()
        except Exception as exc:
            print(f"⚠️  Matchmaking '{action}' failed: {exc!r}")
            text = "⚠️  Something went wrong. Try again, and let an admin know if it keeps up."
            try:
                if interaction.response.is_done():
                    await interaction.followup.send(text, ephemeral=True)
                else:
                    await interaction.response.send_message(text, ephemeral=True)
            except discord.HTTPException:
                pass

    # ── Finding panels ────────────────────────────────────────────────────────

    @staticmethod
    def _button_ids(message) -> list[str]:
        return [getattr(button, "custom_id", None) or ""
                for row in message.components for button in getattr(row, "children", [])]

    def _is_panel(self, message) -> bool:
        # Recognized by its Notify button, so titles and emoji are safe to edit.
        return bool(message.author.id == self.bot.user.id and message.embeds
                    and "mm:notify" in self._button_ids(message))

    async def recover(self):
        """Call from on_ready: find pinned panels again after a restart."""
        for fmt in FORMATS:
            try:
                await self._load_decks(fmt)
            except Exception as exc:
                print(f"⚠️  No {fmt} decks: {exc!r}")
        guild = self.bot.get_guild(self.guild_id)
        if not guild:
            return
        archived = []   # quiet threads drop out of guild.threads
        for channel in guild.text_channels:
            try:
                archived += [t async for t in channel.archived_threads(limit=50)]
            except discord.HTTPException:
                pass   # no access to this channel
        for channel in [*guild.text_channels, *guild.threads, *archived]:
            perms = channel.permissions_for(guild.me)
            if channel.id in self.panels or not (
                    perms.view_channel and perms.read_message_history):
                continue
            try:
                message = next((m for m in await channel.pins() if self._is_panel(m)), None)
                if not message:
                    continue
                panel = Panel(message)
                panel.load()
                await self._find_posts(panel)
                self.panels[channel.id] = panel
                print(f"⚔️  Found matchmaking panel in #{channel.name}")
                if not getattr(channel, "archived", False):
                    async with panel.lock:   # apply any new text or buttons
                        await self._refresh(panel)
            except Exception as exc:   # one bad channel shouldn't stop the search
                print(f"⚠️  Could not read #{channel.name}: {exc!r}")
        self.recovered.set()
        if not self.panels:
            print("ℹ️  No pinned matchmaking panel found. Pin it, or run /match-setup.")

    async def _find_posts(self, panel: Panel):
        """After a restart, find the latest repost and the open "looking for" posts."""
        seen, buried = 0, None
        async for message in panel.message.channel.history(limit=200):
            if message.author.id == self.bot.user.id and not self._is_panel(message):
                owner = next((int(i.removeprefix("mm:in:")) for i in self._button_ids(message)
                              if i.startswith("mm:in:")), None)
                if owner in panel.queue and owner not in panel.announcements:
                    panel.announcements[owner] = message
                elif owner:
                    await self._edit(message, f"⌛ <@{owner}> is no longer waiting.", None)
            if not self._is_panel(message):
                seen += 1
                continue
            if buried is None:
                buried = seen
            if message.id == panel.message.id:
                break
            if panel.copy is None:
                panel.copy = message
            else:
                await self._delete(message)   # leftover older copy
        panel.buried = seen if buried is None else buried

    async def _panel_for(self, interaction: discord.Interaction) -> Panel | None:
        """This channel's panel, else the only one this member can see. Says so if none."""
        try:   # just after a restart, give recover() time to find the panels
            await asyncio.wait_for(self.recovered.wait(), 30)
        except asyncio.TimeoutError:
            pass
        panel = self.panels.get(interaction.channel_id)
        if panel:
            return panel
        visible = [p for p in self.panels.values()
                   if p.message.channel.permissions_for(interaction.user).view_channel]
        if len(visible) == 1:
            return visible[0]
        await interaction.followup.send(
            "There's more than one matchmaking queue, so use `/match` in the channel you want."
            if visible else
            "Matchmaking isn't set up yet. An admin can run `/match-setup` in the channel "
            "where it should live.", ephemeral=True)
        return None

    # ── Shared helpers (call with panel.lock held) ────────────────────────────

    async def _refresh(self, panel: Panel):
        try:
            try:
                await panel.message.edit(embed=panel.embed(), view=panel_view())
            except discord.HTTPException as exc:
                if exc.code != 50083:   # 50083 = thread is archived
                    raise
                await panel.message.channel.edit(archived=False)
                await panel.message.edit(embed=panel.embed(), view=panel_view())
        except discord.NotFound:
            self.panels.pop(panel.message.channel.id, None)
            print("⚠️  Matchmaking panel was deleted; run /match-setup to post a new one.")
        except discord.HTTPException as exc:
            print(f"⚠️  Could not update matchmaking panel: {exc}")
        if panel.copy:
            try:
                await panel.copy.edit(embed=panel.embed(), view=panel_view())
            except discord.NotFound:
                panel.copy = None
            except discord.HTTPException as exc:
                print(f"⚠️  Could not update matchmaking panel copy: {exc}")

    @staticmethod
    async def _delete(message: discord.Message):
        try:
            await message.delete()
        except discord.HTTPException:
            pass

    @staticmethod
    async def _edit(message: discord.Message, text: str, *view):
        """Edit a post's text without pinging. Pass None as well to remove its buttons."""
        try:
            await message.edit(content=text, allowed_mentions=NO_PINGS,
                               **({"view": view[0]} if view else {}))
        except discord.HTTPException as exc:
            print(f"⚠️  Could not update a matchmaking post: {exc}")

    async def _bump(self, panel: Panel):
        """Post a fresh copy at the bottom if chat has buried the panel."""
        if (panel.buried < BUMP_AFTER
                or time.time() - panel.newest.created_at.timestamp() < BUMP_EVERY):
            return
        panel.buried = 0
        old = panel.copy
        panel.copy = await panel.message.channel.send(
            embed=panel.embed(), view=panel_view(), silent=True)
        if old:
            await self._delete(old)

    async def count_message(self, message: discord.Message):
        panel = self.panels.get(message.channel.id)
        if panel and not self._is_panel(message):
            panel.buried += 1

    async def _remove(self, panel: Panel, user_id: int, text: str) -> Entry | None:
        """Take someone out of the queue and retire their "looking for" post."""
        entry = panel.queue.pop(user_id, None)
        message = panel.announcements.pop(user_id, None)
        if message:
            await self._edit(message, text, None)
        return entry

    async def _expire(self, panel: Panel) -> bool:
        now = time.time()
        expired = [u for u, e in panel.queue.items() if e.until <= now]
        for user_id in expired:
            await self._remove(panel, user_id,
                               f"⌛ <@{user_id}> is no longer waiting for a match.")
        return bool(expired)

    async def _announce(self, panel: Panel, user_id: int) -> bool:
        """Post that someone wants a match. Returns True if the role was pinged."""
        channel = panel.message.channel
        role = discord.utils.get(channel.guild.roles, name=ROLE_NAME)
        ping = bool(role and role.members
                    and time.time() - panel.last_ping >= PING_COOLDOWN)
        panel.announcements[user_id] = await channel.send(
            content=(f"{role.mention} " if ping else "")
            + panel.queue[user_id].looking(user_id),
            view=make_view(Action("I'm in", "⚔️", "in", user_id, GREEN)),
            allowed_mentions=discord.AllowedMentions(
                everyone=False, users=False, roles=[role] if ping else False),
        )
        if ping:
            panel.last_ping = time.time()
        return ping

    async def _make_match(self, panel: Panel, opponent: int, user_id: int,
                          shared: list[str]) -> Match:
        players = (opponent, user_id)
        mic = {u: panel.queue[u].mic for u in players
               if u in panel.queue and panel.queue[u].mic}
        match = Match(players, random.choice(shared), shared, mic)
        # Post first: if this fails, nobody loses their place in the queue.
        match.message = await panel.message.channel.send(
            content=match.text(),
            view=make_view(*deck_buttons(match.fmt, 0), Action("Requeue", "🔁", "find", row=1)),
            allowed_mentions=discord.AllowedMentions(
                everyone=False, roles=False, users=[discord.Object(u) for u in players]),
        )
        for u in players:
            self.matches[u] = match
            await self._remove(panel, u, f"✅ <@{u}> found a match.")
        await self._refresh(panel)
        return match

    @staticmethod
    def _matched_text(match: Match, user_id: int) -> str:
        opponent = next(u for u in match.players if u != user_id)
        return (f"⚔️ You're matched with <@{opponent}> for **{FORMATS[match.fmt]}**! "
                f"{match.message.jump_url}{MIC_QUESTION}{DECK_QUESTION}")

    # ── Joining and leaving ───────────────────────────────────────────────────

    async def handle_find(self, interaction: discord.Interaction):
        """Step 1: how long are you around?"""
        text = "⚔️ How long are you around?"
        for panel in self.panels.values():
            entry = panel.queue.get(interaction.user.id)
            if entry:
                text = (f"You're already in the queue for {format_text(entry.formats)} until "
                        f"<t:{entry.until}:t>. To change that, how long are you around?")
        await interaction.response.send_message(text, view=hours_view(), ephemeral=True)

    async def handle_hours(self, interaction: discord.Interaction, hours: str):
        """Step 2: which formats?"""
        await interaction.response.edit_message(
            content="⚔️ **What would you play?** The more you pick, the faster you'll match.",
            view=formats_view(hours))

    async def handle_join(self, interaction: discord.Interaction, hours: str,
                          formats: list[str]):
        """Step 3: match with whoever has waited longest and shares a format, or wait."""
        await interaction.response.defer()
        panel = await self._panel_for(interaction)
        if not panel:
            return
        user_id = interaction.user.id
        formats = [f for f in FORMATS if f in formats]
        match = None
        async with panel.lock:
            await self._expire(panel)
            for other, entry in panel.queue.items():
                shared = [f for f in formats if f in entry.formats]
                if other != user_id and shared:
                    match = await self._make_match(panel, other, user_id, shared)
                    break
            else:
                now = int(time.time())
                old = panel.queue.get(user_id)
                entry = Entry(formats, old.since if old else now,
                              now + int(float(hours) * 3600), old.mic if old else None)
                panel.queue[user_id] = entry
                await self._refresh(panel)
                reply = (f"⚔️ You're in the queue for **{format_text(formats)}** until "
                         f"<t:{entry.until}:t>. I'll tag you when someone else wants to play. "
                         f"{panel.newest.jump_url}")
                if user_id in panel.announcements:
                    await self._edit(panel.announcements[user_id], entry.looking(user_id))
                else:
                    try:
                        if await self._announce(panel, user_id):
                            reply += "\nI've pinged everyone who asked to be notified."
                    except discord.HTTPException as exc:
                        print(f"⚠️  Could not announce match request: {exc}")
                reply += MIC_QUESTION
            if match:
                reply = self._matched_text(match, user_id)
            mic = match.mic.get(user_id) if match else panel.queue[user_id].mic
        await interaction.edit_original_response(content=reply, view=confirm_view(mic, match))

    async def handle_in(self, interaction: discord.Interaction, opponent: int,
                        formats: list[str] | None = None):
        """ "I'm in" on someone's post. If they listed several formats, ask which."""
        picked = formats is not None
        if picked:
            await interaction.response.defer()   # the reply replaces the question
        else:
            await interaction.response.defer(ephemeral=True, thinking=True)
        user_id = interaction.user.id
        panel = await self._panel_for(interaction)
        if not panel:
            return
        async with panel.lock:
            if await self._expire(panel):
                await self._refresh(panel)
            entry = panel.queue.get(opponent)
            if opponent == user_id:
                reply, view = "That's your own post. I'll tag you when someone joins.", None
            elif not entry:
                reply = (f"<@{opponent}> isn't waiting anymore. Want to get in the queue? "
                         "How long are you around?")
                view = hours_view()
            else:
                shared = [f for f in entry.formats if not picked or f in formats]
                if len(shared) > 1 and not picked or not shared:
                    options = [discord.SelectOption(label=FORMATS[f], value=f)
                               for f in entry.formats]
                    reply = f"<@{opponent}> is up for any of these. **What would you play?**"
                    view = make_view(Menu("accept", opponent, "Pick one or more formats",
                                          options, len(options)))
                else:
                    match = await self._make_match(panel, opponent, user_id, shared)
                    reply = self._matched_text(match, user_id)
                    view = confirm_view(match.mic.get(user_id), match)
        # The first reply to a deferred click is edited in place either way.
        await interaction.edit_original_response(content=reply, view=view)

    async def handle_leave(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        panel = await self._panel_for(interaction)
        if not panel:
            return
        user_id = interaction.user.id
        async with panel.lock:
            entry = await self._remove(
                panel, user_id, f"🚪 <@{user_id}> is no longer looking for a match.")
            if entry:
                await self._refresh(panel)
        await interaction.followup.send(
            "You've left the queue. 👋" if entry else "You're not in the queue.",
            ephemeral=True)

    async def handle_mic(self, interaction: discord.Interaction, choice: str):
        """Set on/off mic. Tapping the current choice again clears it."""
        await interaction.response.defer()
        panel = await self._panel_for(interaction)
        if not panel:
            return
        user_id = interaction.user.id
        async with panel.lock:
            entry, match = panel.queue.get(user_id), self.matches.get(user_id)
            if entry:
                match = None
                selected = entry.mic = None if entry.mic == choice else choice
                await self._refresh(panel)
                if user_id in panel.announcements:
                    await self._edit(panel.announcements[user_id], entry.looking(user_id))
            elif match:
                selected = None if match.mic.get(user_id) == choice else choice
                match.mic.pop(user_id, None)
                if selected:
                    match.mic[user_id] = selected
                await self._edit(match.message, match.text())
            else:
                await interaction.followup.send(
                    "You're not in the queue right now, so there's nothing to update.",
                    ephemeral=True)
                return
        await interaction.edit_original_response(view=confirm_view(selected, match))

    # ── Decks ─────────────────────────────────────────────────────────────────

    async def _load_decks(self, fmt: str) -> list[dict]:
        """This format's decks: the newest from GitHub, else the last good copy."""
        if fmt not in FORMATS:
            raise ValueError(f"unknown format {fmt!r}")
        decks, read_at = self.decks.get(fmt, (None, 0.0))
        if decks and time.time() - read_at < DECK_CACHE:
            return decks
        try:
            timeout = aiohttp.ClientTimeout(total=10)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(f"{DECK_URL}/{fmt}.json") as response:
                    response.raise_for_status()
                    decks = read_decks(await response.text(encoding="utf-8"))
        except Exception as exc:
            print(f"⚠️  Could not download {fmt} decks: {exc!r}")
            if not decks:
                decks = read_decks((DECK_DIR / f"{fmt}.json").read_text(encoding="utf-8"))
        self.decks[fmt] = (decks, time.time())
        return decks

    async def _note_deck(self, user_id: int, fmt: str | None, text: str) -> Match | None:
        """Show a player's deck choice on their match post, if this is for that match."""
        match = self.matches.get(user_id)
        if (not match or time.time() - match.made_at > MATCH_OPEN
                or fmt not in (None, match.fmt, *match.others)):
            return None
        match.decks[user_id] = text
        await self._edit(match.message, match.text())
        return match

    async def _send_deck(self, interaction: discord.Interaction, fmt: str, text: str,
                         deck: dict, version: dict, view: discord.ui.View):
        extra = {}
        if version.get("main"):
            extra["file"] = deck_file(f"{FORMATS[fmt]} {deck['name']}", version)
        else:
            text += f"\n📄 Decklist: <{version['link']}>"
        await interaction.followup.send(f"{text}{credit(version)}", view=view, ephemeral=True,
                                        allowed_mentions=NO_PINGS, **extra)

    async def handle_roll(self, interaction: discord.Interaction, fmt: str):
        await interaction.response.defer(ephemeral=True, thinking=True)
        decks = await self._load_decks(fmt)
        user_id = interaction.user.id
        # Skip decks people just got, so opponents differ and a reroll is a new deck.
        cutoff = time.time() - DECK_HOLD
        self.rolls = {k: v for k, v in self.rolls.items() if v[1] > cutoff}
        taken = {name for (_, f), (name, _) in self.rolls.items() if f == fmt}
        rerolled = (user_id, fmt) in self.rolls
        numbers = [i for i, d in enumerate(decks) if d["name"] not in taken]
        pick = random.choice(numbers or range(len(decks)))
        deck = decks[pick]
        self.rolls[user_id, fmt] = (deck["name"], time.time())
        version = random.choice(deck["lists"])

        await self._send_deck(
            interaction, fmt,
            f"🎲 You rolled **{pick + 1}** (out of {len(decks)}). "
            f"You'll be playing **{deck['name']}** in {FORMATS[fmt]}!",
            deck, version, make_view(Action("Roll again", "🎲", "roll", fmt, BLUE),
                                     Action("Choose from the list", "📜", "list", fmt)))

        # Share the result with the opponent; the decklist stays private.
        match = await self._note_deck(user_id, fmt, f"🎲 {deck['name']}")
        if match:
            result = (f"rolled again and got **{pick + 1}**. Now playing" if rerolled
                      else f"rolled **{pick + 1}** and will be playing")
            try:
                await match.message.channel.send(
                    f"🎲 {interaction.user.mention} {result} **{deck['name']}**!",
                    allowed_mentions=NO_PINGS)
            except discord.HTTPException as exc:
                print(f"⚠️  Could not post deck roll: {exc}")

    async def handle_list(self, interaction: discord.Interaction, fmt: str):
        """Privately show the numbered deck list with a menu to choose from."""
        await interaction.response.defer(ephemeral=True, thinking=True)
        decks = (await self._load_decks(fmt))[:25]   # Discord's limit for a menu
        lines = [f"{i}. {d['name']}" + (f" ({d['share']}%)" if d["share"] else "")
                 for i, d in enumerate(decks, 1)]
        note = ("\n-# Share of recent Magic Online decklists." if decks[0]["share"] else "")
        options = [discord.SelectOption(label=f"{i}. {d['name']}"[:100], value=d["name"][:100])
                   for i, d in enumerate(decks, 1)]
        await interaction.followup.send(
            f"📜 **{FORMATS[fmt]} decks**\n" + "\n".join(lines) + note,
            view=make_view(Menu("deck", fmt, "Choose a deck", options)), ephemeral=True)

    async def handle_choose(self, interaction: discord.Interaction, fmt: str, name: str):
        await interaction.response.defer(ephemeral=True, thinking=True)
        deck = next((d for d in await self._load_decks(fmt) if d["name"][:100] == name), None)
        if not deck:   # the menu is older than this week's decks
            await interaction.followup.send(
                "That deck isn't on the list anymore. Here's how to see the new one:",
                view=make_view(Action("Choose from the list", "📜", "list", fmt, BLUE)),
                ephemeral=True)
            return
        user_id = interaction.user.id
        self.rolls[user_id, fmt] = (deck["name"], time.time())
        await self._send_deck(
            interaction, fmt, f"📜 You'll be playing **{deck['name']}** in {FORMATS[fmt]}. "
            "Your opponent only sees that you picked a deck.",
            deck, deck["lists"][0], make_view(Action("Roll instead", "🎲", "roll", fmt)))
        await self._note_deck(user_id, fmt, "📜 Picked a deck from the list")

    async def handle_own(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self._note_deck(interaction.user.id, None, "👍 Has a deck")
        await interaction.followup.send("👍 You're all set. Have fun!", ephemeral=True)

    # ── Notifications and setup ───────────────────────────────────────────────

    async def handle_notify(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        guild, member = interaction.guild, interaction.user
        try:
            role = discord.utils.get(guild.roles, name=ROLE_NAME)
            if not role:
                role = await guild.create_role(
                    name=ROLE_NAME, mentionable=True,
                    reason="Auto-created for matchmaking notifications")
            if role in member.roles:
                await member.remove_roles(role)
                text = "🔕 Notifications off."
            else:
                await member.add_roles(role)
                text = "🔔 You'll be pinged when someone's looking for a match."
        except discord.Forbidden:
            text = (f"⚠️  I can't manage the **{ROLE_NAME}** role. An admin needs to give "
                    "me Manage Roles and keep my role above it.")
        await interaction.followup.send(text, ephemeral=True)

    async def handle_setup(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        channel = interaction.channel
        perms = channel.permissions_for(interaction.guild.me)
        in_thread = isinstance(channel, discord.Thread)
        missing = [name for ok, name in (
            (perms.view_channel, "View Channel"),
            (perms.send_messages_in_threads if in_thread else perms.send_messages,
             "Send Messages in Threads" if in_thread else "Send Messages"),
            (perms.embed_links, "Embed Links"),
            (perms.attach_files, "Attach Files"),
            (perms.read_message_history, "Read Message History"),
        ) if not ok]
        if missing:
            await interaction.followup.send(
                f"❌  I'm missing permissions in this channel: {', '.join(missing)}.",
                ephemeral=True)
            return

        old = self.panels.get(channel.id)
        async with (old.lock if old else asyncio.Lock()):
            message = await channel.send(embed=discord.Embed(title=PANEL_TITLE),
                                         view=panel_view())
            panel = Panel(message)
            if old:   # reposting: keep whoever is waiting
                panel.queue = old.queue
                panel.announcements = old.announcements
                panel.last_ping = old.last_ping
            self.panels[channel.id] = panel
            await self._refresh(panel)
            if old:
                await self._delete(old.message)
                if old.copy:
                    await self._delete(old.copy)

        text = "✅  Matchmaking panel posted."
        try:
            await message.pin()
            text += " I pinned it. Keep it pinned, because that's how I find it after a restart."
        except discord.HTTPException:
            text += (" **I couldn't pin it, so please pin it yourself.** "
                     "That's how I find it after a restart.")
        await interaction.followup.send(text, ephemeral=True)

    # ── Expiry ────────────────────────────────────────────────────────────────

    @tasks.loop(minutes=1)
    async def expire_loop(self):
        for panel in list(self.panels.values()):
            try:
                async with panel.lock:
                    if await self._expire(panel):
                        await self._refresh(panel)
                    await self._bump(panel)
            except Exception as exc:   # never let one error stop the timer
                print(f"⚠️  Matchmaking expiry failed: {exc!r}")

    @expire_loop.before_loop
    async def before_expire(self):
        await self.bot.wait_until_ready()
