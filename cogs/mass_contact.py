import asyncio
import io
import random
import re
from typing import List, Tuple

import discord
from discord.ext import commands

from core import checks
from core.models import PermissionLevel, getLogger

logger = getLogger(__name__)

# Discord snowflakes are 17-20 digit integers.
SNOWFLAKE_RE = re.compile(r"\d{15,20}")

# Sensible pacing defaults. Discord will flag a bot that fires many identical
# unsolicited DMs in a short window, so we go slow by default and add jitter so
# the cadence is not perfectly regular.
DEFAULT_DELAY = 20  # seconds between each recipient
MIN_DELAY = 5  # never go faster than this, even if asked
JITTER = 0.35  # +/- fraction applied to each delay


class MassContact(commands.Cog):
    """
    Slowly DM a list of members by opening a Modmail thread with each one.

    Built for cases like the test-qualification / hyv-ID audit: analytics
    produces a list of Discord IDs to reach out to, and this walks that list
    at a rate that stays under Discord's spam radar. Each person gets their
    own Modmail thread, so any reply lands back in your inbox with context.
    """

    def __init__(self, bot):
        self.bot = bot

    @staticmethod
    def _extract_ids(text: str) -> List[int]:
        """Pull every snowflake-looking id out of arbitrary text, de-duped, order-preserving."""
        seen = set()
        ids = []
        for match in SNOWFLAKE_RE.findall(text or ""):
            uid = int(match)
            if uid not in seen:
                seen.add(uid)
                ids.append(uid)
        return ids

    @staticmethod
    def _render(template: str, user: discord.abc.User) -> str:
        """Light personalisation so the messages aren't byte-for-byte identical."""
        return (
            template.replace("{mention}", user.mention)
            .replace("{name}", user.name)
            .replace("{id}", str(user.id))
        )

    @commands.command(usage="[delay=SECONDS] <message>")
    @checks.has_permissions(PermissionLevel.MODERATOR)
    async def masscontact(self, ctx, *, options: str = ""):
        """
        Open a Modmail thread with many members and send each the same message, paced.

        Attach a `.txt`/`.csv` file listing the target Discord user IDs (one per
        line, or comma/space separated — mentions work too, anything that isn't a
        snowflake is ignored).

        The message is the text after the command. You can lead with
        `delay=SECONDS` to change the gap between sends (default 20s, min 5s).
        The message supports `{mention}`, `{name}` and `{id}` placeholders.

        Example (with an `ids.txt` attachment):
        `{prefix}masscontact delay=25 Hi {name}, we're verifying test records...`
        """
        # --- 1. collect ids from the attachment(s) -----------------------------
        raw = ""
        for att in ctx.message.attachments:
            if att.size and att.size < 1_000_000:
                try:
                    raw += (await att.read()).decode("utf-8", errors="ignore") + "\n"
                except Exception:
                    logger.warning("Could not read attachment %s", att.filename, exc_info=True)

        ids = self._extract_ids(raw)
        if not ids:
            return await ctx.send(
                embed=discord.Embed(
                    title="No recipients",
                    description=(
                        "Attach a `.txt`/`.csv` file containing the Discord **user IDs** "
                        "to contact (one per line or comma/space separated)."
                    ),
                    color=self.bot.error_color,
                )
            )

        # --- 2. figure out delay + message ------------------------------------
        delay = DEFAULT_DELAY
        options = options.strip()
        m = re.match(r"delay\s*=\s*(\d+)\s*", options, re.IGNORECASE)
        if m:
            delay = max(MIN_DELAY, int(m.group(1)))
            options = options[m.end():].strip()

        message_template = options
        if not message_template:
            await ctx.send(
                embed=discord.Embed(
                    description=(
                        "Send the message you'd like each person to receive "
                        "(supports `{mention}`, `{name}`, `{id}`). You have 5 minutes."
                    ),
                    color=self.bot.main_color,
                )
            )
            try:
                reply = await self.bot.wait_for(
                    "message",
                    timeout=300,
                    check=lambda msg: msg.author == ctx.author and msg.channel == ctx.channel,
                )
            except asyncio.TimeoutError:
                return await ctx.send("Timed out — nothing was sent.")
            message_template = reply.content.strip()

        if not message_template:
            return await ctx.send("Empty message — nothing was sent.")

        # --- 3. resolve, and pre-filter obvious skips -------------------------
        recipients = []
        skipped: List[Tuple[int, str]] = []
        for uid in ids:
            try:
                user = await self.bot.get_or_fetch_user(uid)
            except discord.NotFound:
                skipped.append((uid, "user not found"))
                continue
            except Exception:
                skipped.append((uid, "lookup failed"))
                continue

            if user.bot:
                skipped.append((uid, "is a bot"))
                continue
            if await self.bot.is_blocked(user):
                skipped.append((uid, "blocked"))
                continue
            if await self.bot.threads.find(recipient=user):
                skipped.append((uid, "thread already open"))
                continue
            recipients.append(user)

        if not recipients:
            desc = "Nothing to do — every id was skipped.\n" + "\n".join(
                f"`{uid}` — {why}" for uid, why in skipped[:25]
            )
            return await ctx.send(embed=discord.Embed(description=desc, color=self.bot.error_color))

        # --- 4. confirm before firing anything --------------------------------
        est = self._eta(len(recipients), delay)
        preview = self._render(message_template, recipients[0])
        confirm_embed = discord.Embed(
            title="Confirm mass contact",
            color=self.bot.main_color,
            description=(
                f"**Recipients:** {len(recipients)}\n"
                f"**Skipped:** {len(skipped)}\n"
                f"**Delay:** ~{delay}s each (±{int(JITTER * 100)}% jitter)\n"
                f"**Est. time:** ~{est}\n\n"
                f"**Message preview** (as {recipients[0]} would see it):\n>>> {preview[:1500]}"
            ),
        )
        confirm_embed.set_footer(text="React ✅ within 60s to start, ❌ to cancel.")
        prompt = await ctx.send(embed=confirm_embed)
        await prompt.add_reaction("✅")
        await prompt.add_reaction("❌")

        try:
            reaction, _ = await self.bot.wait_for(
                "reaction_add",
                timeout=60,
                check=lambda r, u: u == ctx.author
                and r.message.id == prompt.id
                and str(r.emoji) in ("✅", "❌"),
            )
        except asyncio.TimeoutError:
            return await ctx.send("Confirmation timed out — nothing was sent.")
        if str(reaction.emoji) == "❌":
            return await ctx.send("Cancelled — nothing was sent.")

        # --- 5. walk the list, slowly -----------------------------------------
        delivered, failed = [], []
        status = await ctx.send(
            embed=discord.Embed(description="Starting…", color=self.bot.main_color)
        )

        # Reuse ctx.message as the carrier for thread.reply, but strip the id
        # attachment so it isn't forwarded, and overwrite the content per user.
        ctx.message.attachments = []

        for i, user in enumerate(recipients, 1):
            try:
                thread = await self.bot.threads.create(
                    recipient=user, creator=ctx.author, manual_trigger=True
                )
                await thread.wait_until_ready()
                if getattr(thread, "cancelled", False):
                    failed.append((user.id, "thread creation cancelled"))
                else:
                    ctx.message.content = self._render(message_template, user)
                    res = await thread.reply(ctx.message)
                    # reply() returns (user_msgs, thread_msg) normally, but a bare
                    # Message when the recipient shares no server with the bot.
                    if isinstance(res, tuple) and res[0]:
                        delivered.append(user.id)
                    else:
                        failed.append((user.id, "DMs closed / not reachable"))
            except discord.Forbidden:
                failed.append((user.id, "DMs closed / forbidden"))
            except Exception as e:
                logger.error("masscontact failed for %s", user.id, exc_info=True)
                failed.append((user.id, f"error: {type(e).__name__}"))

            if i % 5 == 0 or i == len(recipients):
                await status.edit(
                    embed=discord.Embed(
                        description=(
                            f"Sending… **{i}/{len(recipients)}**\n"
                            f"✅ delivered: {len(delivered)}  ❌ failed: {len(failed)}"
                        ),
                        color=self.bot.main_color,
                    )
                )

            if i < len(recipients):
                await asyncio.sleep(delay * random.uniform(1 - JITTER, 1 + JITTER))

        # --- 6. report --------------------------------------------------------
        report = discord.Embed(
            title="Mass contact complete",
            color=self.bot.main_color,
            description=(
                f"✅ **Delivered:** {len(delivered)}\n"
                f"❌ **Failed:** {len(failed)}\n"
                f"⏭️ **Skipped up front:** {len(skipped)}"
            ),
        )

        log_lines = ["=== delivered ==="]
        log_lines += [str(uid) for uid in delivered]
        log_lines += ["", "=== failed ==="]
        log_lines += [f"{uid}\t{why}" for uid, why in failed]
        log_lines += ["", "=== skipped ==="]
        log_lines += [f"{uid}\t{why}" for uid, why in skipped]
        buf = io.BytesIO("\n".join(log_lines).encode("utf-8"))
        await ctx.send(embed=report, file=discord.File(buf, filename="masscontact_report.txt"))

    @staticmethod
    def _eta(count: int, delay: int) -> str:
        total = max(0, count - 1) * delay
        m, s = divmod(int(total), 60)
        h, m = divmod(m, 60)
        if h:
            return f"{h}h {m}m"
        if m:
            return f"{m}m {s}s"
        return f"{s}s"


async def setup(bot):
    await bot.add_cog(MassContact(bot))
