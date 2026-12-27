import os, re, json, time, asyncio, datetime as dt
from collections import defaultdict, deque
from zoneinfo import ZoneInfo
import discord
from discord import app_commands, ui
from discord.ext import tasks

TOKEN = os.getenv("DISCORD_TOKEN")
TZ = ZoneInfo("Europe/Paris")          # the quota week starts Monday 00:00 in this timezone
DATA = "data.json"
INVITE = re.compile(r"(?:https?://)?(?:www\.)?(?:discord\.gg|discord(?:app)?\.com/invite)/([\w-]+)/?", re.I)
LINK = re.compile(r"https?://\S+|www\.\S+|\b[\w-]+\.(?:com|net|org|gg|io|me|xyz|fr|co|tv|gl|ly)\b(?:/\S*)?", re.I)
REASONS = ["NSFW", "Wrong Ping", "Problem in Ad", "Store", "Other"]
PING_ROLES = discord.AllowedMentions(everyone=False, roles=True, users=True)
USERS = discord.AllowedMentions(everyone=False, roles=False, users=True)
NONE = discord.AllowedMentions.none()

try:
    with open(DATA, encoding="utf-8") as f: DB = json.load(f)
except FileNotFoundError:
    DB = {}

def save():
    with open(DATA + ".tmp", "w", encoding="utf-8") as f: json.dump(DB, f)
    os.replace(DATA + ".tmp", DATA)

def cfg(guild):
    c = DB.setdefault(str(guild.id), {})
    for k in ("welcome", "quota", "sticky", "listings", "threads", "loa", "cooldown"): c.setdefault(k, {})
    for k in ("allowed", "words", "leaves", "counts"): c.setdefault(k, [])
    return c

def is_admin(m): return isinstance(m, discord.Member) and m.guild_permissions.administrator
def is_staff(m): return is_admin(m) or any(r.id == cfg(m.guild).get("staff") for r in getattr(m, "roles", []))

async def reply(i, text, **kw):
    if i.response.is_done(): await i.followup.send(text, ephemeral=True, **kw)
    else: await i.response.send_message(text, ephemeral=True, **kw)

def chunks(text): return [text[n:n + 2000] for n in range(0, len(text), 2000)]

async def get_channel(guild, cid):
    if not cid: return None
    try: return guild.get_channel_or_thread(cid) or await guild.fetch_channel(cid)
    except discord.HTTPException: return None

async def allow_threads(channel, lock=False):
    ow = channel.overwrites_for(channel.guild.default_role)
    ow.send_messages_in_threads = True
    if lock: ow.send_messages = False
    await channel.set_permissions(channel.guild.default_role, overwrite=ow)

async def private_thread(channel, name, members):
    th = await channel.create_thread(name=name[:100], type=discord.ChannelType.private_thread, invitable=False)
    for m in members:
        try: await th.add_user(m)
        except discord.HTTPException: pass
    return th

async def close(thread):
    try: await thread.edit(locked=True, archived=True)
    except discord.HTTPException: pass

async def valid_invite(text, counts=False):
    m = INVITE.search(text)
    if not m: return None
    try: inv = await bot.fetch_invite(m.group(1), with_counts=counts)
    except discord.HTTPException: return None
    return inv if inv.guild else None

# ---------------- submissions ----------------
class SubmitForm(ui.Modal, title="Register a Server"):
    ad = ui.TextInput(label="Paste your ad here", style=discord.TextStyle.paragraph, max_length=2000)
    link = ui.TextInput(label="Paste your link here", max_length=200)

    async def on_submit(self, i):
        await i.response.defer(ephemeral=True)
        c = cfg(i.guild)
        ch = await get_channel(i.guild, c.get("submitted"))
        if not ch: return await reply(i, "Staff need to run /submitted first.")
        inv = await valid_invite(self.link.value, counts=True)
        if not inv: return await reply(i, "That invite link is invalid or expired.")
        ad = INVITE.sub("", self.ad.value).strip() or "No description."
        e = discord.Embed(title=f"🌐 {inv.guild.name}", description=ad, color=0x6C4CF1)
        if inv.guild.icon: e.set_thumbnail(url=inv.guild.icon.url)
        else: e.set_thumbnail(url="https://cdn.discordapp.com/embed/avatars/0.png")
        created = discord.utils.snowflake_time(inv.guild.id)
        e.add_field(name="📅 Server created", value=discord.utils.format_dt(created, "D"))
        e.add_field(name="👥 Members", value=str(inv.approximate_member_count or "Unknown"))
        e.add_field(name="👤 Submitted by", value=i.user.mention)
        created = discord.utils.snowflake_time(inv.guild.id)
        count = inv.approximate_member_count
        e.add_field(name="📅 Created", value=discord.utils.format_dt(created, "D"))
        e.add_field(name="👥 Members", value=str(count) if count is not None else "Unknown")
        e.add_field(name="👤 Submitted by", value=i.user.mention)
        msg = await ch.send(embed=e, view=PartnerButton(), allowed_mentions=NONE)
        c["listings"][str(msg.id)] = {"user": i.user.id, "ad": ad, "link": inv.url, "channel": ch.id}
        save()
        await reply(i, "Your server has been listed!")

