import io, os, re, json, random, time, heapq, asyncio, datetime as dt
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
BLUE = 0x87CEFA

def box(text=None, **kw): return discord.Embed(description=text, color=BLUE, **kw)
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
    for k in ("welcome", "quota", "sticky", "servers", "ratings", "feeds", "threads", "loa", "cooldown"): c.setdefault(k, {})
    for k in ("allowed", "words", "leaves", "counts"): c.setdefault(k, [])
    return c

def is_admin(m): return isinstance(m, discord.Member) and m.guild_permissions.administrator
def is_staff(m): return is_admin(m) or any(r.id == cfg(m.guild).get("staff") for r in getattr(m, "roles", []))

async def reply(i, text, **kw):
    if i.response.is_done(): await i.followup.send(embed=box(text), ephemeral=True, **kw)
    else: await i.response.send_message(embed=box(text), ephemeral=True, **kw)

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

async def private_thread(channel, name, members, button=True):
    th = await channel.create_thread(name=name[:100], type=discord.ChannelType.private_thread,
                                     invitable=False, auto_archive_duration=10080)
    for m in members:
        try: await th.add_user(m)
        except discord.HTTPException: pass
    if button: await th.send(embed=box("Press the button to close this thread."), view=CloseButton())
    return th

CLOSING = set()

async def close(thread):
    """Warns everyone, waits 5 seconds, then deletes the thread."""
    if thread.id in CLOSING: return
    CLOSING.add(thread.id)
    try:
        try: await thread.send(embed=box("Closing in 5 seconds."))
        except discord.HTTPException: pass
        await asyncio.sleep(5)
        await thread.delete()
    except discord.HTTPException: pass
    finally: CLOSING.discard(thread.id)

async def valid_invite(text, counts=False):
    m = INVITE.search(text)
    if not m: return None
    try: inv = await bot.fetch_invite(m.group(1), with_counts=counts)
    except discord.HTTPException: return None
    return inv if inv.guild else None

# ---------------- server directory ----------------
TAGS = ["SMP", "Community server", "Store", "Server finder", "MC server", "Service", "Java", "Bedrock"]
SORTS = {"most": "Most members", "fewest": "Fewest members", "best": "Best rating",
         "count": "Most ratings", "close": "Closest to your members", "new": "Newest (all servers)"}
NEVER = "That invite expires or is invalid. Please use an invite link that **never expires**."

async def find_invite(link):
    """Returns the invite for a link or code, or None."""
    m = INVITE.search(link)
    code = m.group(1) if m else link.strip()
    if not re.fullmatch(r"[\w-]+", code): return None
    try: inv = await bot.fetch_invite(code)
    except discord.HTTPException: return None
    return inv if inv.guild else None

def stars(c, gid):
    votes = c["ratings"].get(gid, {}).values()
    return (sum(votes) / len(votes) if votes else 0.0), len(votes)

def live(c): return [(g, s) for g, s in c["servers"].items() if s["ok"]]

def learn(c, uid, tags, points):
    feed = c["feeds"].setdefault(str(uid), {"scores": {}, "seen": [], "last": time.time()})
    for t in tags: feed["scores"][t] = max(-5, min(30, feed["scores"].get(t, 0) + points))

def card(c, gid, s):
    avg, n = stars(c, gid)
    e = box(s["ad"][:4000], title=f"🌐 {s['name']}"[:256])
    e.set_thumbnail(url=s["icon"])
    e.add_field(name="📅 Created", value=f"<t:{s['created']}:D>")
    e.add_field(name="👥 Members", value=str(s["members"]))
    e.add_field(name="⭐ Rating", value=f"{avg:.1f} ({n})" if n else "No ratings yet")
    e.add_field(name="🏷️ Tags", value=", ".join(s["tags"]))
    e.add_field(name="👤 Submitted by", value=f"<@{s['user']}>")
    view = ui.View(timeout=None)
    view.add_item(SrvButton("partner", gid))
    view.add_item(ui.Button(label="Join", emoji="🔗", url=s["link"]))
    view.add_item(SrvButton("rate", gid))
    return e, view

async def show(guild, member, picks, footer, key="thread"):
    """key "thread" holds searches, key "daily" holds the personal feed."""
    c = cfg(guild)
    async with bot.locks[f"feed{member.id}"]:
        feed = c["feeds"].setdefault(str(member.id), {"scores": {}, "seen": [], "last": time.time()})
        th = await get_channel(guild, feed.get(key))
        if th is None:
            parent = await get_channel(guild, c.get("submitted"))
            if parent is None: return None
            name = f"personalfeed({member.name})" if key == "daily" else f"servers-{member.name}"
            th = await private_thread(parent, name, [member], button=False)
            feed[key] = th.id
        else:
            if th.archived: await th.edit(archived=False)
            try: await th.purge(limit=60, check=lambda m: m.author == bot.user)
            except discord.HTTPException: pass
        for gid, s in reversed(picks):   # best match is sent last
            e, view = card(c, gid, s)
            await th.send(embed=e, view=view)
        await th.send(embed=box(footer if picks else "No servers found yet."), view=CloseButton())
        if key == "daily": feed["seen"] = [g for g, _ in picks]
        save()
        return th

def recommend(c, uid):
    """Tiny scoring pass: tag taste + rating + freshness, minus just-seen."""
    feed = c["feeds"].get(str(uid), {})
    taste, seen, now = feed.get("scores", {}), set(feed.get("seen", [])), time.time()
    def score(item):
        gid, s = item
        avg, n = stars(c, gid)
        match = sum(taste.get(t, 0) for t in s["tags"]) / len(s["tags"])
        fresh = max(0, 1 - (now - s["posted"]) / 2592000)
        return match + (avg if n >= 3 else 2.5) + fresh - (3 if gid in seen else 0)
    return heapq.nlargest(25, (x for x in live(c) if x[1]["user"] != uid), key=score)

