import asyncio
import logging
import os
import random
import re
from datetime import date

import aiohttp
from aiohttp import web as webserver
import discord
import emoji as emoji_lib
from openai import AsyncOpenAI
from discord import app_commands
from discord.ext import tasks
from dotenv import load_dotenv

import quiz
from filter import contains_slur, load_patterns

load_dotenv()
logging.basicConfig(level=logging.INFO)

LOG_CHANNEL_ID = int(os.getenv("LOG_CHANNEL_ID") or 0)
PATTERNS = load_patterns()
# Set AI_PROVIDER in .env to "groq" or "meta"
PROVIDERS = {
    "groq": ("GROQ_API_KEY", "https://api.groq.com/openai/v1",
             "openai/gpt-oss-20b", "low"),
    "meta": ("MODEL_API_KEY", "https://api.meta.ai/v1",
             "muse-ember-1.1", "minimal"),
}
KEY_NAME, BASE_URL, MODEL, EFFORT = PROVIDERS[os.getenv("AI_PROVIDER") or "groq"]
ai = AsyncOpenAI(api_key=os.environ[KEY_NAME], base_url=BASE_URL)
SYSTEM = ("You are Frontiers, a friendly Discord assistant. Answer briefly and "
          "clearly. Never repeat slurs or hateful language.")
SAFE = discord.AllowedMentions.none()  # the bot can never ping @everyone


# Conversation memory, kept separately for each user in each channel
memory = {}
MAX_MEMORY = 10  # last 5 questions and answers


@tasks.loop(hours=5)
async def clear_memory():
    memory.clear()
    logging.info("Conversation memory cleared")


class Frontiers(discord.Client):
    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = True
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self):
        # Render web services must answer on a port (only runs when PORT is set)
        if os.getenv("PORT"):
            app = webserver.Application()

            async def home(request):
                return webserver.Response(text="Frontiers is running")

            app.router.add_get("/", home)
            runner = webserver.AppRunner(app)
            await runner.setup()
            await webserver.TCPSite(runner, "0.0.0.0", int(os.environ["PORT"])).start()
        await self.tree.sync()
        clear_memory.start()
        quiz.hourly.start()


client = Frontiers()


async def ask_ai(question, key, guild):
    history = memory.get(key, [])
    try:
        # Groq can search the web; the model decides when it needs to
        extra = {}
        if BASE_URL.startswith("https://api.groq.com"):
            extra = {"tools": [{"type": "browser_search"}], "tool_choice": "auto"}
        system = (f"{SYSTEM} Today is {date.today()}. Search the web for recent "
                  "or changing facts if you can.")
        system += (" When asked for a link, search the web and give the full URL "
                   "starting with https://, at most 3 links. Only share URLs you "
                   "found in search results, never guessed ones. If you can't find "
                   "one, say so. No links to adult, pirated, scam or malware sites.")
        # Tell the AI who is in the server
        members = guild.members if guild else []
        names = [m.display_name for m in members
                 if not m.bot and not contains_slur(m.display_name, PATTERNS)]
        system += (" You can see this server's member list, and you may share it "
                   "when asked. Members: " + ", ".join(names[:100]) +
                   ". For fun questions like who's coolest, playfully pick one. "
                   "Never insult anyone.")
        logging.info("Server %s: sending %s names (%s members in total)",
                     guild, len(names), guild.member_count if guild else 0)
        reply = await ai.chat.completions.create(
            model=MODEL,
            max_completion_tokens=2048,
            reasoning_effort=EFFORT,
            messages=[{"role": "system", "content": system},
                      *history,
                      {"role": "user", "content": question[:1500]}],
            **extra,
        )
        text = reply.choices[0].message.content or ""
        text = re.sub("【[^】]*】", "", text)  # remove search reference marks
    except Exception:
        logging.exception("AI request failed")
        return "My master Kiieetthh doesnt allowed me to answers question right now"
    if not text or contains_slur(text, PATTERNS):
        return "Sorry, I can't answer that one."
    text = text[:1900]  # Discord's limit is 2000 characters
    memory[key] = (history + [
        {"role": "user", "content": question[:1500]},
        {"role": "assistant", "content": text},
    ])[-MAX_MEMORY:]
    return text


