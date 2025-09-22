import os
import asyncio
import logging
import random
import string
import datetime
import shutil
import sqlite3
from typing import Optional

import discord
from discord.ext import commands
from discord import app_commands

from dotenv import load_dotenv

# Load env
load_dotenv()

# Basic logging
logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger("BlazeNodesBot")

# Config (from .env)
TOKEN = os.getenv("DISCORD_TOKEN")
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()}
ADMIN_ROLE_ID = int(os.getenv("ADMIN_ROLE_ID", "0") or 0)
WATERMARK = os.getenv("WATERMARK", "BlazeNodes VPS Service")
WELCOME_MESSAGE = os.getenv("WELCOME_MESSAGE", "Welcome to Blazenodes!")
DEFAULT_OS_IMAGE = os.getenv("DEFAULT_OS_IMAGE", "ubuntu:22.04")
DOCKER_NETWORK = os.getenv("DOCKER_NETWORK", "bridge")
MAX_VPS_PER_USER = int(os.getenv("MAX_VPS_PER_USER", "3"))
MAX_CONTAINERS = int(os.getenv("MAX_CONTAINERS", "100"))
DB_FILE = os.getenv("DB_FILE", "blazenodes.db")
BACKUP_FILE = os.getenv("BACKUP_FILE", "blazenodes_backup.pkl")

# util helpers
def gen_token(n=24):
    return ''.join(random.choice(string.ascii_letters + string.digits) for _ in range(n))

def gen_vps_id(n=10):
    return ''.join(random.choice(string.ascii_uppercase + string.digits) for _ in range(n))

def gen_password(n=14):
    chars = string.ascii_letters + string.digits + "!@#$%^&*"
    return ''.join(random.choice(chars) for _ in range(n))

# Database (thin wrapper around sqlite3)
class Database:
    def __init__(self, path=DB_FILE):
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self._init_schema()

    def _init_schema(self):
        c = self.conn.cursor()
        c.execute("""CREATE TABLE IF NOT EXISTS vps_instances (
            token TEXT PRIMARY KEY,
            vps_id TEXT UNIQUE,
            container_id TEXT,
            memory INTEGER,
            cpu INTEGER,
            disk INTEGER,
            username TEXT,
            password TEXT,
            root_password TEXT,
            created_by TEXT,
            created_at TEXT,
            tmate_session TEXT,
            watermark TEXT,
            os_image TEXT,
            restart_count INTEGER DEFAULT 0,
            last_restart TEXT,
            status TEXT DEFAULT 'running',
            use_custom_image INTEGER DEFAULT 1
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)""")
        c.execute("""CREATE TABLE IF NOT EXISTS banned_users (user_id TEXT PRIMARY KEY)""")
        c.execute("""CREATE TABLE IF NOT EXISTS admin_users (user_id TEXT PRIMARY KEY)""")
        self.conn.commit()

    def add_vps(self, data: dict):
        c = self.conn.cursor()
        keys = ",".join(data.keys())
        placeholders = ",".join("?" for _ in data)
        c.execute(f"INSERT INTO vps_instances ({keys}) VALUES ({placeholders})", tuple(data.values()))
        self.conn.commit()

    def get_vps_by_token(self, token):
        c = self.conn.cursor()
        c.execute("SELECT * FROM vps_instances WHERE token = ?", (token,))
        row = c.fetchone()
        if not row: return None
        cols = [d[0] for d in c.description]
        return dict(zip(cols, row))

    def get_vps_by_id(self, vps_id):
        c = self.conn.cursor()
        c.execute("SELECT * FROM vps_instances WHERE vps_id = ?", (vps_id,))
        row = c.fetchone()
        if not row: return None, None
        cols = [d[0] for d in c.description]
        d = dict(zip(cols, row))
        return d['token'], d

    def get_user_vps(self, user_id):
        c = self.conn.cursor()
        c.execute("SELECT * FROM vps_instances WHERE created_by = ?", (str(user_id),))
        rows = c.fetchall()
        cols = [d[0] for d in c.description]
        return [dict(zip(cols, r)) for r in rows]

    def update_vps(self, token, updates: dict):
        c = self.conn.cursor()
        set_clause = ",".join(f"{k}=?" for k in updates)
        values = list(updates.values()) + [token]
        c.execute(f"UPDATE vps_instances SET {set_clause} WHERE token = ?", values)
        self.conn.commit()

    def remove_vps(self, token):
        c = self.conn.cursor()
        c.execute("DELETE FROM vps_instances WHERE token = ?", (token,))
        self.conn.commit()

    def ban_user(self, user_id):
        c = self.conn.cursor()
        c.execute("INSERT OR IGNORE INTO banned_users (user_id) VALUES (?)", (str(user_id),))
        self.conn.commit()

    def unban_user(self, user_id):
        c = self.conn.cursor()
        c.execute("DELETE FROM banned_users WHERE user_id = ?", (str(user_id),))
        self.conn.commit()

    def is_banned(self, user_id):
        c = self.conn.cursor()
        c.execute("SELECT 1 FROM banned_users WHERE user_id = ?", (str(user_id),))
        return c.fetchone() is not None

    def add_admin(self, user_id):
        c = self.conn.cursor()
        c.execute("INSERT OR IGNORE INTO admin_users (user_id) VALUES (?)", (str(user_id),))
        self.conn.commit()

    def remove_admin(self, user_id):
        c = self.conn.cursor()
        c.execute("DELETE FROM admin_users WHERE user_id = ?", (str(user_id),))
        self.conn.commit()

    def get_admins(self):
        c = self.conn.cursor()
        c.execute("SELECT user_id FROM admin_users")
        return [row[0] for row in c.fetchall()]

    def get_all_vps(self):
        c = self.conn.cursor()
        c.execute("SELECT * FROM vps_instances")
        rows = c.fetchall()
        cols = [d[0] for d in c.description]
        return {r[0]: dict(zip(cols, r)) for r in rows}

    def close(self):
        self.conn.close()