def search(c, tags, sort, size):
    newest = sorted(live(c), key=lambda x: x[1]["posted"], reverse=True)
    found = {}
    for t in tags:
        found.update([x for x in newest if t in x[1]["tags"]][:25])
    items = sorted(found.items(), key=lambda x: x[1]["posted"], reverse=True)
    if sort == "most": items.sort(key=lambda x: -x[1]["members"])
    elif sort == "fewest": items.sort(key=lambda x: x[1]["members"])
    elif sort == "close": items.sort(key=lambda x: abs(x[1]["members"] - size))
    elif sort == "count": items.sort(key=lambda x: -stars(c, x[0])[1])
    elif sort == "best":
        items.sort(key=lambda x: (-1, -stars(c, x[0])[0]) if stars(c, x[0])[1] >= 3 else (0, 0))
    return items[:25]

class TagPick(ui.View):
    def __init__(self, gid, data):
        super().__init__(timeout=600); self.gid, self.data = gid, data
    @ui.select(placeholder="Choose 1 to 4 tags", min_values=1, max_values=4, options=[discord.SelectOption(label=t) for t in TAGS])
    async def pick(self, i, select):
        c = cfg(i.guild)
        c["servers"][self.gid] = {**self.data, "tags": select.values}
        save()
        await i.response.edit_message(embed=box("Your server has been registered!"), view=None)

class SubmitForm(ui.Modal, title="Register a Server"):
    ad = ui.TextInput(label="Paste your ad here", style=discord.TextStyle.paragraph, max_length=2000)
    link = ui.TextInput(label="Paste your link here", max_length=200)

    async def on_submit(self, i):
        await i.response.defer(ephemeral=True)
        c = cfg(i.guild)
        inv = await find_invite(self.link.value)
        if not inv or inv.expires_at or inv.max_age: return await reply(i, NEVER)
        gid = str(inv.guild.id)
        old = c["servers"].get(gid)
        if old and old["user"] != i.user.id:
            return await reply(i, "That server is already registered by someone else.")
        icon = inv.guild.icon.url if inv.guild.icon else "https://cdn.discordapp.com/embed/avatars/0.png"
        data = {"user": i.user.id, "ad": INVITE.sub("", self.ad.value).strip() or "No description.",
                "link": inv.url, "code": inv.code, "name": inv.guild.name, "icon": icon,
                "created": int(discord.utils.snowflake_time(inv.guild.id).timestamp()),
                "members": inv.approximate_member_count or 0, "posted": time.time(), "ok": True}
        await reply(i, "Choose your server's tags.", view=TagPick(gid, data))

class RegisterButton(ui.View):
    def __init__(self): super().__init__(timeout=None)
    @ui.button(label="Register a Server", emoji="📝", style=discord.ButtonStyle.primary, custom_id="register")
    async def go(self, i, _): await i.response.send_modal(SubmitForm())

async def deliver(i, picks, footer):
    th = await show(i.guild, i.user, picks, footer)
    await reply(i, f"Your servers are here: {th.mention}" if th else "Staff need to run /submitted first.")

class SizeForm(ui.Modal, title="Your server"):
    size = ui.TextInput(label="How many members does your server have?", max_length=8)
    def __init__(self, tags): super().__init__(); self.tags = tags
    async def on_submit(self, i):
        if not self.size.value.isdecimal(): return await reply(i, "Please enter a number.")
        await i.response.defer(ephemeral=True)
        await deliver(i, search(cfg(i.guild), self.tags, "close", int(self.size.value)), "Here are the servers closest to yours.")

class BrowseMenu(ui.View):
    def __init__(self):
        super().__init__(timeout=600); self.tags, self.sort = [], None
    @ui.select(placeholder="What are you searching for?", max_values=len(TAGS) + 1, options=[discord.SelectOption(label=t) for t in TAGS + ["A little bit of everything"]])
    async def what(self, i, select):
        self.tags = TAGS if "A little bit of everything" in select.values else list(select.values)
        await i.response.defer()
    @ui.select(placeholder="How should they be sorted?", options=[discord.SelectOption(label=v, value=k) for k, v in SORTS.items()])
    async def how(self, i, select):
        self.sort = select.values[0]
        await i.response.defer()
    @ui.button(label="Show servers", style=discord.ButtonStyle.success)
    async def run(self, i, _):
        if not self.tags or not self.sort: return await reply(i, "Answer both questions first.")
        c = cfg(i.guild)
        learn(c, i.user.id, self.tags, 1); save()
        if self.sort == "close": return await i.response.send_modal(SizeForm(self.tags))
        await i.response.defer(ephemeral=True)
        await deliver(i, search(c, self.tags, self.sort, 0), "Here are the servers you asked for.")

FIND_COOLDOWN = {}

async def cooling(i):
    key, now = (i.guild.id, i.user.id), time.monotonic()
    left = FIND_COOLDOWN.get(key, 0) - now
    if left > 0:
        await reply(i, f"Please wait {int(left) + 1} seconds.")
        return True
    FIND_COOLDOWN[key] = now + 20
    return False

class BrowsePanel(ui.View):
    def __init__(self): super().__init__(timeout=None)
    @ui.button(label="Browse Servers", emoji="🔎", style=discord.ButtonStyle.primary, custom_id="browse")
    async def browse(self, i, _):
        if await cooling(i): return
        await reply(i, "Tell me what you're looking for.", view=BrowseMenu())
    @ui.button(label="Explore", emoji="🧭", style=discord.ButtonStyle.success, custom_id="explore")
    async def explore(self, i, _):
        if await cooling(i): return
        await i.response.defer(ephemeral=True)
        c = cfg(i.guild)
        feed = c["feeds"].setdefault(str(i.user.id), {"scores": {}, "seen": []})
        feed["last"] = time.time()
        newest = sorted(live(c), key=lambda x: x[1]["posted"], reverse=True)[:25]
        await deliver(i, newest, "Here are the 25 latest servers. Your personal picks are in your personalfeed thread.")

class StarButtons(ui.View):
    def __init__(self, gid):
        super().__init__(timeout=300)
        for n in range(1, 6):
            b = ui.Button(label=f"{n} ⭐", style=discord.ButtonStyle.secondary)
            b.callback = self.vote(gid, n)
            self.add_item(b)
    def vote(self, gid, n):
        async def cb(i):
            c = cfg(i.guild)
            s = c["servers"].get(gid)
            if not s: return await reply(i, "That server is no longer listed.")
            c["ratings"].setdefault(gid, {})[str(i.user.id)] = n
            learn(c, i.user.id, s["tags"], 2 if n >= 4 else -1 if n <= 2 else 0); save()
            await i.response.edit_message(embed=box(f"You gave **{s['name']}** {n} ⭐"), view=None)
        return cb

