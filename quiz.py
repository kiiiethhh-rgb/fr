"""Hourly trivia with a leaderboard. Questions: Open Trivia DB (opentdb.com)."""
import json
import logging
import os
import random
from urllib.parse import unquote

import aiohttp
import discord
from discord.ext import tasks

SCORE_FILE = "leaderboard.json"
POINTS = {"easy": 1, "medium": 2, "hard": 3}
current = None  # the open question
client = None


def load_scores():
    if not os.path.exists(SCORE_FILE):
        return {}
    with open(SCORE_FILE, encoding="utf-8") as f:
        return json.load(f)


def add_points(guild_id, user_id, points):
    scores = load_scores()
    server = scores.setdefault(str(guild_id), {})
    server[str(user_id)] = server.get(str(user_id), 0) + points
    with open(SCORE_FILE + ".tmp", "w", encoding="utf-8") as f:
        json.dump(scores, f)
    os.replace(SCORE_FILE + ".tmp", SCORE_FILE)  # avoids a half-written file
    return server[str(user_id)]


async def fetch_question():
    level = random.choice(list(POINTS))
    url = ("https://opentdb.com/api.php?amount=1&type=multiple"
           f"&encode=url3986&difficulty={level}")
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as web:
        async with web.get(url) as response:
            response.raise_for_status()
            item = (await response.json())["results"][0]
    answer = unquote(item["correct_answer"])
    options = [unquote(o) for o in item["incorrect_answers"]] + [answer]
    random.shuffle(options)
    return {"level": level, "question": unquote(item["question"]),
            "category": unquote(item["category"]), "options": options,
            "answer": answer, "tried": set()}


async def post_question():
    global current
    channel = client.get_channel(int(os.getenv("QUIZ_CHANNEL_ID") or 0))
    if not channel:
        logging.warning("Quiz is off: check QUIZ_CHANNEL_ID in .env")
        return False
    new = await fetch_question()
    old, current = current, None
    if old:
        await channel.send(f"⏰ Time's up! The answer was **{old['answer']}**.")
    choices = "\n".join(f"**{letter})** {discord.utils.escape_markdown(o)}"
                        for letter, o in zip("ABCD", new["options"]))
    await channel.send(
        f"🧠 **{new['level'].upper()} question** ({POINTS[new['level']]} pt) "
        f"| {new['category']}\n{discord.utils.escape_markdown(new['question'])}\n\n"
        f"{choices}\n\n-# Reply with A, B, C or D. One try each. "
        "Source: Open Trivia DB (CC BY-SA 4.0)",
        allowed_mentions=discord.AllowedMentions.none())
    new["channel"] = channel.id
    current = new
    return True


@tasks.loop(hours=1)
async def hourly():
    try:
        await post_question()
    except Exception:
        logging.exception("Couldn't post the question")  # tries again next hour


@hourly.before_loop
async def wait_for_bot():
    await client.wait_until_ready()


async def check_answer(message):
    """Returns True if the message was a quiz answer."""
    global current
    if not current or message.channel.id != current["channel"]:
        return False
    text = message.content.strip().casefold()
    options = [o.casefold() for o in current["options"]]
    letter = text.rstrip(").")
    if text in options:
        choice = options.index(text)
    elif letter in ("a", "b", "c", "d"):
        choice = "abcd".index(letter)
    else:
        return False  # normal chat
    if message.author.id in current["tried"]:
        return True
    current["tried"].add(message.author.id)
    if current["options"][choice] != current["answer"]:
        await message.add_reaction("❌")
        return True
    won, current = current, None  # close it before anyone else can win
    points = POINTS[won["level"]]
    total = add_points(message.guild.id, message.author.id, points)
    await message.reply(f"✅ Correct! **{won['answer']}**. +{points}, "
                        f"you now have **{total}** points.")
    return True


def setup(bot):
    global client
    client = bot

    @bot.tree.command(name="leaderboard", description="Top quiz players")
    async def leaderboard(interaction: discord.Interaction):
        server = load_scores().get(str(interaction.guild_id), {})
        top = sorted(server.items(), key=lambda x: x[1], reverse=True)[:10]
        lines = [f"**{i}.** <@{user}>: {score} pts"
                 for i, (user, score) in enumerate(top, 1)]
        await interaction.response.send_message(
            "🏆 **Leaderboard**\n" + ("\n".join(lines) or "No scores yet."),
            allowed_mentions=discord.AllowedMentions.none())

    @bot.tree.command(name="quiz", description="Post a question now (mods)")
    @discord.app_commands.default_permissions(manage_guild=True)
    async def quiz_now(interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        try:
            done = await post_question()
        except Exception:
            logging.exception("Couldn't post the question")
            done = False
        await interaction.followup.send(
            "Posted!" if done else "Couldn't post. Check the terminal.",
            ephemeral=True)