async def moderate(message):
    """Returns True if the message broke the rule."""
    if message.author.bot or not message.guild:
        return False
    if not contains_slur(message.content, PATTERNS):
        return False
    try:
        await message.delete()
    except discord.Forbidden:
        logging.warning("Can't delete in #%s: give the bot Manage Messages", message.channel)
    except discord.NotFound:
        pass  # already deleted
    # Flag the sender without repeating what they wrote
    await message.channel.send(
        f"🚩 {message.author.mention} has been flagged for using a banned word."
    )
    log = client.get_channel(LOG_CHANNEL_ID)
    if log and log.id != message.channel.id:
        await log.send(
            f"🚩 {message.author.mention} was flagged in {message.channel.mention}.",
            allowed_mentions=SAFE,
        )
    return True


@client.event
async def on_message(message):
    if await moderate(message) or message.author.bot:
        return
    if await quiz.check_answer(message):
        return
    # Answer when someone @mentions the bot
    if client.user in message.mentions:
        question = message.content.replace(f"<@{client.user.id}>", "").strip()
        if question:
            async with message.channel.typing():
                answer = await ask_ai(question, (message.channel.id, message.author.id),
                                      message.guild)
            await message.reply(answer, allowed_mentions=SAFE)


@client.event
async def on_message_edit(before, after):
    await moderate(after)


@client.tree.command(name="ask", description="Ask Frontiers a question")
@app_commands.checks.cooldown(1, 10)  # one question per user every 10s
async def ask(interaction: discord.Interaction, question: str):
    if contains_slur(question, PATTERNS):
        await interaction.response.send_message("Please rephrase that.", ephemeral=True)
        return
    await interaction.response.defer()
    key = (interaction.channel_id, interaction.user.id)
    await interaction.followup.send(await ask_ai(question, key, interaction.guild),
                                    allowed_mentions=SAFE)


@ask.error
async def ask_error(interaction, error):
    if isinstance(error, app_commands.CommandOnCooldown):
        await interaction.response.send_message("Wait a few seconds.", ephemeral=True)
    else:
        logging.error("Command failed: %s", error)


@client.tree.command(name="image", description="Find a picture on the web")
@app_commands.checks.cooldown(1, 10)
async def image(interaction: discord.Interaction, search: str):
    if contains_slur(search, PATTERNS):
        await interaction.response.send_message("Please rephrase that.", ephemeral=True)
        return
    await interaction.response.defer()
    # Openverse: openly licensed images, no API key, mature results excluded
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as web:
            async with web.get("https://api.openverse.org/v1/images/",
                               params={"q": search, "page_size": 10,
                                       "mature": "false"}) as response:
                response.raise_for_status()
                results = (await response.json())["results"]
    except Exception:
        logging.exception("Image search failed")
        await interaction.followup.send("Image search isn't working right now.")
        return
    results = [r for r in results
               if not contains_slur(r.get("title") or "", PATTERNS)]
    if not results:
        await interaction.followup.send("I couldn't find a picture for that.")
        return
    pick = random.choice(results)
    embed = discord.Embed(title=(pick.get("title") or search)[:250],
                          url=pick.get("foreign_landing_url"))
    embed.set_image(url=pick["url"])
    embed.set_footer(text=f"By {pick.get('creator') or 'unknown'} | "
                          f"License: {pick.get('license', '?').upper()}")
    await interaction.followup.send(embed=embed)


image.error(ask_error)


@client.tree.command(name="forget", description="Clear your conversation here")
async def forget(interaction: discord.Interaction):
    memory.pop((interaction.channel_id, interaction.user.id), None)
    await interaction.response.send_message("Memory cleared.", ephemeral=True)


@client.tree.command(name="members", description="List all members alphabetically")
@app_commands.guild_only()
@app_commands.checks.cooldown(1, 30)
async def members(interaction: discord.Interaction):
    # Built directly from Discord, so no AI quota is used and nobody is skipped
    people = sorted((m.display_name for m in interaction.guild.members
                     if not m.bot and not contains_slur(m.display_name, PATTERNS)),
                    key=str.casefold)
    await interaction.response.defer()
    chunk = f"**Members ({len(people)}), bots not included**"
    for name in people:
        line = "\n• " + discord.utils.escape_markdown(name)
        if len(chunk) + len(line) > 1900:  # split long lists
            await interaction.followup.send(chunk, allowed_mentions=SAFE)
            chunk = ""
        chunk += line
    await interaction.followup.send(chunk, allowed_mentions=SAFE)