async def ask_rating(i, gid):
    s = cfg(i.guild)["servers"].get(gid)
    if not s: return await reply(i, "That server isn't registered.")
    if s["user"] == i.user.id: return await reply(i, "You can't rate your own server.")
    await reply(i, f"Rate **{s['name']}**", view=StarButtons(gid))

async def start_partner(i, gid):
    await i.response.defer(ephemeral=True)
    c = cfg(i.guild)
    s = c["servers"].get(gid)
    if not s or not s["ok"]: return await reply(i, "This server is no longer listed.")
    if s["user"] == i.user.id: return await reply(i, "This is your own server.")
    for tid, t in c["threads"].items():
        if t.get("kind") == "chat" and t.get("server") == gid and t["user"] == i.user.id:
            return await reply(i, f"You already have a thread: <#{tid}>")
    try: owner = await i.guild.fetch_member(s["user"])
    except discord.HTTPException: return await reply(i, "The submitter is no longer here.")
    parent = await get_channel(i.guild, c.get("submitted"))
    if not parent: return await reply(i, "Staff need to run /submitted first.")
    th = await private_thread(parent, f"partner-{i.user.name}-{owner.name}", [i.user, owner])
    c["threads"][str(th.id)] = {"kind": "chat", "user": i.user.id, "server": gid, "last": time.time()}
    learn(c, i.user.id, s["tags"], 3); save()
    await th.send(f"{i.user.mention} {owner.mention}", allowed_mentions=USERS)
    for part in chunks(f"{s['ad']}\n{s['link']}"): await th.send(part, allowed_mentions=NONE)
    await reply(i, f"Thread created: {th.mention}")

class SrvButton(ui.DynamicItem[ui.Button], template=r"srv:(?P<act>partner|rate):(?P<gid>\d+)"):
    def __init__(self, act, gid):
        partner = act == "partner"
        super().__init__(ui.Button(label="Partner" if partner else "Rate", emoji="🤝" if partner else "⭐",
                                   style=discord.ButtonStyle.primary if partner else discord.ButtonStyle.secondary,
                                   custom_id=f"srv:{act}:{gid}"))
        self.act, self.gid = act, gid
    @classmethod
    async def from_custom_id(cls, i, item, match): return cls(match["act"], match["gid"])
    async def callback(self, i):
        if self.act == "partner": await start_partner(i, self.gid)
        else: await ask_rating(i, self.gid)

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
        await th.send(i.user.mention, embed=box("Send your ad here.\n-# We do not partner with NSFW servers or stores."), allowed_mentions=USERS)
        await reply(i, f"Continue here: {th.mention}")

async def partner_step(msg, t):
    c = cfg(msg.guild)
    if msg.author.id != t["user"]: return
    if t["stage"] == "ad":
        if not (INVITE.search(msg.content) and await find_invite(msg.content)):
            return await msg.channel.send(embed=box("Please send your ad with a valid Discord invite link."))
        t["ad"], t["stage"] = msg.content, "shot"; save()
        for part in chunks(c["our_ad"]): await msg.channel.send(part, allowed_mentions=NONE)
        await msg.channel.send(embed=box(f"Send a screenshot of our ad posted in your server, with the valid ping, in this thread. Requirements: <#{c['req']}>"))
    elif t["stage"] == "shot" and any((a.content_type or "").startswith("image/") for a in msg.attachments):
        role = msg.guild.get_role(c["pm"])
        if not role or not role.members:
            return await msg.channel.send(embed=box("No partnership manager is available. Please contact staff."))
        t["stage"] = "review"; save()
        for m in role.members:
            try: await msg.channel.add_user(m)
            except discord.HTTPException: pass
        await msg.channel.send(role.mention, embed=box("Are the ad, screenshot and ping valid?"), view=Review(), allowed_mentions=PING_ROLES)

def pm_check(i):
    t = cfg(i.guild)["threads"].get(str(i.channel.id))
    ok = any(r.id == cfg(i.guild).get("pm") for r in i.user.roles) and t and t.get("stage") == "review" and t["user"] != i.user.id
    return t if ok else None

async def deny(i, reason):
    t = pm_check(i)
    if not t: return await reply(i, "You can't review this, or it was already handled.")
    t["stage"] = "done"; save()
    await reply(i, "Request denied.")
    text = f"Your ad has been denied because of ({reason})"
    try: await (await bot.fetch_user(t["user"])).send(embed=box(text))
    except discord.HTTPException: await i.channel.parent.send(f"<@{t['user']}>", embed=box(text), allowed_mentions=USERS, delete_after=60)
    await i.channel.send(embed=box(f"❌ Denied by {i.user.mention}: {reason}"))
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
            sent = [await ch.send(embed=box(t["ad"]))]
        except (discord.HTTPException, AttributeError):
            t["stage"] = "review"
            return await reply(i, "I couldn't post in the partnerships channel.")
        c["counts"].append({"user": i.user.id, "n": 1, "time": time.time(), "msg": sent[0].id})
        await i.channel.send(embed=box(f"✅ Accepted by {i.user.mention}"))
        c["threads"].pop(str(i.channel.id), None); save()
        await close(i.channel)
    @ui.button(label="Deny", style=discord.ButtonStyle.danger, custom_id="ad_no")
    async def no(self, i, _):
        if not pm_check(i): return await reply(i, "You can't review this.")
        await reply(i, "Why?", view=ReasonMenu())

