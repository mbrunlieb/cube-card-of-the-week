"""
pickup_games.py — "Looking to play right now" queue for the cube bot.

Loaded by cube_scheduler_bot.py (it is not run on its own).

  /pickup-setup   (admin) posts the pickup panel in the channel you run it in
  /lfg [hours]    joins the queue from any channel

Each channel with a panel has its own queue. When two people are waiting, the
bot tags both in a new message and takes them out of the queue.

The queue is stored in the panel post itself, so it survives restarts. On
startup the bot finds its panels by looking at pinned messages, so keep the
panel pinned.

When chat buries the panel, the bot posts a live copy at the bottom and removes
the previous copy. The pinned original stays where it is.

After joining, players can say whether they want to play on or off mic. It's shown
to others but never blocks a match.

They are also privately offered a random Roto deck. Decks are read
live from the Decklists tab of the Roto tracker sheet, which must stay viewable
by anyone with the link. Set ROTO_SHEET_ID in Railway to turn this on. Keep the ID
out of this file: the repo is public and anyone with the link can edit the sheet.
"""

import asyncio
import csv
import io
import os
import random
import re
import time

import aiohttp
import discord
from discord import app_commands
from discord.ext import tasks

DEFAULT_HOURS = 2
HOUR_CHOICES  = (1, 2, 4, 8)   # offered by the "Looking to play" button
PING_COOLDOWN = 60 * 60          # seconds between pings of the notify role
BUMP_AFTER    = 10               # repost once this many messages bury the panel...
BUMP_EVERY    = 60 * 60          # ...but at most once per this many seconds
ROLE_NAME     = "Pickup Games"
PANEL_TITLE   = "🔮  Pickup Games"

# The Decklists tab of the Roto tracker: one deck per column, owner in the top row.
DECK_SHEET_ID  = os.environ.get("ROTO_SHEET_ID", "").strip()   # blank = no deck rolls
DECK_SHEET_GID = "1902819900"
DECK_HOLD      = 2 * 60 * 60     # don't give out a deck someone else rolled this recently

# Mic choices, as shown on the panel, in posts and on the buttons.
MIC = {"on": ("🎙️", "On mic"), "off": ("🔇", "Off mic")}

# One waiting player per line; this is also how the queue is read back.
ENTRY_RE = re.compile(r"<@(\d+)> · since <t:(\d+):R> · until <t:(\d+):t>(?: · (🎙️|🔇))?")


def mic_text(choice: str | None) -> str:
    return " · {} {}".format(*MIC[choice]) if choice else ""


def looking_text(user_id: int, until: int, mic: str | None = None) -> str:
    return (f"🔮 <@{user_id}> is looking for a pickup game until <t:{until}:t>"
            f"{mic_text(mic)}. Anyone in?")


class Match:
    """A "Game on!" post, kept so players can still set their mic choice on it."""

    def __init__(self, players: tuple[int, int], mic: dict[int, str]):
        self.players = players
        self.mic = mic
        self.message: discord.Message | None = None

    def text(self) -> str:
        first, second = self.players
        mics = "".join(f"\n<@{u}>{mic_text(self.mic[u])}"
                       for u in self.players if u in self.mic)
        return (f"⚔️ **Game on!** <@{first}> and <@{second}>, you're both looking "
                f"for a pickup game. Work out the details here, and have fun!{mics}\n"
                "-# Fell through? Hit Requeue to get back in line.")