class RegisterButton(ui.View):
    def __init__(self): super().__init__(timeout=None)
    @ui.button(label="Register a Server", emoji="📝", style=discord.ButtonStyle.primary, custom_id="register")
    async def go(self, i, _): await i.response.send_modal(SubmitForm())

class PartnerButton(ui.View):
    def __init__(self): super().__init__(timeout=None)
    @ui.button(label="Partner", emoji="🤝", style=discord.ButtonStyle.primary, custom_id="partner")
    async def go(self, i, _):
        await i.response.defer(ephemeral=True)
        c = cfg(i.guild)
        item = c["listings"].get(str(i.message.id))
        if not item: return await reply(i, "This listing no longer exists.")
        if item["user"] == i.user.id: return await reply(i, "This is your own listing.")
        for tid, t in c["threads"].items():
            if t.get("kind") == "chat" and t.get("listing") == i.message.id and t["user"] == i.user.id:
                return await reply(i, f"You already have a thread: <#{tid}>")
        try: owner = await i.guild.fetch_member(item["user"])
        except discord.HTTPException: return await reply(i, "The submitter is no longer here.")
        th = await private_thread(i.channel, f"partner-{i.user.name}-{owner.name}", [i.user, owner])
        c["threads"][str(th.id)] = {"kind": "chat", "user": i.user.id, "listing": i.message.id, "last": time.time()}
        save()
        await th.send(f"{i.user.mention} {owner.mention}", allowed_mentions=USERS)
        for part in chunks(f"{item['ad']}\n{item['link']}"): await th.send(part, allowed_mentions=NONE)
        await reply(i, f"Thread created: {th.mention}")

# ---------------- partnership requests ----------------
class SubmitAdButton(ui.View):
    def __init__(self): super().__init__(timeout=None)
    @ui.button(label="Submit Ad", emoji="📨", style=discord.ButtonStyle.primary, custom_id="submitad")
    async def go(self, i, _):
        await i.response.defer(ephemeral=True)
        c = cfg(i.guild)
        if not all(c.get(k) for k in ("our_ad", "req", "pm", "partnerships")):
            return await reply(i, "Staff need to set up /partner and /ad first.")
        key = str(i.user.id)
        until = c["cooldown"].get(key, 0) + 7200
        if time.time() < until: return await reply(i, f"You can try again <t:{int(until)}:R>.")
        c["cooldown"][key] = time.time()
        try: th = await private_thread(i.channel, f"ad-{i.user.name}", [i.user])
        except discord.HTTPException:
            del c["cooldown"][key]
            return await reply(i, "I couldn't create the thread. Check my permissions.")
        c["threads"][str(th.id)] = {"kind": "ad", "user": i.user.id, "stage": "ad"}
        save()
        await th.send(f"{i.user.mention} Send your ad here.\n-# We do not partner with NSFW servers or stores.", allowed_mentions=USERS)
        await reply(i, f"Continue here: {th.mention}")