# ---------------- tickets ----------------
class CloseButton(ui.View):
    def __init__(self): super().__init__(timeout=None)
    @ui.button(label="Close", emoji="🔒", style=discord.ButtonStyle.danger, custom_id="close")
    async def go(self, i, _):
        if not isinstance(i.channel, discord.Thread): return await reply(i, "This only works in a thread.")
        if i.channel.id in CLOSING: return await reply(i, "Already closing.")
        await i.response.defer()
        t = cfg(i.guild)["threads"].get(str(i.channel.id))
        if t and t["kind"] == "ticket" and is_admin(i.user) and t["user"] != i.user.id:
            try: await (await bot.fetch_user(t["user"])).send(embed=box(f"Your ticket in **{i.guild.name}** has been closed."))
            except discord.HTTPException: pass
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
        await th.send(i.user.mention, embed=box("Staff will be with you soon."), allowed_mentions=USERS)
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
        e = discord.Embed(title="🏖️ LOA request", color=BLUE, description=f"{i.user.mention}\n**Days:** {self.days.value}\n**Reason:** {self.why.value}")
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
    try: await (await bot.fetch_user(r["user"])).send(embed=box(text))
    except discord.HTTPException:
        ch = await get_channel(i.guild, r["channel"])
        if ch: await ch.send(f"<@{r['user']}>", embed=box(text), allowed_mentions=USERS)
    await close(i.channel)

class LoaReview(ui.View):
    def __init__(self): super().__init__(timeout=None)
    @ui.button(label="Accept", style=discord.ButtonStyle.success, custom_id="loa_yes")
    async def yes(self, i, _): await decide(i, True)
    @ui.button(label="Deny", style=discord.ButtonStyle.danger, custom_id="loa_no")
    async def no(self, i, _): await decide(i, False)

# ---------------- bot ----------------
PUBLIC = {"rate", "unrate", "ratelb", "quota", "quotalb"}

class AdminTree(app_commands.CommandTree):
    async def interaction_check(self, i):
        if i.guild and (is_admin(i.user) or i.command.name in PUBLIC): return True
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
        self.add_dynamic_items(SrvButton)
        for v in (RegisterButton(), BrowsePanel(), SubmitAdButton(), Review(), CloseButton(), ticket_view(), LoaButton(), LoaReview(), enter_view(), RerollView()):
            self.add_view(v)
        for cmd in self.tree.get_commands():
            if cmd.name not in PUBLIC: cmd.default_permissions = discord.Permissions(administrator=True)
            cmd.guild_only = True
        await self.tree.sync()
        closer.start(); weekly.start(); picks.start(); check_links.start(); reminders.start(); draws.start()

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
    m = await i.channel.send(embed=box(message))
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
async def allowlink(i, category: discord.CategoryChannel = None):
    c = cfg(i.guild); target = category or i.channel
    if target.id not in c["allowed"]: c["allowed"].append(target.id)
    save(); await reply(i, f"Links are allowed in {target.name}.")

@tree.command(description="Block links in this channel or a category again")
async def disallowlink(i, category: discord.CategoryChannel = None):
    c = cfg(i.guild); target = category or i.channel
    if target.id in c["allowed"]: c["allowed"].remove(target.id)
    save(); await reply(i, f"Removed the link permission for {target.name}.")

@tree.command(description="Post a ticket panel")
@app_commands.choices(button_color=[app_commands.Choice(name=n, value=v) for n, v in (("blue", 1), ("grey", 2), ("green", 3), ("red", 4))])
async def ticket(i, text: app_commands.Range[str, 1, 4000], button_text: app_commands.Range[str, 1, 80], button_color: int = 1):
    await i.response.defer(ephemeral=True)
    await allow_threads(i.channel)
    await i.channel.send(embed=box(text.replace("\\n", "\n")), view=ticket_view(button_text, discord.ButtonStyle(button_color)))
    await reply(i, "Ticket panel posted.")

@tree.command(description="Post the Register a Server panel")
async def submit(i):
    await i.response.defer(ephemeral=True)
    await i.channel.send(embed=box("Looking to promote your Discord server?\n\nPress **Register a Server** below and send us your ad with an invite link that never expires.\n-# There's no limit on how many servers you can register.", title="🌐 Server Submission"), view=RegisterButton())
    await reply(i, "Panel posted.")

@tree.command(description="Post the Browse and Explore panel here")
async def submitted(i):
    await i.response.defer(ephemeral=True)
    await allow_threads(i.channel, lock=True)
    cfg(i.guild)["submitted"] = i.channel.id; save()
    await i.channel.send(embed=box("Find your perfect server. Browse with your own filters, or explore the latest ones.", title="🔎 Find a Server"), view=BrowsePanel())
    await reply(i, "Panel posted.")

class SayForm(ui.Modal, title="Say"):
    text = ui.TextInput(label="Your message", style=discord.TextStyle.paragraph, max_length=4000)
    async def on_submit(self, i):
        await i.response.defer(ephemeral=True)
        await i.channel.send(embed=box(self.text.value))
        await reply(i, "Posted.")

@tree.command(description="Post your text in a box")
async def say(i):
    await i.response.send_modal(SayForm())

async def lookup(i, link):
    inv = await find_invite(link)
    gid = str(inv.guild.id) if inv else None
    return gid if gid in cfg(i.guild)["servers"] else None

@tree.command(description="Rate a registered server")
async def rate(i, link: str):
    await i.response.defer(ephemeral=True)
    gid = await lookup(i, link)
    if not gid: return await reply(i, "That server isn't registered.")
    await ask_rating(i, gid)

@tree.command(description="Remove your rating")
async def unrate(i, link: str):
    await i.response.defer(ephemeral=True)
    gid = await lookup(i, link)
    c = cfg(i.guild)
    if not gid or not c["ratings"].get(gid, {}).pop(str(i.user.id), None): return await reply(i, "You haven't rated that server.")
    save(); await reply(i, "Your rating was removed.")

@tree.command(description="Best rated servers (3 ratings minimum)")
async def ratelb(i):
    c = cfg(i.guild)
    rows = [(*stars(c, g), v["name"]) for g, v in live(c) if stars(c, g)[1] >= 3]
    rows.sort(key=lambda r: (-r[0], -r[1]))
    text = "\n".join(f"**{n}.** {name}: {avg:.1f} ⭐ ({count})" for n, (avg, count, name) in enumerate(rows[:10], 1))
    await i.response.send_message(embed=box(text or "No server has 3 ratings yet.", title="🏆 Best rated servers"))

@tree.command(description="Post the Partner with us panel")
async def partner(i, pm_role: discord.Role, partnerships: discord.TextChannel):
    await i.response.defer(ephemeral=True)
    c = cfg(i.guild); c["pm"], c["partnerships"] = pm_role.id, partnerships.id; save()
    await allow_threads(i.channel)
    await i.channel.send(embed=box("# Partner with us"), view=SubmitAdButton())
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