class Panel:
    """One channel's panel post and its queue."""

    def __init__(self, message: discord.Message):
        self.message = message
        self.copy: discord.Message | None = None      # newest repost, if any
        self.buried = 0                               # messages since the newest one
        self.queue: dict[int, tuple[int, int]] = {}   # user id -> (since, until)
        self.mic: dict[int, str] = {}                 # user id -> "on" or "off"
        self.lock = asyncio.Lock()
        self.last_ping = 0.0
        self.announcements: dict[int, discord.Message] = {}  # user id -> post

    @property
    def newest(self) -> discord.Message:
        return self.copy or self.message

    def load(self):
        text = self.message.embeds[0].description or ""
        self.queue, self.mic = {}, {}
        for user, since, until, icon in ENTRY_RE.findall(text):
            self.queue[int(user)] = (int(since), int(until))
            for choice, (emoji, _) in MIC.items():
                if icon == emoji:
                    self.mic[int(user)] = choice

    def embed(self) -> discord.Embed:
        if self.queue:
            waiting = "\n".join(
                f"<@{u}> · since <t:{s}:R> · until <t:{e}:t>{mic_text(self.mic.get(u))}"
                for u, (s, e) in self.queue.items()
            )
        else:
            waiting = "*Nobody's waiting right now.*"
        embed = discord.Embed(
            title=PANEL_TITLE,
            description=f"**Looking to play right now**\n{waiting}",
            color=discord.Color.green() if self.queue else discord.Color.dark_grey(),
        )
        embed.add_field(
            name="How it works",
            value=(
                "**🔮 Looking to play**: join and pick how long you're around\n"
                "**🚪 Leave queue**: gotta go\n"
                "**🔔 Notify me**: get pinged when someone wants a game "
                "(click again to turn off)\n\n"
                "When two people are waiting, I'll tag you both. "
                "`/lfg` does the same thing from any channel."
            ),
            inline=False,
        )
        return embed


# ── Roto decks ────────────────────────────────────────────────────────────────

def clean_card(text: str) -> str:
    """'1x Entomb (DMR) 82' -> '1 Entomb', 'Mox Pearl' -> '1 Mox Pearl'."""
    text = re.sub(r"\s+\([A-Z0-9]{2,6}\)(\s+\S+)?$", "", text.strip())
    match = re.match(r"(\d+)\s*x?\s+(.+)", text)
    return f"{match[1]} {match[2]}" if match else f"1 {text}"


def parse_decks(text: str) -> list[tuple[str, list[str], list[str]]]:
    """Read the Decklists tab (as CSV) into (owner, mainboard, sideboard)."""
    rows = list(csv.reader(io.StringIO(text)))
    if not rows:
        return []
    labels = [row[0].strip().lower() if row else "" for row in rows]
    split = next((i for i, x in enumerate(labels) if x.startswith("sideboard")), len(rows))
    decks = []
    for col, owner in enumerate(rows[0]):
        if col == 0 or not owner.strip():
            continue
        main, side = (
            [clean_card(row[col]) for row in part
             if col < len(row) and row[col].strip()
             and row[col].strip().lower().rstrip(":") not in ("sideboard", "maindeck")]
            for part in (rows[1:split], rows[split:])
        )
        if main:
            decks.append((owner.strip(), main, side))
    return decks


def deck_file(owner: str, main: list[str], side: list[str]) -> discord.File:
    text = "\n".join(main) + ("\n\nSideboard\n" + "\n".join(side) if side else "") + "\n"
    name = re.sub(r"\W+", "_", owner).strip("_") or "roto"
    return discord.File(io.BytesIO(text.encode("utf-8")), filename=f"{name}_deck.txt")


# ── Buttons ───────────────────────────────────────────────────────────────────
# Fixed custom_ids + timeout=None, so buttons on old posts survive restarts.