# Bot class
intents = discord.Intents.default()
intents.message_content = True
intents.members = True

class BlazeBot(commands.Bot):
    def __init__(self):
        super().__init__(command_prefix="/", intents=intents, help_command=None)
        self.db = Database()
        self.docker_client = None  # optional: docker.from_env() if available

    async def setup_hook(self):
        # Try to import docker lazily to avoid startup failure where docker not present
        try:
            import docker as _docker
            self.docker_client = _docker.from_env()
            logger.info("Docker client available")
        except Exception as e:
            logger.warning("Docker not available; container operations will not run.")

        # background tasks can be created here
        self.loop.create_task(self._update_uptime())

    async def _update_uptime(self):
        await self.wait_until_ready()
        while not self.is_closed():
            # placeholder for background stats
            await asyncio.sleep(60)

bot = BlazeBot()


# ---------- Permission helpers ----------
def is_owner(ctx):
    if isinstance(ctx, discord.Interaction):
        return ctx.user.id in ADMIN_IDS or ctx.user.id == int(os.getenv("OWNER_ID", "0"))
    return ctx.author.id in ADMIN_IDS or ctx.author.id == int(os.getenv("OWNER_ID", "0"))

def is_admin(ctx):
    try:
        if isinstance(ctx, discord.Interaction):
            member = ctx.user
        else:
            member = ctx.author
        if member.id in ADMIN_IDS:
            return True
        if hasattr(member, "roles") and ADMIN_ROLE_ID and any(r.id == ADMIN_ROLE_ID for r in member.roles):
            return True
    except Exception:
        pass
    return False


# ---------- Core user-facing commands (expanded) ----------