async def partner_step(msg, t):
    c = cfg(msg.guild)
    if msg.author.id != t["user"]: return
    if t["stage"] == "ad":
        if not await valid_invite(msg.content):
            return await msg.channel.send("Please send your ad with a valid Discord invite link.")
        t["ad"], t["stage"] = msg.content, "shot"; save()
        for part in chunks(c["our_ad"]): await msg.channel.send(part, allowed_mentions=NONE)
        await msg.channel.send(f"Send a screenshot of our ad posted in your server, with the valid ping, in this thread. Requirements: <#{c['req']}>")
    elif t["stage"] == "shot" and any((a.content_type or "").startswith("image/") for a in msg.attachments):
        role = msg.guild.get_role(c["pm"])
        if not role or not role.members:
            return await msg.channel.send("No partnership manager is available. Please contact staff.")
        t["stage"] = "review"; save()
        for m in role.members:
            try: await msg.channel.add_user(m)
            except discord.HTTPException: pass
        await msg.channel.send(f"{role.mention} Are the ad, screenshot and ping valid?", view=Review(), allowed_mentions=PING_ROLES)

def pm_check(i):
    t = cfg(i.guild)["threads"].get(str(i.channel.id))
    ok = any(r.id == cfg(i.guild).get("pm") for r in i.user.roles) and t and t.get("stage") == "review" and t["user"] != i.user.id
    return t if ok else None

async def deny(i, reason):
    t = pm_check(i)
    if not t: return await reply(i, "You can't review this, or it was already handled.")
    t["stage"] = "done"; save()
    await i.response.send_message("Request denied.", ephemeral=True)
    text = f"Your ad has been denied because of ({reason})"
    try: await (await bot.fetch_user(t["user"])).send(text, allowed_mentions=NONE)
    except discord.HTTPException: await i.channel.send(f"<@{t['user']}> {text}", allowed_mentions=USERS)
    await i.channel.send(f"❌ Denied by {i.user.mention}: {reason}", allowed_mentions=NONE)
    cfg(i.guild)["threads"].pop(str(i.channel.id), None); save()
    await close(i.channel)

class OtherReason(ui.Modal, title="Other reason"):
    reason = ui.TextInput(label="Why is it denied?", max_length=300)
    async def on_submit(self, i): await deny(i, self.reason.value)

class ReasonMenu(ui.View):
    def __init__(self): super().__init__(timeout=300)
    @ui.select(placeholder="Choose a reason", options=[discord.SelectOption(label=r) for r in REASONS])
    async def pick(self, i, select):
        if select.values[0] == "Other": await i.response.send_modal(OtherReason())
        else: await deny(i, select.values[0])

class Review(ui.View):
    def __init__(self): super().__init__(timeout=None)
    @ui.button(label="Accept", style=discord.ButtonStyle.success, custom_id="ad_yes")
    async def yes(self, i, _):
        t = pm_check(i)
        if not t: return await reply(i, "You can't review this, or it was already handled.")
        c = cfg(i.guild)
        t["stage"] = "done"
        await i.response.defer()
        ch = await get_channel(i.guild, c["partnerships"])
        try:
            sent = [await ch.send(p, allowed_mentions=NONE) for p in chunks(t["ad"])]
        except (discord.HTTPException, AttributeError):
            t["stage"] = "review"
            return await reply(i, "I couldn't post in the partnerships channel.")
        c["counts"].append({"user": i.user.id, "n": 1, "time": time.time(), "msg": sent[0].id})
        await i.channel.send(f"✅ Accepted by {i.user.mention}", allowed_mentions=NONE)
        c["threads"].pop(str(i.channel.id), None); save()
        await close(i.channel)
    @ui.button(label="Deny", style=discord.ButtonStyle.danger, custom_id="ad_no")
    async def no(self, i, _):
        if not pm_check(i): return await reply(i, "You can't review this.")
        await i.response.send_message("Why?", view=ReasonMenu(), ephemeral=True)

# ---------------- tickets ----------------
class CloseButton(ui.View):
    def __init__(self): super().__init__(timeout=None)
    @ui.button(label="Close", emoji="🔒", style=discord.ButtonStyle.danger, custom_id="close")
    async def go(self, i, _):
        c = cfg(i.guild); t = c["threads"].get(str(i.channel.id))
        if not is_staff(i.user) and (not t or t["user"] != i.user.id): return await reply(i, "Not allowed.")
        await i.response.send_message("Ticket closed.")
        c["threads"].pop(str(i.channel.id), None); save()
        await close(i.channel)

