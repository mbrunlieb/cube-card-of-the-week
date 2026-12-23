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
"""

import asyncio
import re
import time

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

# One waiting player per line; this is also how the queue is read back.
ENTRY_RE = re.compile(r"<@(\d+)> · since <t:(\d+):R> · until <t:(\d+):t>")


class Panel:
    """One channel's panel post and its queue."""

    def __init__(self, message: discord.Message):
        self.message = message
        self.copy: discord.Message | None = None      # newest repost, if any
        self.buried = 0                               # messages since the newest one
        self.queue: dict[int, tuple[int, int]] = {}   # user id -> (since, until)
        self.lock = asyncio.Lock()
        self.last_ping = 0.0
        self.announcements: dict[int, discord.Message] = {}  # user id -> post

    @property
    def newest(self) -> discord.Message:
        return self.copy or self.message

    def load(self):
        text = self.message.embeds[0].description or ""
        self.queue = {int(u): (int(s), int(e)) for u, s, e in ENTRY_RE.findall(text)}

    def embed(self) -> discord.Embed:
        if self.queue:
            waiting = "\n".join(
                f"<@{u}> · since <t:{s}:R> · until <t:{e}:t>"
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
                "**🚪 Leave queue**: changed your mind\n"
                "**🔔 Notify me**: get pinged when someone wants a game "
                "(click again to turn off)\n\n"
                "When two people are waiting, I'll tag you both. "
                "`/lfg` does the same thing from any channel."
            ),
            inline=False,
        )
        return embed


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


class JoinView(discord.ui.View):
    """Single join button, for "X wants a game" posts and match posts."""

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

    def register(self):
        """Call from setup_hook: adds the buttons, commands and expiry timer."""
        self.bot.add_view(PanelView(self))
        self.bot.add_view(JoinView(self, "I'm in", "🎮"))
        self.bot.add_view(HoursView(self))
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
                        print(f"🎮  Found pickup panel in #{channel.name}")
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
        print("🎮  Reposted the pickup panel")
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

    async def _expire(self, panel: Panel) -> bool:
        now = time.time()
        expired = [u for u, (_, until) in panel.queue.items() if until <= now]
        for user_id in expired:
            del panel.queue[user_id]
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
            + f"🎮 <@{user_id}> is looking for a pickup game until <t:{until}:t>. Anyone in?",
            view=JoinView(self, "I'm in", "🎮"),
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
        text = "🎮 How long are you around?"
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
        try:
            async with panel.lock:
                reply = await self._join(panel, user_id, hours)
        except discord.HTTPException as exc:
            print(f"⚠️  Pickup join failed: {exc}")
            reply = "⚠️  I couldn't post in the pickup channel. Let an admin know."
        if from_picker:
            await interaction.edit_original_response(content=reply, view=None)
        else:
            await interaction.followup.send(reply, ephemeral=True)

    async def _join(self, panel: Panel, user_id: int, hours: float) -> str:
        await self._expire(panel)
        now = int(time.time())
        until = now + int(hours * 3600)
        opponent = next((u for u in panel.queue if u != user_id), None)

        if opponent:
            # Post first: if this fails, nobody loses their place in the queue.
            match = await panel.message.channel.send(
                content=(
                    f"⚔️ **Game on!** <@{opponent}> and <@{user_id}>, you're both looking "
                    "for a pickup game. Work out the details here, and have fun!\n"
                    "-# Fell through? Hit Requeue to get back in line."
                ),
                view=JoinView(self, "Requeue", "🔁"),
                allowed_mentions=discord.AllowedMentions(
                    everyone=False, roles=False,
                    users=[discord.Object(opponent), discord.Object(user_id)]),
            )
            for u in (opponent, user_id):
                panel.queue.pop(u, None)
                await self._close_announcement(
                    panel, u, f"✅ <@{u}> found a pickup game.")
            await self._refresh(panel)
            return f"⚔️ You're matched with <@{opponent}>! {match.jump_url}"

        if user_id in panel.queue:
            panel.queue[user_id] = (panel.queue[user_id][0], until)
            await self._refresh(panel)
            message = panel.announcements.get(user_id)
            if message:
                try:
                    await message.edit(
                        content=f"🎮 <@{user_id}> is looking for a pickup game "
                                f"until <t:{until}:t>. Anyone in?",
                        allowed_mentions=discord.AllowedMentions.none())
                except discord.HTTPException:
                    pass
            return f"You're already in the queue. You're now in until <t:{until}:t>."

        panel.queue[user_id] = (now, until)
        await self._refresh(panel)
        reply = (f"🎮 You're in the queue until <t:{until}:t>. "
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
            if was_in:
                await self._close_announcement(
                    panel, user_id,
                    f"🚪 <@{user_id}> is no longer looking for a pickup game.")
                await self._refresh(panel)
        await interaction.followup.send(
            "You've left the queue. 👋" if was_in else "You're not in the queue.",
            ephemeral=True)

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
