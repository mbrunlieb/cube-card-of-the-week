"""Runs the matchmaking flows against a fake Discord. Usage: python -m pytest tests/test_match_games.py"""

import asyncio
import json
import re
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

import match_games as mg

BOT_ID = 999


class FakeMessage:
    count = 1000

    def __init__(self, channel, content=None, embed=None, view=None, **_):
        FakeMessage.count += 1
        self.id, self.channel, self.content = FakeMessage.count, channel, content
        self.author = NS(id=BOT_ID)
        self.embeds = [embed] if embed else []
        self.created_at = discord.utils.utcnow()
        self.jump_url, self.pinned, self.deleted = f"<link {self.id}>", False, False
        self.show(view)

    def show(self, view):
        # to_components() is what really gets sent, so bad labels or sizes fail here.
        rows = view.to_components() if view else []
        self.components = [NS(children=[NS(**c) for c in row["components"]]) for row in rows]
        for row in rows:
            assert len(row["components"]) <= 5

    async def edit(self, content=None, embed=None, view=discord.utils.MISSING, **_):
        self.content = content if content is not None else self.content
        assert len(self.content or "") <= 2000
        if embed:
            self.embeds = [embed]
        if view is not discord.utils.MISSING:
            self.show(view)

    async def pin(self):
        self.pinned = True

    async def delete(self):
        self.deleted = True
        self.channel.messages.remove(self)

    @property
    def ids(self):
        return mg.MatchGames._button_ids(self)


class FakeChannel:
    def __init__(self, guild, id=1):
        self.id, self.guild, self.name, self.messages = id, guild, "matches", []

    async def send(self, content=None, **kw):
        assert len(content or "") <= 2000
        self.messages.append(FakeMessage(self, content, **kw))
        return self.messages[-1]

    def permissions_for(self, _):
        return discord.Permissions.all()

    async def pins(self):
        return [m for m in self.messages if m.pinned]

    async def history(self, limit):
        for m in list(reversed(self.messages))[:limit]:
            yield m

    async def archived_threads(self, limit):
        for t in ():
            yield t


class World:
    def __init__(self):
        self.guild = NS(roles=[], threads=[], me=NS(id=BOT_ID))
        self.channel = FakeChannel(self.guild)
        self.guild.text_channels = [self.channel]
        self.start()

    def start(self):
        self.bot = MagicMock()
        self.bot.user.id = BOT_ID
        self.bot.get_guild.return_value = self.guild
        self.games = mg.MatchGames(self.bot, 5)

    async def press(self, user, custom_id, values=None, channel_id=1):
        """Click something by custom_id, through the same pattern matching discord.py uses."""
        for cls in (mg.Action, mg.Menu):
            found = cls.__discord_ui_compiled_template__.fullmatch(custom_id)
            if found:
                break
        assert found, custom_id
        i = NS(user=NS(id=user, mention=f"<@{user}>", roles=[]), guild=self.guild,
               client=NS(match_games=self.games), channel=self.channel, channel_id=channel_id,
               data={"values": values or []}, replies=[])

        async def reply(content=None, view=None, file=None, **_):
            i.replies.append(FakeMessage(self.channel, content, view=view))
            i.replies[-1].file = file.fp.read().decode() if file else None
            assert len(content or "") <= 2000

        i.response = NS(send_message=reply, edit_message=reply, defer=AsyncMock(),
                        is_done=lambda: True)
        i.followup, i.edit_original_response = NS(send=reply), reply
        item = await cls.from_custom_id(i, NS(label="x"), found)
        await item.callback(i)
        assert not any("Something went wrong" in (r.content or "") for r in i.replies)
        return i.replies[-1] if i.replies else None


@pytest.fixture
def world(monkeypatch):
    monkeypatch.setattr(mg, "DECK_URL", "http://127.0.0.1:9")   # offline: use decks/

    async def make():
        w = World()
        w.games.recovered.set()
        await w.press(1, "mm:setup")
        return w
    return make


def run(coro):
    return asyncio.run(coro)


def test_full_flow(world):
    async def go():
        w = await world()
        panel = w.games.panels[1]
        q = await w.press(10, "mm:find")
        assert "mm:hours:2" in q.ids
        q = await w.press(10, "mm:hours:2")
        assert q.ids == ["mmenu:join:2", "mm:any:2"]
        r = await w.press(10, "mmenu:join:2", ["modern", "vintage"])
        assert "in the queue for **Vintage, Modern**" in r.content
        assert "Vintage, Modern" in panel.message.embeds[0].description
        post = w.channel.messages[-1]
        assert "mm:in:10" in post.ids
        await w.press(10, "mm:mic:on")
        assert "On mic" in post.content

        # No shared format: both wait.
        await w.press(11, "mmenu:join:1", ["standard"])
        assert list(panel.queue) == [10, 11]

        # Shared format: matched, and the other player stays.
        r = await w.press(12, "mmenu:join:1", ["modern", "legacy"])
        assert "matched with <@10> for **Modern**" in r.content
        assert list(panel.queue) == [11]
        match = w.channel.messages[-1]
        assert "Modern match!" in match.content and "On mic" in match.content
        assert post.ids == [] and "found a match" in post.content

        a = await w.press(10, "mm:roll:modern")
        b = await w.press(12, "mm:roll:modern")
        assert "Sideboard" in a.file
        name = lambda m: re.search(r"playing \*\*(.+?)\*\*", m.content)[1]
        assert name(a) != name(b)
        assert f"🎲 {name(a)}" in match.content and "rolled" in w.channel.messages[-1].content
        again = await w.press(10, "mm:roll:modern")
        assert name(again) not in (name(a), name(b))
        assert "rolled again" in w.channel.messages[-1].content

        menu = await w.press(12, "mm:list:modern")
        options = menu.components[0].children[0].options
        assert len(options) == 20
        count = len(w.channel.messages)
        r = await w.press(12, "mmenu:deck:modern", [options[4]["value"]])
        assert options[4]["value"] in r.content and r.file
        assert options[4]["value"] not in match.content.split("Need a deck")[0]
        assert "Picked a deck" in match.content and len(w.channel.messages) == count
        await w.press(10, "mm:own")
        assert "👍 Has a deck" in match.content
        r = await w.press(12, "mmenu:deck:modern", ["Gone"])
        assert "isn't on the list" in r.content
    run(go())