def ticket_view(label="Open Ticket", color=discord.ButtonStyle.primary):
    view = ui.View(timeout=None)
    b = ui.Button(label=label, emoji="🎫", style=color, custom_id="ticket")
    async def go(i):
        await i.response.defer(ephemeral=True)
        c = cfg(i.guild)
        for tid, t in c["threads"].items():
            if t["kind"] == "ticket" and t["user"] == i.user.id:
                return await reply(i, f"You already have a ticket: <#{tid}>")
        role = i.guild.get_role(c.get("staff") or 0)
        staff = set(role.members if role else []) | {m for m in i.guild.members if is_admin(m) and not m.bot}
        th = await private_thread(i.channel, f"ticket-{i.user.name}", [i.user, *staff])
        c["threads"][str(th.id)] = {"kind": "ticket", "user": i.user.id}; save()
        await th.send(f"{i.user.mention} Staff will be with you soon.", view=CloseButton(), allowed_mentions=USERS)
        await reply(i, f"Ticket created: {th.mention}")
    b.callback = go
    view.add_item(b)
    return view

# ---------------- leave of absence ----------------
class LoaForm(ui.Modal, title="Leave of absence"):
    days = ui.TextInput(label="How many days do you want to request?", max_length=3)
    why = ui.TextInput(label="Why request your LOA?", style=discord.TextStyle.paragraph, max_length=1000)
    async def on_submit(self, i):
        if not self.days.value.isdigit() or int(self.days.value) < 1:
            return await reply(i, "Days must be a number, like 7.")
        await i.response.defer(ephemeral=True)
        admins = [m for m in i.guild.members if is_admin(m) and not m.bot]
        th = await private_thread(i.channel, f"loa-{i.user.name}", admins)
        cfg(i.guild)["loa"][str(th.id)] = {"user": i.user.id, "days": int(self.days.value), "channel": i.channel.id}; save()
        e = discord.Embed(title="🏖️ LOA request", color=0x6C4CF1, description=f"{i.user.mention}\n**Days:** {self.days.value}\n**Reason:** {self.why.value}")
        await th.send(embed=e, view=LoaReview())
        await reply(i, "Your request has been sent.")

class LoaButton(ui.View):
    def __init__(self): super().__init__(timeout=None)
    @ui.button(label="LOA", emoji="🏖️", style=discord.ButtonStyle.primary, custom_id="loa")
    async def go(self, i, _): await i.response.send_modal(LoaForm())

async def decide(i, ok):
    if not is_admin(i.user): return await reply(i, "Administrators only.")
    c = cfg(i.guild); r = c["loa"].pop(str(i.channel.id), None)
    if not r: return await reply(i, "Already handled.")
    if ok: c["leaves"].append({"user": r["user"], "start": time.time(), "end": time.time() + r["days"] * 86400})
    save()
    await i.response.defer()
    text = f"Your LOA request for {r['days']} day(s) has been {'accepted ✅' if ok else 'denied ❌'}."
    try: await (await bot.fetch_user(r["user"])).send(text)
    except discord.HTTPException:
        ch = await get_channel(i.guild, r["channel"])
        if ch: await ch.send(f"<@{r['user']}> {text}", allowed_mentions=USERS)
    await i.channel.delete()

class LoaReview(ui.View):
    def __init__(self): super().__init__(timeout=None)
    @ui.button(label="Accept", style=discord.ButtonStyle.success, custom_id="loa_yes")
    async def yes(self, i, _): await decide(i, True)
    @ui.button(label="Deny", style=discord.ButtonStyle.danger, custom_id="loa_no")
    async def no(self, i, _): await decide(i, False)

# ---------------- bot ----------------
class AdminTree(app_commands.CommandTree):
    async def interaction_check(self, i):
        if i.guild and is_admin(i.user): return True
        await reply(i, "Administrators only.")
        return False

class Bot(discord.Client):
    def __init__(self):
        intents = discord.Intents.default()
        intents.members = intents.message_content = True
        super().__init__(intents=intents, allowed_mentions=NONE)
        self.tree = AdminTree(self)
        self.spam = defaultdict(deque)
        self.locks = defaultdict(asyncio.Lock)
    async def setup_hook(self):
        for v in (RegisterButton(), PartnerButton(), SubmitAdButton(), Review(), CloseButton(), ticket_view(), LoaButton(), LoaReview()):
            self.add_view(v)
        for cmd in self.tree.get_commands():
            cmd.default_permissions = discord.Permissions(administrator=True)
            cmd.guild_only = True
        await self.tree.sync()
        closer.start(); weekly.start()

