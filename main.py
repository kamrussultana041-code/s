import asyncio
import datetime
import io
import json
import os
import re
import time
from collections import defaultdict, deque
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands
from keep_alive import get_uptime_text, set_bot_ready, start_keep_alive

# ================= FORT REDFIELD BOT CONFIG =================
LOG_CHANNEL_ID = 1576489105854963745
TICKET_CATEGORY_ID = 1582785207705280654
STAFF_ROLE_ID = 1580162455831580714
VERIFIED_ROLE_NAME = "Verified"

WARN_TIMEOUT_THRESHOLD = 3               # Auto 10-min timeout at 3 warnings
WARN_KICK_THRESHOLD = 5                  # Auto kick at 5 warnings
ALT_ACCOUNT_MIN_DAYS = 7                 # Flag accounts newer than 7 days on join

RAID_JOIN_LIMIT = 6                      # Alert staff if 6+ accounts join within 15s
RAID_WINDOW_SECONDS = 15

# Default blocked words (permanent across Render restarts; edit here or via /automod-addword)
DEFAULT_BANNED_WORDS = [
    # Add lowercase words you always want blocked, e.g.:
    # "badword1",
]

INVITE_REGEX = re.compile(
    r"(discord\.gg/|discord\.com/invite/|discordapp\.com/invite/)",
    re.IGNORECASE,
)
SCAM_REGEX = re.compile(
    r"(free[\s\-_]*nitro|gift[\s\-_]*nitro|free[\s\-_]*robux|robux[\s\-_]*generator|"
    r"dlscord\.|discorcl\.|steamcommunit[y|i]y\.|nitro[\-_]airdrop)",
    re.IGNORECASE,
)

WARNINGS_FILE = "warnings.json"
AUTOMOD_FILE = "automod_config.json"


# ================= STORAGE HELPERS =================
def load_json(path: str, default: dict) -> dict:
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return default.copy()
    return default.copy()


def save_json(path: str, data: dict) -> None:
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
    except Exception as e:
        print(f"[Storage] Could not save {path}: {e}")


DEFAULT_AUTOMOD_CONFIG = {
    "anti_invite": True,
    "anti_scam": True,
    "anti_spam": True,
    "anti_duplicate": True,
    "anti_mass_mention": True,
    "anti_caps": True,
    "anti_raid": True,
    "banned_words": list(DEFAULT_BANNED_WORDS),
}

warnings_db = load_json(WARNINGS_FILE, {})
automod_cfg = load_json(AUTOMOD_FILE, DEFAULT_AUTOMOD_CONFIG)
for k, v in DEFAULT_AUTOMOD_CONFIG.items():
    automod_cfg.setdefault(k, v)

spam_tracker: dict[int, list[float]] = defaultdict(list)
dup_tracker: dict[int, deque] = defaultdict(lambda: deque(maxlen=5))
join_tracker: dict[int, deque] = defaultdict(lambda: deque(maxlen=20))
last_raid_alert: dict[int, float] = {}


# ================= ID & PERMISSION HELPERS =================
def get_log_channel(guild: discord.Guild) -> Optional[discord.TextChannel]:
    ch = guild.get_channel(LOG_CHANNEL_ID)
    return ch if isinstance(ch, discord.TextChannel) else None


def is_staff(member: discord.Member) -> bool:
    if member.guild_permissions.administrator or member.guild_permissions.manage_messages:
        return True
    return any(r.id == STAFF_ROLE_ID for r in member.roles)


async def send_log(guild: discord.Guild, embed: discord.Embed, file: Optional[discord.File] = None, content: Optional[str] = None):
    ch = get_log_channel(guild)
    if not ch:
        return
    try:
        if file:
            await ch.send(content=content, embed=embed, file=file)
        else:
            await ch.send(content=content, embed=embed)
    except discord.Forbidden:
        print(f"[Log] Missing permission to send messages in channel ID {LOG_CHANNEL_ID}")


# ================= PERSISTENT TICKET SYSTEM VIEWS =================
class TicketControlView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Claim Ticket", style=discord.ButtonStyle.primary, emoji="🛡️", custom_id="frf_ticket:claim")
    async def claim_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not isinstance(interaction.user, discord.Member) or not is_staff(interaction.user):
            return await interaction.response.send_message("Only Staff/Moderators can claim tickets.", ephemeral=True)

        embed = discord.Embed(
            description=f"🛡️ Ticket claimed by {interaction.user.mention}. They will assist you shortly.",
            color=discord.Color.blue(),
            timestamp=discord.utils.utcnow(),
        )
        await interaction.response.send_message(embed=embed)

    @discord.ui.button(label="Close & Save Transcript", style=discord.ButtonStyle.danger, emoji="🔒", custom_id="frf_ticket:close")
    async def close_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        channel = interaction.channel
        if not isinstance(channel, discord.TextChannel) or not interaction.guild:
            return

        await interaction.response.send_message("🔒 Generating transcript and closing ticket in 5 seconds...")

        lines = [
            f"Fort Redfield Ticket Transcript — #{channel.name}",
            f"Closed by: {interaction.user} ({interaction.user.id})",
            "-" * 50,
        ]
        async for msg in channel.history(limit=200, oldest_first=True):
            ts = msg.created_at.strftime("%Y-%m-%d %H:%M UTC")
            content = msg.content or "[Embed / Attachment]"
            lines.append(f"[{ts}] {msg.author}: {content}")

        transcript_bytes = io.BytesIO("\n".join(lines).encode("utf-8"))
        transcript_file = discord.File(transcript_bytes, filename=f"transcript-{channel.name}.txt")

        log_embed = discord.Embed(
            title="🎫 Ticket Closed",
            description=f"**Channel:** `#{channel.name}`\n**Closed By:** {interaction.user.mention}",
            color=discord.Color.orange(),
            timestamp=discord.utils.utcnow(),
        )
        await send_log(interaction.guild, log_embed, file=transcript_file)
        await asyncio.sleep(5)
        try:
            await channel.delete(reason=f"Ticket closed by {interaction.user}")
        except discord.Forbidden:
            pass


class TicketPanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    async def _create_ticket(self, interaction: discord.Interaction, category_tag: str, title: str):
        guild = interaction.guild
        user = interaction.user
        if not guild or not isinstance(user, discord.Member):
            return

        safe_name = re.sub(r"[^a-z0-9]", "", user.name.lower())[:14] or str(user.id)
        ch_name = f"{category_tag}-{safe_name}"

        existing = discord.utils.get(guild.text_channels, name=ch_name)
        if existing:
            return await interaction.response.send_message(
                f"You already have an open ticket: {existing.mention}", ephemeral=True
            )

        raw_cat = guild.get_channel(TICKET_CATEGORY_ID)
        category = raw_cat if isinstance(raw_cat, discord.CategoryChannel) else None
        staff_role = guild.get_role(STAFF_ROLE_ID)

        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            user: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True),
            guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, manage_channels=True),
        }
        if staff_role:
            overwrites[staff_role] = discord.PermissionOverwrite(
                view_channel=True, send_messages=True, read_message_history=True
            )

        channel = await guild.create_text_channel(ch_name, category=category, overwrites=overwrites)
        embed = discord.Embed(
            title=f"🇬🇧 Fort Redfield — {title}",
            description=(
                f"Welcome {user.mention}!\n"
                "Please provide your **Roblox username**, relevant details, and screenshots if applicable.\n"
                "A staff member will respond shortly."
            ),
            color=discord.Color.gold(),
            timestamp=discord.utils.utcnow(),
        )
        ping_text = f"{user.mention}" + (f" {staff_role.mention}" if staff_role else "")
        await channel.send(content=ping_text, embed=embed, view=TicketControlView())
        await interaction.response.send_message(f"✅ Ticket created: {channel.mention}", ephemeral=True)

    @discord.ui.button(label="General Support", style=discord.ButtonStyle.primary, emoji="🎫", custom_id="frf_panel:support")
    async def support_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._create_ticket(interaction, "support", "General Support")

    @discord.ui.button(label="RMP / Player Report", style=discord.ButtonStyle.danger, emoji="🚨", custom_id="frf_panel:report")
    async def report_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._create_ticket(interaction, "report", "RMP / Player Report")

    @discord.ui.button(label="Rank / Division Appeal", style=discord.ButtonStyle.success, emoji="🎖️", custom_id="frf_panel:appeal")
    async def appeal_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._create_ticket(interaction, "appeal", "Rank & Division Appeal")