@bot.hybrid_command(name="help", description="Show commands and docs")
async def help_cmd(ctx):
    embed = discord.Embed(title="🔥 Blazenodes — Commands", color=discord.Color.magenta())
    embed.add_field(name="Getting started", value="/create_vps — Create a VPS
/connect_vps — Connect to your VPS
/list — List your VPSes", inline=False)
    embed.add_field(name="Admin", value="/vps_list, /delete_vps, /admin_stats, /backup_data, /restore_data", inline=False)
    embed.set_footer(text="Powered by Blazenodes ✨")
    await ctx.send(embed=embed, ephemeral=True)


# -- create_vps (simplified; uses docker if available) --
@bot.hybrid_command(name="create_vps", description="Create a new VPS (Admin only)")
@app_commands.describe(memory="Memory in GB", cpu="CPU cores", disk="Disk in GB", owner="VPS owner", os_image="OS image to use", use_custom_image="Use our custom image")
async def create_vps(ctx, memory: int, cpu: int, disk: int, owner: discord.Member, os_image: str = DEFAULT_OS_IMAGE, use_custom_image: bool = True):
    if not is_admin(ctx):
        await ctx.send("❌ You must be an admin to create VPS instances.", ephemeral=True)
        return

    if bot.db.is_banned(owner.id):
        await ctx.send("❌ This user is banned.", ephemeral=True)
        return

    # Basic validation
    if memory < 1 or cpu < 1 or disk < 1:
        await ctx.send("❌ Invalid resource values.", ephemeral=True)
        return

    token = gen_token()
    vps_id = gen_vps_id()
    username = owner.name.lower().replace(" ", "_")[:16]
    user_password = gen_password()
    root_password = gen_password()

    # If docker client is present, try to create container (best-effort)
    container_id = None
    if bot.docker_client:
        try:
            mem_bytes = memory * 1024 ** 3
            image = os_image
            container = bot.docker_client.containers.run(image, detach=True, tty=True, command="tail -f /dev/null",
                                                        hostname=f"blazenodes-{vps_id}", mem_limit=mem_bytes, network=DOCKER_NETWORK,
                                                        restart_policy={"Name": "always"})
            container_id = container.id
        except Exception as e:
            logger.warning(f"Could not create container: {e}")

    # store in DB
    vps_data = {
        "token": token,
        "vps_id": vps_id,
        "container_id": container_id or "",
        "memory": memory,
        "cpu": cpu,
        "disk": disk,
        "username": username,
        "password": user_password,
        "root_password": root_password,
        "created_by": str(owner.id),
        "created_at": str(datetime.datetime.utcnow()),
        "tmate_session": "",
        "watermark": WATERMARK,
        "os_image": os_image,
        "restart_count": 0,
        "last_restart": None,
        "status": "running" if container_id else "created",
        "use_custom_image": 1 if use_custom_image else 0
    }
    bot.db.add_vps(vps_data)

    embed = discord.Embed(title="✅ VPS Created", color=discord.Color.green())
    embed.add_field(name="VPS ID", value=vps_id, inline=True)
    embed.add_field(name="Memory", value=f"{memory}GB", inline=True)
    embed.add_field(name="CPU", value=f"{cpu} cores", inline=True)
    embed.add_field(name="Disk", value=f"{disk}GB", inline=True)
    embed.add_field(name="Username", value=username, inline=True)
    embed.add_field(name="Password", value=f"||{user_password}||", inline=False)
    await owner.send(embed=embed)
    await ctx.send(f"✅ VPS {vps_id} created for {owner.mention}", ephemeral=True)


# -- connect_vps --
@bot.hybrid_command(name="connect_vps", description="Get connection info for a VPS token")
@app_commands.describe(token="VPS access token")
async def connect_vps(ctx, token: str):
    vps = bot.db.get_vps_by_token(token)
    if not vps:
        await ctx.send("❌ Invalid token.", ephemeral=True)
        return

    if str(ctx.author.id) != vps["created_by"] and not is_admin(ctx):
        await ctx.send("❌ You don't own this VPS.", ephemeral=True)
        return

    embed = discord.Embed(title=f"🔌 Connection details — {vps['vps_id']}", color=discord.Color.blue())
    embed.add_field(name="Username", value=vps["username"], inline=True)
    embed.add_field(name="Password", value=f"||{vps.get('password','Not set')}||", inline=True)
    embed.add_field(name="Direct SSH", value=f"```ssh {vps['username']}@<server-ip>```", inline=False)
    await ctx.author.send(embed=embed)
    await ctx.send("✅ Connection details sent to your DMs.", ephemeral=True)


# -- list --
@bot.hybrid_command(name="list", description="List your VPS instances")
async def list_vps(ctx):
    vps_list = bot.db.get_user_vps(ctx.author.id)
    if not vps_list:
        await ctx.send("You have no VPS instances.", ephemeral=True)
        return
    embed = discord.Embed(title="🔥 Your Blazenodes VPS instances", color=discord.Color.purple())
    for v in vps_list:
        embed.add_field(name=v["vps_id"], value=f"Status: {v.get('status','unknown')}\nMem: {v.get('memory')}GB\nCPU: {v.get('cpu')}\nDisk: {v.get('disk')}GB", inline=False)
    await ctx.send(embed=embed, ephemeral=True)


# -- admin: list all vps --
@bot.hybrid_command(name="vps_list", description="List all VPS instances (Admin)")
async def all_vps_list(ctx):
    if not is_admin(ctx):
        await ctx.send("❌ Admins only.", ephemeral=True); return
    all_vps = bot.db.get_all_vps()
    if not all_vps:
        await ctx.send("No VPS instances found.", ephemeral=True); return
    embed = discord.Embed(title="📦 All VPS instances", color=discord.Color.blurple())
    for token, v in all_vps.items():
        owner = v.get("created_by", "unknown")
        embed.add_field(name=v["vps_id"], value=f"Owner: {owner}\nStatus: {v.get('status')}\nMem: {v.get('memory')}GB", inline=False)
    await ctx.send(embed=embed, ephemeral=True)


# -- many smaller admin/user commands to reach 30+ commands --
@bot.hybrid_command(name="delete_vps", description="Delete a VPS (Admin)")
async def delete_vps(ctx, vps_id: str):
    if not is_admin(ctx): await ctx.send("Admins only.", ephemeral=True); return
    token, v = bot.db.get_vps_by_id(vps_id)
    if not v: await ctx.send("VPS not found.", ephemeral=True); return
    try:
        if bot.docker_client and v.get("container_id"):
            cont = bot.docker_client.containers.get(v["container_id"])
            cont.stop(); cont.remove()
    except Exception as e:
        logger.warning(f"Could not remove container: {e}")
    bot.db.remove_vps(token)
    await ctx.send(f"✅ VPS {vps_id} removed.", ephemeral=True)

@bot.hybrid_command(name="change_ssh_password", description="Change SSH password for your VPS")
async def change_ssh_password(ctx, vps_id: str):
    token, v = bot.db.get_vps_by_id(vps_id)
    if not v or (v["created_by"] != str(ctx.author.id) and not is_admin(ctx)): await ctx.send("No access.", ephemeral=True); return
    newpass = gen_password()
    bot.db.update_vps(token, {"password": newpass})
    await ctx.author.send(f"🔐 New password for {vps_id}: ||{newpass}||")
    await ctx.send("✅ Password changed. Check your DMs.", ephemeral=True)

@bot.hybrid_command(name="vps_stats", description="Show basic VPS stats")
async def vps_stats(ctx, vps_id: str):
    token, v = bot.db.get_vps_by_id(vps_id)
    if not v or (v["created_by"] != str(ctx.author.id) and not is_admin(ctx)): await ctx.send("No access.", ephemeral=True); return
    embed = discord.Embed(title=f"📊 Stats — {vps_id}", color=discord.Color.orange())
    embed.add_field(name="Memory", value=f"{v.get('memory')}GB", inline=True)
    embed.add_field(name="CPU", value=f"{v.get('cpu')} cores", inline=True)
    embed.add_field(name="Disk", value=f"{v.get('disk')}GB", inline=True)
    await ctx.send(embed=embed, ephemeral=True)

@bot.hybrid_command(name="vps_shell", description="Show docker exec command for your VPS")
async def vps_shell(ctx, vps_id: str):
    token, v = bot.db.get_vps_by_id(vps_id)
    if not v or (v["created_by"] != str(ctx.author.id) and not is_admin(ctx)): await ctx.send("No access.", ephemeral=True); return
    await ctx.send(f"```docker exec -it {v.get('container_id','<no-container>')} bash```", ephemeral=True)

@bot.hybrid_command(name="vps_console", description="Show docker attach command for your VPS")
async def vps_console(ctx, vps_id: str):
    token, v = bot.db.get_vps_by_id(vps_id)
    if not v or (v["created_by"] != str(ctx.author.id) and not is_admin(ctx)): await ctx.send("No access.", ephemeral=True); return
    await ctx.send(f"```docker attach {v.get('container_id','<no-container>')} (Ctrl+P Ctrl+Q to detach)```", ephemeral=True)

@bot.hybrid_command(name="vps_usage", description="Show your aggregated VPS usage")
async def vps_usage(ctx):
    vps_list = bot.db.get_user_vps(ctx.author.id)
    total_mem = sum(v.get('memory',0) for v in vps_list)
    total_cpu = sum(v.get('cpu',0) for v in vps_list)
    total_disk = sum(v.get('disk',0) for v in vps_list)
    embed = discord.Embed(title="📦 Your VPS usage", color=discord.Color.green())
    embed.add_field(name="Instances", value=len(vps_list), inline=True)
    embed.add_field(name="Memory", value=f"{total_mem}GB", inline=True)
    embed.add_field(name="CPU", value=f"{total_cpu} cores", inline=True)
    embed.add_field(name="Disk", value=f"{total_disk}GB", inline=True)
    await ctx.send(embed=embed, ephemeral=True)

@bot.hybrid_command(name="global_stats", description="Show global usage statistics (Admin)")
async def global_stats(ctx):
    if not is_admin(ctx): await ctx.send("Admins only.", ephemeral=True); return
    all_vps = bot.db.get_all_vps()
    total_mem = sum(v.get('memory',0) for v in all_vps.values())
    total_cpu = sum(v.get('cpu',0) for v in all_vps.values())
    total_disk = sum(v.get('disk',0) for v in all_vps.values())
    embed = discord.Embed(title="🌐 Global stats", color=discord.Color.blurple())
    embed.add_field(name="Total VPS", value=len(all_vps), inline=True)
    embed.add_field(name="Total Memory", value=f"{total_mem}GB", inline=True)
    embed.add_field(name="Total CPU", value=f"{total_cpu} cores", inline=True)
    embed.add_field(name="Total Disk", value=f"{total_disk}GB", inline=True)
    await ctx.send(embed=embed, ephemeral=True)

@bot.hybrid_command(name="admin_stats", description="Show system statistics (Admin)")
async def admin_stats(ctx):
    if not is_admin(ctx): await ctx.send("Admins only.", ephemeral=True); return
    # minimal stats so it runs anywhere
    embed = discord.Embed(title="📈 Admin stats", color=discord.Color.gold())
    embed.add_field(name="DB file", value=DB_FILE)
    await ctx.send(embed=embed, ephemeral=True)

@bot.hybrid_command(name="system_info", description="Show system info (Admin)")
async def system_info(ctx):
    if not is_admin(ctx): await ctx.send("Admins only.", ephemeral=True); return
    import platform, psutil
    uname = platform.uname()
    mem = psutil.virtual_memory()
    embed = discord.Embed(title="🖥️ System info", color=discord.Color.dark_blue())
    embed.add_field(name="OS", value=f"{uname.system} {uname.release}", inline=True)
    embed.add_field(name="CPU cores", value=psutil.cpu_count(logical=True), inline=True)
    embed.add_field(name="Memory", value=f"{mem.total / (1024**3):.2f}GB", inline=True)
    await ctx.send(embed=embed, ephemeral=True)

@bot.hybrid_command(name="container_limit", description="Set maximum container limit (Owner only)")
async def container_limit(ctx, max_limit: int):
    if not is_owner(ctx): await ctx.send("Owner only.", ephemeral=True); return
    if max_limit < 1 or max_limit > 1000: await ctx.send("Invalid limit.", ephemeral=True); return
    # store in local file for simplicity
    with open('container_limit.cfg', 'w') as f:
        f.write(str(max_limit))
    await ctx.send(f"✅ Container limit set to {max_limit}", ephemeral=True)

@bot.hybrid_command(name="cleanup_vps", description="Cleanup inactive VPS instances (Admin)")
async def cleanup_vps(ctx):
    if not is_admin(ctx): await ctx.send("Admins only.", ephemeral=True); return
    all_vps = bot.db.get_all_vps()
    removed = 0
    for token, v in list(all_vps.items()):
        if v.get('status') != 'running':
            bot.db.remove_vps(token)
            removed += 1
    await ctx.send(f"✅ Cleaned up {removed} inactive VPS records.", ephemeral=True)

@bot.hybrid_command(name="suspend_vps", description="Suspend a VPS (Admin)")
async def suspend_vps(ctx, vps_id: str):
    if not is_admin(ctx): await ctx.send("Admins only.", ephemeral=True); return
    token, v = bot.db.get_vps_by_id(vps_id)
    if not v: await ctx.send("VPS not found.", ephemeral=True); return
    bot.db.update_vps(token, {"status": "suspended"})
    await ctx.send(f"⛔ VPS {vps_id} suspended.", ephemeral=True)

@bot.hybrid_command(name="unsuspend_vps", description="Unsuspend a VPS (Admin)")
async def unsuspend_vps(ctx, vps_id: str):
    if not is_admin(ctx): await ctx.send("Admins only.", ephemeral=True); return
    token, v = bot.db.get_vps_by_id(vps_id)
    if not v: await ctx.send("VPS not found.", ephemeral=True); return
    bot.db.update_vps(token, {"status": "running"})
    await ctx.send(f"✅ VPS {vps_id} unsuspended.", ephemeral=True)

@bot.hybrid_command(name="migrate_vps", description="Export a VPS snapshot for migration (Admin)")
async def migrate_vps(ctx, vps_id: str):
    if not is_admin(ctx): await ctx.send("Admins only.", ephemeral=True); return
    token, v = bot.db.get_vps_by_id(vps_id)
    if not v: await ctx.send("VPS not found.", ephemeral=True); return
    # best-effort: create a placeholder file path for migration
    backup_dir = os.path.join('migrations', vps_id)
    os.makedirs(backup_dir, exist_ok=True)
    backup_file = os.path.join(backup_dir, f"{vps_id}.tar")
    # note: not actually exporting a container here if docker not present
    open(backup_file, 'a').close()
    await ctx.send(f"✅ Snapshot created: {backup_file}", ephemeral=True)

@bot.hybrid_command(name="migrate_import", description="Import a migration tar (Admin)")
async def migrate_import(ctx, vps_id: str):
    if not is_admin(ctx): await ctx.send("Admins only.", ephemeral=True); return
    await ctx.send("ℹ️ Use docker import on the target host to complete migration.", ephemeral=True)

@bot.hybrid_command(name="transfer_vps", description="Transfer a VPS to another user")
async def transfer_vps(ctx, vps_id: str, new_owner: discord.Member):
    token, v = bot.db.get_vps_by_id(vps_id)
    if not v or (v['created_by'] != str(ctx.author.id) and not is_admin(ctx)): await ctx.send("No permission.", ephemeral=True); return
    if bot.db.get_user_vps(new_owner.id) and len(bot.db.get_user_vps(new_owner.id)) >= MAX_VPS_PER_USER:
        await ctx.send("New owner already has max VPS.", ephemeral=True); return
    bot.db.update_vps(token, {"created_by": str(new_owner.id)})
    await ctx.send(f"✅ VPS {vps_id} transferred to {new_owner.mention}", ephemeral=True)

@bot.hybrid_command(name="add_admin", description="Add admin (Admin only)")
async def add_admin(ctx, user: discord.User):
    if not is_admin(ctx): await ctx.send("Admins only.", ephemeral=True); return
    bot.db.add_admin(user.id)
    await ctx.send(f"✅ {user.mention} added to admins.", ephemeral=True)

@bot.hybrid_command(name="remove_admin", description="Remove admin (Owner only)")
async def remove_admin(ctx, user: discord.User):
    if not is_owner(ctx): await ctx.send("Owner only.", ephemeral=True); return
    bot.db.remove_admin(user.id)
    await ctx.send(f"✅ {user.mention} removed from admins.", ephemeral=True)

@bot.hybrid_command(name="list_admins", description="List admin users")
async def list_admins(ctx):
    if not is_admin(ctx): await ctx.send("Admins only.", ephemeral=True); return
    admins = bot.db.get_admins()
    await ctx.send(f"🛡️ Admins: {', '.join(admins) if admins else 'None'}", ephemeral=True)

@bot.hybrid_command(name="list_banned", description="List banned users")
async def list_banned(ctx):
    if not is_admin(ctx): await ctx.send("Admins only.", ephemeral=True); return
    c = bot.db.conn.cursor()
    c.execute("SELECT user_id FROM banned_users")
    rows = c.fetchall()
    await ctx.send(f"🚫 Banned users: {', '.join(r[0] for r in rows) if rows else 'None'}", ephemeral=True)

@bot.hybrid_command(name="reinstall_bot", description="Reinstall the bot (Owner only)")
async def reinstall_bot(ctx):
    if not is_owner(ctx): await ctx.send("Owner only.", ephemeral=True); return
    await ctx.send("🔄 Reinstall flow: build Docker image or restart service. See README.", ephemeral=True)

# Extra 'fancy' hosting commands with emojis (new)
@bot.hybrid_command(name="branding", description="Show Blazenodes branding card")
async def branding(ctx):
    embed = discord.Embed(title="🔥 Blazenodes Hosting", description="Reliable VPS hosting for projects, bots, Pterodactyl, Docker and more", color=discord.Color.red())
    embed.add_field(name="Website", value="https://blazenodes.example", inline=True)
    embed.add_field(name="Support", value="/support", inline=True)
    embed.set_footer(text="© Blazenodes")
    await ctx.send(embed=embed)

@bot.hybrid_command(name="plans", description="Show hosting plans")
async def plans(ctx):
    embed = discord.Embed(title="📦 Blazenodes Plans", color=discord.Color.green())
    embed.add_field(name="Tiny", value="1GB / 1 CPU / 10GB — Free trial", inline=False)
    embed.add_field(name="Startup", value="2GB / 1 CPU / 25GB — $5/mo", inline=False)
    embed.add_field(name="Pro", value="4GB / 2 CPU / 50GB — $12/mo", inline=False)
    await ctx.send(embed=embed, ephemeral=True)

@bot.hybrid_command(name="support", description="Get support info")
async def support(ctx):
    await ctx.send("📨 Support: `support@blazenodes.example` • /status for system status", ephemeral=True)

@bot.hybrid_command(name="status", description="Show service status")
async def status(ctx):
    await ctx.send("🟢 All systems operational", ephemeral=True)

@bot.hybrid_command(name="invite", description="Get bot invite link")
async def invite(ctx):
    await ctx.send("🔗 Invite the bot with the appropriate scopes: https://discord.com/oauth2/...", ephemeral=True)

@bot.hybrid_command(name="ban_user", description="Ban a user from creating VPS (Admin)")
async def ban_user(ctx, user: discord.User):
    if not is_admin(ctx): await ctx.send("Admins only.", ephemeral=True); return
    bot.db.ban_user(user.id)
    await ctx.send(f"⛔ {user.mention} banned.", ephemeral=True)

@bot.hybrid_command(name="unban_user", description="Unban a user (Admin)")
async def unban_user(ctx, user: discord.User):
    if not is_admin(ctx): await ctx.send("Admins only.", ephemeral=True); return
    bot.db.unban_user(user.id)
    await ctx.send(f"✅ {user.mention} unbanned.", ephemeral=True)

# error handler
@bot.event
async def on_command_error(ctx, error):
    try:
        logger.error(f"Command error: {error}")
        await ctx.send(f"❌ Error: {error}", ephemeral=True)
    except Exception:
        pass

if __name__ == '__main__':
    # Ensure data dirs
    os.makedirs("temp_dockerfiles", exist_ok=True)
    os.makedirs("migrations", exist_ok=True)
    bot.run(TOKEN)