@tree.command(description="Set the weekly partnership and message quota")
async def quotasetup(i, partnerships: app_commands.Range[int, 0, 1000], messages: app_commands.Range[int, 0, 100000],
                     message_channel: discord.TextChannel, role: discord.Role, strike_channel: discord.TextChannel,
                     partnership_channel: discord.TextChannel = None):
    c = cfg(i.guild)
    if partnership_channel: c["partnerships"] = partnership_channel.id
    if not c.get("partnerships"): return await reply(i, "Please also choose the partnership_channel.")
    c["quota"] = {"links": partnerships, "messages": messages, "msg_channel": message_channel.id, "role": role.id,
                  "channel": strike_channel.id, "week": monday().timestamp(), "since": time.time()}; save()
    await reply(i, f"{role.name} needs {partnerships} partnerships and {messages} messages in {message_channel.mention} per week. Strikes start with the first full week.")

@tree.command(description="See your progress on this week's quota")
async def quota(i):
    c = cfg(i.guild); q = c["quota"]
    if not q: return await reply(i, "No quota has been set up yet.")
    if not is_admin(i.user) and not any(r.id == q["role"] for r in i.user.roles): return await reply(i, "You don't have a quota.")
    start = monday()
    links = sum(x["n"] for x in c["counts"] if x["user"] == i.user.id and x["time"] >= start.timestamp())
    sent = c.get("msgs", {}).get(str(int(start.timestamp())), {}).get(str(i.user.id), 0)
    end = int((start + dt.timedelta(days=7)).timestamp())
    await reply(i, f"**Your weekly quota**\n🤝 Partnerships: {links}/{q['links']}\n💬 Messages: {sent}/{q.get('messages', 0)}\n⏳ Week ends <t:{end}:R> (<t:{end}:F>)")

def progress(c, uid, start, end):
    links = sum(x["n"] for x in c["counts"] if x["user"] == uid and start <= x["time"] < end)
    return links, c.get("msgs", {}).get(str(int(start)), {}).get(str(uid), 0)

def excused(c, uid, start, end):
    return any(l["user"] == uid and l["start"] < end and l["end"] > start for l in c["leaves"])

@tree.command(description="This week's most active staff")
async def quotalb(i):
    c = cfg(i.guild); q = c["quota"]
    if not q: return await reply(i, "No quota has been set up yet.")
    role = i.guild.get_role(q["role"])
    if not role: return await reply(i, "The quota role no longer exists.")
    start = monday(); end = (start + dt.timedelta(days=7)).timestamp()
    rows = sorted(((*progress(c, m.id, start.timestamp(), end), m.id) for m in role.members if not m.bot), reverse=True)[:10]
    text = "\n".join(f"**{n}.** <@{uid}>: {l} partnerships, {sent} messages" for n, (l, sent, uid) in enumerate(rows, 1))
    await i.response.send_message(embed=box("**🏆 Staff this week**\n" + (text or "No staff found.")))

strikes = app_commands.Group(name="strikes", description="View or remove staff strikes")

@strikes.command(name="view", description="See a member's strikes")
async def strike_view(i, member: discord.Member):
    mine = [x for x in cfg(i.guild).get("strikes", []) if x["user"] == member.id]
    text = "\n".join(f"**{n}.** <t:{int(x['time'])}:D>: {x['reason']}" for n, x in enumerate(mine, 1))
    await reply(i, (f"{member.mention} has {len(mine)} strike(s).\n{text}")[:4000])

@strikes.command(name="remove", description="Remove one strike, using its number from /strikes view")
async def strike_remove(i, member: discord.Member, number: app_commands.Range[int, 1]):
    c = cfg(i.guild)
    mine = [x for x in c.get("strikes", []) if x["user"] == member.id]
    if number > len(mine): return await reply(i, "That strike doesn't exist.")
    c["strikes"].remove(mine[number - 1]); save()
    await reply(i, f"Strike {number} removed from {member.mention}.")

tree.add_command(strikes)

@tree.command(description="Get a private copy of this server's bot data")
async def backup(i):
    data = json.dumps({str(i.guild.id): cfg(i.guild)}).encode("utf-8")
    await reply(i, "Here is your backup. Keep it private and never upload it to a public GitHub.",
                file=discord.File(io.BytesIO(data), filename="data.json"))

@tree.command(description="Post the leave of absence panel")
async def loa(i):
    await i.response.defer(ephemeral=True)
    await allow_threads(i.channel)
    await i.channel.send(embed=discord.Embed(description="## 🏖️ Request a leave of absence", color=BLUE), view=LoaButton())
    await reply(i, "Panel posted.")

# ---------------- giveaways ----------------
def giveaways(guild): return cfg(guild).setdefault("giveaways", {})

def seconds(text):
    text = text.lower().replace(" ", "")
    if not re.fullmatch(r"(\d+[smhdw])+", text): return 0
    unit = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
    return sum(int(n) * unit[u] for n, u in re.findall(r"(\d+)([smhdw])", text))

def invited(g, uid): return len(g.get("inv", {}).get(str(uid), []))
def qualifies(g, uid): return uid in g.get("added", []) or invited(g, uid) >= g.get("need", 0)

INVITES = {}   # guild id -> {code: (uses, inviter id, max uses)}

async def snapshot(guild):
    try: found = await guild.invites()
    except discord.HTTPException: return None
    return {v.code: (v.uses or 0, v.inviter.id if v.inviter else None, v.max_uses or 0) for v in found}

