"""Hourly trivia with a leaderboard. Questions: Open Trivia DB (opentdb.com)."""
import asyncio
import json
import logging
import os
import random
import re
import time
from urllib.parse import unquote

import aiohttp
import discord
from discord.ext import tasks

SCORE_FILE = "leaderboard.json"
POINTS = {"easy": 1, "medium": 2, "hard": 3}
current = None  # the open question
client = None
lock = asyncio.Lock()  # stops two questions posting at once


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


def math_question(level):
    a, b, c = random.randint(10, 60), random.randint(3, 12), random.randint(2, 9)
    if level == "easy":
        text, answer = random.choice([(f"{a} + {b}", a + b), (f"{a} - {b}", a - b)])
    elif level == "medium":
        text, answer = f"{a} × {b}", a * b
    else:
        text, answer = random.choice([(f"{a} × {b} + {c}", a * b + c),
                                      (f"({a} - {b}) × {c}", (a - b) * c)])
    return {"kind": "math", "level": level, "category": "Math",
            "question": f"What is {text}?", "answer": str(answer)}


def works_without_choices(item):
    question = unquote(item["question"]).casefold()
    answer = unquote(item["correct_answer"])
    needs_choices = ("which of", "following", "these", " not ", "which one")
    return len(answer) <= 25 and not any(w in question for w in needs_choices)


async def fetch_question():
    level = random.choice(list(POINTS))
    kind = random.choice(["multiple", "identification", "math"])
    if kind == "math":
        return math_question(level)
    url = ("https://opentdb.com/api.php?amount=10&type=multiple"
           f"&encode=url3986&difficulty={level}")
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as web:
        async with web.get(url) as response:
            response.raise_for_status()
            items = (await response.json())["results"]
    if kind == "identification":
        items = [i for i in items if works_without_choices(i)]
        if not items:
            return math_question(level)
    item = items[0]
    answer = unquote(item["correct_answer"])
    options = [unquote(o) for o in item["incorrect_answers"]] + [answer]
    random.shuffle(options)
    return {"kind": kind, "level": level, "question": unquote(item["question"]),
            "category": unquote(item["category"]), "options": options,
            "answer": answer}


async def post_question(force=True):
    global current
    async with lock:
        # Without force, leave an open question alone for up to an hour
        if not force and current and time.time() - current["posted"] < 3600:
            return False
        channel = client.get_channel(int(os.getenv("QUIZ_CHANNEL_ID") or 0))
        if not channel:
            logging.warning("Quiz is off: check QUIZ_CHANNEL_ID in .env")
            return False
        new = await fetch_question()
        old, current = current, None
        if old:
            await channel.send(f"⏰ Skipped! The answer was **{old['answer']}**.")
        body = discord.utils.escape_markdown(new["question"])
        if new["kind"] == "multiple":
            body += "\n\n" + "\n".join(
                f"**{letter})** {discord.utils.escape_markdown(o)}"
                for letter, o in zip("ABCD", new["options"]))
            hint = "Press A, B, C or D below. One try each."
        elif new["kind"] == "identification":
            hint = "Identification: type the answer."
        else:
            hint = "Math: type the number."
        if new["kind"] != "math":
            hint += " Source: Open Trivia DB (CC BY-SA 4.0)"
        buttons = {"view": AnswerButtons(new)} if new["kind"] == "multiple" else {}
        await channel.send(
            f"🧠 **{new['level'].upper()} question** ({POINTS[new['level']]} pt) "
            f"| {new['category']}\n{body}\n\n-# {hint}",
            allowed_mentions=discord.AllowedMentions.none(), **buttons)
        new.update(channel=channel.id, posted=time.time(), tried=set())
        current = new
        return True


@tasks.loop(minutes=1)
async def hourly():
    # Posts the first question, retries failures, and skips hour-old questions
    try:
        await post_question(force=False)
    except Exception:
        logging.exception("Couldn't post the question")


@hourly.before_loop
async def wait_for_bot():
    await client.wait_until_ready()


def clean(text):
    """Ignore capitals, punctuation and a leading a/an/the."""
    text = re.sub(r"[^\w\s]", "", text.casefold()).strip()
    return re.sub(r"^(the|a|an) ", "", text)


async def check_answer(message):
    """Returns True if the message was a quiz answer."""
    global current
    if not current or message.channel.id != current["channel"]:
        return False
    text = message.content.strip().casefold()
    # A typed @mention of the bot: no AI help while a question is open
    if re.search(rf"<@!?{client.user.id}>", message.content):
        await message.reply("No hints while a quiz question is open! 🤫 "
                            "Send your answer without tagging me.")
        return True
    if current["kind"] == "multiple":
        return False  # answered with the buttons
    elif current["kind"] == "math":
        number = text.replace(",", "")
        if not re.fullmatch(r"-?\d+", number):
            return False
        correct = int(number) == int(current["answer"])
    else:
        # Unlimited tries
        correct = text == current["answer"].casefold() or (
            bool(clean(text)) and clean(text) == clean(current["answer"]))
    if not correct:
        try:
            await message.add_reaction("❌")
        except discord.HTTPException:
            logging.warning("Can't react: give the bot Add Reactions")
        return True
    won, current = current, None  # close it before anyone else can win
    await message.reply(award(won, message.guild.id, message.author.id))
    await next_question()
    return True


def award(won, guild_id, user_id):
    points = POINTS[won["level"]]
    total = add_points(guild_id, user_id, points)
    return (f"✅ <@{user_id}> is correct! **{won['answer']}**. +{points}, "
            f"total **{total}** points. Next question coming…")


async def next_question():
    await asyncio.sleep(6)  # short break; the trivia site limits requests
    try:
        if not current:
            await post_question(force=False)
    except Exception:
        logging.exception("Couldn't post the next question")  # the loop retries


class AnswerButtons(discord.ui.View):
    def __init__(self, question):
        super().__init__(timeout=None)
        self.question = question
        for index, letter in enumerate("ABCD"):
            button = discord.ui.Button(label=letter,
                                       style=discord.ButtonStyle.primary)
            button.callback = self.handler(index)
            self.add_item(button)

    def handler(self, index):
        async def pressed(interaction):
            global current
            question, user = self.question, interaction.user
            if current is not question:
                await interaction.response.send_message(
                    "This question is already closed.", ephemeral=True)
                return
            if user.id in question["tried"]:
                await interaction.response.send_message(
                    "You've already used your one try.", ephemeral=True)
                return
            question["tried"].add(user.id)
            if question["options"][index] != question["answer"]:
                await interaction.response.send_message(
                    f"❌ {user.mention} answered **{'ABCD'[index]}**. Wrong!")
                return
            current = None  # close it before anyone else can win
            await interaction.response.send_message(
                award(question, interaction.guild_id, user.id))
            await next_question()
        return pressed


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