bot = Bot()
tree = bot.tree

# ---------------- commands ----------------
@tree.command(description="List the commands")
async def help(i):
    await reply(i, "\n".join(f"**/{c.name}**: {c.description}" for c in sorted(tree.get_commands(), key=lambda c: c.name)))

@tree.command(description="Lock a channel")
async def lock(i, channel: discord.TextChannel = None):
    ch = channel or i.channel
    ow = ch.overwrites_for(i.guild.default_role); ow.send_messages = False
    await ch.set_permissions(i.guild.default_role, overwrite=ow)
    await reply(i, f"Locked {ch.mention}")

@tree.command(description="Unlock a channel")
async def unlock(i, channel: discord.TextChannel = None):
    ch = channel or i.channel
    ow = ch.overwrites_for(i.guild.default_role); ow.send_messages = None
    await ch.set_permissions(i.guild.default_role, overwrite=ow)
    await reply(i, f"Unlocked {ch.mention}")

@tree.command(description="Keep a message at the bottom of this channel")
async def sticky(i, message: app_commands.Range[str, 1, 2000]):
    await i.response.defer(ephemeral=True)
    m = await i.channel.send(message)
    cfg(i.guild)["sticky"][str(i.channel.id)] = {"text": message, "msg": m.id}; save()
    await reply(i, "Sticky set.")

@tree.command(description="Remove this channel's sticky")
async def unsticky(i):
    s = cfg(i.guild)["sticky"].pop(str(i.channel.id), None); save()
    if s:
        try: await i.channel.get_partial_message(s["msg"]).delete()
        except discord.HTTPException: pass
    await reply(i, "Sticky removed.")

@tree.command(description="Set the welcome message. Use (user) for the new member")
async def welcome(i, channel: discord.TextChannel, message: app_commands.Range[str, 1, 1800]):
    cfg(i.guild)["welcome"] = {"channel": channel.id, "text": message}; save()
    await reply(i, "Welcome message saved.")

@tree.command(description="Set the staff role that skips anti-spam and the word filter")
async def admins(i, role: discord.Role):
    cfg(i.guild)["staff"] = role.id; save()
    await reply(i, f"Staff role: {role.name}")

words = app_commands.Group(name="wordfilter", description="Manage blocked words")

@words.command(description="Block a word")
async def add(i, word: str):
    c = cfg(i.guild)
    if word.lower() not in c["words"]: c["words"].append(word.lower())
    save(); await reply(i, "Added.")

@words.command(description="Unblock a word")
async def remove(i, word: str):
    c = cfg(i.guild)
    if word.lower() in c["words"]: c["words"].remove(word.lower())
    save(); await reply(i, "Removed.")

@words.command(name="list", description="Show blocked words")
async def list_words(i):
    await reply(i, (", ".join(cfg(i.guild)["words"]) or "No blocked words.")[:2000])

tree.add_command(words)

@tree.command(description="Allow links in this channel")
async def allowlink(i):
    c = cfg(i.guild)
    if i.channel.id not in c["allowed"]: c["allowed"].append(i.channel.id)
    save(); await reply(i, "Links are allowed here.")

@tree.command(description="Block links in this channel again")
async def disallowlink(i):
    c = cfg(i.guild)
    if i.channel.id in c["allowed"]: c["allowed"].remove(i.channel.id)
    save(); await reply(i, "Links are blocked here.")

@tree.command(description="Post a ticket panel")
@app_commands.describe(color="Hex code for the side bar, like #6C4CF1")
@app_commands.choices(button_color=[app_commands.Choice(name=n, value=v) for n, v in (("blue", 1), ("grey", 2), ("green", 3), ("red", 4))])
async def ticket(i, text: app_commands.Range[str, 1, 4000], color: str, button_text: app_commands.Range[str, 1, 80], button_color: int = 1):
    try: col = discord.Color(int(color.lstrip("#"), 16)); assert col.value <= 0xFFFFFF
    except (ValueError, AssertionError): return await reply(i, "Use a hex color like #6C4CF1.")
    await i.response.defer(ephemeral=True)
    await allow_threads(i.channel)
    await i.channel.send(embed=discord.Embed(description=text.replace("\\n", "\n"), color=col), view=ticket_view(button_text, discord.ButtonStyle(button_color)))
    await reply(i, "Ticket panel posted.")