members.error(ask_error)


def build_standard_emojis():
    # name -> character, e.g. "cat_face" -> the cat face emoji
    names = {}
    for char, data in emoji_lib.EMOJI_DATA.items():
        if data["status"] != emoji_lib.STATUS["fully_qualified"]:
            continue
        for name in [data["en"], *data.get("alias", [])]:
            names[name.strip(":").casefold()] = char
    # Make these match what Discord calls them
    names.update({"cat": "🐱", "dog": "🐶", "joy": "😂", "fire": "🔥",
                  "heart": "❤️", "thumbsup": "👍", "skull": "💀", "sob": "😭"})
    return names


STANDARD = build_standard_emojis()
POPULAR = ["joy", "heart", "fire", "thumbsup", "skull", "sob", "cat", "dog"]


def usable_emojis():
    # Custom emojis (including animated) from every server the bot is in
    return sorted((e for e in client.emojis if e.is_usable()),
                  key=lambda e: e.name.casefold())


@client.tree.command(name="react", description="React to a message with an emoji")
@app_commands.describe(reaction="Type to search, or paste a normal emoji",
                       message_id="Message ID or link (empty = last message)")
@app_commands.guild_only()
@app_commands.checks.cooldown(3, 10)
async def react(interaction: discord.Interaction, reaction: str,
                message_id: str = None):
    await interaction.response.defer(ephemeral=True)
    typed = reaction.strip()
    name = typed.strip(":").casefold()
    emoji = next((e for e in usable_emojis()
                  if typed in (str(e.id), str(e)) or name == e.name.casefold()),
                 STANDARD.get(name, typed))
    try:
        if message_id:
            number = int(message_id.strip().rstrip("/").split("/")[-1])
            message = await interaction.channel.fetch_message(number)
        else:
            message = [m async for m in interaction.channel.history(limit=1)][0]
        await message.add_reaction(emoji)
    except (ValueError, IndexError, discord.NotFound):
        result = "I couldn't find that message or emoji in this channel."
    except discord.Forbidden:
        result = "I need the Add Reactions and Read Message History permissions."
    except discord.HTTPException:
        result = "Discord didn't accept that reaction."
    else:
        result = (f"Reacted {emoji} to {message.jump_url}\n"
                  "Tap it within 15 seconds to keep it under your name.")
        await interaction.followup.send(result, ephemeral=True)
        await asyncio.sleep(15)
        try:
            await message.remove_reaction(emoji, client.user)  # removes only mine
        except discord.HTTPException:
            pass  # message or reaction already gone
        return
    await interaction.followup.send(result, ephemeral=True)


@react.autocomplete("reaction")
async def reaction_choices(interaction: discord.Interaction, current: str):
    # Discord shows at most 25 choices, so typing narrows the list
    text = current.strip(": ").casefold().replace(" ", "_")
    choices = [app_commands.Choice(name=f"{e.name} ({e.guild.name})"[:100],
                                   value=str(e.id))
               for e in usable_emojis() if text in e.name.casefold()]
    if text:
        # Exact names first, then names that start with what was typed
        found = sorted((n for n in STANDARD if text in n),
                       key=lambda n: (n != text, not n.startswith(text), n))
    else:
        choices, found = choices[:17], POPULAR
    seen = set()
    for n in found:
        if STANDARD[n] not in seen:
            seen.add(STANDARD[n])
            choices.append(app_commands.Choice(name=f"{STANDARD[n]} :{n}:"[:100],
                                               value=STANDARD[n]))
    return choices[:25]


react.error(ask_error)


@client.tree.command(name="emotes", description="Show every custom emoji I can use")
async def emotes(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    chunk = ""
    for e in usable_emojis():
        line = f"{e} `{e.name}`\n"
        if len(chunk) + len(line) > 1900:
            await interaction.followup.send(chunk, ephemeral=True)
            chunk = ""
        chunk += line
    await interaction.followup.send(chunk or "I have no custom emojis.",
                                    ephemeral=True)


quiz.setup(client)
client.run(os.environ["DISCORD_TOKEN"])