async def track_join(member):
    guild = member.guild
    async with bot.locks[f"inv{guild.id}"]:
        old, new = INVITES.get(guild.id), await snapshot(guild)
        if new is None: return
        INVITES[guild.id] = new
        if old is None or member.bot: return
        used = [v[1] for code, v in new.items() if v[0] > old.get(code, (0,))[0]]
        if not used:   # a limited invite disappears after its last use
            used = [v[1] for code, v in old.items() if code not in new and v[2] and v[0] == v[2] - 1]
        if len(used) != 1 or not used[0] or used[0] == member.id: return
        inviter = used[0]
        for g in list(giveaways(guild).values()):
            if g["ended"] or not g.get("need") or time.time() >= g["end"]: continue
            if any(member.id in ids for ids in g["inv"].values()): continue
            g["inv"].setdefault(str(inviter), []).append(member.id); save()
            n = invited(g, inviter)
            if n >= g["need"] and inviter not in g["notified"]:
                g["notified"].append(inviter); save()
                ch = await get_channel(guild, g["channel"])
                if ch:
                    try: await ch.send(f"<@{inviter}> has now {n} invite(s), you can now participate in the event", allowed_mentions=USERS)
                    except discord.HTTPException: pass

def enter_view(label="Enter", style=discord.ButtonStyle.primary, disabled=False):
    view = ui.View(timeout=None)
    b = ui.Button(label=label, emoji="🎉", style=style, custom_id="gw_enter", disabled=disabled)
    async def go(i):
        g = giveaways(i.guild).get(str(i.message.id))
        if not g or g["ended"] or time.time() >= g["end"]: return await reply(i, "This giveaway has ended.")
        if not qualifies(g, i.user.id):
            return await reply(i, f"You have {invited(g, i.user.id)}/{g['need']} invites. Invite more people to enter.")
        if i.user.id in g["entries"]: return await reply(i, "You're already entered.")
        g["entries"].append(i.user.id); save()
        await reply(i, "You're entered. Good luck!")
    b.callback = go
    view.add_item(b)
    return view

async def draw(guild, g, exclude=()):
    pool = []
    for uid in g["entries"]:
        if uid in exclude or not qualifies(g, uid): continue
        try: await guild.fetch_member(uid)
        except discord.NotFound: continue
        except discord.HTTPException: pass
        pool.append(uid)
    return random.sample(pool, min(g["winners"], len(pool)))

async def announce(channel, g, won):
    mentions = " ".join(f"<@{u}>" for u in won)
    text = f"🎉 Winners: {mentions}" if won else "No eligible entries."
    m = await channel.send(mentions or None, embed=box(f"{text}\n\n{g['text']}"[:4096]), view=RerollView(), allowed_mentions=USERS)
    g["result"] = m.id
    g["past"] = g.get("past", []) + won
    save()

class RerollView(ui.View):
    def __init__(self): super().__init__(timeout=None)
    @ui.button(label="Reroll", emoji="🔁", style=discord.ButtonStyle.secondary, custom_id="gw_reroll")
    async def go(self, i, _):
        if not is_admin(i.user): return await reply(i, "Administrators only.")
        await i.response.defer(ephemeral=True)
        g = next((g for g in giveaways(i.guild).values() if g.get("result") == i.message.id), None)
        if not g: return await reply(i, "This giveaway can't be rerolled.")
        won = await draw(i.guild, g, set(g.get("past", [])))
        if not won: return await reply(i, "There is nobody else to pick.")
        try: await i.message.edit(view=None)
        except discord.HTTPException: pass
        await announce(i.channel, g, won)
        await reply(i, "Rerolled.")

@tasks.loop(seconds=10)
async def draws():
    for guild in bot.guilds:
        for mid, g in list(giveaways(guild).items()):
            if g["ended"] or time.time() < g["end"]: continue
            ch = await get_channel(guild, g["channel"])
            if not ch: continue
            try:
                await ch.get_partial_message(int(mid)).edit(view=enter_view(g["label"], discord.ButtonStyle(g["style"]), True))
                await announce(ch, g, await draw(guild, g))
                g["ended"] = True; save()
            except discord.NotFound:
                giveaways(guild).pop(mid, None); save()
            except discord.HTTPException: pass

@draws.before_loop
async def draws_ready(): await bot.wait_until_ready()

@tree.command(description="Start a giveaway. Time like 30m, 2h, 3d or 1w")
@app_commands.rename(duration="time")
@app_commands.choices(button_color=[app_commands.Choice(name=n, value=v) for n, v in (("blue", 1), ("grey", 2), ("green", 3), ("red", 4))])
async def giveawaycreate(i, text: app_commands.Range[str, 1, 3000], button_text: app_commands.Range[str, 1, 80],
                         button_color: int, duration: str, winners: app_commands.Range[int, 1, 50]):
    length = seconds(duration)
    if not 10 <= length <= 5184000: return await reply(i, "Use a time between 10s and 60d, like 30m, 2h or 3d.")
    await i.response.defer(ephemeral=True)
    end = int(time.time()) + length
    body = text.replace("\\n", "\n")
    m = await i.channel.send(embed=box(f"{body}\n\n⏳ Ends <t:{end}:R>\n🏆 Winners: {winners}", title="🎉 Giveaway"),
                             view=enter_view(button_text, discord.ButtonStyle(button_color)))
    giveaways(i.guild)[str(m.id)] = {"channel": i.channel.id, "text": body, "label": button_text, "style": button_color,
                                     "end": end, "winners": winners, "entries": [], "ended": False}
    save()
    await reply(i, "Giveaway started.")

@tree.command(description="Giveaway you enter by inviting people. Time like 2h, 3d or 1w")
@app_commands.rename(duration="time")
@app_commands.choices(button_color=[app_commands.Choice(name=n, value=v) for n, v in (("blue", 1), ("grey", 2), ("green", 3), ("red", 4))])
async def invitegiveaway(i, invites: app_commands.Range[int, 1, 1000], winners: app_commands.Range[int, 1, 50], duration: str,
                         text: app_commands.Range[str, 1, 3000], button_text: app_commands.Range[str, 1, 80], button_color: int):
    length = seconds(duration)
    if not 10 <= length <= 5184000: return await reply(i, "Use a time between 10s and 60d, like 30m, 2h or 3d.")
    await i.response.defer(ephemeral=True)
    now = await snapshot(i.guild)
    if now is None: return await reply(i, "I need the Manage Server permission to count invites.")
    INVITES[i.guild.id] = now
    end = int(time.time()) + length
    body = text.replace("\\n", "\n")
    m = await i.channel.send(embed=box(f"{body}\n\n📨 Invites needed: {invites}\n⏳ Ends <t:{end}:R>\n🏆 Winners: {winners}", title="🎉 Invite Giveaway"),
                             view=enter_view(button_text, discord.ButtonStyle(button_color)))
    giveaways(i.guild)[str(m.id)] = {"channel": i.channel.id, "text": body, "label": button_text, "style": button_color,
                                     "end": end, "winners": winners, "entries": [], "ended": False,
                                     "need": invites, "inv": {}, "notified": []}
    save()
    await reply(i, "Invite giveaway started. Counting invites from now.")