@tree.command(description="Post the Register a Server panel")
async def submit(i):
    e = discord.Embed(title="🌐 Server Submission", color=0x6C4CF1, description="Looking to promote your Discord server?\n\nPress **Register a Server** below and send us your server's ad along with its invite link.\n-# There's no limit on how many listings you can submit.")
    await i.response.defer(ephemeral=True)
    await i.channel.send(embed=e, view=RegisterButton())
    await reply(i, "Panel posted.")

@tree.command(description="Make this the listings channel and lock it")
async def submitted(i):
    await i.response.defer(ephemeral=True)
    await allow_threads(i.channel, lock=True)
    cfg(i.guild)["submitted"] = i.channel.id; save()
    await reply(i, "Listings will appear here.")

@tree.command(description="Post the Partner with us panel")
async def partner(i, pm_role: discord.Role, partnerships: discord.TextChannel):
    await i.response.defer(ephemeral=True)
    c = cfg(i.guild); c["pm"], c["partnerships"] = pm_role.id, partnerships.id; save()
    await allow_threads(i.channel)
    await i.channel.send(embed=discord.Embed(description="# Partner with us", color=0x6C4CF1), view=SubmitAdButton())
    await reply(i, "Panel posted. Make sure /ad is set up too.")

class AdForm(ui.Modal, title="Our server ad"):
    text = ui.TextInput(label="Paste our ad here", style=discord.TextStyle.paragraph, max_length=4000)
    def __init__(self, req): super().__init__(); self.req = req
    async def on_submit(self, i):
        c = cfg(i.guild); c["our_ad"], c["req"] = self.text.value, self.req; save()
        await reply(i, "Ad saved.")

@tree.command(description="Set our ad and the partnership requirements channel")
async def ad(i, requirements: discord.TextChannel):
    await i.response.send_modal(AdForm(requirements.id))

@tree.command(description="Set the weekly link quota")
async def quota(i, links: app_commands.Range[int, 1, 1000], role: discord.Role, channel: discord.TextChannel):
    c = cfg(i.guild)
    c["quota"] = {"links": links, "role": role.id, "channel": channel.id, "week": monday().timestamp(), "since": time.time()}; save()
    await reply(i, f"{role.name} needs {links} links per week. The first full week counted starts next Monday.")

@tree.command(description="Post the leave of absence panel")
async def loa(i):
    await i.response.defer(ephemeral=True)
    await allow_threads(i.channel)
    await i.channel.send(embed=discord.Embed(description="## 🏖️ Request a leave of absence", color=0x6C4CF1), view=LoaButton())
    await reply(i, "Panel posted.")

# ---------------- events ----------------
async def moderate(msg):
    """Returns True if the message was removed."""
    c, m, ch = cfg(msg.guild), msg.author, msg.channel
    bad = None
    if not is_staff(m) and any(re.search(rf"(?<!\w){re.escape(w)}(?!\w)", msg.content, re.I) for w in c["words"]):
        bad = "that word isn't allowed."
    parent = getattr(ch, "parent_id", None)
    pm_post = ch.id == c.get("partnerships") and any(r.id == c.get("pm") for r in getattr(m, "roles", []))
    allowed = is_admin(m) or pm_post or ch.id in c["allowed"] or parent in c["allowed"] or str(ch.id) in c["threads"]
    if not bad and not allowed and LINK.search(msg.content): bad = "links aren't allowed here."
    if not bad: return False
    try:
        await msg.delete()
        await ch.send(f"{m.mention}, {bad}", delete_after=5, allowed_mentions=USERS)
    except discord.HTTPException: pass
    return True