def test_im_in(world):
    async def go():
        w = await world()
        await w.press(10, "mm:any:4")
        assert "Any format" in w.games.panels[1].message.embeds[0].description
        r = await w.press(10, "mm:in:10")
        assert "your own post" in r.content
        r = await w.press(11, "mm:in:10")
        assert r.ids == ["mmenu:accept:10"]
        r = await w.press(11, "mmenu:accept:10", ["old-school"])
        assert "for **Old School**" in r.content
        r = await w.press(12, "mm:in:10")
        assert "isn't waiting" in r.content and "mm:hours:1" in r.ids
        await w.press(13, "mmenu:join:1", ["legacy"])
        r = await w.press(12, "mm:in:13")   # one format: straight in
        assert "for **Legacy**" in r.content
    run(go())


def test_two_people_at_once(world):
    async def go():
        w = await world()
        await w.press(10, "mmenu:join:1", ["modern"])
        await asyncio.gather(*(w.press(u, "mmenu:join:1", ["modern"]) for u in (11, 12)))
        assert len(w.games.panels[1].queue) == 1
        assert sum("match!" in (m.content or "") for m in w.channel.messages) == 1
    run(go())


def test_restart_and_expiry(world):
    async def go():
        w = await world()
        await w.press(10, "mmenu:join:2", ["premodern", "middle-school"])
        await w.press(10, "mm:mic:off")
        await w.press(11, "mm:any:1")       # matches 10
        await w.press(10, "mmenu:join:2", ["premodern", "middle-school"])
        await w.press(10, "mm:mic:off")
        await w.press(13, "mmenu:join:1", ["modern"])
        before = {u: vars(e) for u, e in w.games.panels[1].queue.items()}
        post13 = w.channel.messages[-1]
        w.start()
        waiting = asyncio.create_task(w.press(12, "mm:leave"))   # clicked before recovery
        await asyncio.sleep(0)
        await w.games.recover()
        assert "not in the queue" in (await waiting).content
        panel = w.games.panels[1]
        assert {u: vars(e) for u, e in panel.queue.items()} == before
        assert set(panel.announcements) == {10, 13}
        # Old match post still gives decks after a restart.
        assert (await w.press(11, "mm:roll:premodern")).file
        panel.queue[13].until = 0
        assert await w.games._expire(panel)
        assert "no longer waiting" in post13.content and post13.ids == []
        await w.press(10, "mm:leave")
        assert not panel.queue
    run(go())


def test_private_deck_outside_a_match(world):
    async def go():
        w = await world()
        count = len(w.channel.messages)
        for fmt in mg.FORMATS:
            r = await w.press(50, f"mm:roll:{fmt}")
            assert r.file or "moxfield.com/decks/" in r.content
            menu = await w.press(50, f"mm:list:{fmt}")
            for option in menu.components[0].children[0].options:
                r = await w.press(50, f"mmenu:deck:{fmt}", [option["value"]])
                assert r.file or "moxfield.com/decks/" in r.content
        assert len(w.channel.messages) == count
    run(go())


def test_reposts_buried_panel(world, monkeypatch):
    async def go():
        monkeypatch.setattr(mg, "BUMP_EVERY", 0)
        w = await world()
        panel = w.games.panels[1]
        for _ in range(mg.BUMP_AFTER):
            await w.games.count_message(NS(channel=w.channel, author=NS(id=3), embeds=[]))
        await w.games._bump(panel)
        assert panel.copy is w.channel.messages[-1] and panel.buried == 0
    run(go())


def test_registers_with_discord():
    """The real library accepts the commands and routes a click to us."""
    async def go():
        from discord.ext import commands
        bot = commands.Bot(command_prefix="!", intents=discord.Intents.default())
        games = mg.MatchGames(bot, 5)
        games.expire_loop = MagicMock()
        games.register()
        names = {c.name for c in bot.tree.get_commands(guild=discord.Object(5))}
        assert names == {"match", "deck", "match-setup"}
        for command in bot.tree.get_commands(guild=discord.Object(5)):
            json.dumps(command.to_dict(bot.tree))
        store = bot._connection._view_store
        assert {c for c in store._dynamic_items.values()} == {mg.Action, mg.Menu}
    run(go())