@tree.command(description="Enter someone into the latest active giveaway")
async def addgiveaway(i, user: discord.Member):
    if user.bot: return await reply(i, "Bots can't enter giveaways.")
    active = {k: g for k, g in giveaways(i.guild).items() if not g["ended"] and time.time() < g["end"]}
    here = [k for k, g in active.items() if g["channel"] == i.channel.id]
    if not active: return await reply(i, "There is no active giveaway.")
    g = active[max(here or active, key=int)]
    if user.id not in g.setdefault("added", []): g["added"].append(user.id)
    if user.id not in g["entries"]: g["entries"].append(user.id)
    save()
    await reply(i, f"{user.mention} is entered in the giveaway in <#{g['channel']}>.")

@tree.command(description="Delete a giveaway (message link, or the latest one here)")
async def giveawaydelete(i, message: str = None):
    await i.response.defer(ephemeral=True)
    all_g = giveaways(i.guild)
    if message:
        mid = message.strip().rstrip("/").split("/")[-1]
    else:
        here = [k for k, g in all_g.items() if g["channel"] == i.channel.id]
        mid = max(here, key=int) if here else None
    g = all_g.pop(mid, None)
    if not g: return await reply(i, "I couldn't find that giveaway.")
    save()
    ch = await get_channel(i.guild, g["channel"])
    for x in (int(mid), g.get("result")):
        if ch and x:
            try: await ch.get_partial_message(x).delete()
            except discord.HTTPException: pass
    await reply(i, "Giveaway deleted.")

@tree.command(description="Number of entries (server owner only)")
async def giveawayentries(i):
    if i.user.id != i.guild.owner_id: return await reply(i, "Only the server owner can see this.")
    rows = [f"{'Ended' if g['ended'] else 'Running'}: {g['text'][:60]} | {len(g['entries'])} entries"
            for g in giveaways(i.guild).values() if g["channel"] == i.channel.id]
    await reply(i, "\n".join(rows[-15:]) or "No giveaways in this channel.")

# ---------------- events ----------------
async def moderate(msg):
    """Returns True if the message was removed."""
    c, m, ch = cfg(msg.guild), msg.author, msg.channel
    bad = None
    if not is_staff(m) and any(re.search(rf"(?<!\w){re.escape(w)}(?!\w)", msg.content, re.I) for w in c["words"]):
        bad = "that word isn't allowed."
    parent = getattr(ch, "parent_id", None)
    pm_post = ch.id == c.get("partnerships") and any(r.id == c.get("pm") for r in getattr(m, "roles", []))
    allowed = is_admin(m) or pm_post or ch.id in c["allowed"] or parent in c["allowed"] or getattr(ch, "category_id", None) in c["allowed"] or str(ch.id) in c["threads"]
    if not bad and not allowed and LINK.search(msg.content): bad = "links aren't allowed here."
    if not bad: return False
    try:
        await msg.delete()
        await ch.send(m.mention, embed=box(bad.capitalize()), delete_after=5, allowed_mentions=USERS)
    except discord.HTTPException: pass
    return True

async def restick(msg):
    c = cfg(msg.guild)
    s = c["sticky"].get(str(msg.channel.id))
    if s and msg.id != s["msg"] and not (msg.author == bot.user and msg.embeds and msg.embeds[0].description == s["text"]):
        lk = bot.locks[msg.channel.id]
        if lk.locked(): return
        async with lk:
            await asyncio.sleep(3)
            s = c["sticky"].get(str(msg.channel.id))
            if not s: return
            try: await msg.channel.get_partial_message(s["msg"]).delete()
            except discord.HTTPException: pass
            s["msg"] = (await msg.channel.send(embed=box(s["text"]))).id; save()

@bot.event
async def on_message(msg):
    if not msg.guild: return
    if msg.author.bot and msg.author != bot.user: return await restick(msg)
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
        q = c["quota"]
        if q and msg.channel.id == q.get("msg_channel") and any(r.id == q["role"] for r in getattr(msg.author, "roles", [])):
            week = c.setdefault("msgs", {}).setdefault(str(int(monday().timestamp())), {})
            week[str(msg.author.id)] = week.get(str(msg.author.id), 0) + 1; save()
        t = c["threads"].get(str(msg.channel.id))
        if t and t["kind"] == "chat": t["last"] = time.time(); save()
        if t and t["kind"] == "ad": await partner_step(msg, t)
        links = len(LINK.findall(msg.content))
        if msg.channel.id == c.get("partnerships") and links:
            c["counts"].append({"user": msg.author.id, "n": links, "time": time.time(), "msg": msg.id}); save()
    await restick(msg)

@bot.event
async def on_message_edit(before, after):
    if after.guild and not after.author.bot and before.content != after.content: await moderate(after)

@bot.event
async def on_raw_message_delete(p):
    if not p.guild_id: return
    c = cfg(discord.Object(p.guild_id))
    c["counts"] = [x for x in c["counts"] if x["msg"] != p.message_id]
    save()

@bot.event
async def on_ready():
    for guild in bot.guilds:
        now = await snapshot(guild)
        if now is not None: INVITES[guild.id] = now

@bot.event
async def on_invite_create(invite):
    if invite.guild:
        INVITES.setdefault(invite.guild.id, {})[invite.code] = (invite.uses or 0, invite.inviter.id if invite.inviter else None, invite.max_uses or 0)

@bot.event
async def on_member_join(m):
    await track_join(m)
    w = cfg(m.guild)["welcome"]
    ch = m.guild.get_channel(w.get("channel", 0))
    if ch: await ch.send(m.mention, embed=box(w["text"].replace("(user)", m.mention)), allowed_mentions=USERS)
    await daily(m.guild, m)