@bot.event
async def on_message(msg):
    if not msg.guild or msg.author.bot and msg.author != bot.user: return
    c = cfg(msg.guild)
    if msg.author != bot.user:
        if isinstance(msg.author, discord.Member) and not is_staff(msg.author):
            q = bot.spam[(msg.guild.id, msg.author.id)]
            now = time.monotonic(); q.append(now)
            while now - q[0] > 5: q.popleft()
            if len(q) > 3:
                q.clear()
                try: await msg.author.timeout(dt.timedelta(minutes=5), reason="Spam")
                except discord.HTTPException: pass
        if await moderate(msg): return
        t = c["threads"].get(str(msg.channel.id))
        if t and t["kind"] == "chat": t["last"] = time.time(); save()
        if t and t["kind"] == "ad": await partner_step(msg, t)
        links = len(LINK.findall(msg.content))
        if msg.channel.id == c.get("partnerships") and links:
            c["counts"].append({"user": msg.author.id, "n": links, "time": time.time(), "msg": msg.id}); save()
    s = c["sticky"].get(str(msg.channel.id))
    if s and msg.id != s["msg"] and not (msg.author == bot.user and msg.content == s["text"]):
        lk = bot.locks[msg.channel.id]
        if lk.locked(): return
        async with lk:
            await asyncio.sleep(3)
            s = c["sticky"].get(str(msg.channel.id))
            if not s: return
            try: await msg.channel.get_partial_message(s["msg"]).delete()
            except discord.HTTPException: pass
            s["msg"] = (await msg.channel.send(s["text"])).id; save()

@bot.event
async def on_message_edit(before, after):
    if after.guild and not after.author.bot and before.content != after.content: await moderate(after)

@bot.event
async def on_raw_message_delete(p):
    if not p.guild_id: return
    c = cfg(discord.Object(p.guild_id))
    c["counts"] = [x for x in c["counts"] if x["msg"] != p.message_id]
    c["listings"].pop(str(p.message_id), None); save()

@bot.event
async def on_member_join(m):
    w = cfg(m.guild)["welcome"]
    ch = m.guild.get_channel(w.get("channel", 0))
    if ch: await ch.send(w["text"].replace("(user)", m.mention), allowed_mentions=USERS)

@bot.event
async def on_raw_member_remove(p):
    guild = bot.get_guild(p.guild_id)
    if not guild: return
    c = cfg(guild)
    for mid, item in list(c["listings"].items()):
        if item["user"] != p.user.id: continue
        ch = await get_channel(guild, item["channel"])
        if ch:
            try: await ch.get_partial_message(int(mid)).delete()
            except discord.HTTPException: pass
        c["listings"].pop(mid, None)
    save()

# ---------------- timers ----------------
def monday():
    now = dt.datetime.now(TZ)
    return dt.datetime.combine(now.date() - dt.timedelta(days=now.weekday()), dt.time(), TZ)

@tasks.loop(minutes=5)
async def closer():
    for guild in bot.guilds:
        c = cfg(guild)
        for tid, t in list(c["threads"].items()):
            if t["kind"] == "chat" and time.time() - t["last"] >= 86400:
                th = await get_channel(guild, int(tid))
                if th: await close(th)
                c["threads"].pop(tid, None); save()

@tasks.loop(minutes=10)
async def weekly():
    for guild in bot.guilds:
        c = cfg(guild); q = c["quota"]; end = monday()
        if not q or q["week"] >= end.timestamp(): continue
        start = (end - dt.timedelta(days=7)).timestamp(); end = end.timestamp()
        role, ch = guild.get_role(q["role"]), guild.get_channel(q["channel"])
        if role and ch and q["since"] <= start:
            for m in role.members:
                if any(l["user"] == m.id and l["start"] < end and l["end"] > start for l in c["leaves"]): continue
                n = sum(x["n"] for x in c["counts"] if x["user"] == m.id and start <= x["time"] < end)
                if n < q["links"]:
                    await ch.send(f"⚠️ Strike: {m.mention} posted {n}/{q['links']} links last week.", allowed_mentions=USERS)
        q["week"] = end
        c["counts"] = [x for x in c["counts"] if x["time"] >= end]
        save()

@closer.before_loop
@weekly.before_loop
async def ready(): await bot.wait_until_ready()

if __name__ == "__main__":
    if not TOKEN: raise SystemExit("Set the DISCORD_TOKEN environment variable first.")
    bot.run(TOKEN)