# ================= INTERACTIVE EVENT RSVP VIEW =================
class EventRSVPView(discord.ui.View):
    def __init__(self, title: str, when: str, host: discord.Member, details: str):
        super().__init__(timeout=None)
        self.title = title
        self.when = when
        self.host = host
        self.details = details
        self.attending: set[int] = set()
        self.maybe: set[int] = set()
        self.absent: set[int] = set()

    def build_embed(self) -> discord.Embed:
        def fmt(uids: set[int]) -> str:
            return ", ".join(f"<@{u}>" for u in uids) if uids else "None yet"

        embed = discord.Embed(
            title=f"🇬🇧 FORT REDFIELD EVENT — {self.title}",
            description=self.details,
            color=discord.Color.gold(),
            timestamp=discord.utils.utcnow(),
        )
        embed.add_field(name="🕒 Time", value=self.when, inline=True)
        embed.add_field(name="🎖️ Host", value=self.host.mention, inline=True)
        embed.add_field(name=f"✅ Attending ({len(self.attending)})", value=fmt(self.attending), inline=False)
        embed.add_field(name=f"❔ Maybe ({len(self.maybe)})", value=fmt(self.maybe), inline=True)
        embed.add_field(name=f"❌ Absent ({len(self.absent)})", value=fmt(self.absent), inline=True)
        embed.set_footer(text="Click a button below to RSVP!")
        return embed

    async def _set_rsvp(self, interaction: discord.Interaction, bucket: set[int]):
        uid = interaction.user.id
        self.attending.discard(uid)
        self.maybe.discard(uid)
        self.absent.discard(uid)
        bucket.add(uid)
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @discord.ui.button(label="Attending", style=discord.ButtonStyle.success, emoji="✅")
    async def btn_yes(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._set_rsvp(interaction, self.attending)

    @discord.ui.button(label="Maybe", style=discord.ButtonStyle.secondary, emoji="❔")
    async def btn_maybe(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._set_rsvp(interaction, self.maybe)

    @discord.ui.button(label="Can't Make It", style=discord.ButtonStyle.danger, emoji="❌")
    async def btn_no(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._set_rsvp(interaction, self.absent)


# ================= BOT SETUP =================
class FortRedfieldBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = True
        intents.moderation = True
        super().__init__(command_prefix="!", intents=intents)

    async def setup_hook(self):
        self.add_view(TicketPanelView())
        self.add_view(TicketControlView())
        synced = await self.tree.sync()
        print(f"[Bot] Synced {len(synced)} global slash commands.")


bot = FortRedfieldBot()


# ================= CORE WARNING & AUTOMOD HELPER =================
async def add_warning_and_escalate(guild: discord.Guild, member: discord.Member, mod_label: str, reason: str) -> tuple[int, str]:
    gid = str(guild.id)
    uid = str(member.id)
    warnings_db.setdefault(gid, {}).setdefault(uid, [])
    warnings_db[gid][uid].append({
        "reason": reason,
        "moderator": mod_label,
        "time": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
    })
    save_json(WARNINGS_FILE, warnings_db)
    count = len(warnings_db[gid][uid])

    escalation = ""
    try:
        if count >= WARN_KICK_THRESHOLD:
            await member.kick(reason=f"Auto-kick: reached {count} warnings ({reason})")
            escalation = f"🚨 Auto-kicked at **{count} warnings**."
        elif count == WARN_TIMEOUT_THRESHOLD:
            await member.timeout(datetime.timedelta(minutes=10), reason=f"Auto-timeout: reached {count} warnings")
            escalation = f"⏳ Auto-timed out for **10 minutes** ({count} warnings)."
    except discord.Forbidden:
        escalation = "⚠️ Could not apply auto-escalation (move bot role higher)."

    embed = discord.Embed(
        title="⚠️ Member Warned",
        color=discord.Color.orange(),
        timestamp=discord.utils.utcnow(),
    )
    embed.add_field(name="Member", value=f"{member.mention} (`{member.id}`)", inline=True)
    embed.add_field(name="Moderator", value=mod_label, inline=True)
    embed.add_field(name="Total Warnings", value=str(count), inline=True)
    embed.add_field(name="Reason", value=reason, inline=False)
    if escalation:
        embed.add_field(name="Auto-Escalation", value=escalation, inline=False)
    await send_log(guild, embed)
    return count, escalation


async def safe_delete(message: discord.Message):
    try:
        await message.delete()
    except (discord.Forbidden, discord.NotFound):
        pass


# ================= GATEWAY & AUTOMOD EVENTS =================
@bot.event
async def on_ready():
    set_bot_ready(True)
    print(f"[Bot] Logged in as {bot.user} (ID: {bot.user.id})")
    await bot.change_presence(
        activity=discord.Activity(type=discord.ActivityType.watching, name="Fort Redfield | AutoMod Active")
    )


@bot.event
async def on_resumed():
    set_bot_ready(True)
    print("[Bot] Gateway session resumed.")


@bot.event
async def on_disconnect():
    set_bot_ready(False)
    print("[Bot] Disconnected from Discord gateway; auto-reconnect active.")


@bot.event
async def on_automod_action(execution: discord.AutoModAction):
    if not execution.guild:
        return
    embed = discord.Embed(
        title="🛡️ Native Discord AutoMod Triggered",
        color=discord.Color.dark_orange(),
        timestamp=discord.utils.utcnow(),
    )
    embed.add_field(name="User", value=f"<@{execution.user_id}> (`{execution.user_id}`)", inline=True)
    embed.add_field(name="Matched", value=f"`{execution.matched_keyword or execution.matched_content or 'Rule triggered'}`", inline=True)
    if execution.content:
        embed.add_field(name="Message", value=execution.content[:500], inline=False)
    await send_log(execution.guild, embed)


@bot.event
async def on_message(message: discord.Message):
    if message.author.bot or not message.guild or not isinstance(message.author, discord.Member):
        return

    if not is_staff(message.author):
        content = message.content or ""
        lower_content = content.lower()
        now = time.time()
        uid = message.author.id

        # 1. Anti-Scam / Phishing Links (Instant Delete + 15m Timeout)
        if automod_cfg["anti_scam"] and SCAM_REGEX.search(content):
            await safe_delete(message)
            try:
                await message.author.timeout(datetime.timedelta(minutes=15), reason="AutoMod: Suspected scam/phishing link")
            except discord.Forbidden:
                pass
            await message.channel.send(
                f"🚨 {message.author.mention} was timed out for 15 minutes (blocked scam/phishing link).",
                delete_after=6,
            )
            await add_warning_and_escalate(message.guild, message.author, "AutoMod", "Posted suspected scam/phishing link")
            return

        # 2. Anti-Discord Invite Links
        if automod_cfg["anti_invite"] and INVITE_REGEX.search(content):
            await safe_delete(message)
            await message.channel.send(
                f"🚫 {message.author.mention}, external Discord invites are not allowed here.",
                delete_after=5,
            )
            await add_warning_and_escalate(message.guild, message.author, "AutoMod", "Posted unauthorized Discord invite")
            return

        # 3. Blocked Words Filter
        banned_words = automod_cfg.get("banned_words", [])
        if banned_words and any(re.search(rf"\b{re.escape(w)}\b", lower_content) for w in banned_words if w):
            await safe_delete(message)
            await message.channel.send(
                f"🚫 {message.author.mention}, please watch your language.",
                delete_after=5,
            )
            await add_warning_and_escalate(message.guild, message.author, "AutoMod", "Used prohibited language")
            return

        # 4. Anti-Mass-Mention (5+ unique mentions)
        if automod_cfg["anti_mass_mention"] and len(message.mentions) >= 5:
            await safe_delete(message)
            try:
                await message.author.timeout(datetime.timedelta(minutes=5), reason="AutoMod: Mass mention spam")
            except discord.Forbidden:
                pass
            await message.channel.send(
                f"🔇 {message.author.mention} timed out for 5 minutes (mass mentions).",
                delete_after=6,
            )
            await add_warning_and_escalate(message.guild, message.author, "AutoMod", "Mass mention spam")
            return

        # 5. Anti-Duplicate / Copy-Pasta Spam (3 identical messages in 10s)
        if automod_cfg["anti_duplicate"] and len(content.strip()) >= 4:
            norm = content.strip().lower()
            recent_msgs = dup_tracker[uid]
            recent_msgs.append((now, norm))
            same_count = sum(1 for ts, txt in recent_msgs if now - ts <= 10.0 and txt == norm)
            if same_count >= 3:
                recent_msgs.clear()
                await safe_delete(message)
                try:
                    await message.author.timeout(datetime.timedelta(minutes=2), reason="AutoMod: Duplicate message spam")
                except discord.Forbidden:
                    pass
                await message.channel.send(
                    f"🔇 {message.author.mention} timed out for 2 minutes (repeated duplicate messages).",
                    delete_after=6,
                )
                await add_warning_and_escalate(message.guild, message.author, "AutoMod", "Repeated duplicate message spam")
                return

        # 6. Anti-Rapid-Spam (5 messages within 5 seconds)
        if automod_cfg["anti_spam"]:
            spam_tracker[uid] = [t for t in spam_tracker[uid] if now - t < 5.0]
            spam_tracker[uid].append(now)
            if len(spam_tracker[uid]) >= 5:
                spam_tracker[uid].clear()
                await safe_delete(message)
                try:
                    await message.author.timeout(datetime.timedelta(minutes=2), reason="AutoMod: Rapid message spam")
                except discord.Forbidden:
                    pass
                await message.channel.send(
                    f"🔇 {message.author.mention} timed out for 2 minutes (spamming).",
                    delete_after=6,
                )
                await add_warning_and_escalate(message.guild, message.author, "AutoMod", "Rapid message spamming")
                return

        # 7. Anti-CAPS Abuse (15+ letters with 80%+ uppercase)
        if automod_cfg["anti_caps"]:
            letters = [c for c in content if c.isalpha()]
            if len(letters) >= 15 and (sum(1 for c in letters if c.isupper()) / len(letters)) >= 0.80:
                await safe_delete(message)
                await message.channel.send(
                    f"📢 {message.author.mention}, please avoid excessive ALL CAPS.",
                    delete_after=5,
                )
                return

    await bot.process_commands(message)


@bot.event
async def on_message_delete(message: discord.Message):
    if not message.guild or message.author.bot:
        return
    embed = discord.Embed(title="🗑️ Message Deleted", color=discord.Color.red(), timestamp=discord.utils.utcnow())
    embed.add_field(name="Author", value=f"{message.author.mention} (`{message.author.id}`)", inline=True)
    embed.add_field(name="Channel", value=message.channel.mention, inline=True)
    embed.add_field(name="Content", value=message.content[:1000] or "*[Empty / Attachment]*", inline=False)
    await send_log(message.guild, embed)


@bot.event
async def on_message_edit(before: discord.Message, after: discord.Message):
    if not before.guild or before.author.bot or before.content == after.content:
        return
    embed = discord.Embed(title="✏️ Message Edited", color=discord.Color.blue(), timestamp=discord.utils.utcnow())
    embed.add_field(name="Author", value=f"{before.author.mention}", inline=True)
    embed.add_field(name="Channel", value=before.channel.mention, inline=True)
    embed.add_field(name="Before", value=before.content[:500] or "*[Empty]*", inline=False)
    embed.add_field(name="After", value=after.content[:500] or "*[Empty]*", inline=False)
    await send_log(before.guild, embed)


@bot.event
async def on_member_join(member: discord.Member):
    account_age = (discord.utils.utcnow() - member.created_at).days
    is_new_alt = account_age < ALT_ACCOUNT_MIN_DAYS

    embed = discord.Embed(
        title="🚨 New Member Joined (POSSIBLE ALT)" if is_new_alt else "📥 Member Joined",
        description=f"{member.mention} (`{member.id}`)\n**Account Age:** `{account_age} days`",
        color=discord.Color.red() if is_new_alt else discord.Color.green(),
        timestamp=discord.utils.utcnow(),
    )
    if is_new_alt:
        embed.add_field(name="Security Notice", value=f"Account created less than {ALT_ACCOUNT_MIN_DAYS} days ago!", inline=False)
    await send_log(member.guild, embed)

    # Anti-Raid Join Surge Detection
    if automod_cfg["anti_raid"]:
        now = time.time()
        gid = member.guild.id
        joins = join_tracker[gid]
        joins.append(now)
        recent_joins = [t for t in joins if now - t <= RAID_WINDOW_SECONDS]
        if len(recent_joins) >= RAID_JOIN_LIMIT and now - last_raid_alert.get(gid, 0) >= 60:
            last_raid_alert[gid] = now
            staff_role = member.guild.get_role(STAFF_ROLE_ID)
            raid_embed = discord.Embed(
                title="🚨 POSSIBLE RAID DETECTED",
                description=(
                    f"**{len(recent_joins)} accounts** joined within `{RAID_WINDOW_SECONDS} seconds`.\n"
                    "Use `/lock` in public channels or raise server verification level if needed."
                ),
                color=discord.Color.dark_red(),
                timestamp=discord.utils.utcnow(),
            )
            await send_log(member.guild, raid_embed, content=staff_role.mention if staff_role else None)


@bot.event
async def on_member_remove(member: discord.Member):
    embed = discord.Embed(
        title="📤 Member Left",
        description=f"**{member}** (`{member.id}`)",
        color=discord.Color.light_grey(),
        timestamp=discord.utils.utcnow(),
    )
    await send_log(member.guild, embed)


@bot.event
async def on_member_ban(guild: discord.Guild, user: discord.User):
    embed = discord.Embed(
        title="🔨 Member Banned (Server Audit)",
        description=f"**{user}** (`{user.id}`)",
        color=discord.Color.dark_red(),
        timestamp=discord.utils.utcnow(),
    )
    await send_log(guild, embed)


# ================= AUTOMOD SLASH COMMANDS =================
@bot.tree.command(name="automod-status", description="Show active Fort Redfield AutoMod rules and filters")
@app_commands.checks.has_permissions(manage_messages=True)
async def automod_status_slash(interaction: discord.Interaction):
    def badge(val: bool) -> str:
        return "🟢 ON" if val else "🔴 OFF"

    embed = discord.Embed(title="🛡️ Fort Redfield AutoMod Status", color=discord.Color.gold(), timestamp=discord.utils.utcnow())
    embed.add_field(name="Anti-Invite Links", value=badge(automod_cfg["anti_invite"]), inline=True)
    embed.add_field(name="Anti-Scam Links", value=badge(automod_cfg["anti_scam"]), inline=True)
    embed.add_field(name="Anti-Spam (5/5s)", value=badge(automod_cfg["anti_spam"]), inline=True)
    embed.add_field(name="Anti-Duplicate", value=badge(automod_cfg["anti_duplicate"]), inline=True)
    embed.add_field(name="Anti-Mass-Mention", value=badge(automod_cfg["anti_mass_mention"]), inline=True)
    embed.add_field(name="Anti-CAPS", value=badge(automod_cfg["anti_caps"]), inline=True)
    embed.add_field(name="Anti-Raid Alerts", value=badge(automod_cfg["anti_raid"]), inline=True)
    embed.add_field(name="Blocked Words", value=str(len(automod_cfg.get("banned_words", []))), inline=True)
    await interaction.response.send_message(embed=embed, ephemeral=True)


@bot.tree.command(name="automod-toggle", description="Turn an AutoMod rule ON or OFF")
@app_commands.checks.has_permissions(administrator=True)
@app_commands.choices(
    rule=[
        app_commands.Choice(name="Anti-Invite Links", value="anti_invite"),
        app_commands.Choice(name="Anti-Scam/Phishing Links", value="anti_scam"),
        app_commands.Choice(name="Anti-Rapid-Spam", value="anti_spam"),
        app_commands.Choice(name="Anti-Duplicate Messages", value="anti_duplicate"),
        app_commands.Choice(name="Anti-Mass-Mention", value="anti_mass_mention"),
        app_commands.Choice(name="Anti-CAPS Abuse", value="anti_caps"),
        app_commands.Choice(name="Anti-Raid Join Alerts", value="anti_raid"),
    ]
)
async def automod_toggle_slash(interaction: discord.Interaction, rule: app_commands.Choice[str], enabled: bool):
    automod_cfg[rule.value] = enabled
    save_json(AUTOMOD_FILE, automod_cfg)
    state = "🟢 ENABLED" if enabled else "🔴 DISABLED"
    await interaction.response.send_message(f"🛡️ **{rule.name}** is now {state}.", ephemeral=True)


@bot.tree.command(name="automod-addword", description="Add a word to the AutoMod blocked-words filter")
@app_commands.checks.has_permissions(administrator=True)
async def automod_addword_slash(interaction: discord.Interaction, word: str):
    cleaned = word.strip().lower()
    if not cleaned:
        return await interaction.response.send_message("❌ Word cannot be empty.", ephemeral=True)
    words = automod_cfg.setdefault("banned_words", [])
    if cleaned not in words:
        words.append(cleaned)
        save_json(AUTOMOD_FILE, automod_cfg)
    await interaction.response.send_message(f"✅ Added `{cleaned}` to AutoMod blocked words.", ephemeral=True)


@bot.tree.command(name="automod-removeword", description="Remove a word from the AutoMod blocked-words filter")
@app_commands.checks.has_permissions(administrator=True)
async def automod_removeword_slash(interaction: discord.Interaction, word: str):
    cleaned = word.strip().lower()
    words = automod_cfg.setdefault("banned_words", [])
    if cleaned in words:
        words.remove(cleaned)
        save_json(AUTOMOD_FILE, automod_cfg)
        return await interaction.response.send_message(f"🧹 Removed `{cleaned}` from AutoMod blocked words.", ephemeral=True)
    await interaction.response.send_message(f"ℹ️ `{cleaned}` is not in the blocked words list.", ephemeral=True)


@bot.tree.command(name="setup-native-automod", description="Install Discord's built-in 24/7 AutoMod rules (works even if bot restarts)")
@app_commands.checks.has_permissions(administrator=True)
async def setup_native_automod_slash(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    guild = interaction.guild
    staff_role = guild.get_role(STAFF_ROLE_ID)
    exempt_roles = [staff_role] if staff_role else []
    results = []

    # 1. Native Profanity, Slurs & Sexual Content Block
    try:
        await guild.create_automod_rule(
            name="Fort Redfield — Profanity & Slurs",
            event_type=discord.AutoModRuleEventType.message_send,
            trigger=discord.AutoModTrigger(
                type=discord.AutoModRuleTriggerType.keyword_preset,
                presets=discord.AutoModPresets(profanity=True, slurs=True, sexual_content=True),
            ),
            actions=[
                discord.AutoModRuleAction(
                    type=discord.AutoModRuleActionType.block_message,
                    custom_message="Blocked by Fort Redfield AutoMod.",
                ),
                discord.AutoModRuleAction(
                    type=discord.AutoModRuleActionType.send_alert_message,
                    channel_id=LOG_CHANNEL_ID,
                ),
            ],
            enabled=True,
            exempt_roles=exempt_roles,
        )
        results.append("✅ Installed **Native Profanity & Slurs** rule")
    except discord.HTTPException as e:
        results.append(f"⚠️ Profanity rule skipped (likely already exists): `{e.text}`")

    # 2. Native Mention Spam Block + 5m Timeout
    try:
        await guild.create_automod_rule(
            name="Fort Redfield — Mention Spam",
            event_type=discord.AutoModRuleEventType.message_send,
            trigger=discord.AutoModTrigger(
                type=discord.AutoModRuleTriggerType.mention_spam,
                mention_limit=5,
            ),
            actions=[
                discord.AutoModRuleAction(
                    type=discord.AutoModRuleActionType.block_message,
                    custom_message="Mass mentions are blocked in Fort Redfield.",
                ),
                discord.AutoModRuleAction(
                    type=discord.AutoModRuleActionType.timeout,
                    duration=datetime.timedelta(minutes=5),
                ),
                discord.AutoModRuleAction(
                    type=discord.AutoModRuleActionType.send_alert_message,
                    channel_id=LOG_CHANNEL_ID,
                ),
            ],
            enabled=True,
            exempt_roles=exempt_roles,
        )
        results.append("✅ Installed **Native Mention Spam** rule")
    except discord.HTTPException as e:
        results.append(f"⚠️ Mention Spam rule skipped (likely already exists): `{e.text}`")

    await interaction.followup.send(
        "**Native Discord AutoMod Setup:**\n" + "\n".join(results) + "\n*(These run directly on Discord's servers 24/7.)*",
        ephemeral=True,
    )


# ================= MODERATION SLASH COMMANDS =================
@bot.tree.command(name="warn", description="Issue a warning to a member (auto-escalates at 3 & 5 warns)")
@app_commands.checks.has_permissions(moderate_members=True)
async def warn_slash(interaction: discord.Interaction, member: discord.Member, reason: str):
    if member.bot or member == interaction.user:
        return await interaction.response.send_message("You cannot warn that user.", ephemeral=True)
    count, esc = await add_warning_and_escalate(interaction.guild, member, str(interaction.user), reason)
    msg = f"⚠️ Warned {member.mention} (Total: **{count}**).\n**Reason:** {reason}"
    if esc:
        msg += f"\n{esc}"
    await interaction.response.send_message(msg)


@bot.tree.command(name="warnings", description="View a member's warning history")
async def warnings_slash(interaction: discord.Interaction, member: discord.Member):
    records = warnings_db.get(str(interaction.guild.id), {}).get(str(member.id), [])
    if not records:
        return await interaction.response.send_message(f"✅ {member.mention} has a clean record (0 warnings).", ephemeral=True)
    lines = [f"**{i}.** `{r['time']}` — {r['reason']} *(by {r['moderator']})*" for i, r in enumerate(records[-10:], 1)]
    embed = discord.Embed(
        title=f"⚠️ Warnings for {member.display_name} ({len(records)})",
        description="\n".join(lines),
        color=discord.Color.orange(),
    )
    await interaction.response.send_message(embed=embed, ephemeral=True)


@bot.tree.command(name="clearwarnings", description="Clear all warnings for a member")
@app_commands.checks.has_permissions(administrator=True)
async def clearwarnings_slash(interaction: discord.Interaction, member: discord.Member):
    warnings_db.get(str(interaction.guild.id), {}).pop(str(member.id), None)
    save_json(WARNINGS_FILE, warnings_db)
    await interaction.response.send_message(f"🧹 Cleared all warnings for {member.mention}.")


@bot.tree.command(name="timeout", description="Timeout (mute) a member for a set number of minutes")
@app_commands.checks.has_permissions(moderate_members=True)
async def timeout_slash(
    interaction: discord.Interaction,
    member: discord.Member,
    minutes: app_commands.Range[int, 1, 10080],
    reason: str = "No reason provided",
):
    await member.timeout(datetime.timedelta(minutes=minutes), reason=f"{interaction.user}: {reason}")
    embed = discord.Embed(
        title="🔇 Member Timed Out",
        description=f"{member.mention} for **{minutes} min**\n**Reason:** {reason}",
        color=discord.Color.orange(),
        timestamp=discord.utils.utcnow(),
    )
    await send_log(interaction.guild, embed)
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="untimeout", description="Remove timeout from a member")
@app_commands.checks.has_permissions(moderate_members=True)
async def untimeout_slash(interaction: discord.Interaction, member: discord.Member):
    await member.timeout(None, reason=f"Timeout removed by {interaction.user}")
    await interaction.response.send_message(f"🔊 Timeout removed for {member.mention}.")


@bot.tree.command(name="kick", description="Kick a member from the server")
@app_commands.checks.has_permissions(kick_members=True)
async def kick_slash(interaction: discord.Interaction, member: discord.Member, reason: str = "No reason provided"):
    await member.kick(reason=f"{interaction.user}: {reason}")
    embed = discord.Embed(
        title="👢 Member Kicked",
        description=f"**{member}** (`{member.id}`)\n**By:** {interaction.user.mention}\n**Reason:** {reason}",
        color=discord.Color.red(),
        timestamp=discord.utils.utcnow(),
    )
    await send_log(interaction.guild, embed)
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="ban", description="Ban a member from the server")
@app_commands.checks.has_permissions(ban_members=True)
async def ban_slash(interaction: discord.Interaction, member: discord.Member, reason: str = "No reason provided"):
    await member.ban(reason=f"{interaction.user}: {reason}")
    embed = discord.Embed(
        title="🔨 Member Banned",
        description=f"**{member}** (`{member.id}`)\n**By:** {interaction.user.mention}\n**Reason:** {reason}",
        color=discord.Color.dark_red(),
        timestamp=discord.utils.utcnow(),
    )
    await send_log(interaction.guild, embed)
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="unban", description="Unban a user by their Discord User ID")
@app_commands.checks.has_permissions(ban_members=True)
async def unban_slash(interaction: discord.Interaction, user_id: str):
    if not user_id.strip().isdigit():
        return await interaction.response.send_message("❌ Please enter a valid numeric Discord User ID.", ephemeral=True)
    user = await bot.fetch_user(int(user_id.strip()))
    await interaction.guild.unban(user, reason=f"Unbanned by {interaction.user}")
    await interaction.response.send_message(f"✅ Unbanned **{user}** (`{user.id}`).")


# ================= CHANNEL CONTROL COMMANDS =================
@bot.tree.command(name="purge", description="Bulk-delete up to 100 messages in this channel")
@app_commands.checks.has_permissions(manage_messages=True)
async def purge_slash(interaction: discord.Interaction, amount: app_commands.Range[int, 1, 100]):
    await interaction.response.defer(ephemeral=True)
    deleted = await interaction.channel.purge(limit=amount)
    await interaction.followup.send(f"🧹 Deleted **{len(deleted)}** messages.", ephemeral=True)


@bot.tree.command(name="lock", description="Lock this channel so regular members cannot send messages")
@app_commands.checks.has_permissions(manage_channels=True)
async def lock_slash(interaction: discord.Interaction):
    await interaction.channel.set_permissions(interaction.guild.default_role, send_messages=False)
    await interaction.response.send_message("🔒 Channel locked by Command Staff.")


@bot.tree.command(name="unlock", description="Unlock this channel")
@app_commands.checks.has_permissions(manage_channels=True)
async def unlock_slash(interaction: discord.Interaction):
    await interaction.channel.set_permissions(interaction.guild.default_role, send_messages=True)
    await interaction.response.send_message("🔓 Channel unlocked.")


@bot.tree.command(name="slowmode", description="Set slowmode delay (0 to disable)")
@app_commands.checks.has_permissions(manage_channels=True)
async def slowmode_slash(interaction: discord.Interaction, seconds: app_commands.Range[int, 0, 21600]):
    await interaction.channel.edit(slowmode_delay=seconds)
    await interaction.response.send_message(f"⏱️ Slowmode set to **{seconds} seconds**.")


# ================= ROWIFI UNVERIFIED CLEANUP TOOLS =================
@bot.tree.command(name="unverified-check", description="List members missing the Verified role and how long they've been here")
@app_commands.checks.has_permissions(kick_members=True)
async def unverified_check_slash(interaction: discord.Interaction):
    verified_role = discord.utils.get(interaction.guild.roles, name=VERIFIED_ROLE_NAME)
    if not verified_role:
        return await interaction.response.send_message(
            f"❌ Role `{VERIFIED_ROLE_NAME}` not found. Update `VERIFIED_ROLE_NAME` in `main.py`.", ephemeral=True
        )

    now = discord.utils.utcnow()
    unverified = [m for m in interaction.guild.members if not m.bot and verified_role not in m.roles]
    if not unverified:
        return await interaction.response.send_message("✅ Every human member in the server is verified!", ephemeral=True)

    lines = []
    for m in unverified[:25]:
        hrs = int((now - m.joined_at).total_seconds() // 3600) if m.joined_at else 0
        lines.append(f"• {m.mention} (`{hrs}h` in server)")
    embed = discord.Embed(
        title=f"🕵️ Unverified Members ({len(unverified)} total)",
        description="\n".join(lines) + (f"\n*...and {len(unverified) - 25} more*" if len(unverified) > 25 else ""),
        color=discord.Color.gold(),
    )
    await interaction.response.send_message(embed=embed, ephemeral=True)


@bot.tree.command(name="prune-unverified", description="Kick unverified members who have stayed longer than X hours")
@app_commands.checks.has_permissions(administrator=True)
async def prune_unverified_slash(
    interaction: discord.Interaction,
    min_hours: app_commands.Range[int, 1, 720] = 48,
    dry_run: bool = True,
):
    verified_role = discord.utils.get(interaction.guild.roles, name=VERIFIED_ROLE_NAME)
    if not verified_role:
        return await interaction.response.send_message(f"❌ Role `{VERIFIED_ROLE_NAME}` not found.", ephemeral=True)

    await interaction.response.defer(ephemeral=True)
    now = discord.utils.utcnow()
    targets = [
        m for m in interaction.guild.members
        if not m.bot and verified_role not in m.roles and m.joined_at
        and (now - m.joined_at).total_seconds() >= min_hours * 3600
    ]

    if dry_run:
        preview = ", ".join(m.name for m in targets[:20]) or "None"
        return await interaction.followup.send(
            f"🔎 **DRY RUN (no one kicked):** Found **{len(targets)}** unverified members older than `{min_hours}h`:\n`{preview}`\nRe-run with `dry_run: False` to kick them.",
            ephemeral=True,
        )

    kicked = 0
    for m in targets:
        try:
            await m.kick(reason=f"Unverified after {min_hours}h (pruned by {interaction.user})")
            kicked += 1
        except discord.Forbidden:
            pass

    log_embed = discord.Embed(
        title="🧹 Unverified Prune Completed",
        description=f"Kicked **{kicked}/{len(targets)}** unverified members (>{min_hours}h old).\n**Run by:** {interaction.user.mention}",
        color=discord.Color.orange(),
        timestamp=discord.utils.utcnow(),
    )
    await send_log(interaction.guild, log_embed)
    await interaction.followup.send(f"✅ Pruned **{kicked}** unverified members.", ephemeral=True)


# ================= TICKET, EVENT & COMMUNITY COMMANDS =================
@bot.tree.command(name="ticket-panel", description="Post the persistent Fort Redfield Support & RMP Ticket panel")
@app_commands.checks.has_permissions(administrator=True)
async def ticket_panel_slash(interaction: discord.Interaction):
    embed = discord.Embed(
        title="🇬🇧 Fort Redfield — Support & RMP Desk",
        description=(
            "Select the category below to open a private ticket with Fort Redfield Command:\n\n"
            "🎫 **General Support** — Verification help, bugs, or questions\n"
            "🚨 **RMP / Player Report** — Report rule-breakers or exploiters\n"
            "🎖️ **Rank / Division Appeal** — BMT, RMP, TRADOC, or ban appeals"
        ),
        color=discord.Color.gold(),
    )
    await interaction.channel.send(embed=embed, view=TicketPanelView())
    await interaction.response.send_message("✅ Ticket panel posted!", ephemeral=True)


@bot.tree.command(name="event", description="Announce a Fort Redfield Parade, BMT, or Raid Night with RSVP buttons")
@app_commands.checks.has_permissions(manage_events=True)
async def event_slash(interaction: discord.Interaction, title: str, when: str, details: str):
    view = EventRSVPView(title, when, interaction.user, details)
    await interaction.response.send_message(embed=view.build_embed(), view=view)


@bot.tree.command(name="announce", description="Post an official Fort Redfield Command announcement")
@app_commands.checks.has_permissions(manage_messages=True)
async def announce_slash(interaction: discord.Interaction, title: str, message: str, ping_everyone: bool = False):
    embed = discord.Embed(
        title=f"📢 {title}",
        description=message,
        color=discord.Color.gold(),
        timestamp=discord.utils.utcnow(),
    )
    embed.set_footer(text=f"Fort Redfield Command • Issued by {interaction.user.display_name}")
    await interaction.channel.send(content="@everyone" if ping_everyone else None, embed=embed)
    await interaction.response.send_message("✅ Announcement sent.", ephemeral=True)


@bot.tree.command(name="serverinfo", description="Display Fort Redfield server stats & verification breakdown")
async def serverinfo_slash(interaction: discord.Interaction):
    g = interaction.guild
    verified_role = discord.utils.get(g.roles, name=VERIFIED_ROLE_NAME)
    humans = [m for m in g.members if not m.bot]
    ver_count = sum(1 for m in humans if verified_role and verified_role in m.roles)

    embed = discord.Embed(title=f"🇬🇧 {g.name} — Server Intel", color=discord.Color.gold(), timestamp=discord.utils.utcnow())
    if g.icon:
        embed.set_thumbnail(url=g.icon.url)
    embed.add_field(name="Total Humans", value=str(len(humans)), inline=True)
    embed.add_field(name="Verified", value=f"{ver_count} / {len(humans)}", inline=True)
    embed.add_field(name="Unverified", value=str(len(humans) - ver_count), inline=True)
    embed.add_field(name="Channels", value=str(len(g.channels)), inline=True)
    embed.add_field(name="Roles", value=str(len(g.roles)), inline=True)
    embed.add_field(name="Created", value=g.created_at.strftime("%d %b %Y"), inline=True)
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="userinfo", description="Inspect a member's Discord age, join date, and roles")
async def userinfo_slash(interaction: discord.Interaction, member: Optional[discord.Member] = None):
    m = member or interaction.user
    roles = [r.mention for r in m.roles if r != interaction.guild.default_role]
    embed = discord.Embed(title=f"🪪 Personnel File — {m.display_name}", color=m.color, timestamp=discord.utils.utcnow())
    embed.set_thumbnail(url=m.display_avatar.url)
    embed.add_field(name="User ID", value=f"`{m.id}`", inline=True)
    embed.add_field(name="Account Created", value=m.created_at.strftime("%d %b %Y"), inline=True)
    embed.add_field(name="Joined Server", value=m.joined_at.strftime("%d %b %Y") if m.joined_at else "Unknown", inline=True)
    embed.add_field(name=f"Roles ({len(roles)})", value=" ".join(roles[:15]) or "None", inline=False)
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="uptime", description="Check 24/7 bot uptime and ping")
async def uptime_slash(interaction: discord.Interaction):
    embed = discord.Embed(
        title="Fort Redfield Bot Status",
        description=f"🟢 **Online 24/7**\n**Uptime:** `{get_uptime_text()}`\n**Latency:** `{round(bot.latency * 1000)}ms`",
        color=discord.Color.green(),
    )
    await interaction.response.send_message(embed=embed)


# ================= GLOBAL SLASH ERROR HANDLER =================
@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.MissingPermissions):
        msg = "🔒 You don't have permission to use this command."
    else:
        msg = f"❌ Command error: `{error}`"
    if interaction.response.is_done():
        await interaction.followup.send(msg, ephemeral=True)
    else:
        await interaction.response.send_message(msg, ephemeral=True)


# ================= RESILIENT 24/7 RUNNER =================
async def main():
    token = os.environ.get("DISCORD_TOKEN")
    if not token:
        raise ValueError("Missing DISCORD_TOKEN environment variable!")

    # Start keep-alive HTTP server first so Render detects an open port immediately
    web_runner = await start_keep_alive()
    try:
        async with bot:
            await bot.start(token, reconnect=True)
    except discord.HTTPException as e:
        set_bot_ready(False)
        if e.status == 429:
            # Wait 3 minutes before exiting so Render restarts cleanly instead of looping into a Cloudflare ban
            print("[Bot] Discord 429 rate limit hit on shared IP. Cooling down 180s before restart...")
            await asyncio.sleep(180)
        raise
    finally:
        set_bot_ready(False)
        await web_runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