@bot.event
async def on_raw_thread_delete(p):
    guild = bot.get_guild(p.guild_id)
    if not guild: return
    c = cfg(guild)
    c["threads"].pop(str(p.thread_id), None); c["loa"].pop(str(p.thread_id), None)
    for feed in c["feeds"].values():
        for key in ("thread", "daily"):
            if feed.get(key) == p.thread_id:
                feed[key] = 0
                if key == "daily": feed["next"] = time.time() + 43200
    save()

@bot.event
async def on_raw_thread_update(p):
    # if Discord auto-archives one of the bot's private threads, delete it
    data = p.data
    if data.get("thread_metadata", {}).get("archived") and data.get("type") == 12 and int(data.get("owner_id", 0)) == bot.user.id:
        guild = bot.get_guild(p.guild_id)
        th = await get_channel(guild, p.thread_id) if guild else None
        if th:
            try: await th.delete()
            except discord.HTTPException: pass

@bot.event
async def on_raw_member_remove(p):
    guild = bot.get_guild(p.guild_id)
    if not guild: return
    c = cfg(guild)
    for gid, item in list(c["servers"].items()):
        if item["user"] == p.user.id:
            c["servers"].pop(gid); c["ratings"].pop(gid, None)
    c["feeds"].pop(str(p.user.id), None)
    for g in giveaways(guild).values():
        if g["ended"]: continue
        for ids in g.get("inv", {}).values():
            if p.user.id in ids: ids.remove(p.user.id)
    save()

@bot.event
async def on_interaction(i):
    # any button or menu press keeps a member's daily picks active
    if i.guild and i.type == discord.InteractionType.component:
        feed = cfg(i.guild)["feeds"].get(str(i.user.id))
        if feed: feed["last"] = time.time(); save()

# ---------------- timers ----------------
def monday():
    now = dt.datetime.now(TZ)
    return dt.datetime.combine(now.date() - dt.timedelta(days=now.weekday()), dt.time(), TZ)

@tasks.loop(minutes=5)
async def closer():
    for guild in bot.guilds:
        c = cfg(guild)
        for tid, t in list(c["threads"].items()):
            if t["kind"] == "chat" and time.time() - t["last"] >= 129600:
                th = await get_channel(guild, int(tid))
                if th: await close(th)
                c["threads"].pop(tid, None); save()

@tasks.loop(minutes=10)
async def weekly():
    for guild in bot.guilds:
        c = cfg(guild); q = c["quota"]; end = monday()
        if not q or q["week"] >= end.timestamp(): continue
        start = (end - dt.timedelta(days=7)).timestamp(); end = end.timestamp()
        msgs = c.get("msgs", {}).get(str(int(start)), {})
        role, ch = guild.get_role(q["role"]), guild.get_channel(q["channel"])
        if role and ch and q["since"] <= start:
            for m in role.members:
                if any(l["user"] == m.id and l["start"] < end and l["end"] > start for l in c["leaves"]): continue
                n = sum(x["n"] for x in c["counts"] if x["user"] == m.id and start <= x["time"] < end)
                sent = msgs.get(str(m.id), 0)
                if n < q["links"] or sent < q.get("messages", 0):
                    c.setdefault("strikes", []).append({"user": m.id, "time": time.time(), "reason": f"{n}/{q['links']} partnerships, {sent}/{q.get('messages', 0)} messages"})
                    save()
                    await ch.send(m.mention, embed=box(f"⚠️ Strike: {m.mention} had {n}/{q['links']} partnerships and {sent}/{q.get('messages', 0)} messages last week."), allowed_mentions=USERS)
        q["week"] = end
        c["counts"] = [x for x in c["counts"] if x["time"] >= end]
        c["msgs"] = {k: v for k, v in c.get("msgs", {}).items() if int(k) >= end}
        save()

async def daily(guild, member):
    c = cfg(guild)
    if member.bot or not live(c) or not c.get("submitted"): return
    feed = c["feeds"].setdefault(str(member.id), {"scores": {}, "seen": [], "last": time.time()})
    try:
        th = await show(guild, member, recommend(c, member.id), "Here are today's best picks for you to find your perfect server.", key="daily")
    except discord.HTTPException: return
    if th:
        feed["next"] = time.time() + 43200; save()

@tasks.loop(minutes=1)
async def picks():
    for guild in bot.guilds:
        c = cfg(guild)
        for member in list(guild.members):
            feed = c["feeds"].get(str(member.id), {})
            now = time.time()
            due = now >= feed.get("next", 0) and now - feed.get("last", now) <= 172800
            if "daily" not in feed or due: await daily(guild, member)

@tasks.loop(hours=6)
async def check_links():
    for guild in bot.guilds:
        for s in list(cfg(guild)["servers"].values()):
            try:
                inv = await bot.fetch_invite(s["code"])
                s["ok"], s["members"] = True, inv.approximate_member_count or s["members"]
            except discord.NotFound: s["ok"] = False
            except discord.HTTPException: pass
            await asyncio.sleep(2)
        save()

@tasks.loop(minutes=10)
async def reminders():
    for guild in bot.guilds:
        c = cfg(guild); q = c["quota"]
        if not q: continue
        week = monday(); start = week.timestamp(); end = (week + dt.timedelta(days=7)).timestamp()
        role = guild.get_role(q["role"])
        if not role or q["since"] > start or q.get("reminded") == start or time.time() < end - 86400: continue
        q["reminded"] = start; save()
        for m in role.members:
            if m.bot or excused(c, m.id, start, end): continue
            links, sent = progress(c, m.id, start, end)
            if links >= q["links"] and sent >= q.get("messages", 0): continue
            try: await m.send(embed=box(f"⏰ Your quota in **{guild.name}** ends <t:{int(end)}:R>.\n🤝 Partnerships: {links}/{q['links']}\n💬 Messages: {sent}/{q.get('messages', 0)}"))
            except discord.HTTPException: pass

@reminders.before_loop
@picks.before_loop
@check_links.before_loop
@closer.before_loop
@weekly.before_loop
async def ready(): await bot.wait_until_ready()

if __name__ == "__main__":
    if not TOKEN: raise SystemExit("Set the DISCORD_TOKEN environment variable first.")
    bot.run(TOKEN)