class PanelView(discord.ui.View):
    def __init__(self, games: "PickupGames"):
        super().__init__(timeout=None)
        self.games = games

    @discord.ui.button(label="Looking to play", emoji="🔮",
                       style=discord.ButtonStyle.success, custom_id="pickup_pick")
    async def pick(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.games.handle_pick(interaction)

    @discord.ui.button(label="Leave queue", emoji="🚪",
                       style=discord.ButtonStyle.secondary, custom_id="pickup_leave")
    async def leave(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.games.handle_leave(interaction)

    @discord.ui.button(label="Notify me", emoji="🔔",
                       style=discord.ButtonStyle.primary, custom_id="pickup_notify")
    async def notify(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.games.handle_notify(interaction)


class RollButton(discord.ui.Button):
    def __init__(self, label: str = "Roll for a Roto deck"):
        super().__init__(label=label, emoji="🎲", style=discord.ButtonStyle.primary,
                         custom_id="pickup_roll")

    async def callback(self, interaction: discord.Interaction):
        await self.view.games.handle_roll(interaction)


class RollView(discord.ui.View):
    def __init__(self, games: "PickupGames", label: str = "Roll for a Roto deck"):
        super().__init__(timeout=None)
        self.games = games
        self.add_item(RollButton(label))


class MicButton(discord.ui.Button):
    def __init__(self, choice: str, selected: bool = False):
        emoji, label = MIC[choice]
        super().__init__(label=label, emoji=emoji, custom_id=f"pickup_mic_{choice}",
                         style=discord.ButtonStyle.success if selected
                         else discord.ButtonStyle.secondary)
        self.choice = choice

    async def callback(self, interaction: discord.Interaction):
        await self.view.games.handle_mic(interaction, self.choice)


class ConfirmView(discord.ui.View):
    """Buttons on the private "you're in the queue" / "you're matched" reply."""

    def __init__(self, games: "PickupGames", mic: str | None = None):
        super().__init__(timeout=None)
        self.games = games
        for choice in MIC:
            self.add_item(MicButton(choice, selected=choice == mic))
        if DECK_SHEET_ID:
            self.add_item(RollButton())


class JoinView(discord.ui.View):
    """Join button, for "X wants a game" posts and match posts."""

    def __init__(self, games: "PickupGames", label: str, emoji: str):
        super().__init__(timeout=None)
        self.games = games
        self.join.label = label
        self.join.emoji = emoji

    @discord.ui.button(style=discord.ButtonStyle.success, custom_id="pickup_join")
    async def join(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.games.handle_join(interaction)


class HoursButton(discord.ui.Button):
    def __init__(self, hours: int):
        super().__init__(label=f"{hours} hour{'s' if hours != 1 else ''}",
                         style=discord.ButtonStyle.primary,
                         custom_id=f"pickup_hours_{hours}")
        self.hours = hours

    async def callback(self, interaction: discord.Interaction):
        await self.view.games.handle_join(interaction, self.hours, from_picker=True)


class HoursView(discord.ui.View):
    """The private "how long are you around?" question."""

    def __init__(self, games: "PickupGames"):
        super().__init__(timeout=None)
        self.games = games
        for hours in HOUR_CHOICES:
            self.add_item(HoursButton(hours))


# ── Queue logic ───────────────────────────────────────────────────────────────

class PickupGames:

    def __init__(self, bot: discord.Client, guild_id: int):
        self.bot = bot
        self.guild_id = guild_id
        self.panels: dict[int, Panel] = {}   # channel id -> Panel
        self.recovered = False
        self.decks: list = []                             # last good read of the sheet
        self.rolls: dict[int, tuple[str, float]] = {}     # user id -> (owner, when)
        self.matches: dict[int, Match] = {}               # user id -> latest match

    def register(self):
        """Call from setup_hook: adds the buttons, commands and expiry timer."""
        self.bot.add_view(PanelView(self))
        self.bot.add_view(JoinView(self, "I'm in", "🔮"))
        self.bot.add_view(HoursView(self))
        self.bot.add_view(RollView(self))
        self.bot.add_view(ConfirmView(self))
        guild = discord.Object(id=self.guild_id)

        @self.bot.tree.command(name="lfg", guild=guild,
                               description="I'm looking to play a pickup game right now")
        @app_commands.describe(
            hours=f"How long you're available, in hours (default {DEFAULT_HOURS})")
        async def lfg(interaction: discord.Interaction,
                      hours: app_commands.Range[float, 0.5, 12.0] = float(DEFAULT_HOURS)):
            await self.handle_join(interaction, hours)

        @self.bot.tree.command(name="pickup-setup", guild=guild,
                               description="Post the pickup games panel in this channel (admin)")
        @app_commands.default_permissions(administrator=True)
        @app_commands.checks.has_permissions(administrator=True)
        async def pickup_setup(interaction: discord.Interaction):
            await self.handle_setup(interaction)

        self.bot.add_listener(self.count_message, "on_message")
        self.expire_loop.start()

    # ── Finding panels ────────────────────────────────────────────────────────

    def _is_panel(self, message) -> bool:
        # Recognized by its Notify button, so titles and emoji are safe to edit.
        return bool(
            message and message.author.id == self.bot.user.id and message.embeds
            and any(getattr(button, "custom_id", None) == "pickup_notify"
                    for row in message.components
                    for button in getattr(row, "children", []))
        )

    def _adopt(self, message: discord.Message) -> Panel:
        panel = Panel(message)
        panel.load()
        self.panels[message.channel.id] = panel
        return panel

    async def recover(self):
        """Call from on_ready: find pinned panels again after a restart."""
        if DECK_SHEET_ID:
            print(f"🎲  Roto decks loaded: {len(await self._load_decks())}")
        else:
            print("ℹ️  ROTO_SHEET_ID isn't set, so deck rolls are off.")
        guild = self.bot.get_guild(self.guild_id)
        if not guild:
            return
        # Quiet threads get auto-archived and drop out of guild.threads.
        archived = []
        for channel in guild.text_channels:
            try:
                archived += [t async for t in channel.archived_threads(limit=50)]
            except discord.HTTPException:
                pass   # no access to this channel
        for channel in [*guild.text_channels, *guild.threads, *archived]:
            if channel.id in self.panels:
                continue
            perms = channel.permissions_for(guild.me)
            if not (perms.view_channel and perms.read_message_history):
                continue
            try:
                for message in await channel.pins():
                    if self._is_panel(message) and channel.id not in self.panels:
                        panel = self._adopt(message)
                        print(f"🔮  Found pickup panel in #{channel.name}")
                        await self._find_copy(panel)
                        print(f"    {panel.buried} messages below it")
                        if not getattr(channel, "archived", False):
                            async with panel.lock:   # apply any new text or buttons
                                await self._refresh(panel)
            except Exception as exc:   # one bad channel shouldn't stop the search
                print(f"⚠️  Could not read pins in #{channel.name}: {exc}")
        self.recovered = True
        if not self.panels:
            print("ℹ️  No pinned pickup panel found. Pin it, or run /pickup-setup.")

    async def _find_copy(self, panel: Panel):
        """After a restart, find the latest repost and how buried it is."""
        seen, buried = 0, None
        async for message in panel.message.channel.history(limit=200):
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

    def _panel_for(self, interaction: discord.Interaction) -> Panel | None:
        """This channel's panel, else the only panel this member can see."""
        panel = self.panels.get(interaction.channel_id)
        if panel:
            return panel
        # Clicked before recover() found it. A repost isn't the pinned original, so
        # only trust an unpinned one if recover() has finished without a match.
        if self._is_panel(interaction.message) and (
                interaction.message.pinned or self.recovered):
            return self._adopt(interaction.message)
        visible = [
            p for p in self.panels.values()
            if p.message.channel.permissions_for(interaction.user).view_channel
        ]
        return visible[0] if len(visible) == 1 else None

    async def _no_panel(self, interaction: discord.Interaction):
        text = (
            "There's more than one pickup queue, so use `/lfg` in the channel you want."
            if len(self.panels) > 1 else
            "Pickup games aren't set up yet. An admin can run `/pickup-setup` "
            "in the channel where they should live."
        )
        await interaction.followup.send(text, ephemeral=True)

    # ── Shared helpers (call with panel.lock held) ────────────────────────────

    async def _refresh(self, panel: Panel):
        try:
            try:
                await panel.message.edit(embed=panel.embed(), view=PanelView(self))
            except discord.HTTPException as exc:
                if exc.code != 50083:   # 50083 = thread is archived
                    raise
                await panel.message.channel.edit(archived=False)
                await panel.message.edit(embed=panel.embed(), view=PanelView(self))
        except discord.NotFound:
            self.panels.pop(panel.message.channel.id, None)
            print("⚠️  Pickup panel was deleted; run /pickup-setup to post a new one.")
        except discord.HTTPException as exc:
            print(f"⚠️  Could not update pickup panel: {exc}")
        if panel.copy:
            try:
                await panel.copy.edit(embed=panel.embed(), view=PanelView(self))
            except discord.NotFound:
                panel.copy = None
            except discord.HTTPException as exc:
                print(f"⚠️  Could not update pickup panel copy: {exc}")

    @staticmethod
    async def _delete(message: discord.Message):
        try:
            await message.delete()
        except discord.HTTPException:
            pass

    async def _bump(self, panel: Panel):
        """Post a fresh copy at the bottom if chat has buried the panel."""
        if (panel.buried < BUMP_AFTER
                or time.time() - panel.newest.created_at.timestamp() < BUMP_EVERY):
            return
        panel.buried = 0
        old = panel.copy
        panel.copy = await panel.message.channel.send(
            embed=panel.embed(), view=PanelView(self), silent=True)
        print("🔮  Reposted the pickup panel")
        if old:
            await self._delete(old)

    async def count_message(self, message: discord.Message):
        panel = self.panels.get(message.channel.id)
        if panel and not self._is_panel(message):
            panel.buried += 1

    async def _close_announcement(self, panel: Panel, user_id: int, text: str):
        """Retire a "X wants a game" post so it doesn't look current."""
        message = panel.announcements.pop(user_id, None)
        if message:
            try:
                await message.edit(content=text, view=None,
                                   allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException:
                pass

    async def _update_announcement(self, panel: Panel, user_id: int):
        """Bring a "X wants a game" post in line with their time and mic choice."""
        message = panel.announcements.get(user_id)
        if message:
            try:
                await message.edit(
                    content=looking_text(user_id, panel.queue[user_id][1],
                                         panel.mic.get(user_id)),
                    allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException:
                pass

    async def _expire(self, panel: Panel) -> bool:
        now = time.time()
        expired = [u for u, (_, until) in panel.queue.items() if until <= now]
        for user_id in expired:
            del panel.queue[user_id]
            panel.mic.pop(user_id, None)
            await self._close_announcement(
                panel, user_id, f"⌛ <@{user_id}> is no longer waiting for a pickup game.")
        return bool(expired)

    async def _announce(self, panel: Panel, user_id: int, until: int) -> bool:
        """Post that someone wants a game. Returns True if the role was pinged."""
        channel = panel.message.channel
        role = discord.utils.get(channel.guild.roles, name=ROLE_NAME)
        ping = bool(role and role.members
                    and time.time() - panel.last_ping >= PING_COOLDOWN)
        message = await channel.send(
            content=(f"{role.mention} " if ping else "")
            + looking_text(user_id, until, panel.mic.get(user_id)),
            view=JoinView(self, "I'm in", "🔮"),
            allowed_mentions=discord.AllowedMentions(
                everyone=False, users=False, roles=[role] if ping else False),
        )
        panel.announcements[user_id] = message
        if ping:
            panel.last_ping = time.time()
        return ping

    # ── Actions ───────────────────────────────────────────────────────────────

    async def handle_pick(self, interaction: discord.Interaction):
        """Panel button: ask how long, unless there's already someone to play."""
        panel = self._panel_for(interaction)
        user_id, now = interaction.user.id, time.time()
        if not panel or any(u != user_id and until > now
                            for u, (_, until) in panel.queue.items()):
            await self.handle_join(interaction)
            return
        text = "🔮 How long are you around?"
        if user_id in panel.queue:
            text = (f"You're already in the queue until <t:{panel.queue[user_id][1]}:t>. "
                    "Want to change how long you're around?")
        await interaction.response.send_message(text, view=HoursView(self), ephemeral=True)

    async def handle_join(self, interaction: discord.Interaction,
                          hours: float = DEFAULT_HOURS, from_picker: bool = False):
        if from_picker:
            await interaction.response.defer()   # the reply replaces the question
        else:
            await interaction.response.defer(ephemeral=True, thinking=True)
        panel = self._panel_for(interaction)
        if not panel:
            await self._no_panel(interaction)
            return
        user_id = interaction.user.id
        view = None
        try:
            async with panel.lock:
                reply = await self._join(panel, user_id, hours)
                view = ConfirmView(self, panel.mic.get(user_id))
            reply += "\n\n🎙️ **On mic or off?** Tap one below to let people know."
            if DECK_SHEET_ID:
                reply += ("\n\n🎲 **Want to play a random Roto deck?** Roll below, "
                          "and I'll post what you got in the pickup channel.")
        except discord.HTTPException as exc:
            print(f"⚠️  Pickup join failed: {exc}")
            reply = "⚠️  I couldn't post in the pickup channel. Let an admin know."
        if from_picker:
            await interaction.edit_original_response(content=reply, view=view)
        else:
            await interaction.followup.send(
                reply, ephemeral=True, **({"view": view} if view else {}))

    async def _join(self, panel: Panel, user_id: int, hours: float) -> str:
        await self._expire(panel)
        now = int(time.time())
        until = now + int(hours * 3600)
        opponent = next((u for u in panel.queue if u != user_id), None)

        if opponent:
            view = JoinView(self, "Requeue", "🔁")
            if DECK_SHEET_ID:
                view.add_item(RollButton())
            players = (opponent, user_id)
            match = Match(players, {u: panel.mic[u] for u in players if u in panel.mic})
            # Post first: if this fails, nobody loses their place in the queue.
            match.message = await panel.message.channel.send(
                content=match.text(),
                view=view,
                allowed_mentions=discord.AllowedMentions(
                    everyone=False, roles=False,
                    users=[discord.Object(opponent), discord.Object(user_id)]),
            )
            for u in (opponent, user_id):
                panel.queue.pop(u, None)
                panel.mic.pop(u, None)
                self.matches[u] = match
                await self._close_announcement(
                    panel, u, f"✅ <@{u}> found a pickup game.")
            await self._refresh(panel)
            return f"⚔️ You're matched with <@{opponent}>! {match.message.jump_url}"

        if user_id in panel.queue:
            panel.queue[user_id] = (panel.queue[user_id][0], until)
            await self._refresh(panel)
            await self._update_announcement(panel, user_id)
            return f"You're already in the queue. You're now in until <t:{until}:t>."

        panel.queue[user_id] = (now, until)
        await self._refresh(panel)
        reply = (f"🔮 You're in the queue until <t:{until}:t>. "
                 f"I'll tag you when someone else wants to play. {panel.newest.jump_url}")
        try:
            if await self._announce(panel, user_id, until):
                reply += "\nI've pinged everyone who asked to be notified."
        except discord.HTTPException as exc:
            print(f"⚠️  Could not announce pickup game: {exc}")
        return reply

    async def handle_leave(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        panel = self._panel_for(interaction)
        if not panel:
            await self._no_panel(interaction)
            return
        user_id = interaction.user.id
        async with panel.lock:
            was_in = panel.queue.pop(user_id, None)
            panel.mic.pop(user_id, None)
            if was_in:
                await self._close_announcement(
                    panel, user_id,
                    f"🚪 <@{user_id}> is no longer looking for a pickup game.")
                await self._refresh(panel)
        await interaction.followup.send(
            "You've left the queue. 👋" if was_in else "You're not in the queue.",
            ephemeral=True)

    async def handle_mic(self, interaction: discord.Interaction, choice: str):
        """Set on/off mic. Tapping the current choice again clears it."""
        await interaction.response.defer()
        panel = self._panel_for(interaction)
        user_id = interaction.user.id
        if not panel:
            await self._no_panel(interaction)
            return
        async with panel.lock:
            match = self.matches.get(user_id)
            queued = user_id in panel.queue
            if not queued and not match:
                await interaction.followup.send(
                    "You're not in the queue right now, so there's nothing to update.",
                    ephemeral=True)
                return
            mics = panel.mic if queued else match.mic
            if mics.get(user_id) == choice:
                del mics[user_id]
            else:
                mics[user_id] = choice
            selected = mics.get(user_id)
            if queued:
                await self._refresh(panel)
                await self._update_announcement(panel, user_id)
            else:
                try:
                    await match.message.edit(
                        content=match.text(),
                        allowed_mentions=discord.AllowedMentions.none())
                except discord.HTTPException as exc:
                    print(f"⚠️  Could not update match post: {exc}")
        await interaction.edit_original_response(view=ConfirmView(self, selected))

    async def _load_decks(self) -> list:
        """Read the sheet fresh so deck edits show up; fall back to the last copy."""
        url = (f"https://docs.google.com/spreadsheets/d/{DECK_SHEET_ID}"
               f"/export?format=csv&gid={DECK_SHEET_GID}")
        try:
            timeout = aiohttp.ClientTimeout(total=15)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(url) as response:
                    response.raise_for_status()
                    if "csv" not in response.headers.get("Content-Type", ""):
                        raise ValueError("got a web page, so the sheet may not be shared")
                    decks = parse_decks(await response.text(encoding="utf-8"))
            if decks:
                self.decks = decks
        except Exception as exc:
            print(f"⚠️  Could not read Roto decks: {exc!r}")
        return self.decks

    async def handle_roll(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        decks = await self._load_decks()
        if not decks:
            await interaction.followup.send(
                "⚠️  I couldn't read the Roto decklists. Try again in a minute.",
                ephemeral=True)
            return
        # Skip decks other people just rolled, so opponents don't get the same one.
        cutoff = time.time() - DECK_HOLD
        taken = {owner for user, (owner, when) in self.rolls.items()
                 if user != interaction.user.id and when > cutoff}
        numbers = [i for i, deck in enumerate(decks) if deck[0] not in taken]
        pick = random.choice(numbers or range(len(decks)))
        owner, main, side = decks[pick]
        rerolled = self.rolls.get(interaction.user.id, ("", 0))[1] > cutoff
        self.rolls[interaction.user.id] = (owner, time.time())

        # "Tim (NCR)" -> "Tim's deck (NCR)"
        name, _, team = owner.partition(" (")
        title = discord.utils.escape_markdown(f"{name}'s deck" + (f" ({team}" if team else ""))
        text = (f"🎲 You rolled **{pick + 1}** (out of {len(decks)}). "
                f"You'll be playing **{title}**!")

        # Share the result publicly; the decklist file stays private.
        panel = self._panel_for(interaction)
        if panel:
            try:
                result = (f"rolled again and got **{pick + 1}**. Now playing **{title}**!"
                          if rerolled else
                          f"rolled **{pick + 1}** and will be playing **{title}**!")
                await panel.message.channel.send(
                    f"🎲 {interaction.user.mention} {result}",
                    allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException as exc:
                print(f"⚠️  Could not post deck roll: {exc}")
        options = dict(view=RollView(self, "Roll again"), ephemeral=True,
                       allowed_mentions=discord.AllowedMentions.none())
        try:
            await interaction.followup.send(
                text, file=deck_file(owner, main, side), **options)
        except discord.HTTPException as exc:
            print(f"⚠️  Could not attach decklist: {exc}")
            await interaction.followup.send(
                f"{text}\nI couldn't attach the list, but it's in the Decklists tab: "
                f"<https://docs.google.com/spreadsheets/d/{DECK_SHEET_ID}/edit"
                f"#gid={DECK_SHEET_GID}>", **options)

    async def handle_notify(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        guild, member = interaction.guild, interaction.user
        try:
            role = discord.utils.get(guild.roles, name=ROLE_NAME)
            if not role:
                role = await guild.create_role(
                    name=ROLE_NAME, mentionable=True,
                    reason="Auto-created for pickup game notifications")
            if role in member.roles:
                await member.remove_roles(role)
                text = "🔕 Notifications off."
            else:
                await member.add_roles(role)
                text = "🔔 You'll be pinged when someone's looking for a pickup game."
        except discord.Forbidden:
            text = (f"⚠️  I can't manage the **{ROLE_NAME}** role. An admin needs to give "
                    "me Manage Roles and keep my role above it.")
        await interaction.followup.send(text, ephemeral=True)

    async def handle_setup(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        channel = interaction.channel
        perms = channel.permissions_for(interaction.guild.me)
        in_thread = isinstance(channel, discord.Thread)
        can_send = perms.send_messages_in_threads if in_thread else perms.send_messages
        missing = [name for ok, name in (
            (perms.view_channel, "View Channel"),
            (can_send, "Send Messages in Threads" if in_thread else "Send Messages"),
            (perms.embed_links, "Embed Links"),
            (perms.read_message_history, "Read Message History"),
        ) if not ok]
        if missing:
            await interaction.followup.send(
                f"❌  I'm missing permissions in this channel: {', '.join(missing)}.",
                ephemeral=True)
            return

        old = self.panels.get(channel.id)
        async with (old.lock if old else asyncio.Lock()):
            embed = discord.Embed(title=PANEL_TITLE)
            message = await channel.send(embed=embed, view=PanelView(self))
            panel = Panel(message)
            if old:   # reposting: keep whoever is waiting
                panel.queue = old.queue
                panel.mic = old.mic
                panel.announcements = old.announcements
                panel.last_ping = old.last_ping
            self.panels[channel.id] = panel
            await self._refresh(panel)
            if old:
                await self._delete(old.message)
                if old.copy:
                    await self._delete(old.copy)

        text = "✅  Pickup panel posted."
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
                print(f"⚠️  Pickup expiry failed: {exc}")

    @expire_loop.before_loop
    async def before_expire(self):
        await self.bot.wait_until_ready()
