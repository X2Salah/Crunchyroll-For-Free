import os
import json
import time
import random
import asyncio
import logging
import threading
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, time as dt_time
from pathlib import Path
from base64 import b64decode
from typing import Optional, List, Dict, Any, Tuple, Set, Callable, Awaitable
from zoneinfo import ZoneInfo
from urllib.parse import urlparse

import discord
from discord import app_commands
from discord.ext import commands
import aiohttp
from github import Github, GithubException

try:
    from dotenv import load_dotenv


    load_dotenv(".env")
    load_dotenv(".ENV")
except ImportError:
    pass

try:
    import asyncpg
    HAS_ASYNCPG = True
except ImportError:
    HAS_ASYNCPG = False

import botcore

from crunchyroll_checker import (
    check_cookie_content,
    probe_cookie_content,
    probe_quick_cookie_content,
    CrunchyrollCheckError,
    CloudflareBlockedError,
)

BOT_VERSION = "v1.0.3"

SERVICE_KEY = "crunchyroll"
CRUNCHYROLL_BANNER_GIF = "https://cdn.discordapp.com/attachments/1515490244353458227/1554751475257970760/Crunchyroll.gif"
CRUNCHYROLL_LOGO = "https://upload.wikimedia.org/wikipedia/commons/thumb/7/7b/Crunchyroll_Logo.png/320px-Crunchyroll_Logo.png"
GET_KEY_URL = "https://linkjust.com/"
TUTORIAL_VIDEO_URL = "https://mega.nz/file/KvAAlK4I#MfwbiMpcPe40lgTeMqiD7PeImFeU3k8p6PpapOvzMR8"
DISCORD_USER_URL = "https://discord.com/users/994817247061225633"
DISCORD_SERVER_URL = "https://discord.gg/CRcGzBnsd8"

DISCORD_BOT_TOKEN = os.environ.get("DISCORD_TOKEN", "").strip()
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "").strip()

if not DISCORD_BOT_TOKEN:
    raise ValueError("Missing DISCORD_TOKEN environment variable")

EGYPT_TZ = ZoneInfo("Africa/Cairo")

COOKIES_FOLDER = Path("cookies-2")
USER_LOG_FILE = Path("cr_users.txt")
CHANNEL_LOG_USAGE_FILE = Path("channel_log_usage.txt")
CONFIG_FILE = Path("cr_config.json")
SETUP_TRACKER_FILE = Path("cr_setup_messages.json")
GUILD_CONFIG_FILE = Path("cr_guild_config.json")
CHECK_ALL_SCHEDULE_FILE = Path("cr_check_all_schedule.json")

SCRIPT_TIMEOUT = botcore.env_float("SCRIPT_TIMEOUT", 60.0, minimum=1.0)
QUICK_CHECK_TIMEOUT = botcore.env_float("QUICK_CHECK_TIMEOUT", 20.0, minimum=1.0)
CREATE_COOKIE_BUDGET_SECONDS = botcore.env_float("CREATE_COOKIE_BUDGET_SECONDS", 300.0, minimum=10.0)
CLEANUP_DELAY_SECONDS = botcore.env_int("CLEANUP_DELAY_SECONDS", 600, minimum=0)
COOLDOWN_HOURS = botcore.env_float("COOLDOWN_HOURS", 24.0, minimum=0.0)
CHECK_ALL_ENABLED = botcore.env_bool("CHECK_ALL_ENABLED", True)
CHECK_ALL_HOUR = min(23, botcore.env_int("CHECK_ALL_HOUR", 3, minimum=0))
CHECK_ALL_MINUTE = min(59, botcore.env_int("CHECK_ALL_MINUTE", 0, minimum=0))
CHECK_ALL_INTERVAL_DAYS = botcore.env_int("CHECK_ALL_INTERVAL_DAYS", 2, minimum=1)

CHECK_ALL_RECONFIRM = botcore.env_int("CHECK_ALL_RECONFIRM", 1, minimum=0)
QUICK_CHECK_ATTEMPTS = botcore.env_int("QUICK_CHECK_ATTEMPTS", 2, minimum=1)

ALLOW_GUILD_ADMIN_BANS = botcore.env_bool("ALLOW_GUILD_ADMIN_BANS", False)
REGISTRY_REFRESH_SECONDS = botcore.env_int("REGISTRY_REFRESH_SECONDS", 120, minimum=30)
USERS_LOG_MAX_LINES = botcore.env_int("USERS_LOG_MAX_LINES", 2000, minimum=100)
USERS_LOG_CACHE_TTL = botcore.env_float("USERS_LOG_CACHE_TTL", 60.0, minimum=0.0)

COOKIE_CHECK_LIMIT = int(os.environ.get("COOKIE_CHECK_LIMIT", "5"))
COOKIE_CHECK_WINDOW_HOURS = int(os.environ.get("COOKIE_CHECK_WINDOW_HOURS", "24"))
COOKIE_CHECK_WINDOW_SECONDS = COOKIE_CHECK_WINDOW_HOURS * 60 * 60

_DEFAULT_CRUNCHYROLL_LOG_URL = "https://raw.githubusercontent.com/X2Salah/bot-users/main/CrunchyRoll-users.txt"
USERS_LOG_URL = (
    os.environ.get("USERS_LOG_URL", "").strip()
    or os.environ.get("CRUNCHYROLL_LOG_URL", "").strip()
    or _DEFAULT_CRUNCHYROLL_LOG_URL
)
CRUNCHYROLL_LOG_URL = USERS_LOG_URL

MAX_CONCURRENT_CHECKS = int(os.environ.get("MAX_CONCURRENT_CHECKS", "8"))
_check_all_executor = ThreadPoolExecutor(
    max_workers=max(1, MAX_CONCURRENT_CHECKS),
    thread_name_prefix="cr_check_all",
)
CREATE_SAME_COOKIE_TIMEOUT_RETRIES = 2

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger("CrunchyrollBot")

ALLOWED_GUILD_IDS: List[int] = []
for key, val in os.environ.items():
    if key.startswith("GUILD_ID_") and val and val.strip().isdigit():
        ALLOWED_GUILD_IDS.append(int(val.strip()))
_legacy_guild = os.environ.get("GUILD_ID", "").strip()
if _legacy_guild.isdigit() and int(_legacy_guild) not in ALLOWED_GUILD_IDS:
    ALLOWED_GUILD_IDS.append(int(_legacy_guild))

DEFAULT_CHANNEL_ID: Optional[int] = None
_default_ch = os.environ.get("DEFAULT_CHANNEL_ID", "").strip()
if _default_ch.isdigit():
    DEFAULT_CHANNEL_ID = int(_default_ch)

DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()


def _parse_github_blob_url(url: str) -> Tuple[Optional[str], Optional[str]]:
    if not url:
        return None, None
    p = urlparse(url)
    if p.netloc != "github.com":
        return None, None
    parts = p.path.strip("/").split("/")
    if len(parts) < 2:
        return None, None
    repo = f"{parts[0]}/{parts[1]}"
    if "blob" in parts:
        bi = parts.index("blob")
        if bi + 2 < len(parts):
            return repo, "/".join(parts[bi + 2:])
    return repo, None


def _parse_github_tree_url(url: str) -> Tuple[Optional[str], Optional[str], str]:
    if not url:
        return None, None, "main"
    p = urlparse(url)
    if p.netloc != "github.com":
        return None, None, "main"
    parts = p.path.strip("/").split("/")
    if len(parts) < 2:
        return None, None, "main"
    repo = f"{parts[0]}/{parts[1]}"
    branch, path = "main", ""
    if "tree" in parts:
        ti = parts.index("tree")
        if ti + 1 < len(parts):
            branch = parts[ti + 1]
        if ti + 2 < len(parts):
            path = "/".join(parts[ti + 2:])
    return repo, path, branch


REMOTE_LOG_URL = os.environ.get("REMOTE_LOG_URL", "").strip() or None
CHANNEL_LOG_URL = os.environ.get("CHANNEL_LOG_URL", "").strip() or None
BAN_USERS_URL = os.environ.get("BAN_USERS_URL", "https://github.com/X2Salah/bot-users/blob/main/ban-users.txt").strip() or None
BAN_SERVERS_URL = os.environ.get("BAN_SERVERS_URL", "https://github.com/X2Salah/bot-users/blob/main/ban-servers.txt").strip() or None
ADMIN_USERS_URL = os.environ.get("ADMIN_USERS_URL", "https://github.com/X2Salah/bot-users/blob/main/admin-users.txt").strip() or None
VIP_USERS_URL = os.environ.get("VIP_USERS_URL", "https://github.com/X2Salah/bot-users/blob/main/vip-users.txt").strip() or None
CHANNEL_LOG_USAGE_URL = os.environ.get("CHANNEL_LOG_USAGE_URL", "https://github.com/X2Salah/bot-users/blob/main/channel-log-usage.txt").strip() or None
COOKIES_REPO_URL = os.environ.get("COOKIES_REPO_URL", "").strip() or None
BACKUP_REPO_URL = os.environ.get("BACKUP_REPO_URL", "").strip() or None

GITHUB_REPO, GITHUB_FILE_PATH = _parse_github_blob_url(REMOTE_LOG_URL)
CHANNEL_LOG_GITHUB_REPO, CHANNEL_LOG_GITHUB_PATH = _parse_github_blob_url(CHANNEL_LOG_URL)
BAN_USERS_GITHUB_REPO, BAN_USERS_GITHUB_PATH = _parse_github_blob_url(BAN_USERS_URL)
BAN_SERVERS_GITHUB_REPO, BAN_SERVERS_GITHUB_PATH = _parse_github_blob_url(BAN_SERVERS_URL)
ADMIN_USERS_GITHUB_REPO, ADMIN_USERS_GITHUB_PATH = _parse_github_blob_url(ADMIN_USERS_URL)
VIP_USERS_GITHUB_REPO, VIP_USERS_GITHUB_PATH = _parse_github_blob_url(VIP_USERS_URL)
CHANNEL_LOG_USAGE_GITHUB_REPO, CHANNEL_LOG_USAGE_GITHUB_PATH = _parse_github_blob_url(CHANNEL_LOG_USAGE_URL)
COOKIES_GITHUB_REPO, COOKIES_GITHUB_PATH, COOKIES_GITHUB_BRANCH = _parse_github_tree_url(COOKIES_REPO_URL)
BACKUP_GITHUB_REPO, BACKUP_GITHUB_PATH, BACKUP_GITHUB_BRANCH = _parse_github_tree_url(BACKUP_REPO_URL)


def _gh_client():
    if not GITHUB_TOKEN:
        return None
    return Github(GITHUB_TOKEN)


def _get_repo(repo_name: Optional[str]):
    if not repo_name:
        return None
    gh = _gh_client()
    if not gh:
        return None
    try:
        return gh.get_repo(repo_name)
    except GithubException as exc:
        log.error(f"Cannot access GitHub repo {repo_name}: {exc}")
        return None


def _read_github_file(repo_name: Optional[str], file_path: Optional[str]) -> Tuple[str, Optional[str]]:
    if not repo_name or not file_path:
        return "", None
    repo = _get_repo(repo_name)
    if not repo:
        return "", None
    try:
        contents = repo.get_contents(file_path)
        return b64decode(contents.content).decode("utf-8"), contents.sha
    except GithubException as exc:
        if exc.status == 404:
            return "", None
        log.error(f"Failed to read {repo_name}/{file_path}: {exc}")
        return "", None


def _write_github_file(repo_name: Optional[str], file_path: Optional[str], content: str,
                       commit_msg: str, max_retries: int = 3) -> bool:
    if not repo_name or not file_path:
        return False
    repo = _get_repo(repo_name)
    if not repo:
        return False
    for attempt in range(1, max_retries + 1):
        try:
            try:
                contents = repo.get_contents(file_path)
                current_sha = contents.sha
            except GithubException as exc:
                if exc.status == 404:
                    current_sha = None
                else:
                    raise
            if current_sha:
                repo.update_file(file_path, commit_msg, content, current_sha, branch="main")
            else:
                repo.create_file(file_path, commit_msg, content, branch="main")
            log.info(f"GitHub write OK ({repo_name}/{file_path}) attempt {attempt}")
            return True
        except GithubException as exc:
            status = exc.status
            msg = exc.data.get("message", "") if isinstance(exc.data, dict) else str(exc.data)
            if status in (409, 500, 502, 503) and attempt < max_retries:
                wait = 1 if status == 409 else 2
                log.warning(f"GitHub write {status} – retry {attempt}/{max_retries} in {wait}s")
                time.sleep(wait)
                continue
            log.error(f"GitHub write failed after {attempt} attempt(s): {status} – {msg}")
            return False
        except Exception as exc:
            log.error(f"Unexpected GitHub write error (attempt {attempt}): {exc}")
            if attempt < max_retries:
                time.sleep(1)
                continue
            return False
    return False


BOT_OWNER_ID = 994817247061225633
BOT_COADMIN_ID = 1138625081942233273
_PRIVILEGED_IDS = frozenset({BOT_OWNER_ID, BOT_COADMIN_ID})
_admin_registry: Dict[int, Dict] = {}
_banned_user_ids: set = set()
_ban_attempt_counts: Dict[int, int] = {}
_banned_guild_ids: set = set()
_cookie_check_attempts: Dict[int, List[float]] = {}
_vip_user_ids: set = set()
_ban_attempt_persist_at: Dict[int, float] = {}


def _registry_io(repo: Optional[str], path: Optional[str], label: str):

    def read_text() -> str:
        return _read_github_file(repo, path)[0]

    def write_text(text: str) -> bool:
        stamp = datetime.now(EGYPT_TZ).strftime("%Y-%m-%d %H:%M")
        return _write_github_file(repo, path, text, f"{label} [{stamp} EGY]")

    return read_text, write_text


_ban_users_io = _registry_io(BAN_USERS_GITHUB_REPO, BAN_USERS_GITHUB_PATH, "🚫 Update ban list")
_BAN_USERS_STORE = botcore.TextRegistry(
    name="ban-users",
    read_text=_ban_users_io[0],
    write_text=_ban_users_io[1],
    scope_field="service",
    scope_value=SERVICE_KEY,
    ttl=30.0,
    logger=log,
)

_ban_servers_io = _registry_io(
    BAN_SERVERS_GITHUB_REPO, BAN_SERVERS_GITHUB_PATH, "🚫 Update server ban list"
)
_BAN_SERVERS_STORE = botcore.TextRegistry(
    name="ban-servers",
    read_text=_ban_servers_io[0],
    write_text=_ban_servers_io[1],
    scope_field="service",
    scope_value=SERVICE_KEY,
    ttl=30.0,
    logger=log,
)


_vip_io = _registry_io(VIP_USERS_GITHUB_REPO, VIP_USERS_GITHUB_PATH, "👑 Update VIP list")
_VIP_STORE = botcore.TextRegistry(
    name="vip-users",
    read_text=_vip_io[0],
    write_text=_vip_io[1],
    scope_field="service",
    scope_value=SERVICE_KEY,
    ttl=60.0,
    logger=log,
)


_USERS_LOG_CACHE = botcore.TextCache(
    lambda: _read_github_file(GITHUB_REPO, GITHUB_FILE_PATH)[0],
    ttl=USERS_LOG_CACHE_TTL,
)
_users_log_lock = threading.Lock()
_local_log_lock = threading.Lock()
_channel_log_usage_lock = threading.Lock()


def load_admins_from_github() -> Dict[int, Dict]:
    raw, _ = _read_github_file(ADMIN_USERS_GITHUB_REPO, ADMIN_USERS_GITHUB_PATH)
    registry: Dict[int, Dict] = {}
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            parts = {kv.split("=", 1)[0].strip(): kv.split("=", 1)[1].strip()
                     for kv in line.split("|") if "=" in kv}
            uid = int(parts.get("user_id", "0"))
            if uid:
                registry[uid] = {
                    "username": parts.get("username", str(uid)),
                    "added_by": parts.get("added_by", "system"),
                    "added_at": parts.get("added_at", "unknown"),
                }
        except Exception:
            continue
    log.info(f"Loaded {len(registry)} admin(s) from GitHub")
    return registry


def _serialize_admins(registry: Dict[int, Dict]) -> str:
    lines = ["# Admin users – managed automatically by the bot", ""]
    for uid, info in registry.items():
        lines.append(
            f"user_id={uid} | username={info['username']} "
            f"| added_by={info['added_by']} | added_at={info['added_at']}"
        )
    return "\n".join(lines) + "\n"


def save_admins_to_github(registry: Dict[int, Dict]) -> bool:
    now_str = datetime.now(EGYPT_TZ).strftime("%Y-%m-%d %H:%M")
    return _write_github_file(
        ADMIN_USERS_GITHUB_REPO, ADMIN_USERS_GITHUB_PATH,
        _serialize_admins(registry),
        f"👮 Update admin list [{now_str} EGY]",
    )


def load_banned_users_from_github() -> set:
    entries = _BAN_USERS_STORE.effective(force=True)
    for uid, fields in entries.items():
        try:
            _ban_attempt_counts[uid] = int(fields.get("attempts", "0") or 0)
        except (TypeError, ValueError):
            _ban_attempt_counts[uid] = 0
    banned = set(entries.keys())
    log.info(f"Loaded {len(banned)} banned user(s)")
    return banned


def add_ban_to_github(
    user_id: int,
    username: str,
    reason: str = "Bot rule violation",
    scope: str = "all",
    banned_by: str = "system",
) -> bool:
    now_str = datetime.now(EGYPT_TZ).strftime("%Y-%m-%d %H:%M:%S")
    fields = dict(
        username=username,
        reason=reason,
        banned_by=banned_by,
        banned_at=now_str,
        attempts=0,
        last_attempt="never",
        service=(scope or "all").strip().lower(),
    )


    if int(user_id) in _BAN_USERS_STORE.entries(force=True):
        return _BAN_USERS_STORE.set(user_id, **fields)
    return _BAN_USERS_STORE.add(user_id, **fields)


def remove_ban_from_github(user_id: int) -> bool:
    return _BAN_USERS_STORE.remove(user_id)


def update_ban_attempts_on_github(user_id: int, attempts: int) -> None:
    stamp = datetime.now(EGYPT_TZ).strftime("%Y-%m-%d %H:%M:%S")
    _BAN_USERS_STORE.update(user_id, attempts=attempts, last_attempt=stamp)


def load_banned_servers_from_github() -> set:
    banned = set(_BAN_SERVERS_STORE.effective(force=True).keys())
    log.info(f"Loaded {len(banned)} banned server(s)")
    return banned


def add_server_ban_to_github(
    guild_id: int,
    guild_name: str,
    reason: str,
    scope: str = "all",
    banned_by: str = "system",
) -> bool:
    now_str = datetime.now(EGYPT_TZ).strftime("%Y-%m-%d %H:%M:%S")
    fields = dict(
        guild_name=guild_name,
        reason=reason,
        banned_by=banned_by,
        banned_at=now_str,
        service=(scope or "all").strip().lower(),
    )
    if int(guild_id) in _BAN_SERVERS_STORE.entries(force=True):
        return _BAN_SERVERS_STORE.set(guild_id, **fields)
    return _BAN_SERVERS_STORE.add(guild_id, **fields)


def remove_server_ban_from_github(guild_id: int) -> bool:
    return _BAN_SERVERS_STORE.remove(guild_id)


def load_vip_users_from_github() -> set:
    vip = set(_VIP_STORE.effective(force=True).keys())
    log.info(f"Loaded {len(vip)} VIP user(s)")
    return vip


def add_vip_to_github(
    user_id: int,
    username: str,
    added_by: str,
    note: str = "",
    scope: str = "all",
) -> bool:
    now_str = datetime.now(EGYPT_TZ).strftime("%Y-%m-%d %H:%M:%S")
    fields: Dict[str, Any] = {
        "username": username,
        "added_by": added_by,
        "added_at": now_str,
        "service": (scope or "all").strip().lower(),
    }
    if note:
        fields["note"] = note

    if int(user_id) in _VIP_STORE.entries(force=True):
        return _VIP_STORE.set(user_id, **fields)
    return _VIP_STORE.add(user_id, **fields)


def remove_vip_from_github(user_id: int) -> bool:
    return _VIP_STORE.remove(user_id)


def is_admin(user_id: int) -> bool:
    return user_id in _PRIVILEGED_IDS or user_id in _admin_registry


def is_owner(user_id: int) -> bool:
    return user_id == BOT_OWNER_ID


def is_user_banned(user_id: int) -> bool:
    return user_id in _banned_user_ids


def is_server_banned(guild_id: int) -> bool:
    return guild_id in _banned_guild_ids


def is_vip(user_id: int) -> bool:
    return user_id in _vip_user_ids or user_id in _PRIVILEGED_IDS


def is_exempt(user_id: int) -> bool:
    return is_admin(user_id) or is_vip(user_id)


def ban_reason_for(user_id: int) -> str:
    entry = _BAN_USERS_STORE.get(user_id) or {}
    return str(entry.get("reason") or "Bot rule violation")


def record_ban_attempt(user_id: int) -> int:
    _ban_attempt_counts[user_id] = _ban_attempt_counts.get(user_id, 0) + 1
    count = _ban_attempt_counts[user_id]
    now = time.monotonic()
    if count % 5 == 0 or now - _ban_attempt_persist_at.get(user_id, 0.0) > 60:
        _ban_attempt_persist_at[user_id] = now
        try:
            loop = asyncio.get_running_loop()
            loop.run_in_executor(None, update_ban_attempts_on_github, user_id, count)
        except RuntimeError:
            pass
    return count


TRANSLATIONS: Dict[str, Dict[str, str]] = {
    "en": {
        "lang_prompt": "🌐 **Please select your language:**",
        "lang_selected": "✅ Language selected: **English**",
        "confirm_prompt": "🍣 **Please choose your Crunchyroll plan**\n",
        "device_prompt": "📱 **Choose your device: PC, Phone, or TV**",
        "pc_label": "PC",
        "phone_label": "Phone",
        "tv_label": "TV",
        "progress": "⏳ **Generating your Crunchyroll cookie… please wait.**",
        "retry_status": "⏳ **Generating your Crunchyroll cookie… please wait.**",
        "wait_stock_check": "⏳ Stock check is running… please wait. Your cookie will generate when it finishes.",
        "no_cookies_folder": "❌ Cookies folder not found. Please contact the administrator.",
        "no_cookie_files": "❌ No accounts available right now. Please try again later.",
        "timeout": "⌛ Validation took too long. Please try again later.",
        "unexpected_error": "⚠️ An unexpected error occurred. Please try again.",
        "cookie_invalid": "❌ The selected session is invalid or expired. Please try again.",
        "success_title": "✅ 🍣 Crunchyroll Premium Cookie Ready!",
        "success_desc": "🍪 Your cookie is below. Copy it and import it into your browser.",
        "footer": "⚠️ This cookie is for personal use only – do not share it.",
        "fan_label": "Fan 🎈",
        "mega_fan_label": "Mega Fan 💎",
        "ultimate_fan_label": "Ultimate Fan 🚀",
        "cancelled": "🚫 Process cancelled.",
        "not_for_you": "🚫 You cannot interact with this menu.",
        "timeout_msg": "⏰ Request timed out due to inactivity.",
        "wrong_channel_no_config": "⚠️ No channel configured. Admins must run `/channel` first.",
        "wrong_channel_with_config": "❌ This command can only be used in {channel}.",
        "wrong_guild": "❌ This bot is not available in this server.",
        "not_admin": "❌ You do not have permission to use this command.",
        "cooldown": "⏳ You already generated a cookie recently.\n\n⌛ Please wait **{hours}h {minutes}m** before creating another one.",
        "retry_prompt": "❌ The attempt failed. Please try again.\n\n🔄 **Try Again**",
        "retry_button": "🔄 Try Again",
        "account_inactive": "❌ This account is not currently active or cannot generate a valid cookie. It may be unsubscribed or expired.",
        "validation_failed": "❌ Could not validate the account. Please try again later.",
        "blocked": "🛡️ Crunchyroll is temporarily blocking automated checks, so no account could be tested. Nothing was removed — please try again in a minute or two.",
        "failure": "❌ Failure",
        "cookie_editor_instruction": (
            "🍪 **Copy the cookie header above** and use it to authenticate.\n"
            "You can add these cookies manually using a browser extension like **Cookie-Editor**.\n"
            "🔗 **Download it from:** <https://cookie-editor.com/>"
        ),
        "tutorial_title": "🎥 Tutorial Video",
        "tutorial_desc": "Watch this short video to see exactly how to import your cookie:",
        "tv_instruction": (
            "📺 **TV Activation Instructions**\n\n"
            "1️⃣  Open **https://www.crunchyroll.com/activate** on your browser.\n"
            "2️⃣  Enter the activation code shown on your TV screen.\n"
            "3️⃣  The cookie will be automatically linked to your TV session.\n\n"
            "💡 If you don't see a code, make sure your TV app is up to date."
        ),
    },
    "ar": {
        "lang_prompt": "🌐 **Please select your language:**\n🌐 **الرجاء اختيار اللغة:**",
        "lang_selected": "\u200f✅ تم اختيار اللغة: **العربية**",
        "confirm_prompt": "\u200f🍣 **يرجى اختيار باقة كرانشيرول**\n",
        "device_prompt": "\u200f📱 **اختر جهازك: الكمبيوتر، الهاتف، أو التلفاز**",
        "pc_label": "PC",
        "phone_label": "Phone",
        "tv_label": "TV",
        "progress": "\u200f⏳ **جاري إنشاء الكوكي الخاص بك… يرجى الانتظار.**",
        "retry_status": "\u200f⏳ **جاري إنشاء الكوكي الخاص بك… يرجى الانتظار.**",
        "wait_stock_check": "\u200f⏳ جاري فحص المخزون… يرجى الانتظار. سيتم إنشاء الكوكي بعد انتهائه.",
        "no_cookies_folder": "\u200f❌ مجلد الكوكيز غير موجود. يرجى الاتصال بالمسؤول.",
        "no_cookie_files": "\u200f❌ لا توجد حسابات متاحة حالياً. حاول لاحقاً.",
        "timeout": "\u200f⌛ استغرق التحقق وقتاً طويلاً. يرجى المحاولة مرة أخرى.",
        "unexpected_error": "\u200f⚠️ حدث خطأ غير متوقع.",
        "cookie_invalid": "\u200f❌ الحساب المختار غير صالح أو منتهي الصلاحية. حاول مجدداً.",
        "success_title": "\u200f✅ 🍣 كوكي كرانشيرول بريميوم جاهز!",
        "success_desc": "\u200f🍪 الكوكي موجود أدناه. انسخه واستورده في متصفحك.",
        "footer": "\u200f⚠️ هذا الكوكي للاستخدام الشخصي فقط – يُمنع مشاركته.",
        "fan_label": "Fan 🎈",
        "mega_fan_label": "Mega Fan 💎",
        "ultimate_fan_label": "Ultimate Fan 🚀",
        "cancelled": "\u200f🚫 تم إلغاء العملية.",
        "not_for_you": "\u200f🚫 لا يمكنك التفاعل مع هذه القائمة.",
        "timeout_msg": "\u200f⏰ انتهت مهلة الطلب بسبب عدم التفاعل.",
        "wrong_channel_no_config": "\u200f⚠️ لم يتم إعداد القناة. يجب على المسؤول استخدام `/channel` أولاً.",
        "wrong_channel_with_config": "\u200f❌ لا يمكن استخدام هذا الأمر إلا في {channel}.",
        "wrong_guild": "\u200f❌ هذا البوت غير متاح في هذا السيرفر.",
        "not_admin": "\u200f❌ ليس لديك صلاحية استخدام هذا الأمر.",
        "cooldown": "\u200f⏳ لقد حصلت على كوكي مؤخراً.\n\n\u200f⌛ انتظر **{hours} ساعة و{minutes} دقيقة** قبل إنشاء كوكي جديد.",
        "retry_prompt": "❌ The attempt failed. Please try again.\n\n❌ فشلت المحاولة. يرجى المحاولة مرة أخرى.\n\n🔄 **Try Again | حاول مرة أخرى**",
        "retry_button": "🔄 Try Again | حاول مرة أخرى",
        "account_inactive": "❌ هذا الحساب غير نشط حاليًا أو لا يمكن إنشاء كوكي صالح. قد يكون غير مشترك أو منتهي الصلاحية.",
        "validation_failed": "❌ تعذر التحقق من الحساب. يرجى المحاولة مرة أخرى لاحقًا.",
        "blocked": "\u200f🛡️ كرانشيرول تحجب التحقق الآلي مؤقتًا، لذلك لم يتم اختبار أي حساب. لم يُحذف أي شيء — يرجى المحاولة بعد دقيقة أو دقيقتين.",
        "failure": "❌ فشل",
        "cookie_editor_instruction": (
            "🍪 **انسخ رأس الكوكي أعلاه** واستخدمه للمصادقة.\n"
            "يمكنك إضافة هذه الكوكيز يدويًا باستخدام إضافة متصفح مثل **Cookie-Editor**.\n"
            "🔗 **حمّلها من:** <https://cookie-editor.com/>"
        ),
        "tutorial_title": "🎥 فيديو تعليمي",
        "tutorial_desc": "شاهد هذا الفيديو القصير لمعرفة كيفية استيراد الكوكي خطوة بخطوة:",
        "tv_instruction": (
            "\u200f📺 **تعليمات تفعيل التلفاز**\n\n"
            "1️⃣  افتح **https://www.crunchyroll.com/activate** في متصفحك.\n"
            "2️⃣  أدخل رمز التفعيل الظاهر على شاشة التلفاز.\n"
            "3️⃣  سيتم ربط الكوكي تلقائياً بجلسة التلفاز الخاصة بك.\n\n"
            "💡 إذا لم يظهر رمز، تأكد من تحديث تطبيق التلفاز."
        ),
    },
}


def get_user_lang(interaction: discord.Interaction) -> str:
    try:
        if str(interaction.locale or "").startswith("ar"):
            return "ar"
    except Exception:
        pass
    guild = getattr(interaction, "guild", None)
    if guild is not None:
        try:
            preferred = channel_log_config.get_guild_language(guild.id)
            if preferred in ("ar", "en"):
                return preferred
        except Exception:
            pass
    return "en"


def _bi(lang: str, en: str, ar: str) -> str:
    return ar if lang == "ar" else en


def parse_netscape_to_cookie_header(content: str) -> str:
    pairs = []
    for line in content.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) >= 7:
            name, value = parts[5].strip(), parts[6].strip()
            if name and value:
                pairs.append(f"{name}={value}")
        else:
            for token in line.split(";"):
                token = token.strip()
                if "=" in token:
                    k, v = token.split("=", 1)
                    if k and v:
                        pairs.append(f"{k.strip()}={v.strip()}")
    return "; ".join(pairs)


async def _send_tutorial_video_message(
    interaction: discord.Interaction,
    language: str,
) -> Optional[discord.Message]:
    t = TRANSLATIONS.get(language) or TRANSLATIONS["en"]
    try:
        embed = discord.Embed(
            title=t["tutorial_title"],
            description=(
                f"{t['tutorial_desc']}\n\n"
                f"▶️ **Watch here:** [Click to play the video]({TUTORIAL_VIDEO_URL})\n\n"
                f"{TUTORIAL_VIDEO_URL}"
            ),
            color=CRUNCHYROLL_ORANGE,
            timestamp=datetime.now(EGYPT_TZ),
        )
        embed.set_footer(text="X2 Salah Utility • Crunchyroll Bot 🍣")
        msg = await interaction.followup.send(embed=embed, ephemeral=True)
        log.info("Sent tutorial video message.")
        return msg
    except Exception as e:
        log.error(f"Failed to send tutorial video message: {e}")
        return None


class ChannelLogConfig:
    def __init__(self, file_path: Path = GUILD_CONFIG_FILE):
        self.file_path = file_path
        self.data: Dict[str, Any] = {}
        self._load()

    def _load(self):
        if self.file_path.exists():
            try:
                with open(self.file_path, "r") as f:
                    self.data = json.load(f)
            except Exception:
                self.data = {}
        else:
            self.data = {"guilds": {}, "last_fetch": None}

    def _save(self):
        try:
            with open(self.file_path, "w") as f:
                json.dump(self.data, f, indent=2)
        except Exception as e:
            log.error(f"Failed to save guild_config: {e}")

    def get_guild_config(self, guild_id: int) -> Dict[str, Any]:
        return self.data.setdefault("guilds", {}).get(str(guild_id), {})

    def set_guild_config(self, guild_id: int, config: Dict[str, Any]):
        self.data.setdefault("guilds", {})[str(guild_id)] = config
        self._save()

    def get_channel_id(self, guild_id: int) -> Optional[int]:
        return self.get_guild_config(guild_id).get("channel_id")

    def set_channel(self, guild_id: int, channel_id: int, sync_done: bool = False, last_ts: Optional[str] = None):
        cfg = dict(self.get_guild_config(guild_id))
        cfg.update({
            "channel_id": channel_id,
            "sync_done": sync_done,
            "last_timestamp": last_ts,
        })
        self.set_guild_config(guild_id, cfg)

    def get_guild_language(self, guild_id: int) -> Optional[str]:
        value = self.get_guild_config(guild_id).get("language")
        return value if value in ("ar", "en", "auto") else None

    def set_guild_language(self, guild_id: int, language: str):
        cfg = dict(self.get_guild_config(guild_id))
        if language == "auto":
            cfg.pop("language", None)
        else:
            cfg["language"] = language
        self.set_guild_config(guild_id, cfg)

    def get_last_fetch(self) -> Optional[str]:
        return self.data.get("last_fetch")

    def set_last_fetch(self, timestamp: str):
        self.data["last_fetch"] = timestamp
        self._save()


LogEntry = botcore.UsageRecord


def _to_raw_github_url(url: str) -> str:
    if not url:
        return url
    p = urlparse(url)
    if p.netloc == "github.com" and "/blob/" in p.path:
        parts = p.path.strip("/").split("/")
        if len(parts) >= 5 and parts[2] == "blob":
            owner, repo, branch = parts[0], parts[1], parts[3]
            path = "/".join(parts[4:])
            return f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/{path}"
    return url


def _parse_log_entries(text: str) -> List[LogEntry]:
    entries = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        entry = LogEntry.from_line(line)

        if entry and entry.timestamp is not None:
            entries.append(entry)
    return entries


class LogFetcher:
    def __init__(self, url: str = CRUNCHYROLL_LOG_URL):
        self.url = url
        self.session: Optional[aiohttp.ClientSession] = None

    async def __aenter__(self):
        self.session = aiohttp.ClientSession()
        return self

    async def __aexit__(self, *args):
        if self.session:
            await self.session.close()

    def _read_via_github_api(self) -> str:
        repo = _get_repo(GITHUB_REPO)
        if not repo:
            raise RuntimeError(f"Cannot access GitHub repo {GITHUB_REPO}")
        try:
            contents = repo.get_contents(GITHUB_FILE_PATH)
            return b64decode(contents.content).decode("utf-8")
        except GithubException as exc:
            if exc.status == 404:
                return ""
            raise

    async def fetch_log(self, retries: int = 3) -> List[LogEntry]:
        if GITHUB_TOKEN and GITHUB_REPO and GITHUB_FILE_PATH:
            for attempt in range(retries):
                try:
                    text = await asyncio.to_thread(self._read_via_github_api)
                    entries = _parse_log_entries(text)
                    log.info(f"Fetched {len(entries)} entries from remote log (GitHub API)")
                    return entries
                except Exception as e:
                    log.warning(f"GitHub log fetch attempt {attempt + 1}/{retries} failed: {e}")
                    await asyncio.sleep(2 ** attempt)
            log.error("Failed to fetch remote log after retries (GitHub API)")
            return []

        if self.session is None:
            self.session = aiohttp.ClientSession()
        http_url = _to_raw_github_url(self.url)
        headers = {}
        if GITHUB_TOKEN:
            headers["Authorization"] = f"token {GITHUB_TOKEN}"
            headers["Accept"] = "application/vnd.github.raw"
        for attempt in range(retries):
            try:
                async with self.session.get(http_url, timeout=15, headers=headers) as resp:
                    if resp.status != 200:
                        log.warning(f"Remote log fetch status {resp.status}")
                        continue
                    text = await resp.text()
                    entries = _parse_log_entries(text)
                    log.info(f"Fetched {len(entries)} entries from remote log")
                    return entries
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                log.warning(f"Attempt {attempt + 1}/{retries} failed: {e}")
                await asyncio.sleep(2 ** attempt)
        log.error("Failed to fetch remote log after retries")
        return []


class CrunchyrollMonitor:
    def __init__(self, bot: commands.Bot, config: ChannelLogConfig):
        self.bot = bot
        self.config = config
        self.running = False
        self.task: Optional[asyncio.Task] = None
        self._embed_color = discord.Color.from_rgb(247, 120, 23)

    def start(self):
        if self.running:
            return
        self.running = True
        self.task = asyncio.create_task(self._run())

    async def stop(self):
        self.running = False
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass

    async def _run(self):
        log.info("CrunchyrollMonitor started – checking every 60s.")
        while self.running:
            try:
                await self._check_and_post()
            except Exception as e:
                log.error(f"Monitor error: {e}", exc_info=True)
            await asyncio.sleep(60)

    async def _check_and_post(self):
        async with LogFetcher() as fetcher:
            all_entries = await fetcher.fetch_log()
        if not all_entries:
            return
        all_entries.sort(key=lambda e: e.timestamp)

        last_fetch_str = self.config.get_last_fetch()
        last_fetch = None
        if last_fetch_str:
            try:
                last_fetch = datetime.fromisoformat(last_fetch_str)
            except ValueError:
                pass

        new_entries = [e for e in all_entries if not last_fetch or e.timestamp > last_fetch]
        if not new_entries:
            return

        for guild_id_str, cfg in self.config.data.get("guilds", {}).items():
            guild_id = int(guild_id_str)
            channel_id = cfg.get("channel_id")
            if not channel_id:
                continue
            channel = self.bot.get_channel(channel_id)
            if not channel:
                log.warning(f"Channel {channel_id} not found for guild {guild_id}, removing config.")
                self.config.data["guilds"].pop(guild_id_str, None)
                self.config._save()
                continue

            guild_last_str = cfg.get("last_timestamp")
            guild_last = None
            if guild_last_str:
                try:
                    guild_last = datetime.fromisoformat(guild_last_str)
                except ValueError:
                    pass

            guild_new = [e for e in new_entries if not guild_last or e.timestamp > guild_last]
            if not guild_new:
                continue

            for entry in guild_new:
                try:
                    await channel.send(embed=self._build_embed(entry))
                    log.info(f"Posted log entry for {entry.user} in guild {guild_id}")
                except discord.Forbidden:
                    log.warning(f"No permission to post in channel {channel_id}")
                    break
                except Exception as e:
                    log.error(f"Failed to post embed: {e}")

            latest = max(e.timestamp for e in guild_new)
            self.config.set_guild_config(guild_id, {
                "channel_id": channel_id,
                "sync_done": True,
                "last_timestamp": latest.isoformat(),
            })

        latest_all = max(e.timestamp for e in all_entries)
        self.config.set_last_fetch(latest_all.isoformat())

    def _build_embed(self, entry: LogEntry) -> discord.Embed:
        embed = discord.Embed(
            title="🍣 User Activity Log",
            color=self._embed_color,
            timestamp=entry.timestamp,
        )
        embed.set_thumbnail(url=CRUNCHYROLL_LOGO)
        fields = [
            ("👤 User", f"{entry.user} ({entry.display_name})", True),
            ("🆔 ID", str(entry.user_id), True),
            ("📌 Date of Use", entry.timestamp.strftime("%Y-%m-%d %H:%M:%S"), True),
            ("🎁 Plan", entry.plan, True),
            ("⏸️ Days Left", entry.days_left, True),
            ("💻 Device", entry.device, True),
            ("🏠 Server", entry.server, True),
            ("💬 Channel", f"#{entry.channel}", True),
            ("🔎 Result", entry.result, True),
            ("🌐 Language", entry.language, True),
            ("👑 Access", entry.access or "Standard", True),
            ("📄 Files Used", entry.files_used, True),
            ("📊 Status", entry.status, True),
        ]
        for name, value, inline in fields:
            embed.add_field(name=name, value=value, inline=inline)
        embed.set_footer(text="X2 Salah Utility • Crunchyroll Bot 🍣")
        return embed


intents = discord.Intents.default()
intents.message_content = True
bot = commands.Bot(command_prefix="!", intents=intents)

channel_log_config = ChannelLogConfig()
monitor = CrunchyrollMonitor(bot, channel_log_config)


class Config:
    def __init__(self) -> None:
        self.guilds: Dict[str, int] = {}
        self.allowed_channel_id: Optional[int] = None
        self._db_pool = None

    async def init_db(self) -> None:
        if DATABASE_URL and HAS_ASYNCPG:
            try:
                dsn = DATABASE_URL.replace("postgres://", "postgresql://", 1)
                self._db_pool = await asyncpg.create_pool(dsn, min_size=1, max_size=3)
                async with self._db_pool.acquire() as conn:
                    await conn.execute("""
                        CREATE TABLE IF NOT EXISTS guild_config (
                            guild_id   TEXT  PRIMARY KEY,
                            channel_id BIGINT NOT NULL
                        )
                    """)
                    rows = await conn.fetch("SELECT guild_id, channel_id FROM guild_config")
                    for row in rows:
                        self.guilds[row["guild_id"]] = int(row["channel_id"])
                log.info(f"PostgreSQL loaded – {len(self.guilds)} guild(s)")
            except Exception as exc:
                log.error(f"PostgreSQL init failed: {exc} – using file fallback")
                self._db_pool = None
                self._load_from_file()
        else:
            log.warning("PostgreSQL unavailable – using file/env/GitHub fallback")
            self._load_from_file()

        loop = asyncio.get_event_loop()
        github_links = await loop.run_in_executor(None, load_channel_links_from_github)
        for gid, cid in github_links.items():
            if gid not in self.guilds:
                self.guilds[gid] = cid
                log.info(f"Restored from GitHub logs: guild {gid} → channel {cid}")

    async def _save_to_db(self, guild_id: str, channel_id: int) -> None:
        if not self._db_pool:
            return
        try:
            async with self._db_pool.acquire() as conn:
                await conn.execute("""
                    INSERT INTO guild_config (guild_id, channel_id) VALUES ($1, $2)
                    ON CONFLICT (guild_id) DO UPDATE SET channel_id = EXCLUDED.channel_id
                """, guild_id, channel_id)
        except Exception as exc:
            log.error(f"PostgreSQL save failed: {exc}")

    def _load_from_file(self) -> None:
        if not CONFIG_FILE.exists():
            return
        try:
            with open(CONFIG_FILE) as f:
                data = json.load(f)
            if isinstance(data.get("guilds"), dict):
                self.guilds = {str(k): int(v) for k, v in data["guilds"].items()}
            elif data.get("allowed_channel_id"):
                self.allowed_channel_id = int(data["allowed_channel_id"])
        except Exception as exc:
            log.error(f"Failed to read config: {exc}")

    def _save_to_file(self) -> None:
        try:
            with open(CONFIG_FILE, "w") as f:
                json.dump({"guilds": self.guilds}, f, indent=2)
        except Exception as exc:
            log.warning(f"Could not save config: {exc}")

    def get_channel_for_guild(self, guild_id: int) -> Optional[int]:
        guild_key = str(guild_id)
        if guild_key in self.guilds:
            return self.guilds[guild_key]
        if self.allowed_channel_id:
            return self.allowed_channel_id
        return DEFAULT_CHANNEL_ID

    async def set_allowed_channel(
        self, guild_id: int, channel_id: int,
        guild_name: str = "Unknown", channel_name: str = "Unknown",
    ) -> None:
        guild_key = str(guild_id)
        self.guilds[guild_key] = channel_id
        self.allowed_channel_id = channel_id
        await self._save_to_db(guild_key, channel_id)
        self._save_to_file()
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(
            None, save_channel_link_to_github,
            guild_id, guild_name, channel_id, channel_name,
        )
        log.info(f"Channel set: guild {guild_id} → channel {channel_id}")


def save_channel_link_to_github(guild_id: int, guild_name: str, channel_id: int, channel_name: str) -> None:
    if not CHANNEL_LOG_GITHUB_REPO or not CHANNEL_LOG_GITHUB_PATH:
        return
    raw, _ = _read_github_file(CHANNEL_LOG_GITHUB_REPO, CHANNEL_LOG_GITHUB_PATH)
    now_str = datetime.now(EGYPT_TZ).strftime("%Y-%m-%d %H:%M:%S")
    new_entry = (
        f"CHANNEL_LINK | guild_id={guild_id} | guild_name={guild_name} | "
        f"channel_id={channel_id} | channel_name={channel_name} | set_at={now_str}\n"
    )
    lines = [ln for ln in raw.splitlines(keepends=True)
             if not (ln.startswith("CHANNEL_LINK") and f"guild_id={guild_id}" in ln)]
    lines.append(new_entry)
    _write_github_file(
        CHANNEL_LOG_GITHUB_REPO, CHANNEL_LOG_GITHUB_PATH, "".join(lines),
        f"📌 Update channel link: guild {guild_id} → channel {channel_id}",
    )


def load_channel_links_from_github() -> Dict[str, int]:
    if not CHANNEL_LOG_GITHUB_REPO or not CHANNEL_LOG_GITHUB_PATH:
        return {}
    raw, _ = _read_github_file(CHANNEL_LOG_GITHUB_REPO, CHANNEL_LOG_GITHUB_PATH)
    result: Dict[str, int] = {}
    for line in raw.splitlines():
        if not line.startswith("CHANNEL_LINK"):
            continue
        try:
            parts = {kv.split("=", 1)[0].strip(): kv.split("=", 1)[1].strip()
                     for kv in line.split("|")[1:] if "=" in kv}
            result[parts["guild_id"]] = int(parts["channel_id"])
        except Exception:
            continue
    log.info(f"Loaded {len(result)} channel link(s) from GitHub logs")
    return result


config = Config()

PLAN_FOLDER_MAP = {
    "fan": "Fan",
    "mega_fan": "Mega Fan",
    "ultimate_fan": "Ultimate Fan",
}
PLAN_DISPLAY_MAP = {
    "fan": "Fan 🎈",
    "mega_fan": "Mega Fan 💎",
    "ultimate_fan": "Ultimate Fan 🚀",
}


def _count_txt_files_in_folder(plan_folder: str) -> int:
    if COOKIES_GITHUB_REPO and COOKIES_GITHUB_PATH is not None:
        base_path = (COOKIES_GITHUB_PATH.rstrip("/") + "/" + plan_folder) if COOKIES_GITHUB_PATH else plan_folder
        try:
            return len(_fetch_github_cookie_list_in_path(base_path))
        except Exception:
            pass
    local_dir = COOKIES_FOLDER / plan_folder
    if not local_dir.exists():
        return 0
    return len(list(local_dir.glob("*.txt")))


_used_cookie_files: List[Path] = []
_used_github_cookie_names: List[str] = []
_cookies_repo_cache = None
_cookie_rotation_lock = threading.Lock()


def pick_cookie_file(txt_files: List[Path]) -> Path:
    global _used_cookie_files
    with _cookie_rotation_lock:
        _used_cookie_files = [f for f in _used_cookie_files if f in txt_files]
        remaining = [f for f in txt_files if f not in _used_cookie_files]
        if not remaining:
            log.info("All cookie files used – resetting rotation")
            _used_cookie_files.clear()
            remaining = list(txt_files)
        chosen = random.choice(remaining)
        _used_cookie_files.append(chosen)
        return chosen


def pick_github_cookie_rotation(filenames: List[str]) -> str:
    global _used_github_cookie_names
    with _cookie_rotation_lock:
        _used_github_cookie_names = [f for f in _used_github_cookie_names if f in filenames]
        remaining = [f for f in filenames if f not in _used_github_cookie_names]
        if not remaining:
            log.info("All GitHub cookie files used – resetting rotation")
            _used_github_cookie_names.clear()
            remaining = list(filenames)
        chosen = random.choice(remaining)
        _used_github_cookie_names.append(chosen)
        return chosen


def _get_cookies_repo():
    global _cookies_repo_cache
    if _cookies_repo_cache is not None:
        return _cookies_repo_cache
    repo = _get_repo(COOKIES_GITHUB_REPO)
    if repo is not None:
        _cookies_repo_cache = repo
    return repo


def _fetch_github_cookie_list_in_path(folder_path: str) -> List[str]:
    repo = _get_cookies_repo()
    if not repo:
        return []
    try:
        contents = repo.get_contents(folder_path, ref=COOKIES_GITHUB_BRANCH)
        return [c.name for c in contents if c.type == "file" and c.name.endswith(".txt")]
    except GithubException as exc:
        log.error(f"Failed to list GitHub path {folder_path}: {exc}")
        return []


def _fetch_github_cookie_content_in_path(folder_path: str, filename: str) -> Optional[str]:
    repo = _get_cookies_repo()
    if not repo:
        return None
    try:
        file_path = f"{folder_path.rstrip('/')}/{filename}"
        content_obj = repo.get_contents(file_path, ref=COOKIES_GITHUB_BRANCH)
        return b64decode(content_obj.content).decode("utf-8")
    except GithubException as exc:
        log.error(f"Failed to download {folder_path}/{filename}: {exc}")
        return None


async def _pick_cookie_candidate(
    plan_folder: str, exclude_names: Set[str],
) -> Tuple[Optional[str], Optional[str]]:
    if COOKIES_GITHUB_REPO and COOKIES_GITHUB_PATH is not None:
        base_path = (COOKIES_GITHUB_PATH.rstrip("/") + "/" + plan_folder) if COOKIES_GITHUB_PATH else plan_folder
        github_names = await asyncio.to_thread(_fetch_github_cookie_list_in_path, base_path)
        available = [n for n in github_names if n not in exclude_names]
        if available:
            chosen_file_name = await asyncio.to_thread(pick_github_cookie_rotation, available)
            cookie_content = await asyncio.to_thread(
                _fetch_github_cookie_content_in_path, base_path, chosen_file_name
            )
            if cookie_content is not None:
                return chosen_file_name, cookie_content

    local_dir = COOKIES_FOLDER / plan_folder
    if not local_dir.exists():
        local_dir = COOKIES_FOLDER
    if not local_dir.exists():
        return None, None

    txt_files = [p for p in local_dir.glob("*.txt") if p.name not in exclude_names]
    if not txt_files:
        return None, None

    chosen_path = pick_cookie_file(txt_files)
    try:
        return chosen_path.name, chosen_path.read_text(encoding="utf-8")
    except Exception as exc:
        log.error(f"Failed to read local cookie: {exc}")
        return chosen_path.name, None


async def log_user_activity(
    interaction: discord.Interaction,
    condition: str,
    result: str,
    used_txt_files: Optional[List[str]] = None,
    language: Optional[str] = None,
    plan_key: Optional[str] = None,
    device: Optional[str] = None,
    plan: Optional[str] = None,
    days_left: Optional[str] = None,
    timestamp: Optional[str] = None,
) -> None:
    if timestamp is None:
        timestamp = datetime.now(EGYPT_TZ).strftime("%Y-%m-%d %H:%M:%S")

    user = interaction.user
    guild = interaction.guild
    channel_name = getattr(interaction.channel, "name", "N/A")

    lang_label = {"ar": "Arabic 🇸🇦", "en": "English 🇬🇧"}.get(language or "", language or "N/A")
    device_label = {"pc": "PC", "phone": "Phone", "tv": "TV", "all": "All"}.get(device or "", "N/A")
    plan_display = plan or PLAN_DISPLAY_MAP.get(plan_key or "", "N/A")
    days_display = "N/A" if days_left in (None, "") else str(days_left)
    files_used_display = ", ".join(used_txt_files) if used_txt_files else "N/A"


    line = botcore.build_usage_line(
        timestamp=timestamp,
        user=user,
        display_name=getattr(user, "display_name", str(user)),
        user_id=user.id,
        server=guild.name if guild else "DM",
        server_id=guild.id if guild else 0,
        channel=channel_name,
        status=condition,
        result=result,
        plan=plan_display,
        days_left=days_display,
        device=device_label,
        language=lang_label,
        files_used=files_used_display,
        access=botcore.access_label(is_vip=is_vip(user.id), is_admin=is_admin(user.id)),
        folder=plan_key or "",
    )

    try:
        with _local_log_lock:
            with open(USER_LOG_FILE, "a", encoding="utf-8") as f:
                f.write(line)
    except Exception as exc:
        log.error(f"Failed to write local log: {exc}")

    try:
        await asyncio.to_thread(update_users_txt_on_github, line)
    except Exception as exc:
        log.error(f"Failed to push usage log to GitHub: {exc}")


def update_users_txt_on_github(new_line: str) -> bool:
    if not GITHUB_REPO or not GITHUB_FILE_PATH:
        return False


    with _users_log_lock:
        raw, _ = _read_github_file(GITHUB_REPO, GITHUB_FILE_PATH)
        lines = raw.splitlines(keepends=True)
        if len(lines) >= USERS_LOG_MAX_LINES:
            lines = lines[-(USERS_LOG_MAX_LINES - 1):]
            log.info(f"users log trimmed to {USERS_LOG_MAX_LINES} lines")
        content = "".join(lines) + new_line
        now_str = datetime.now(EGYPT_TZ).strftime("%Y-%m-%d %H:%M")
        ok = _write_github_file(
            GITHUB_REPO, GITHUB_FILE_PATH, content,
            f"📝 Log entry [{now_str} EGY]",
        )
    _USERS_LOG_CACHE.invalidate()
    return ok


def _append_channel_log_usage_github(line: str) -> bool:
    if not CHANNEL_LOG_USAGE_GITHUB_REPO or not CHANNEL_LOG_USAGE_GITHUB_PATH:
        return False
    with _channel_log_usage_lock:
        raw, _ = _read_github_file(
            CHANNEL_LOG_USAGE_GITHUB_REPO, CHANNEL_LOG_USAGE_GITHUB_PATH
        )
        lines = raw.splitlines(keepends=True)
        if len(lines) >= 1000:
            lines = lines[-999:]
        content = "".join(lines) + line
        stamp = datetime.now(EGYPT_TZ).strftime("%Y-%m-%d %H:%M")
        return _write_github_file(
            CHANNEL_LOG_USAGE_GITHUB_REPO,
            CHANNEL_LOG_USAGE_GITHUB_PATH,
            content,
            f"Log channel_log usage [{stamp} EGY]",
        )


async def _record_channel_log_usage(
    interaction: discord.Interaction, channel: discord.abc.GuildChannel
) -> None:
    guild = interaction.guild
    if not guild:
        return
    stamp = datetime.now(EGYPT_TZ).strftime("%Y-%m-%d %H:%M:%S")
    line = (
        f"[{stamp} EGY] service={SERVICE_KEY} | guild_id={guild.id} | "
        f"guild_name={botcore.clean_field(guild.name)} | channel_id={channel.id} | "
        f"channel_name={botcore.clean_field(getattr(channel, 'name', channel.id))} | "
        f"action=set | set_by={botcore.clean_field(interaction.user)} ({interaction.user.id})\n"
    )
    try:
        with _channel_log_usage_lock:
            with open(CHANNEL_LOG_USAGE_FILE, "a", encoding="utf-8") as f:
                f.write(line)
    except Exception as exc:
        log.error(f"Failed to write channel_log usage file: {exc}")
    try:
        await asyncio.to_thread(_append_channel_log_usage_github, line)
    except Exception as exc:
        log.error(f"Failed to push channel_log usage: {exc}")


def _last_success_for_user(raw: str, user_id: int) -> Optional[datetime]:
    return botcore.last_success_for_user(raw, user_id, tz=EGYPT_TZ)


def check_user_cooldown(user_id: int) -> Tuple[bool, float]:
    if is_exempt(user_id):
        return False, 0.0
    if not GITHUB_REPO or not GITHUB_FILE_PATH:
        return False, 0.0
    raw = _USERS_LOG_CACHE.get()
    if not raw:
        return False, 0.0
    return botcore.cooldown_status(
        raw, user_id, COOLDOWN_HOURS, tz=EGYPT_TZ, exempt=is_exempt(user_id)
    )


_setup_message_ids: Dict[int, Dict[str, Optional[int]]] = {}


def _load_setup_tracker() -> None:
    global _setup_message_ids
    if SETUP_TRACKER_FILE.exists():
        try:
            with open(SETUP_TRACKER_FILE) as f:
                raw = json.load(f)
            _setup_message_ids = {int(k): v for k, v in raw.items()}
        except Exception as exc:
            log.warning(f"Could not load setup tracker: {exc}")


def _save_setup_tracker() -> None:
    try:
        with open(SETUP_TRACKER_FILE, "w") as f:
            json.dump({str(k): v for k, v in _setup_message_ids.items()}, f, indent=2)
    except Exception as exc:
        log.warning(f"Could not save setup tracker: {exc}")


CRUNCHYROLL_ORANGE = discord.Color.from_rgb(247, 120, 23)
FOOTER_TEXT = "X2 Salah Utility • Crunchyroll Bot 🍣"


async def _build_main_embed() -> discord.Embed:
    fan_c, mega_c, ult_c = await asyncio.gather(
        asyncio.to_thread(_count_txt_files_in_folder, "Fan"),
        asyncio.to_thread(_count_txt_files_in_folder, "Mega Fan"),
        asyncio.to_thread(_count_txt_files_in_folder, "Ultimate Fan"),
    )
    total = fan_c + mega_c + ult_c

    description = (
        f"🍪 **Alive cookies** — `{total}`\n"
        f"\n"
        f"🎈 **Fan:** `{fan_c}`\n"
        f"💎 **Mega Fan:** `{mega_c}`\n"
        f"🚀 **Ultimate Fan:** `{ult_c}`\n"
        f"\n"
        f"🏷️ **Version:** `{BOT_VERSION}`    •    🟢 **Status:** Online\n"
        f"\n"
        f"**Discord**\n"
        f"`{DISCORD_USER_URL}`\n"
        f"\n"
        f"**Discord Server**\n"
        f"`{DISCORD_SERVER_URL}`"
    )
    embed = discord.Embed(
        title="🍣 Crunchyroll Checker | X2 Salah Utility",
        description=description,
        color=CRUNCHYROLL_ORANGE,
        timestamp=datetime.now(EGYPT_TZ),
    )
    embed.set_image(url=CRUNCHYROLL_BANNER_GIF)
    embed.set_footer(text="X2 Salah Utility • Crunchyroll Bot 🍣")
    return embed


def _build_cookie_header_chunks(cookie_header: str, max_len: int = 1900) -> List[str]:
    if len(cookie_header) <= max_len:
        return [f"```text\n{cookie_header}\n```"]
    parts = [cookie_header[i:i + max_len] for i in range(0, len(cookie_header), max_len)]
    return [f"```text\n{part}\n```" for part in parts]


async def _log_cookie_check_to_channel(
    interaction: discord.Interaction,
    status: str,
    result: str,
    info: Optional[Dict[str, Any]] = None,
    used_files: Optional[List[str]] = None,
) -> None:
    guild = interaction.guild
    if not guild:
        return
    channel_id = channel_log_config.get_channel_id(guild.id)
    if not channel_id:
        return
    channel = interaction.client.get_channel(channel_id)
    if not channel:
        return

    member = interaction.user
    info = info or {}
    embed = discord.Embed(
        title="⚙️ Cookie Check Activity",
        color=CRUNCHYROLL_ORANGE,
        timestamp=datetime.now(EGYPT_TZ),
    )
    avatar_url = member.display_avatar.url if member.display_avatar else CRUNCHYROLL_LOGO
    embed.set_thumbnail(url=avatar_url)
    channel_name = interaction.channel.mention if interaction.channel else "N/A"

    fields = [
        ("👤 User", f"{member.mention} ({member.display_name})", True),
        ("🆔 ID", str(member.id), True),
        ("🏠 Server", guild.name, True),
        ("💬 Channel", channel_name, True),
        ("📊 Status", status, True),
        ("🔎 Result", result, True),
        ("👑 Access", botcore.access_label(
            is_vip=is_vip(member.id), is_admin=is_admin(member.id)), True),
    ]
    if info:
        fields.extend([
            ("🎁 Plan", str(info.get("plan", "N/A")), True),
            ("⏸️ Days Left", str(info.get("days_left", "N/A")), True),
            ("🌍 Country", str(info.get("country", "N/A")), True),
        ])
    if used_files:
        fields.append(("📄 Files Used", ", ".join(used_files), True))

    for name, value, inline in fields:
        embed.add_field(name=name, value=value, inline=inline)
    embed.set_footer(text="X2 Salah Utility • Cookie Check Log")

    try:
        await channel.send(embed=embed)
        log.info(f"Sent cookie-check activity ({status}) for {member} to channel {channel.id}")
    except Exception as e:
        log.error(f"Failed to send cookie-check activity to log channel: {e}")


async def _log_usage_event(
    interaction: discord.Interaction,
    status: str,
    result: str,
    *,
    title: str = "📋 Usage Event",
) -> None:
    guild = interaction.guild
    if not guild:
        return

    channel_id = channel_log_config.get_channel_id(guild.id)
    if not channel_id:
        return

    channel = interaction.client.get_channel(channel_id)
    if not channel:
        return

    member = interaction.user
    embed = discord.Embed(title=title, color=CRUNCHYROLL_ORANGE, timestamp=datetime.now(EGYPT_TZ))
    avatar_url = member.display_avatar.url if member.display_avatar else CRUNCHYROLL_LOGO
    embed.set_thumbnail(url=avatar_url)
    embed.add_field(name="👤 User", value=f"{member.mention} ({member.display_name})", inline=True)
    embed.add_field(name="🆔 ID", value=str(member.id), inline=True)
    embed.add_field(name="🏠 Server", value=f"{guild.name} (ID: {guild.id})", inline=True)
    embed.add_field(
        name="👑 Access",
        value=botcore.access_label(
            is_vip=is_vip(member.id), is_admin=is_admin(member.id)
        ),
        inline=True,
    )
    embed.add_field(name="📊 Status", value=status, inline=True)
    embed.add_field(name="🔎 Details", value=str(result)[:1024], inline=False)
    embed.set_footer(text="X2 Salah Utility • Usage Events")

    try:
        await channel.send(embed=embed)
    except Exception as e:
        log.debug(f"Failed to send usage event: {e}")


class CookieCheckModal(discord.ui.Modal, title="⚙️ Check Cookie → Info"):
    cookie_input: discord.ui.TextInput = discord.ui.TextInput(
        label="Paste your Crunchyroll cookie here",
        style=discord.TextStyle.paragraph,
        placeholder="etp_rt=...; session_id=...; device_id=...; OptanonConsent=...",
        required=True,
        max_length=4000,
    )

    def __init__(self, original_interaction: discord.Interaction) -> None:
        super().__init__()
        self.original_interaction = original_interaction

    async def on_submit(self, interaction: discord.Interaction) -> None:


        lang = get_user_lang(interaction)
        if is_user_banned(interaction.user.id):
            attempts = record_ban_attempt(interaction.user.id)
            reason = ban_reason_for(interaction.user.id)
            await interaction.response.send_message(
                _bi(
                    lang,
                    f"🚫 You have been banned from using this bot. (Attempt #{attempts})\n"
                    f"📋 Reason: {reason}",
                    f"🚫 تم حظرك من استخدام هذا البوت. (المحاولة #{attempts})\n"
                    f"📋 السبب: {reason}",
                ),
                ephemeral=True,
            )
            asyncio.create_task(_log_usage_event(
                interaction,
                _bi(lang, "🚫 Banned attempt", "🚫 محاولة محظورة"),
                f"Blocked cookie check (attempt #{attempts}) – {reason}",
                title=_bi(lang, "🚫 Ban Enforcement", "🚫 تطبيق الحظر"),
            ))
            return
        if interaction.guild and is_server_banned(interaction.guild.id):
            await interaction.response.send_message(
                _bi(
                    lang,
                    "🚫 This server has been banned from using this bot due to a violation of the bot rules.",
                    "🚫 تم حظر هذا السيرفر من استخدام البوت بسبب مخالفة قواعد البوت.",
                ),
                ephemeral=True,
            )
            return

        cookie_content = (self.cookie_input.value or "").strip()
        if not cookie_content:
            await interaction.response.send_message("❌ No cookie provided.", ephemeral=True)
            asyncio.create_task(_log_cookie_check_to_channel(
                self.original_interaction,
                status="⚠️ Empty Submission",
                result="User submitted the modal without a cookie",
            ))
            return

        if not is_exempt(interaction.user.id):
            now = time.time()
            history = _cookie_check_attempts.get(interaction.user.id, [])
            history = [t for t in history if now - t < COOKIE_CHECK_WINDOW_SECONDS]
            if len(history) >= COOKIE_CHECK_LIMIT:
                oldest = min(history)
                remaining_seconds = COOKIE_CHECK_WINDOW_SECONDS - (now - oldest)
                remaining_hours = max(0.0, remaining_seconds / 3600.0)
                await interaction.response.send_message(
                    f"⏳ You've reached the limit of **{COOKIE_CHECK_LIMIT}** cookie checks per "
                    f"{COOKIE_CHECK_WINDOW_HOURS} hours.\n"
                    f"Please try again in about **{remaining_hours:.1f} h**.",
                    ephemeral=True,
                )
                asyncio.create_task(_log_cookie_check_to_channel(
                    self.original_interaction,
                    status="⏳ Rate Limited",
                    result=f"Hit limit ({COOKIE_CHECK_LIMIT}/{COOKIE_CHECK_WINDOW_HOURS}h)",
                ))
                return
            history.append(now)
            _cookie_check_attempts[interaction.user.id] = history

        await interaction.response.defer(ephemeral=True, thinking=True)

        try:
            _link, info = await asyncio.wait_for(
                asyncio.to_thread(check_cookie_content, cookie_content),
                timeout=SCRIPT_TIMEOUT,
            )
        except asyncio.TimeoutError:
            await interaction.followup.send("⌛ Validation took too long. Please try again later.", ephemeral=True)
            asyncio.create_task(_log_cookie_check_to_channel(
                self.original_interaction, status="⌛ Timeout", result="Validation timed out",
            ))
            return
        except CloudflareBlockedError as exc:
            log.warning(f"Cookie check blocked by Cloudflare: {exc}")
            msg = (
                "🛡️ **Crunchyroll is temporarily blocking automated checks.**\n"
                "This does **not** mean your cookie is invalid — it was never tested.\n"
                "Please try again in a minute or two."
            )
            await interaction.followup.send(msg, ephemeral=True)
            asyncio.create_task(_log_cookie_check_to_channel(
                self.original_interaction, status="🛡️ Blocked", result=f"Cloudflare block: {exc}",
            ))
            return
        except CrunchyrollCheckError as exc:
            log.warning(f"Cookie check could not complete: {exc}")
            msg = (
                "⚠️ **Could not reach Crunchyroll right now.**\n"
                "Your cookie was not rejected — the check simply did not complete. Please try again."
            )
            await interaction.followup.send(msg, ephemeral=True)
            asyncio.create_task(_log_cookie_check_to_channel(
                self.original_interaction, status="⚠️ Unreachable", result=str(exc),
            ))
            return
        except Exception as exc:
            log.error(f"Cookie check error: {exc}")
            await interaction.followup.send("⚠️ An unexpected error occurred. Please try again.", ephemeral=True)
            asyncio.create_task(_log_cookie_check_to_channel(
                self.original_interaction, status="⚠️ Error", result=f"Exception: {exc}",
            ))
            return

        if not info:
            msg = "❌ This cookie is **invalid**, **expired**, or missing the required fields."
            await interaction.followup.send(msg, ephemeral=True)
            asyncio.create_task(_log_cookie_check_to_channel(
                self.original_interaction, status="❌ Invalid", result=msg,
            ))
            return

        if info.get("membership_status") != "Premium":
            msg = (
                "❌ This account is **not currently active** (free or unsubscribed). "
                "A premium account is required."
            )
            await interaction.followup.send(msg, ephemeral=True)
            asyncio.create_task(_log_cookie_check_to_channel(
                self.original_interaction, status="❌ Not Premium", result=msg, info=info,
            ))
            return


        if botcore.account_is_expired(info):
            msg = (
                "⌛ This subscription **has ended** "
                f"(**{info.get('days_left', 0)}** day(s) left), so it cannot generate "
                "a working cookie."
            )
            await interaction.followup.send(msg, ephemeral=True)
            asyncio.create_task(_log_cookie_check_to_channel(
                self.original_interaction, status="⌛ Expired", result=msg, info=info,
            ))
            return

        embed = discord.Embed(
            title="✅ 🍣 Crunchyroll Account Info",
            color=CRUNCHYROLL_ORANGE,
            timestamp=datetime.now(EGYPT_TZ),
        )
        embed.set_thumbnail(url=CRUNCHYROLL_LOGO)
        field_map = {
            "👤 Name": info.get("name", "N/A"),
            "✉️ Email": info.get("email", "N/A"),
            "🌍 Country": info.get("country", "N/A"),
            "🎁 Plan": info.get("plan", "N/A"),
            "📅 Member Since": info.get("member_since", "N/A"),
            "🔄 Next Billing": info.get("next_billing", "N/A"),
            "⏸️ Days Left": str(info.get("days_left", "N/A")),
            "💳 Payment": info.get("payment_method", "N/A"),
            "🎫 Membership": info.get("membership_status", "N/A"),
        }
        for name, value in field_map.items():
            if value and value != "N/A":
                embed.add_field(name=name, value=f"`{value}`", inline=True)
        embed.set_footer(text="X2 Salah Utility • Cookie Checker 🍣")

        await interaction.followup.send(embed=embed, ephemeral=True)

        cookie_header = parse_netscape_to_cookie_header(cookie_content)
        if cookie_header:
            chunks = _build_cookie_header_chunks(cookie_header)
            for idx, chunk in enumerate(chunks, 1):
                prefix = "Your Crunchyroll cookie header:"
                if len(chunks) > 1:
                    prefix = f"Your Crunchyroll cookie header (part {idx}/{len(chunks)}):"
                await interaction.followup.send(f"{prefix}\n{chunk}", ephemeral=True)

        ce_msg = TRANSLATIONS["en"]["cookie_editor_instruction"]
        await interaction.followup.send(ce_msg, ephemeral=True)

        await _send_tutorial_video_message(interaction, "en")

        asyncio.create_task(_log_cookie_check_to_channel(
            self.original_interaction,
            status="✅ Success",
            result="Valid cookie — info + header generated",
            info=info,
            used_files=["<user-supplied cookie>"],
        ))

        try:
            activity_timestamp = datetime.now(EGYPT_TZ).strftime("%Y-%m-%d %H:%M:%S")
            asyncio.create_task(log_user_activity(
                interaction, "✅ Success", "Cookie check (info)",
                used_txt_files=[], language="en", plan_key=None, device="all",
                plan=info.get("plan", "N/A"),
                days_left=info.get("days_left", "N/A"),
                timestamp=activity_timestamp,
            ))
        except Exception as exc:
            log.warning(f"Failed to log cookie-check activity: {exc}")


class MainMenuView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)

        free_btn = discord.ui.Button(
            label="Crunchyroll Free",
            style=discord.ButtonStyle.danger,
            emoji="🍣",
            custom_id="main_crunchyroll_free",
        )
        free_btn.callback = self._crunchyroll_free_callback
        self.add_item(free_btn)

        key_btn = discord.ui.Button(
            label="Get Key",
            style=discord.ButtonStyle.link,
            url=GET_KEY_URL,
            emoji="🔑",
        )
        self.add_item(key_btn)

        check_btn = discord.ui.Button(
            label="Check Cookie → Info",
            style=discord.ButtonStyle.primary,
            emoji="⚙️",
            custom_id="main_check_cookie",
        )
        check_btn.callback = self._check_cookie_callback
        self.add_item(check_btn)

    async def _crunchyroll_free_callback(self, interaction: discord.Interaction) -> None:
        await _start_create_flow(interaction)

    async def _check_cookie_callback(self, interaction: discord.Interaction) -> None:
        asyncio.create_task(_log_cookie_check_to_channel(
            interaction,
            status="⚙️ Button Clicked",
            result="User opened the Check Cookie modal",
        ))
        await interaction.response.send_modal(CookieCheckModal(interaction))


async def _reply_ephemeral(interaction: discord.Interaction, message: str) -> None:
    if interaction.response.is_done():
        await interaction.followup.send(message, ephemeral=True)
    else:
        await interaction.response.send_message(message, ephemeral=True)


async def _start_create_flow(interaction: discord.Interaction) -> None:
    user_lang = get_user_lang(interaction)


    if is_user_banned(interaction.user.id):
        attempts = record_ban_attempt(interaction.user.id)
        reason = ban_reason_for(interaction.user.id)
        await _reply_ephemeral(
            interaction,
            _bi(
                user_lang,
                f"🚫 You have been banned from using this bot. (Attempt #{attempts})\n"
                f"📋 Reason: {reason}",
                f"🚫 تم حظرك من استخدام هذا البوت. (المحاولة #{attempts})\n"
                f"📋 السبب: {reason}",
            ),
        )
        asyncio.create_task(_log_usage_event(
            interaction,
            _bi(user_lang, "🚫 Banned attempt", "🚫 محاولة محظورة"),
            f"Blocked /create (attempt #{attempts}) – {reason}",
            title=_bi(user_lang, "🚫 Ban Enforcement", "🚫 تطبيق الحظر"),
        ))
        return
    if interaction.guild and is_server_banned(interaction.guild.id):
        await _reply_ephemeral(
            interaction,
            _bi(
                user_lang,
                "🚫 This server has been banned from using this bot due to a violation of the bot rules.",
                "🚫 تم حظر هذا السيرفر من استخدام البوت بسبب مخالفة قواعد البوت.",
            ),
        )
        return

    if not is_allowed_channel(interaction):
        guild_id = interaction.guild.id if interaction.guild else None
        channel_id = config.get_channel_for_guild(guild_id) if guild_id else None
        if channel_id is None:
            await interaction.response.send_message(
                TRANSLATIONS[user_lang]["wrong_channel_no_config"], ephemeral=True
            )
        else:
            allowed_channel = bot.get_channel(channel_id)
            mention = allowed_channel.mention if allowed_channel else "the designated channel"
            await interaction.response.send_message(
                TRANSLATIONS[user_lang]["wrong_channel_with_config"].format(channel=mention),
                ephemeral=True,
            )
        return

    on_cooldown, remaining_hours = await asyncio.to_thread(check_user_cooldown, interaction.user.id)
    if on_cooldown:
        total_minutes = int(remaining_hours * 60)
        hours_left, minutes_left = total_minutes // 60, total_minutes % 60
        await interaction.response.send_message(
            TRANSLATIONS[user_lang]["cooldown"].format(hours=hours_left, minutes=minutes_left),
            ephemeral=True,
        )
        log.info(
            f"Cooldown: {interaction.user} (ID: {interaction.user.id}) "
            f"blocked – {hours_left}h {minutes_left}m remaining"
        )
        return

    view = LanguageSelectView(interaction)
    await interaction.response.send_message(
        TRANSLATIONS["ar"]["lang_prompt"], view=view, ephemeral=True
    )


async def _fetch_or_scan(channel: discord.TextChannel, msg_id: Optional[int], title_prefix: str) -> Optional[discord.Message]:
    if msg_id:
        try:
            return await channel.fetch_message(msg_id)
        except discord.NotFound:
            log.info(f"Tracked message {msg_id} gone – scanning history for '{title_prefix}'")
        except Exception as exc:
            log.warning(f"fetch_message({msg_id}) failed: {exc}")
    try:
        async for msg in channel.history(limit=50):
            if msg.author != bot.user:
                continue
            if msg.embeds and msg.embeds[0].title and msg.embeds[0].title.startswith(title_prefix):
                return msg
    except Exception as exc:
        log.warning(f"History scan failed: {exc}")
    return None


async def send_or_update_setup_messages(channel: discord.TextChannel, guild_id: int) -> None:
    stored = _setup_message_ids.get(guild_id, {}) or {}

    for legacy_key in ("welcome", "rules"):
        legacy_id = stored.get(legacy_key)
        if legacy_id:
            try:
                legacy_msg = await channel.fetch_message(legacy_id)
                await legacy_msg.delete()
                log.info(f"Deleted legacy '{legacy_key}' message {legacy_id}")
            except Exception:
                pass

    main_embed = await _build_main_embed()
    view = MainMenuView()

    main_id = stored.get("main") or stored.get("stats")
    main_msg = await _fetch_or_scan(channel, main_id, "🍣 Crunchyroll Checker")

    if main_msg:
        try:
            await main_msg.edit(embed=main_embed, view=view)
            log.info(f"Updated main message {main_msg.id}")
        except Exception as exc:
            log.warning(f"Could not update main message: {exc}")
            main_msg = None

    if main_msg is None:
        try:
            main_msg = await channel.send(embed=main_embed, view=view)
            try:
                await main_msg.pin()
            except Exception:
                pass
            log.info(f"Sent and pinned main message {main_msg.id} in #{channel.name}")
        except discord.Forbidden:
            log.warning(f"No permission to send/pin in #{channel.name}")
            return
        except Exception as exc:
            log.error(f"Failed to send main message: {exc}")
            return

    _setup_message_ids[guild_id] = {"main": main_msg.id if main_msg else None}
    _save_setup_tracker()


async def _refresh_stats_message(guild_id: int) -> None:
    channel_id = config.get_channel_for_guild(guild_id)
    if not channel_id:
        return
    channel = bot.get_channel(channel_id)
    if not channel:
        return

    stored = _setup_message_ids.get(guild_id, {}) or {}
    main_id = stored.get("main") or stored.get("stats")
    main_embed = await _build_main_embed()
    view = MainMenuView()

    if main_id:
        try:
            stats_msg = await channel.fetch_message(main_id)
            await stats_msg.edit(embed=main_embed, view=view)
            return
        except discord.NotFound:
            _setup_message_ids.setdefault(guild_id, {})["main"] = None
        except Exception as exc:
            log.warning(f"Could not refresh main message: {exc}")
            return

    try:
        async for msg in channel.history(limit=50):
            if msg.author != bot.user:
                continue
            if msg.embeds and msg.embeds[0].title and msg.embeds[0].title.startswith("🍣 Crunchyroll Checker"):
                await msg.edit(embed=main_embed, view=view)
                _setup_message_ids.setdefault(guild_id, {})["main"] = msg.id
                _save_setup_tracker()
                return
    except Exception as exc:
        log.warning(f"History scan failed for guild {guild_id}: {exc}")

    try:
        new_msg = await channel.send(embed=main_embed, view=view)
        try:
            await new_msg.pin()
        except Exception:
            pass
        _setup_message_ids.setdefault(guild_id, {})["main"] = new_msg.id
        _save_setup_tracker()
    except Exception as exc:
        log.error(f"Failed to re-send main message: {exc}")


async def cleanup_messages(
    interaction: discord.Interaction,
    messages: List[Optional[discord.Message]],
    delay_seconds: int,
    lang_message: Optional[discord.Message] = None,
    confirm_message: Optional[discord.Message] = None,
) -> None:
    await asyncio.sleep(delay_seconds)
    try:
        await interaction.delete_original_response()
    except Exception:
        pass
    all_msgs = list(messages) + [lang_message, confirm_message]
    for msg in all_msgs:
        if msg is None:
            continue
        try:
            await msg.delete()
        except Exception:
            pass


def _delete_failed_cookie_sync(plan_folder: str, filename: str) -> bool:
    if COOKIES_GITHUB_REPO and COOKIES_GITHUB_PATH is not None:
        base_path = (COOKIES_GITHUB_PATH.rstrip("/") + "/" + plan_folder) if COOKIES_GITHUB_PATH else plan_folder
        file_path = f"{base_path.rstrip('/')}/{filename}"
        try:
            repo = _get_cookies_repo()
            if repo:
                content_obj = repo.get_contents(file_path, ref=COOKIES_GITHUB_BRANCH)
                repo.delete_file(
                    file_path,
                    f"🗑️ Remove failed cookie [{filename}]",
                    content_obj.sha,
                    branch=COOKIES_GITHUB_BRANCH,
                )
                log.info(f"Deleted failed GitHub cookie: {file_path}")
                return True
        except Exception as exc:
            log.warning(f"Could not delete GitHub cookie {file_path}: {exc}")
    local_path = COOKIES_FOLDER / plan_folder / filename
    if local_path.exists():
        try:
            local_path.unlink()
            log.info(f"Deleted failed local cookie: {local_path}")
            return True
        except Exception as exc:
            log.warning(f"Could not delete local cookie {local_path}: {exc}")
    return False


async def _delete_failed_cookie(plan_folder: str, filename: str) -> bool:
    return await asyncio.to_thread(_delete_failed_cookie_sync, plan_folder, filename)


def _get_backup_repo():
    return _get_repo(BACKUP_GITHUB_REPO)


def _list_backup_files_in_path(path: str) -> List[str]:
    repo = _get_backup_repo()
    if not repo:
        return []
    try:
        contents = repo.get_contents(path, ref=BACKUP_GITHUB_BRANCH)
        return [c.name for c in contents if c.type == "file"]
    except GithubException as exc:
        if exc.status == 404:
            return []
        log.error(f"Failed to list backup path {path}: {exc}")
        return []


def _backup_cookie_file(
    content: str, filename: str, plan_folder: str, reason: str = ""
) -> bool:
    if not BACKUP_GITHUB_REPO or not BACKUP_GITHUB_PATH:
        log.warning("Backup repo not configured – skipping backup.")
        return False

    stamp = datetime.now(EGYPT_TZ)
    folder_path = f"{BACKUP_GITHUB_PATH.rstrip('/')}/{stamp.strftime('%Y-%m-%d')}"
    backup_filename = (
        f"backup-{stamp.strftime('%H%M%S')}-{botcore.short_hash(filename, content)}.txt"
    )
    backup_path = f"{folder_path}/{backup_filename}"

    commit_msg = f"Backup of invalid cookie: {plan_folder}/{filename}"
    if reason:
        commit_msg += f" ({reason})"
    log.info(f"Backing up {plan_folder}/{filename} to {backup_path}")
    success = _write_github_file(BACKUP_GITHUB_REPO, backup_path, content, commit_msg)
    if success:
        log.info(f"Backup successful: {backup_path}")
    else:
        log.error(f"Backup failed for {plan_folder}/{filename}")
    return success


async def _load_local_cookie_files() -> Dict[str, List[Tuple[str, str]]]:
    result: Dict[str, List[Tuple[str, str]]] = {}
    for folder in ("Fan", "Mega Fan", "Ultimate Fan"):
        local_dir = COOKIES_FOLDER / folder
        if not local_dir.exists():
            result[folder] = []
            continue
        files = []
        for path in local_dir.glob("*.txt"):
            try:
                files.append((path.name, path.read_text(encoding="utf-8")))
            except Exception as e:
                log.warning(f"Failed to read {path}: {e}")
        result[folder] = files
    return result


async def _get_all_cookie_files_from_source() -> Dict[str, List[Tuple[str, str]]]:
    folders = ["Fan", "Mega Fan", "Ultimate Fan"]

    if not (COOKIES_GITHUB_REPO and COOKIES_GITHUB_PATH is not None):
        return await asyncio.to_thread(_load_local_cookie_files)

    fetch_sem = asyncio.Semaphore(min(20, max(MAX_CONCURRENT_CHECKS, 1)))

    async def _fetch_one(base_path: str, fname: str) -> Optional[Tuple[str, str]]:
        async with fetch_sem:
            content = await asyncio.to_thread(_fetch_github_cookie_content_in_path, base_path, fname)
        if content is None:
            return None
        return fname, content

    async def _load_folder(folder: str) -> Tuple[str, List[Tuple[str, str]]]:
        base_path = (COOKIES_GITHUB_PATH.rstrip("/") + "/" + folder) if COOKIES_GITHUB_PATH else folder
        try:
            filenames = await asyncio.to_thread(_fetch_github_cookie_list_in_path, base_path)
        except Exception as e:
            log.error(f"Failed to list GitHub folder {base_path}: {e}")
            return folder, []
        if not filenames:
            return folder, []
        fetched = await asyncio.gather(*[_fetch_one(base_path, fname) for fname in filenames])
        return folder, [item for item in fetched if item is not None]

    folder_results = await asyncio.gather(*[_load_folder(folder) for folder in folders])
    return {folder: files for folder, files in folder_results}


async def _run_in_check_all_executor(func, *args):
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(_check_all_executor, func, *args)


async def _check_single_cookie(
    content: str, filename: str
) -> Optional[Tuple[bool, Optional[Dict[str, Any]]]]:
    last_error: Optional[str] = None
    for attempt in range(1, QUICK_CHECK_ATTEMPTS + 1):
        try:
            state, info = await asyncio.wait_for(
                _run_in_check_all_executor(probe_quick_cookie_content, content, filename),
                timeout=QUICK_CHECK_TIMEOUT,
            )
            if state == "unknown":
                last_error = "upstream unavailable (network/challenge)"
            else:
                return state == "valid", info
        except asyncio.TimeoutError:
            last_error = f"timeout after {QUICK_CHECK_TIMEOUT}s"
        except CloudflareBlockedError as exc:
            last_error = f"cloudflare block: {exc}"
        except CrunchyrollCheckError as exc:
            last_error = str(exc)
        except Exception as exc:
            last_error = str(exc)
        if attempt < QUICK_CHECK_ATTEMPTS:
            await asyncio.sleep(1.5 * attempt)
    log.warning(
        f"Check unknown for {filename} after {QUICK_CHECK_ATTEMPTS} attempt(s): {last_error}"
    )
    return None


async def _backup_and_remove_cookie(
    plan_folder: str,
    filename: str,
    content: str,
    info: Optional[Dict[str, Any]] = None,
    reason: str = "",
) -> Tuple[bool, bool]:
    if not reason:
        reason = botcore.invalid_reason(info)
    backup_ok = await _run_in_check_all_executor(
        _backup_cookie_file, content, filename, plan_folder, reason
    )
    if not backup_ok:
        log.warning(
            f"Backup failed for {plan_folder}/{filename} – file kept (reason: {reason})."
        )
        return False, False
    deleted = await _run_in_check_all_executor(
        _delete_failed_cookie_sync, plan_folder, filename
    )
    return True, deleted


_check_all_lock: Optional[asyncio.Lock] = None


def _get_check_all_lock() -> asyncio.Lock:
    global _check_all_lock
    if _check_all_lock is None:
        _check_all_lock = asyncio.Lock()
    return _check_all_lock


def _load_check_all_last_run() -> Optional[datetime]:
    if not CHECK_ALL_SCHEDULE_FILE.exists():
        return None
    try:
        data = json.loads(CHECK_ALL_SCHEDULE_FILE.read_text(encoding="utf-8"))
        raw = data.get("last_run")
        if not raw:
            return None
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=EGYPT_TZ)
        return dt.astimezone(EGYPT_TZ)
    except Exception as exc:
        log.warning(f"Failed to read {CHECK_ALL_SCHEDULE_FILE}: {exc}")
        return None


def _save_check_all_last_run(when: datetime) -> None:
    try:
        when_egypt = when.astimezone(EGYPT_TZ) if when.tzinfo else when.replace(tzinfo=EGYPT_TZ)
        CHECK_ALL_SCHEDULE_FILE.write_text(
            json.dumps({"last_run": when_egypt.isoformat()}, indent=2),
            encoding="utf-8",
        )
    except Exception as exc:
        log.warning(f"Failed to write {CHECK_ALL_SCHEDULE_FILE}: {exc}")


def _next_check_all_run(now: Optional[datetime] = None) -> datetime:
    now = now or datetime.now(EGYPT_TZ)
    now = now.replace(tzinfo=EGYPT_TZ) if now.tzinfo is None else now.astimezone(EGYPT_TZ)

    last_run = _load_check_all_last_run()
    target_tod = dt_time(hour=CHECK_ALL_HOUR, minute=CHECK_ALL_MINUTE)

    if last_run is None:
        candidate = datetime.combine(now.date(), target_tod, tzinfo=EGYPT_TZ)
        if candidate <= now:
            candidate += timedelta(days=1)
        return candidate

    base_date = last_run.astimezone(EGYPT_TZ).date() + timedelta(days=CHECK_ALL_INTERVAL_DAYS)
    candidate = datetime.combine(base_date, target_tod, tzinfo=EGYPT_TZ)
    while candidate <= now:
        candidate += timedelta(days=CHECK_ALL_INTERVAL_DAYS)
    return candidate


async def run_check_all_pipeline(
    progress_callback: Optional[Callable[[int, int, float], Awaitable[None]]] = None,
) -> Dict[str, Any]:
    lock = _get_check_all_lock()
    async with lock:
        all_files = await _get_all_cookie_files_from_source()

        async def _on_invalid(
            plan_folder: str,
            filename: str,
            content: str,
            info: Optional[Dict[str, Any]],
            reason: str,
        ) -> Tuple[bool, bool]:
            return await _backup_and_remove_cookie(
                plan_folder, filename, content, info, reason
            )

        stats = await botcore.run_bulk_check(
            files=all_files,
            check=lambda filename, content: _check_single_cookie(content, filename),
            on_invalid=_on_invalid,
            concurrency=MAX_CONCURRENT_CHECKS,
            reconfirm=CHECK_ALL_RECONFIRM,
            progress=progress_callback,
            progress_every=5,
            backup_concurrency=1,
            logger=log,
        )
        log.info(
            f"Full check finished: {stats['valid']} valid / {stats['invalid']} invalid "
            f"({stats['expired']} expired) / {stats['unknown']} unknown "
            f"in {botcore.humanize_seconds(stats['duration'])}"
        )
        return stats


def _build_check_all_report_embed(stats: Dict[str, Any], lang: str = "en") -> discord.Embed:
    ar = lang == "ar"
    embed = discord.Embed(
        title="🔍 تقرير الفحص الكامل" if ar else "🔍 Full Check Report",
        color=CRUNCHYROLL_ORANGE,
        timestamp=datetime.now(EGYPT_TZ),
    )
    embed.add_field(
        name="📂 إجمالي الملفات" if ar else "📂 Total Files",
        value=str(stats.get("total", 0)), inline=True,
    )
    embed.add_field(
        name="✅ صالح" if ar else "✅ Valid", value=str(stats.get("valid", 0)), inline=True
    )
    embed.add_field(
        name="❌ غير صالح" if ar else "❌ Invalid",
        value=str(stats.get("invalid", 0)), inline=True,
    )
    embed.add_field(
        name="⌛ منتهي (0 يوم)" if ar else "⌛ Expired (0 days)",
        value=str(stats.get("expired", 0)), inline=True,
    )
    embed.add_field(
        name="🚫 غير نشط" if ar else "🚫 Inactive",
        value=str(stats.get("inactive", 0)), inline=True,
    )
    embed.add_field(
        name="❔ غير معروف (محتفظ به)" if ar else "❔ Unknown (kept)",
        value=str(stats.get("unknown", 0)), inline=True,
    )
    embed.add_field(
        name="💾 تم النسخ الاحتياطي" if ar else "💾 Backed up",
        value=str(stats.get("backup_success", 0)), inline=True,
    )
    embed.add_field(
        name="⚠️ فشل النسخ الاحتياطي" if ar else "⚠️ Backup Failed",
        value=str(stats.get("backup_failed", 0)), inline=True,
    )
    embed.add_field(
        name="🗑️ تم الحذف" if ar else "🗑️ Deleted",
        value=str(stats.get("deleted", 0)), inline=True,
    )
    embed.add_field(
        name="❌ فشل الحذف" if ar else "❌ Deletion Failed",
        value=str(stats.get("delete_failed", 0)), inline=True,
    )
    embed.add_field(
        name="⏱️ المدة" if ar else "⏱️ Duration",
        value=botcore.humanize_seconds(stats.get("duration", 0)),
        inline=True,
    )
    per_folder = stats.get("per_folder") or {}
    if per_folder:
        embed.add_field(
            name="📁 الملفات لكل فئة" if ar else "📁 Files per plan",
            value=" • ".join(f"{folder}: `{count}`" for folder, count in per_folder.items()),
            inline=False,
        )
    embed.set_footer(text=FOOTER_TEXT)
    if not BACKUP_GITHUB_REPO or not BACKUP_GITHUB_PATH:
        embed.add_field(
            name="⚠️ تحذير النسخ الاحتياطي" if ar else "⚠️ Backup Warning",
            value=(
                "لم يتم إعداد مستودع النسخ الاحتياطي. لم يتم نسخ الملفات غير الصالحة أو حذفها."
                if ar
                else "Backup repository is not configured. Invalid files were NOT backed up or deleted."
            ),
            inline=False,
        )
    else:
        embed.add_field(
            name="📁 مكان النسخ الاحتياطي" if ar else "📁 Backup Location",
            value=f"`{BACKUP_GITHUB_REPO}/{BACKUP_GITHUB_PATH}/<date>/backup-<time>-<hash>.txt`",
            inline=False,
        )
    return embed


class CheckAllScheduler:
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.running = False
        self.task: Optional[asyncio.Task] = None

    def start(self):
        if not CHECK_ALL_ENABLED:
            log.info("CheckAllScheduler disabled (CHECK_ALL_ENABLED=false)")
            return
        if self.running:
            return
        self.running = True
        self.task = asyncio.create_task(self._run())

    async def stop(self):
        self.running = False
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass

    async def _sleep_until(self, target: datetime) -> None:
        while self.running:
            now = datetime.now(EGYPT_TZ)
            remaining = (target - now).total_seconds()
            if remaining <= 0:
                return
            await asyncio.sleep(min(remaining, 3600))

    async def _refresh_all_guild_stocks(self) -> None:
        guild_ids = set()
        for gid_str in config.guilds.keys():
            try:
                guild_ids.add(int(gid_str))
            except (TypeError, ValueError):
                continue
        if ALLOWED_GUILD_IDS:
            guild_ids.update(ALLOWED_GUILD_IDS)
        for guild_id in guild_ids:
            if not config.get_channel_for_guild(guild_id):
                continue
            try:
                await _refresh_stats_message(guild_id)
            except Exception as exc:
                log.warning(f"Scheduled check_all stock refresh failed for guild {guild_id}: {exc}")

    async def _run(self):
        next_run = _next_check_all_run()
        log.info(
            f"CheckAllScheduler started – next run at {next_run.strftime('%Y-%m-%d %H:%M %Z')} "
            f"(every {CHECK_ALL_INTERVAL_DAYS} days at {CHECK_ALL_HOUR:02d}:{CHECK_ALL_MINUTE:02d} Egypt)."
        )
        while self.running:
            try:
                next_run = _next_check_all_run()
                await self._sleep_until(next_run)
                if not self.running:
                    break
                lock = _get_check_all_lock()
                if lock.locked():
                    log.info("CheckAllScheduler: manual /check_all in progress – waiting.")
                log.info("CheckAllScheduler: starting scheduled quick-check…")
                stats = await run_check_all_pipeline()
                _save_check_all_last_run(datetime.now(EGYPT_TZ))
                await self._refresh_all_guild_stocks()
                log.info(f"CheckAllScheduler completed: {stats}")
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.error(f"CheckAllScheduler error: {e}", exc_info=True)
                await asyncio.sleep(60)


check_all_scheduler = CheckAllScheduler(bot)


async def _send_success_cookie_response(
    interaction: discord.Interaction,
    language: str,
    plan_key: str,
    device: str,
    cookie_content: str,
    info: Dict[str, Any],
    chosen_file_name: Optional[str],
    lang_message: Optional[discord.Message],
    confirm_message: Optional[discord.Message],
) -> None:
    lang = language
    t = TRANSLATIONS[lang]

    command_message = None
    try:
        async for msg in interaction.channel.history(limit=10):
            if (msg.author == interaction.client.user
                    and msg.interaction_metadata
                    and msg.interaction_metadata.id == interaction.id):
                command_message = msg
                break
    except Exception:
        pass

    embed = discord.Embed(
        title=t["success_title"],
        color=CRUNCHYROLL_ORANGE,
        timestamp=datetime.now(EGYPT_TZ),
    )
    embed.set_thumbnail(url=CRUNCHYROLL_LOGO)

    days_left_value = info.get("days_left", "N/A")
    if days_left_value is None:
        days_left_value = "N/A"

    field_map = {
        "👤 Name": info.get("name", "N/A"),
        "✉️ Email": info.get("email", "N/A"),
        "🌍 Country": info.get("country", "N/A"),
        "🎁 Plan": info.get("plan", "N/A"),
        "📅 Member Since": info.get("member_since", "N/A"),
        "🔄 Next Billing": info.get("next_billing", "N/A"),
        "⏸️ Days Left": str(days_left_value),
        "💳 Payment": info.get("payment_method", "N/A"),
        "🎫 Membership": info.get("membership_status", "N/A"),
    }
    for name, value in field_map.items():
        if value and value != "N/A":
            embed.add_field(name=name, value=f"`{value}`", inline=True)

    if is_vip(interaction.user.id):
        embed.add_field(
            name="👑 VIP Access",
            value="Unlimited use • the 24h cooldown does not apply",
            inline=False,
        )

    embed.set_footer(text=t["footer"] + "  •  X2 Salah Utility 🍣")

    try:
        await interaction.edit_original_response(content=None, embed=embed, view=None)
    except Exception as e:
        log.error(f"Failed to edit original response: {e}")

    first_message = None
    try:
        first_message = await interaction.original_response()
    except Exception:
        pass

    extra_messages: List[Optional[discord.Message]] = []

    cookie_header = parse_netscape_to_cookie_header(cookie_content)
    if cookie_header:
        chunks = _build_cookie_header_chunks(cookie_header)
        for idx, chunk in enumerate(chunks, 1):
            prefix = "Your Crunchyroll cookie header:"
            if len(chunks) > 1:
                prefix = f"Your Crunchyroll cookie header (part {idx}/{len(chunks)}):"
            try:
                msg = await interaction.followup.send(f"{prefix}\n{chunk}", ephemeral=True)
                extra_messages.append(msg)
            except Exception as e:
                log.error(f"Failed to send cookie header part {idx}: {e}")
                break
    else:
        try:
            msg = await interaction.followup.send(
                "⚠️ Cookie content could not be parsed into a valid header.", ephemeral=True
            )
            extra_messages.append(msg)
        except Exception:
            pass

    try:
        msg = await interaction.followup.send(t["cookie_editor_instruction"], ephemeral=True)
        extra_messages.append(msg)
    except Exception as e:
        log.error(f"Failed to send cookie-editor instruction: {e}")

    tutorial_msg = await _send_tutorial_video_message(interaction, lang)
    if tutorial_msg is not None:
        extra_messages.append(tutorial_msg)

    if device == "tv":
        try:
            msg = await interaction.followup.send(t["tv_instruction"], ephemeral=True)
            extra_messages.append(msg)
        except Exception as e:
            log.error(f"Failed to send TV instruction: {e}")

    activity_timestamp = datetime.now(EGYPT_TZ).strftime("%Y-%m-%d %H:%M:%S")
    used_files = [chosen_file_name] if chosen_file_name else []

    asyncio.create_task(log_user_activity(
        interaction, "✅ Success", "Cookie generated",
        used_txt_files=used_files, language=lang, plan_key=plan_key, device=device,
        plan=info.get("plan", "N/A"),
        days_left=str(days_left_value),
        timestamp=activity_timestamp,
    ))

    asyncio.create_task(send_user_activity_to_log_channel(
        interaction,
        info,
        plan_key,
        device,
        "✅ Success",
        "Cookie generated",
        used_files,
        lang,
        activity_timestamp,
    ))

    if interaction.guild:
        asyncio.create_task(_refresh_stats_message(interaction.guild.id))

    asyncio.create_task(cleanup_messages(
        interaction,
        messages=[m for m in extra_messages if m is not None],
        delay_seconds=CLEANUP_DELAY_SECONDS,
        lang_message=lang_message,
        confirm_message=confirm_message,
    ))


async def send_user_activity_to_log_channel(
    interaction: discord.Interaction,
    info: Dict[str, Any],
    plan_key: str,
    device: str,
    status: str,
    result: str,
    used_files: List[str],
    language: str,
    timestamp: str,
) -> None:
    guild = interaction.guild
    if not guild:
        return

    channel_id = channel_log_config.get_channel_id(guild.id)
    if not channel_id:
        return

    channel = interaction.client.get_channel(channel_id)
    if not channel:
        return

    member = interaction.user
    embed = discord.Embed(
        title="🍣 User Activity Log",
        color=CRUNCHYROLL_ORANGE,
        timestamp=datetime.now(EGYPT_TZ),
    )
    avatar_url = member.display_avatar.url if member.display_avatar else CRUNCHYROLL_LOGO
    embed.set_thumbnail(url=avatar_url)

    lang_label = {"en": "English 🇬🇧", "ar": "Arabic 🇸🇦"}.get(language, language)
    device_display = {"pc": "PC 🖥️", "phone": "Phone 📱", "tv": "TV 📺", "all": "All Devices 🖥️📱📺"}.get(device, device.capitalize())
    channel_mention = interaction.channel.mention if interaction.channel else "N/A"

    plan = info.get("plan", "N/A")
    days_left = info.get("days_left", "N/A")
    if days_left is None:
        days_left = "N/A"

    fields = [
        ("👤 User", f"{member.mention} ({member.display_name})", True),
        ("🆔 ID", str(member.id), True),
        ("📌 Date of Use", timestamp, True),
        ("🎁 Plan", plan, True),
        ("⏸️ Days Left", str(days_left), True),
        ("💻 Device", device_display, True),
        ("🏠 Server", guild.name, True),
        ("💬 Channel", channel_mention, True),
        ("🔎 Result", result, True),
        ("🌐 Language", lang_label, True),
        ("👑 Access", botcore.access_label(
            is_vip=is_vip(member.id), is_admin=is_admin(member.id)), True),
        ("📄 Files Used", ", ".join(used_files) if used_files else "N/A", True),
        ("📊 Status", status, True),
    ]

    for name, value, inline in fields:
        embed.add_field(name=name, value=value, inline=inline)

    embed.set_footer(text="X2 Salah Utility • Crunchyroll Bot 🍣")

    try:
        await channel.send(embed=embed)
        log.info(f"Sent user activity for {member} to log channel {channel.id}")

        cfg = channel_log_config.get_guild_config(guild.id)
        if timestamp:
            current_ts = cfg.get("last_timestamp")
            if current_ts is None or timestamp > current_ts:
                channel_log_config.set_guild_config(guild.id, {
                    "channel_id": channel_id,
                    "sync_done": cfg.get("sync_done", False),
                    "last_timestamp": timestamp,
                })
    except Exception as e:
        log.error(f"Failed to send user activity to log channel: {e}")


async def _wait_for_check_all_idle(interaction: discord.Interaction, language: str) -> None:
    lock = _get_check_all_lock()
    if not lock.locked():
        return
    t = TRANSLATIONS[language]
    try:
        await interaction.edit_original_response(content=t["wait_stock_check"], embed=None, view=None)
    except Exception:
        pass
    while lock.locked():
        await asyncio.sleep(2)
    try:
        await interaction.edit_original_response(content=t["progress"], embed=None, view=None)
    except Exception:
        pass


async def _generate_and_send_cookie(
    interaction: discord.Interaction,
    language: str,
    plan_key: str,
    device: str,
    lang_message: Optional[discord.Message] = None,
    confirm_message: Optional[discord.Message] = None,
) -> None:
    lang = language
    t = TRANSLATIONS[lang]
    plan_folder = PLAN_FOLDER_MAP[plan_key]
    guild_id = interaction.guild.id if interaction.guild else None

    await _wait_for_check_all_idle(interaction, lang)

    try:
        await interaction.edit_original_response(content=t["progress"], embed=None, view=None)
    except Exception:
        pass

    exclude_names: Set[str] = set()
    soft_timeout_counts: Dict[str, int] = {}
    retry_same_name: Optional[str] = None
    retry_same_content: Optional[str] = None
    attempt = 0
    deadline = time.monotonic() + CREATE_COOKIE_BUDGET_SECONDS
    last_chosen: Optional[str] = None
    saw_timeout = False
    saw_block = False
    saw_inactive = False

    while time.monotonic() < deadline:
        attempt += 1

        await _wait_for_check_all_idle(interaction, lang)

        if retry_same_content is not None and retry_same_name is not None:
            chosen_file_name, cookie_content = retry_same_name, retry_same_content
            retry_same_name, retry_same_content = None, None
        else:
            chosen_file_name, cookie_content = await _pick_cookie_candidate(plan_folder, exclude_names)

        if cookie_content is None:
            if chosen_file_name:
                exclude_names.add(chosen_file_name)
                continue
            if attempt == 1:
                local_dir = COOKIES_FOLDER / plan_folder
                if not local_dir.exists() and not (COOKIES_GITHUB_REPO and COOKIES_GITHUB_PATH is not None):
                    await interaction.edit_original_response(content=t["no_cookies_folder"])
                    await log_user_activity(interaction, "Error", "Cookies folder missing",
                                            language=lang, plan_key=plan_key, device=device)
                    return
                await interaction.edit_original_response(content=t["no_cookie_files"])
                await log_user_activity(interaction, "Error", "No cookie files",
                                        language=lang, plan_key=plan_key, device=device)
                return
            break

        last_chosen = chosen_file_name
        saved_content = cookie_content
        info = None
        state = "unknown"
        timed_out = False
        errored = False

        try:


            state, info = await asyncio.wait_for(
                asyncio.to_thread(probe_cookie_content, cookie_content, chosen_file_name),
                timeout=SCRIPT_TIMEOUT,
            )
        except asyncio.TimeoutError:
            state = "unknown"
            timed_out = True
            saw_timeout = True
            log.warning(f"Checker timeout on attempt {attempt} ({chosen_file_name})")
        except CloudflareBlockedError as exc:
            state = "unknown"
            errored = True
            saw_block = True
            log.warning(
                f"Cloudflare blocked attempt {attempt} ({chosen_file_name}) – file kept: {exc}"
            )
        except CrunchyrollCheckError as exc:
            state = "unknown"
            errored = True
            log.warning(
                f"Check incomplete on attempt {attempt} ({chosen_file_name}) – file kept: {exc}"
            )
        except Exception as exc:
            state = "unknown"
            errored = True
            log.error(f"Checker error on attempt {attempt}: {exc}")

        is_premium = bool((info or {}).get("membership_status") == "Premium")
        is_expired = botcore.account_is_expired(info)
        if state == "valid" and is_premium and not is_expired:
            await _send_success_cookie_response(
                interaction, language, plan_key, device,
                saved_content, info or {}, chosen_file_name,
                lang_message, confirm_message,
            )
            return

        if timed_out or errored or state == "unknown":
            key = chosen_file_name or ""
            soft_timeout_counts[key] = soft_timeout_counts.get(key, 0) + 1
            if soft_timeout_counts[key] > CREATE_SAME_COOKIE_TIMEOUT_RETRIES:
                if chosen_file_name:
                    exclude_names.add(chosen_file_name)
                log.warning(
                    f"Soft-excluding {plan_folder}/{chosen_file_name} after "
                    f"{soft_timeout_counts[key]} timeout/error attempts (file kept)."
                )
            else:
                retry_same_name = chosen_file_name
                retry_same_content = saved_content
                log.info(
                    f"Keeping {plan_folder}/{chosen_file_name} after timeout/error "
                    f"(retry {soft_timeout_counts[key]}/{CREATE_SAME_COOKIE_TIMEOUT_RETRIES})."
                )
            continue


        saw_inactive = True
        if chosen_file_name:
            exclude_names.add(chosen_file_name)
            reason = botcore.invalid_reason(info)
            backup_ok, deleted = await _backup_and_remove_cookie(
                plan_folder, chosen_file_name, saved_content, info, reason
            )
            log.info(
                f"Auto-retry: {'backed up' if backup_ok else 'backup FAILED for'} "
                f"{plan_folder}/{chosen_file_name} ({reason}, attempt {attempt})"
            )
            if deleted and guild_id:
                asyncio.create_task(_refresh_stats_message(guild_id))

    if saw_block:
        error_msg = t["blocked"]
    elif saw_timeout:
        error_msg = t["timeout"]
    elif saw_inactive:
        error_msg = t["account_inactive"]
    else:
        error_msg = t["validation_failed"]

    retry_view = RetryView(interaction, lang)
    await interaction.edit_original_response(content=error_msg, view=retry_view)
    await log_user_activity(
        interaction, t["failure"], error_msg,
        used_txt_files=[last_chosen] if last_chosen else [],
        language=lang, plan_key=plan_key, device=device,
    )


class RetryView(discord.ui.View):
    def __init__(self, original_interaction: discord.Interaction, language: str) -> None:
        super().__init__(timeout=CLEANUP_DELAY_SECONDS)
        self.original_interaction = original_interaction
        self.language = language

    @discord.ui.button(label="🔄 Try Again | حاول مرة أخرى", style=discord.ButtonStyle.danger)
    async def retry_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.user.id != self.original_interaction.user.id:
            await interaction.response.send_message(
                TRANSLATIONS[self.language]["not_for_you"], ephemeral=True
            )
            return
        for child in self.children:
            child.disabled = True
        await interaction.response.edit_message(
            content=TRANSLATIONS[self.language]["progress"], view=None
        )
        view = LanguageSelectView(interaction)
        await interaction.followup.send(TRANSLATIONS["ar"]["lang_prompt"], view=view, ephemeral=True)
        self.stop()

    async def on_timeout(self) -> None:
        for child in self.children:
            child.disabled = True
        try:
            await self.original_interaction.edit_original_response(
                content=TRANSLATIONS[self.language]["timeout_msg"], view=None
            )
        except Exception:
            pass


class LanguageSelectView(discord.ui.View):
    def __init__(self, original_interaction: discord.Interaction) -> None:
        super().__init__(timeout=60)
        self.original_interaction = original_interaction

    @discord.ui.button(label="English", style=discord.ButtonStyle.primary, emoji="🇬🇧")
    async def english_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._set_language(interaction, "en")

    @discord.ui.button(label="العربية", style=discord.ButtonStyle.primary, emoji="🇸🇦")
    async def arabic_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._set_language(interaction, "ar")

    async def _set_language(self, interaction: discord.Interaction, lang: str) -> None:
        if interaction.user.id != self.original_interaction.user.id:
            await interaction.response.send_message(
                TRANSLATIONS[get_user_lang(interaction)]["not_for_you"], ephemeral=True
            )
            return
        for child in self.children:
            child.disabled = True
        await interaction.response.edit_message(content=TRANSLATIONS[lang]["lang_selected"], view=self)
        lang_message = await interaction.original_response()
        confirm_view = PlanSelectView(
            self.original_interaction.user, self.original_interaction, lang
        )
        confirm_message = await interaction.followup.send(
            TRANSLATIONS[lang]["confirm_prompt"], view=confirm_view, ephemeral=True
        )
        confirm_view.lang_message = lang_message
        confirm_view.confirm_message = confirm_message
        self.stop()

    async def on_timeout(self) -> None:
        for child in self.children:
            child.disabled = True
        try:
            await self.original_interaction.edit_original_response(
                content=TRANSLATIONS["en"]["timeout_msg"], view=None
            )
        except Exception:
            pass


class PlanSelectView(discord.ui.View):
    def __init__(
        self,
        original_user: discord.User | discord.Member,
        original_interaction: discord.Interaction,
        language: str,
    ) -> None:
        super().__init__(timeout=60)
        self.original_user = original_user
        self.original_interaction = original_interaction
        self.language = language
        self.lang_message: Optional[discord.Message] = None
        self.confirm_message: Optional[discord.Message] = None

        for key, label, style, emoji in [
            ("fan",          TRANSLATIONS[language]["fan_label"],          discord.ButtonStyle.primary, "🎈"),
            ("mega_fan",     TRANSLATIONS[language]["mega_fan_label"],     discord.ButtonStyle.success, "💎"),
            ("ultimate_fan", TRANSLATIONS[language]["ultimate_fan_label"], discord.ButtonStyle.danger,  "🚀"),
        ]:
            btn = discord.ui.Button(label=label, style=style, emoji=emoji)
            btn.callback = self._make_plan_callback(key)
            self.add_item(btn)

    def _make_plan_callback(self, plan_key: str):
        async def callback(interaction: discord.Interaction) -> None:
            if interaction.user.id != self.original_user.id:
                await interaction.response.send_message(
                    TRANSLATIONS[self.language]["not_for_you"], ephemeral=True
                )
                return
            for child in self.children:
                child.disabled = True
            device_view = DeviceSelectView(
                self.original_user, self.original_interaction,
                self.language, plan_key,
                self.lang_message, self.confirm_message,
            )
            await interaction.response.edit_message(
                content=TRANSLATIONS[self.language]["device_prompt"], view=device_view
            )
            self.stop()
        return callback

    async def on_timeout(self) -> None:
        for child in self.children:
            child.disabled = True
        try:
            await self.original_interaction.edit_original_response(
                content=TRANSLATIONS[self.language]["timeout_msg"], view=None
            )
        except Exception:
            pass


class DeviceSelectView(discord.ui.View):
    def __init__(
        self,
        original_user: discord.User | discord.Member,
        original_interaction: discord.Interaction,
        language: str,
        plan_key: str,
        lang_message: Optional[discord.Message] = None,
        confirm_message: Optional[discord.Message] = None,
    ) -> None:
        super().__init__(timeout=60)
        self.original_user = original_user
        self.original_interaction = original_interaction
        self.language = language
        self.plan_key = plan_key
        self.lang_message = lang_message
        self.confirm_message = confirm_message

        for key, label, style, emoji in [
            ("pc",    TRANSLATIONS[language]["pc_label"],    discord.ButtonStyle.primary,   "🖥️"),
            ("phone", TRANSLATIONS[language]["phone_label"], discord.ButtonStyle.success,   "📱"),
            ("tv",    TRANSLATIONS[language]["tv_label"],    discord.ButtonStyle.secondary, "📺"),
        ]:
            btn = discord.ui.Button(label=label, style=style, emoji=emoji)
            btn.callback = self._make_device_callback(key)
            self.add_item(btn)

    def _make_device_callback(self, device_key: str):
        async def callback(interaction: discord.Interaction) -> None:
            if interaction.user.id != self.original_user.id:
                await interaction.response.send_message(
                    TRANSLATIONS[self.language]["not_for_you"], ephemeral=True
                )
                return
            for child in self.children:
                child.disabled = True
            await interaction.response.edit_message(
                content=TRANSLATIONS[self.language]["progress"], view=None
            )
            await _generate_and_send_cookie(
                interaction, self.language, self.plan_key, device_key,
                self.lang_message, self.confirm_message,
            )
            self.stop()
        return callback

    async def on_timeout(self) -> None:
        for child in self.children:
            child.disabled = True
        try:
            await self.original_interaction.edit_original_response(
                content=TRANSLATIONS[self.language]["timeout_msg"], view=None
            )
        except Exception:
            pass


@bot.tree.command(name="create", description="🍣 Generate a Crunchyroll premium cookie")
async def create(interaction: discord.Interaction) -> None:
    await _start_create_flow(interaction)


@bot.tree.command(name="channel", description="📌 Set the text channel where the bot will work")
@app_commands.describe(channel="The text channel to designate as the bot's working channel")
async def set_channel(interaction: discord.Interaction, channel: discord.TextChannel) -> None:
    lang = get_user_lang(interaction)
    if not is_admin(interaction.user.id):
        await interaction.response.send_message(TRANSLATIONS[lang]["not_admin"], ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    guild_id = interaction.guild.id
    guild_name = interaction.guild.name if interaction.guild else "Unknown"
    await config.set_allowed_channel(guild_id, channel.id, guild_name=guild_name, channel_name=channel.name)
    msg = _bi(
        lang,
        f"✅ Bot will now **only** respond in {channel.mention}.",
        f"✅ سيرد البوت الآن **فقط** داخل {channel.mention}.",
    )
    await interaction.followup.send(msg, ephemeral=True)
    await send_or_update_setup_messages(channel, guild_id)
    log.info(f"/channel set by {interaction.user} in guild {guild_id} → #{channel.name}")


@bot.tree.command(name="channel_log", description="📌 Set channel for Crunchyroll user activity log (Admin only)")
@app_commands.describe(channel="The text channel to receive activity posts")
async def channel_log(interaction: discord.Interaction, channel: discord.TextChannel) -> None:
    lang = get_user_lang(interaction)
    if not is_admin(interaction.user.id):
        await interaction.response.send_message(
            _bi(lang, "❌ You don't have permission.", "❌ ليس لديك صلاحية."), ephemeral=True
        )
        return
    guild_id = interaction.guild.id
    now_iso = datetime.now(EGYPT_TZ).isoformat()
    channel_log_config.set_channel(guild_id, channel.id, sync_done=True, last_ts=now_iso)
    await interaction.response.send_message(
        _bi(
            lang,
            f"✅ Log channel set to {channel.mention}. Only future activities will be posted.",
            f"✅ تم تعيين قناة السجل إلى {channel.mention}. سيتم نشر الأنشطة الجديدة فقط.",
        ),
        ephemeral=True,
    )
    log.info(f"/channel_log set by {interaction.user} in guild {guild_id} → #{channel.name} (last_ts={now_iso})")
    asyncio.create_task(_record_channel_log_usage(interaction, channel))


def _parse_discord_id(raw: Any) -> Optional[int]:
    match = re.search(r"\d{15,25}", str(raw or ""))
    if not match:
        return None
    try:
        return int(match.group())
    except ValueError:
        return None


def _user_label(uid: int) -> str:
    return f"<@{uid}> (`{uid}`)"


def _fmt_hours(remaining_hours: float) -> str:
    total_minutes = int(max(0.0, remaining_hours) * 60)
    return f"{total_minutes // 60}h {total_minutes % 60:02d}m"


def _is_moderator(interaction: discord.Interaction) -> bool:
    if is_admin(interaction.user.id):
        return True
    if not ALLOW_GUILD_ADMIN_BANS:
        return False
    guild = interaction.guild
    permissions = getattr(interaction.user, "guild_permissions", None)
    return bool(guild and permissions and permissions.administrator)


@bot.tree.command(name="ban", description="🚫 Block a user from using the bot by their Discord ID (Admin only)")
@app_commands.describe(
    user_id="The Discord user ID to ban",
    reason="Why the user is being banned (stored in the ban list)",
    only_this_bot="Ban only this bot (Crunchyroll) instead of all three bots",
)
async def ban_user(
    interaction: discord.Interaction,
    user_id: str,
    reason: str = "Bot rule violation",
    only_this_bot: bool = False,
) -> None:
    lang = get_user_lang(interaction)
    if not _is_moderator(interaction):
        await interaction.response.send_message(TRANSLATIONS[lang]["not_admin"], ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    uid = _parse_discord_id(user_id)
    if uid is None:
        await interaction.followup.send(
            _bi(lang, "❌ Invalid user ID – must be a numeric Discord ID.",
                     "❌ معرّف المستخدم غير صالح – يجب أن يكون معرّف Discord رقمياً."),
            ephemeral=True,
        )
        return
    if uid == BOT_OWNER_ID or uid in _PRIVILEGED_IDS or uid in _admin_registry:
        await interaction.followup.send(
            _bi(lang,
                "❌ Bot owners/admins cannot be banned. Remove them from the admin list first.",
                "❌ لا يمكن حظر مالك البوت أو مسؤوليه. أزلهم من قائمة المسؤولين أولاً."),
            ephemeral=True,
        )
        return
    if uid == interaction.user.id:
        await interaction.followup.send(
            _bi(lang, "❌ You cannot ban yourself.", "❌ لا يمكنك حظر نفسك."), ephemeral=True
        )
        return
    if is_user_banned(uid):
        await interaction.followup.send(
            _bi(lang, f"⚠️ User `{uid}` is already banned.", f"⚠️ المستخدم `{uid}` محظور بالفعل."),
            ephemeral=True,
        )
        return
    username = str(uid)
    try:
        target = await bot.fetch_user(uid)
        username = str(target)
    except Exception:
        pass
    _banned_user_ids.add(uid)
    _ban_attempt_counts.setdefault(uid, 0)
    scope = SERVICE_KEY if only_this_bot else "all"
    success = await asyncio.to_thread(
        add_ban_to_github, uid, username, reason, scope, str(interaction.user)
    )
    if success:
        log.info(f"{interaction.user} banned {username} (ID: {uid}) – scope={scope}, reason={reason}")
        msg = _bi(
            lang,
            f"✅ User `{username}` (ID: `{uid}`) has been **banned**.\n"
            f"📋 Reason: {reason}\n"
            f"🎯 Scope: **{'this bot only' if only_this_bot else 'all bots'}**",
            f"✅ تم **حظر** المستخدم `{username}` (المعرّف: `{uid}`).\n"
            f"📋 السبب: {reason}\n"
            f"🎯 النطاق: **{'هذا البوت فقط' if only_this_bot else 'كل البوتات'}**",
        )
    else:
        msg = _bi(
            lang,
            f"⚠️ User `{uid}` banned locally but **GitHub push failed**.",
            f"⚠️ تم حظر المستخدم `{uid}` محلياً لكن **فشل الحفظ على GitHub**.",
        )
    await interaction.followup.send(msg, ephemeral=True)
    await _log_usage_event(
        interaction,
        _bi(lang, "🚫 User banned", "🚫 حظر مستخدم"),
        f"Target: {_user_label(uid)} – {reason}",
        title=_bi(lang, "🚫 Ban Update", "🚫 تحديث الحظر"),
    )


@bot.tree.command(name="unban", description="✅ Remove a bot ban for a user by their Discord ID (Admin only)")
@app_commands.describe(user_id="The Discord user ID to unban")
async def unban_user(interaction: discord.Interaction, user_id: str) -> None:
    lang = get_user_lang(interaction)
    if not _is_moderator(interaction):
        await interaction.response.send_message(TRANSLATIONS[lang]["not_admin"], ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    uid = _parse_discord_id(user_id)
    if uid is None:
        await interaction.followup.send(
            _bi(lang, "❌ Invalid user ID – must be a numeric Discord ID.",
                     "❌ معرّف المستخدم غير صالح."),
            ephemeral=True,
        )
        return
    if not is_user_banned(uid):
        await interaction.followup.send(
            _bi(lang, f"⚠️ User `{uid}` is not currently banned.",
                     f"⚠️ المستخدم `{uid}` غير محظور حالياً."),
            ephemeral=True,
        )
        return
    _banned_user_ids.discard(uid)
    attempts = _ban_attempt_counts.pop(uid, 0)
    success = await asyncio.to_thread(remove_ban_from_github, uid)
    if success:
        log.info(f"{interaction.user} unbanned user {uid} (had {attempts} attempt(s))")
        msg = _bi(
            lang,
            f"✅ User `{uid}` has been **unbanned**. They had **{attempts}** blocked attempt(s).",
            f"✅ تم **إلغاء حظر** المستخدم `{uid}`. كانت لديه **{attempts}** محاولة محظورة.",
        )
    else:
        msg = _bi(
            lang,
            f"⚠️ User `{uid}` unbanned locally but **GitHub push failed**.",
            f"⚠️ تم إلغاء الحظر محلياً لكن **فشل الحفظ على GitHub**.",
        )
    await interaction.followup.send(msg, ephemeral=True)
    await _log_usage_event(
        interaction,
        _bi(lang, "✅ User unbanned", "✅ إلغاء حظر مستخدم"),
        f"Target: {_user_label(uid)}",
        title=_bi(lang, "🚫 Ban Update", "🚫 تحديث الحظر"),
    )


@bot.tree.command(
    name="banserver",
    description="🚫 Ban a server from using the bot due to a bot-rule violation (Admin only)",
)
@app_commands.describe(
    guild_id="The Discord server (guild) ID to ban",
    reason="Reason for the server ban (e.g. bot rule violation)",
    only_this_bot="Ban only this bot (Crunchyroll) instead of all three bots",
)
async def ban_server(
    interaction: discord.Interaction,
    guild_id: str,
    reason: str = "Bot rule violation",
    only_this_bot: bool = False,
) -> None:
    lang = get_user_lang(interaction)
    if not is_admin(interaction.user.id):
        await interaction.response.send_message(TRANSLATIONS[lang]["not_admin"], ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    gid = _parse_discord_id(guild_id)
    if gid is None:
        await interaction.followup.send(
            _bi(lang, "❌ Invalid server ID – must be a numeric Discord guild ID.",
                     "❌ معرّف السيرفر غير صالح – يجب أن يكون معرّف Discord رقمياً."),
            ephemeral=True,
        )
        return
    if interaction.guild and gid == interaction.guild.id:
        await interaction.followup.send(
            _bi(lang, "❌ You cannot ban the server this command was used in.",
                     "❌ لا يمكنك حظر السيرفر الذي استُخدم فيه الأمر."),
            ephemeral=True,
        )
        return
    if is_server_banned(gid):
        await interaction.followup.send(
            _bi(lang, f"⚠️ Server `{gid}` is already banned.",
                     f"⚠️ السيرفر `{gid}` محظور بالفعل."),
            ephemeral=True,
        )
        return
    guild_name = str(gid)
    target_guild = bot.get_guild(gid)
    if target_guild:
        guild_name = target_guild.name
    _banned_guild_ids.add(gid)
    scope = SERVICE_KEY if only_this_bot else "all"
    success = await asyncio.to_thread(
        add_server_ban_to_github, gid, guild_name, reason, scope, str(interaction.user)
    )
    if success:
        log.info(f"{interaction.user} banned server '{guild_name}' (ID: {gid}) – scope={scope}, reason: {reason}")
        msg = _bi(
            lang,
            f"✅ Server `{guild_name}` (ID: `{gid}`) has been **banned**.\n"
            f"📋 Reason: {reason}\n"
            f"🎯 Scope: **{'this bot only' if only_this_bot else 'all bots'}**",
            f"✅ تم **حظر** السيرفر `{guild_name}` (المعرّف: `{gid}`).\n"
            f"📋 السبب: {reason}\n"
            f"🎯 النطاق: **{'هذا البوت فقط' if only_this_bot else 'كل البوتات'}**",
        )
    else:
        msg = _bi(
            lang,
            f"⚠️ Server `{gid}` banned locally but **GitHub push failed**.",
            f"⚠️ تم حظر السيرفر `{gid}` محلياً لكن **فشل الحفظ على GitHub**.",
        )
    await interaction.followup.send(msg, ephemeral=True)
    await _log_usage_event(
        interaction,
        _bi(lang, "🚫 Server banned", "🚫 حظر سيرفر"),
        f"Target: `{gid}` ({guild_name}) – {reason}",
        title=_bi(lang, "🚫 Ban Update", "🚫 تحديث الحظر"),
    )


@bot.tree.command(
    name="unbanserver",
    description="✅ Remove a bot ban from a server by its guild ID (Admin only)",
)
@app_commands.describe(guild_id="The Discord server (guild) ID to unban")
async def unban_server(interaction: discord.Interaction, guild_id: str) -> None:
    lang = get_user_lang(interaction)
    if not is_admin(interaction.user.id):
        await interaction.response.send_message(TRANSLATIONS[lang]["not_admin"], ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    gid = _parse_discord_id(guild_id)
    if gid is None:
        await interaction.followup.send(
            _bi(lang, "❌ Invalid server ID – must be a numeric Discord guild ID.",
                     "❌ معرّف السيرفر غير صالح."),
            ephemeral=True,
        )
        return
    if not is_server_banned(gid):
        await interaction.followup.send(
            _bi(lang, f"⚠️ Server `{gid}` is not currently banned.",
                     f"⚠️ السيرفر `{gid}` غير محظور حالياً."),
            ephemeral=True,
        )
        return
    _banned_guild_ids.discard(gid)
    success = await asyncio.to_thread(remove_server_ban_from_github, gid)
    if success:
        log.info(f"{interaction.user} unbanned server {gid}")
        msg = _bi(lang, f"✅ Server `{gid}` has been **unbanned**.",
                        f"✅ تم **إلغاء حظر** السيرفر `{gid}`.")
    else:
        msg = _bi(
            lang,
            f"⚠️ Server `{gid}` unbanned locally but **GitHub push failed**.",
            f"⚠️ تم إلغاء الحظر محلياً لكن **فشل الحفظ على GitHub**.",
        )
    await interaction.followup.send(msg, ephemeral=True)
    await _log_usage_event(
        interaction,
        _bi(lang, "✅ Server unbanned", "✅ إلغاء حظر سيرفر"),
        f"Target: `{gid}`",
        title=_bi(lang, "🚫 Ban Update", "🚫 تحديث الحظر"),
    )


admin_group = app_commands.Group(name="admin", description="👮 Manage bot admins")


@admin_group.command(name="add", description="👮 Add a bot admin")
@app_commands.describe(user_id="Discord user ID to grant admin access")
async def admin_add(interaction: discord.Interaction, user_id: str) -> None:
    lang = get_user_lang(interaction)
    if not is_owner(interaction.user.id):
        await interaction.response.send_message(TRANSLATIONS[lang]["not_admin"], ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    try:
        uid = int(user_id.strip())
    except ValueError:
        await interaction.followup.send("❌ Invalid user ID.", ephemeral=True)
        return
    if uid in _admin_registry:
        await interaction.followup.send(f"⚠️ User `{uid}` is already an admin.", ephemeral=True)
        return
    username = str(uid)
    try:
        target = await bot.fetch_user(uid)
        username = str(target)
    except Exception:
        pass
    now_str = datetime.now(EGYPT_TZ).strftime("%Y-%m-%d %H:%M:%S")
    _admin_registry[uid] = {"username": username, "added_by": str(interaction.user), "added_at": now_str}
    ok = await asyncio.to_thread(save_admins_to_github, _admin_registry)
    msg = (
        f"✅ `{username}` (ID: `{uid}`) has been added as a **bot admin**."
        if ok else f"✅ `{uid}` added locally but **GitHub push failed**."
    )
    await interaction.followup.send(msg, ephemeral=True)


@admin_group.command(name="remove", description="👮 Remove a bot admin")
@app_commands.describe(user_id="Discord user ID to revoke admin access")
async def admin_remove(interaction: discord.Interaction, user_id: str) -> None:
    lang = get_user_lang(interaction)
    if interaction.user.id not in _PRIVILEGED_IDS:
        await interaction.response.send_message(TRANSLATIONS[lang]["not_admin"], ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    try:
        uid = int(user_id.strip())
    except ValueError:
        await interaction.followup.send("❌ Invalid user ID.", ephemeral=True)
        return
    if uid == BOT_OWNER_ID and interaction.user.id != BOT_OWNER_ID:
        await interaction.followup.send("❌ You cannot remove the bot owner.", ephemeral=True)
        return
    if uid not in _admin_registry:
        await interaction.followup.send(f"⚠️ User `{uid}` is not in the admin list.", ephemeral=True)
        return
    removed_info = _admin_registry.pop(uid)
    ok = await asyncio.to_thread(save_admins_to_github, _admin_registry)
    msg = (
        f"✅ `{removed_info['username']}` (ID: `{uid}`) has been **removed** from admins."
        if ok else f"✅ `{uid}` removed locally but **GitHub push failed**."
    )
    await interaction.followup.send(msg, ephemeral=True)


@admin_group.command(name="list", description="👮 List all current bot admins")
async def admin_list(interaction: discord.Interaction) -> None:
    lang = get_user_lang(interaction)
    if interaction.user.id not in _PRIVILEGED_IDS:
        await interaction.response.send_message(TRANSLATIONS[lang]["not_admin"], ephemeral=True)
        return
    embed = discord.Embed(title="👮 Bot Admin List", color=CRUNCHYROLL_ORANGE, timestamp=datetime.now(EGYPT_TZ))
    embed.add_field(name=f"👑 X2 Salah (ID: {BOT_OWNER_ID})", value="Role: **Bot Owner** – permanent full access", inline=False)
    embed.add_field(name=f"⭐ HASHO_Z (ID: {BOT_COADMIN_ID})", value="Role: **Co-Admin**", inline=False)
    if _admin_registry:
        embed.add_field(name="─────────────", value="**Additional Admins:**", inline=False)
        for uid, info in _admin_registry.items():
            embed.add_field(
                name=f"{info['username']} (ID: {uid})",
                value=f"Added by: `{info['added_by']}`\nDate: `{info['added_at']}`",
                inline=False,
            )
    else:
        embed.add_field(name="─────────────", value="*No additional admins.*", inline=False)
    embed.set_footer(text=FOOTER_TEXT)
    await interaction.response.send_message(embed=embed, ephemeral=True)


bot.tree.add_command(admin_group)


@bot.tree.command(
    name="vip",
    description="👑 Give a user unlimited access to all bots – no 24h cooldown, no limits (Admin)",
)
@app_commands.describe(
    user_id="Discord user ID or @mention of the user to upgrade",
    note="Optional note stored next to the entry",
)
async def vip_add(interaction: discord.Interaction, user_id: str, note: str = "") -> None:
    lang = get_user_lang(interaction)
    if not is_admin(interaction.user.id):
        await interaction.response.send_message(TRANSLATIONS[lang]["not_admin"], ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)

    uid = _parse_discord_id(user_id)
    if uid is None:
        await interaction.followup.send(
            _bi(lang, "❌ Invalid user ID – paste the numeric Discord ID (or a mention).",
                     "❌ معرّف المستخدم غير صالح – الصق معرّف Discord الرقمي (أو الإشارة)."),
            ephemeral=True,
        )
        return
    if uid in _PRIVILEGED_IDS or uid in _admin_registry:
        await interaction.followup.send(
            _bi(lang,
                f"ℹ️ {_user_label(uid)} is an **admin** and already has unlimited access.",
                f"ℹ️ {_user_label(uid)} **مسؤول** ويتمتع بالفعل بوصول غير محدود."),
            ephemeral=True,
        )
        return
    if uid in _vip_user_ids:
        await interaction.followup.send(
            _bi(lang, f"⚠️ {_user_label(uid)} is **already VIP**.",
                     f"⚠️ {_user_label(uid)} **VIP بالفعل**."),
            ephemeral=True,
        )
        return

    username = str(uid)
    try:
        username = str(await bot.fetch_user(uid))
    except Exception:
        pass

    _vip_user_ids.add(uid)
    ok = await asyncio.to_thread(add_vip_to_github, uid, username, str(interaction.user), note)
    if ok:
        log.info(f"VIP granted to {username} (ID: {uid}) by {interaction.user}")
        msg = _bi(
            lang,
            f"✅ {_user_label(uid)} (`{username}`) is now **VIP** – unlimited use of "
            f"**all bots** with no 24h cooldown.\n"
            f"👑 Applies to Netflix, Crunchyroll and Claude within ~2 minutes.",
            f"✅ أصبح {_user_label(uid)} (`{username}`) الآن **VIP** – استخدام غير محدود "
            f"لجميع البوتات دون انتظار 24 ساعة.\n"
            f"👑 يُطبَّق على Netflix وCrunchyroll وClaude خلال دقيقتين تقريباً.",
        )
        if note:
            msg += _bi(lang, f"\n📝 Note: {note}", f"\n📝 ملاحظة: {note}")
    else:
        msg = _bi(
            lang,
            f"⚠️ {_user_label(uid)} was granted VIP **locally**, but the GitHub "
            f"push failed. It will be lost on restart – check `GITHUB_TOKEN`/`VIP_USERS_URL`.",
            f"⚠️ مُنح {_user_label(uid)} صلاحية VIP **محلياً**، لكن فشل الحفظ على GitHub. "
            f"ستُفقد عند إعادة التشغيل – تحقق من `GITHUB_TOKEN` و`VIP_USERS_URL`.",
        )
    await interaction.followup.send(msg, ephemeral=True)
    await _log_usage_event(
        interaction,
        _bi(lang, "👑 VIP granted", "👑 منح VIP"),
        f"Target: {_user_label(uid)} ({username})",
        title=_bi(lang, "👑 VIP Update", "👑 تحديث VIP"),
    )


@bot.tree.command(
    name="unvip",
    description="👑 Remove unlimited access from a VIP user (Admin)",
)
@app_commands.describe(user_id="Discord user ID or @mention of the VIP user")
async def vip_remove(interaction: discord.Interaction, user_id: str) -> None:
    lang = get_user_lang(interaction)
    if not is_admin(interaction.user.id):
        await interaction.response.send_message(TRANSLATIONS[lang]["not_admin"], ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)

    uid = _parse_discord_id(user_id)
    if uid is None:
        await interaction.followup.send(
            _bi(lang, "❌ Invalid user ID.", "❌ معرّف المستخدم غير صالح."), ephemeral=True
        )
        return
    if uid not in _vip_user_ids:
        await interaction.followup.send(
            _bi(lang, f"⚠️ {_user_label(uid)} is **not** in the VIP list.",
                     f"⚠️ {_user_label(uid)} **ليس** في قائمة VIP."),
            ephemeral=True,
        )
        return

    _vip_user_ids.discard(uid)
    ok = await asyncio.to_thread(remove_vip_from_github, uid)
    if ok:
        log.info(f"VIP removed from {uid} by {interaction.user}")
        msg = _bi(
            lang,
            f"✅ {_user_label(uid)} is no longer VIP – the 24h cooldown applies again.",
            f"✅ لم يعد {_user_label(uid)} VIP – سيُطبَّق انتظار 24 ساعة مرة أخرى.",
        )
    else:
        msg = _bi(
            lang,
            f"⚠️ {_user_label(uid)} was removed **locally**, but the GitHub push failed.",
            f"⚠️ أُزيل {_user_label(uid)} **محلياً**، لكن فشل الحفظ على GitHub.",
        )
    await interaction.followup.send(msg, ephemeral=True)
    await _log_usage_event(
        interaction,
        _bi(lang, "👑 VIP removed", "👑 إزالة VIP"),
        f"Target: {_user_label(uid)}",
        title=_bi(lang, "👑 VIP Update", "👑 تحديث VIP"),
    )


@bot.tree.command(name="vip_list", description="👑 Show every VIP user (Admin)")
async def vip_list(interaction: discord.Interaction) -> None:
    lang = get_user_lang(interaction)
    if not is_admin(interaction.user.id):
        await interaction.response.send_message(TRANSLATIONS[lang]["not_admin"], ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    entries = await asyncio.to_thread(_VIP_STORE.effective, force=True)
    embed = discord.Embed(
        title=("👑 مستخدمو VIP – وصول غير محدود" if lang == "ar"
               else "👑 VIP Users – unlimited access"),
        description=_bi(
            lang,
            "VIP users skip the 24h cooldown and the cookie-check limit on "
            "**Netflix, Crunchyroll and Claude**.\n"
            f"Total: **{len(entries)}**",
            "مستخدمو VIP لا يخضعون لانتظار 24 ساعة ولا لحد فحص الكوكيز على "
            "**Netflix وCrunchyroll وClaude**.\n"
            f"الإجمالي: **{len(entries)}**",
        ),
        color=CRUNCHYROLL_ORANGE,
        timestamp=datetime.now(EGYPT_TZ),
    )
    if entries:
        for uid, fields in list(entries.items())[:24]:
            note = fields.get("note") or ""
            added_by = fields.get("added_by") or "system"
            added_at = fields.get("added_at") or "unknown"
            value = _bi(
                lang,
                f"Added by `{added_by}` • `{added_at}` • scope: `{fields.get('service', 'all')}`",
                f"أُضيف بواسطة `{added_by}` • `{added_at}` • النطاق: `{fields.get('service', 'all')}`",
            )
            if note:
                value += f"\n📝 {note}"
            embed.add_field(
                name=f"{fields.get('username') or uid} (ID: {uid})",
                value=value,
                inline=False,
            )
        if len(entries) > 24:
            embed.set_footer(text=_bi(
                lang,
                f"Showing 24 of {len(entries)} VIP users • {FOOTER_TEXT}",
                f"عرض 24 من {len(entries)} مستخدم VIP • {FOOTER_TEXT}",
            ))
        else:
            embed.set_footer(text=FOOTER_TEXT)
    else:
        embed.add_field(
            name="لا يوجد مستخدمو VIP" if lang == "ar" else "No VIP users",
            value=_bi(
                lang,
                "Use `/vip user_id:<id>` to grant unlimited access.",
                "استخدم `/vip user_id:<id>` لمنح وصول غير محدود.",
            ),
            inline=False,
        )
        embed.set_footer(text=FOOTER_TEXT)
    await interaction.followup.send(embed=embed, ephemeral=True)


@bot.tree.command(name="banlist", description="📋 Show banned users and servers (Admin)")
async def ban_list(interaction: discord.Interaction) -> None:
    lang = get_user_lang(interaction)
    if not is_admin(interaction.user.id):
        await interaction.response.send_message(TRANSLATIONS[lang]["not_admin"], ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    users = await asyncio.to_thread(_BAN_USERS_STORE.effective, force=True)
    servers = await asyncio.to_thread(_BAN_SERVERS_STORE.effective, force=True)
    embed = discord.Embed(
        title="🚫 سجل الحظر" if lang == "ar" else "🚫 Ban Registry",
        color=CRUNCHYROLL_ORANGE,
        timestamp=datetime.now(EGYPT_TZ),
    )
    user_lines = []
    for uid, fields in list(users.items())[:15]:
        user_lines.append(
            f"`{uid}` – {fields.get('username', '?')} • "
            f"{fields.get('reason', 'Bot rule violation')} • "
            f"{'المحاولات' if lang == 'ar' else 'attempts'}: {fields.get('attempts', '0')} • "
            f"{'النطاق' if lang == 'ar' else 'scope'}: {fields.get('service', 'all')}"
        )
    embed.add_field(
        name=(f"المستخدمون ({len(users)})" if lang == "ar" else f"Users ({len(users)})"),
        value="\n".join(user_lines) if user_lines else (
            "*لا يوجد*" if lang == "ar" else "*None*"
        ),
        inline=False,
    )
    if len(users) > 15:
        embed.add_field(
            name="…",
            value=(
                f"و{len(users) - 15} حظر مستخدم إضافي"
                if lang == "ar"
                else f"and {len(users) - 15} more user ban(s)"
            ),
            inline=False,
        )

    server_lines = []
    for gid, fields in list(servers.items())[:15]:
        server_lines.append(
            f"`{gid}` – {fields.get('guild_name', '?')} • "
            f"{fields.get('reason', 'Bot rule violation')} • "
            f"{'البوت' if lang == 'ar' else 'bot'}: {fields.get('service', 'all')}"
        )
    embed.add_field(
        name=(f"السيرفرات ({len(servers)})" if lang == "ar" else f"Servers ({len(servers)})"),
        value="\n".join(server_lines) if server_lines else (
            "*لا يوجد*" if lang == "ar" else "*None*"
        ),
        inline=False,
    )
    if len(servers) > 15:
        embed.add_field(
            name="…",
            value=(
                f"و{len(servers) - 15} حظر سيرفر إضافي"
                if lang == "ar"
                else f"and {len(servers) - 15} more server ban(s)"
            ),
            inline=False,
        )
    embed.set_footer(text=FOOTER_TEXT)
    await interaction.followup.send(embed=embed, ephemeral=True)


async def _fetch_usage_entries(limit_days: int = 7) -> List[LogEntry]:
    async with LogFetcher() as fetcher:
        entries = await fetcher.fetch_log()
    cutoff = datetime.now(EGYPT_TZ) - timedelta(days=max(1, limit_days))
    return [
        e for e in entries
        if e.timestamp and e.timestamp.replace(tzinfo=EGYPT_TZ) >= cutoff
    ]


def _build_usage_embed(
    summary: Dict[str, Any],
    *,
    title: str,
    since_days: int,
    server_name: str = "",
    lang: str = "en",
) -> discord.Embed:
    ar = lang == "ar"
    embed = discord.Embed(
        title=title,
        description="\n".join(botcore.format_summary_lines(summary, lang=lang)),
        color=CRUNCHYROLL_ORANGE,
        timestamp=datetime.now(EGYPT_TZ),
    )
    top_users = summary.get("top_users") or []
    if top_users:
        lines = []
        for user in top_users[:7]:
            lines.append(
                f"<@{user['user_id']}> – **{user['total']}** "
                f"{'طلب' if ar else 'request(s)'}, "
                f"**{user['success']}** {'ناجح' if ar else 'success'}"
            )
        embed.add_field(
            name="🏆 أفضل المستخدمين" if ar else "🏆 Top users",
            value="\n".join(lines),
            inline=False,
        )
    top_servers = summary.get("top_servers") or []
    if top_servers and not server_name:
        lines = [
            f"**{server['name']}** (`{server['server_id']}`) – {server['total']} "
            f"{'طلب' if ar else 'request(s)'}, {server['users']} {'مستخدم' if ar else 'user(s)'}"
            for server in top_servers[:7]
        ]
        embed.add_field(
            name="🏠 أفضل السيرفرات" if ar else "🏠 Top servers",
            value="\n".join(lines),
            inline=False,
        )
    by_access = summary.get("by_access") or {}
    if by_access:
        embed.add_field(
            name="👑 توزيع الصلاحيات" if ar else "👑 Access mix",
            value=" • ".join(f"{label}: **{count}**" for label, count in by_access.items()),
            inline=False,
        )
    embed.set_footer(
        text=(
            f"آخر {since_days} يوم • {FOOTER_TEXT}"
            if ar
            else f"Last {since_days} day(s) • {FOOTER_TEXT}"
        )
    )
    return embed


@bot.tree.command(name="usage", description="📊 Usage statistics for this server (Admin)")
@app_commands.describe(
    days="How many days back to include (1-365, default 7)",
    user_id="Only show one user's numbers (optional)",
)
async def usage_command(
    interaction: discord.Interaction,
    days: app_commands.Range[int, 1, 365] = 7,
    user_id: str = "",
) -> None:
    lang = get_user_lang(interaction)
    if not _is_moderator(interaction):
        await interaction.response.send_message(TRANSLATIONS[lang]["not_admin"], ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)

    entries = await _fetch_usage_entries(days)
    target = _parse_discord_id(user_id) if user_id else None
    if target is not None:
        entries = [e for e in entries if int(getattr(e, "user_id", 0) or 0) == target]

    guild_id = interaction.guild.id if interaction.guild else None
    summary = botcore.summarize_usage(entries, guild_id=guild_id, tz=EGYPT_TZ)
    if target is not None:
        title = f"📊 {_user_label(target)}"
    elif interaction.guild:
        title = (
            f"📊 إحصائيات {interaction.guild.name}"
            if lang == "ar"
            else f"📊 Usage – {interaction.guild.name}"
        )
    else:
        title = "📊 إحصائيات الرسائل الخاصة" if lang == "ar" else "📊 Usage – DMs"
    embed = _build_usage_embed(summary, title=title, since_days=days, lang=lang)
    await interaction.followup.send(embed=embed, ephemeral=True)


@bot.tree.command(name="myusage", description="📈 Your own usage and cooldown status")
async def my_usage(interaction: discord.Interaction) -> None:
    lang = get_user_lang(interaction)
    await interaction.response.defer(ephemeral=True)
    entries = await _fetch_usage_entries(30)
    mine = [e for e in entries if int(getattr(e, "user_id", 0) or 0) == interaction.user.id]
    summary = botcore.summarize_usage(mine, tz=EGYPT_TZ)
    on_cooldown, remaining = await asyncio.to_thread(check_user_cooldown, interaction.user.id)

    embed = discord.Embed(
        title="📈 إحصائياتك" if lang == "ar" else "📈 Your Usage",
        color=CRUNCHYROLL_ORANGE,
        timestamp=datetime.now(EGYPT_TZ),
    )
    embed.add_field(
        name="👑 الوصول" if lang == "ar" else "👑 Access",
        value=botcore.access_label(
            is_vip=is_vip(interaction.user.id),
            is_admin=is_admin(interaction.user.id),
            lang=lang,
        ),
        inline=True,
    )
    embed.add_field(
        name="⏳ الانتظار" if lang == "ar" else "⏳ Cooldown",
        value=(
            (f"نشط – متبقي {_fmt_hours(remaining)}" if lang == "ar"
             else f"Active – {_fmt_hours(remaining)} left")
            if on_cooldown
            else ("جاهز ✅" if lang == "ar" else "Ready ✅")
        ),
        inline=True,
    )
    embed.add_field(
        name="📨 الطلبات (30 يوماً)" if lang == "ar" else "📨 Requests (30d)",
        value=str(summary["total"]),
        inline=True,
    )
    embed.add_field(
        name="✅ الناجحة" if lang == "ar" else "✅ Success",
        value=f"{summary['success']} ({summary['success_rate']}%)",
        inline=True,
    )
    embed.add_field(
        name="❌ الفاشلة" if lang == "ar" else "❌ Failed",
        value=str(summary["failure"]),
        inline=True,
    )
    recent = [e for e in mine if e.timestamp][-5:]
    if recent:
        embed.add_field(
            name="🕘 النشاط الأخير" if lang == "ar" else "🕘 Recent activity",
            value="\n".join(
                f"`{e.timestamp.strftime('%m-%d %H:%M')}` – {e.result[:60]} ({e.status})"
                for e in recent
            ),
            inline=False,
        )
    embed.set_footer(text=FOOTER_TEXT)
    await interaction.followup.send(embed=embed, ephemeral=True)


@bot.tree.command(
    name="userinfo",
    description="👤 Show a user's access, ban and usage status (Admin)",
)
@app_commands.describe(user_id="Discord user ID or @mention (default: yourself)")
async def user_info(interaction: discord.Interaction, user_id: str = "") -> None:
    lang = get_user_lang(interaction)
    if not _is_moderator(interaction):
        await interaction.response.send_message(TRANSLATIONS[lang]["not_admin"], ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)

    uid = _parse_discord_id(user_id) if user_id else interaction.user.id
    if uid is None:
        await interaction.followup.send(
            _bi(lang, "❌ Invalid user ID.", "❌ معرّف المستخدم غير صالح."), ephemeral=True
        )
        return

    display = str(uid)
    try:
        user = bot.get_user(uid) or await bot.fetch_user(uid)
        display = str(user)
    except Exception:
        user = None

    if is_owner(uid):
        access = "👑 المالك" if lang == "ar" else "👑 Owner"
    elif is_admin(uid):
        access = "🛡️ مسؤول" if lang == "ar" else "🛡️ Admin"
    elif is_vip(uid):
        access = "👑 VIP – غير محدود" if lang == "ar" else "👑 VIP – unlimited"
    else:
        access = "👤 عادي" if lang == "ar" else "👤 Standard"

    banned = is_user_banned(uid)
    ban_value = (
        f"🚫 {'محظور' if lang == 'ar' else 'Banned'} – {ban_reason_for(uid)} "
        f"({_ban_attempt_counts.get(uid, 0)} {'محاولة' if lang == 'ar' else 'attempt(s)'})"
        if banned
        else ("✅ غير محظور" if lang == "ar" else "✅ Not banned")
    )

    on_cooldown, remaining = await asyncio.to_thread(check_user_cooldown, uid)
    cooldown_value = (
        (f"نشط – متبقي {_fmt_hours(remaining)}" if lang == "ar"
         else f"Active – {_fmt_hours(remaining)} left")
        if on_cooldown
        else ("جاهز ✅" if lang == "ar" else "Ready ✅")
    )

    entries = await _fetch_usage_entries(30)
    mine = [e for e in entries if int(getattr(e, "user_id", 0) or 0) == uid]
    summary = botcore.summarize_usage(mine, tz=EGYPT_TZ)
    usage_value = (
        f"{summary['total']} {'طلب' if lang == 'ar' else 'request(s)'} • "
        f"{summary['success']} {'ناجح' if lang == 'ar' else 'success'} • "
        f"{summary['failure']} {'فاشل' if lang == 'ar' else 'failed'}"
    )

    embed = discord.Embed(
        title=("👤 معلومات المستخدم" if lang == "ar" else "👤 User Info"),
        description=f"{_user_label(uid)} (`{display}`)",
        color=CRUNCHYROLL_ORANGE,
        timestamp=datetime.now(EGYPT_TZ),
    )
    if user is not None and getattr(user, "display_avatar", None):
        embed.set_thumbnail(url=user.display_avatar.url)
    embed.add_field(
        name="👑 الوصول" if lang == "ar" else "👑 Access", value=access, inline=True
    )
    embed.add_field(
        name="🚫 الحظر" if lang == "ar" else "🚫 Ban", value=ban_value, inline=False
    )
    embed.add_field(
        name="⏳ الانتظار" if lang == "ar" else "⏳ Cooldown", value=cooldown_value, inline=True
    )
    embed.add_field(
        name="📊 الاستخدام (30 يوماً)" if lang == "ar" else "📊 Usage (30d)",
        value=usage_value,
        inline=False,
    )
    embed.set_footer(text=FOOTER_TEXT)
    await interaction.followup.send(embed=embed, ephemeral=True)


@bot.tree.command(
    name="serverinfo",
    description="🏠 Show this server's configuration and usage (Admin)",
)
async def server_info(interaction: discord.Interaction) -> None:
    lang = get_user_lang(interaction)
    if not _is_moderator(interaction):
        await interaction.response.send_message(TRANSLATIONS[lang]["not_admin"], ephemeral=True)
        return
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message(
            _bi(lang, "❌ This command must be used in a server.",
                     "❌ يجب استخدام هذا الأمر داخل سيرفر."),
            ephemeral=True,
        )
        return
    await interaction.response.defer(ephemeral=True)

    working_id = config.get_channel_for_guild(guild.id)
    log_id = channel_log_config.get_channel_id(guild.id)
    working = f"<#{working_id}> (`{working_id}`)" if working_id else (
        "غير مُعد" if lang == "ar" else "Not configured"
    )
    log_channel = f"<#{log_id}> (`{log_id}`)" if log_id else (
        "غير مُعد" if lang == "ar" else "Not configured"
    )
    banned = is_server_banned(guild.id)
    status = (
        ("🚫 محظور" if lang == "ar" else "🚫 Banned")
        if banned
        else ("✅ نشط" if lang == "ar" else "✅ Active")
    )
    language = channel_log_config.get_guild_language(guild.id) or "auto"

    entries = await _fetch_usage_entries(7)
    summary = botcore.summarize_usage(entries, guild_id=guild.id, tz=EGYPT_TZ)

    embed = discord.Embed(
        title=("🏠 معلومات السيرفر" if lang == "ar" else "🏠 Server Info"),
        description=f"**{guild.name}** (`{guild.id}`)",
        color=CRUNCHYROLL_ORANGE,
        timestamp=datetime.now(EGYPT_TZ),
    )
    embed.add_field(
        name="📌 الحالة" if lang == "ar" else "📌 Status", value=status, inline=True
    )
    embed.add_field(
        name="📺 قناة العمل" if lang == "ar" else "📺 Working channel",
        value=working, inline=False,
    )
    embed.add_field(
        name="📝 قناة السجل" if lang == "ar" else "📝 Log channel",
        value=log_channel, inline=False,
    )
    embed.add_field(
        name="🌐 اللغة" if lang == "ar" else "🌐 Language", value=language, inline=True
    )
    embed.add_field(
        name="📊 الاستخدام (7 أيام)" if lang == "ar" else "📊 Usage (7d)",
        value=(
            f"{summary['total']} {'طلب' if lang == 'ar' else 'request(s)'} • "
            f"{summary['unique_users']} {'مستخدم' if lang == 'ar' else 'user(s)'} • "
            f"{summary['success_rate']}%"
        ),
        inline=False,
    )
    embed.set_footer(text=FOOTER_TEXT)
    await interaction.followup.send(embed=embed, ephemeral=True)


@bot.tree.command(
    name="channels",
    description="📺 Show the working and log channels configured for this server (Admin)",
)
async def channels_info(interaction: discord.Interaction) -> None:
    lang = get_user_lang(interaction)
    if not is_admin(interaction.user.id):
        await interaction.response.send_message(TRANSLATIONS[lang]["not_admin"], ephemeral=True)
        return
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message(
            _bi(lang, "❌ This command must be used in a server.",
                     "❌ يجب استخدام هذا الأمر داخل سيرفر."),
            ephemeral=True,
        )
        return
    working_id = config.get_channel_for_guild(guild.id)
    log_id = channel_log_config.get_channel_id(guild.id)
    embed = discord.Embed(
        title=("📺 قنوات البوت" if lang == "ar" else "📺 Bot Channels"),
        color=CRUNCHYROLL_ORANGE,
        timestamp=datetime.now(EGYPT_TZ),
    )
    embed.add_field(
        name="📌 قناة العمل" if lang == "ar" else "📌 Working channel",
        value=f"<#{working_id}> (`{working_id}`)" if working_id else (
            "غير مُعد – استخدم `/channel`" if lang == "ar"
            else "Not configured – use `/channel`"
        ),
        inline=False,
    )
    embed.add_field(
        name="📝 قناة السجل" if lang == "ar" else "📝 Log channel",
        value=f"<#{log_id}> (`{log_id}`)" if log_id else (
            "غير مُعد – استخدم `/channel_log`" if lang == "ar"
            else "Not configured – use `/channel_log`"
        ),
        inline=False,
    )
    embed.set_footer(text=FOOTER_TEXT)
    await interaction.response.send_message(embed=embed, ephemeral=True)


@bot.tree.command(
    name="setlang",
    description="🌐 Set the default language for this server (Admin)",
)
@app_commands.describe(language="auto = follow each user's Discord language")
@app_commands.choices(
    language=[
        app_commands.Choice(name="العربية", value="ar"),
        app_commands.Choice(name="English", value="en"),
        app_commands.Choice(name="Auto (user locale)", value="auto"),
    ]
)
async def set_language(
    interaction: discord.Interaction, language: app_commands.Choice[str]
) -> None:
    lang = get_user_lang(interaction)
    if not is_admin(interaction.user.id):
        await interaction.response.send_message(TRANSLATIONS[lang]["not_admin"], ephemeral=True)
        return
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message(
            _bi(lang, "❌ This command must be used in a server.",
                     "❌ يجب استخدام هذا الأمر داخل سيرفر."),
            ephemeral=True,
        )
        return
    channel_log_config.set_guild_language(guild.id, language.value)
    if language.value == "ar":
        msg = "✅ اللغة الافتراضية لهذا السيرفر أصبحت **العربية**."
    elif language.value == "en":
        msg = "✅ The default language for this server is now **English**."
    else:
        msg = _bi(
            lang,
            "✅ Language set to **auto** (each user's Discord language).",
            "✅ تم ضبط اللغة على **تلقائي** (لغة كل مستخدم في Discord).",
        )
    await interaction.response.send_message(msg, ephemeral=True)


@bot.tree.command(name="stock", description="📊 Refresh the main message (Admin only)")
async def stock_refresh(interaction: discord.Interaction) -> None:
    lang = get_user_lang(interaction)
    if not is_admin(interaction.user.id) and not (
        interaction.guild and interaction.user.guild_permissions.administrator
    ):
        await interaction.response.send_message(TRANSLATIONS[lang]["not_admin"], ephemeral=True)
        return
    guild_id = interaction.guild.id if interaction.guild else None
    if not guild_id:
        await interaction.response.send_message(
            _bi(lang, "❌ This command must be used in a server.",
                     "❌ يجب استخدام هذا الأمر داخل سيرفر."),
            ephemeral=True,
        )
        return
    await interaction.response.defer(ephemeral=True)
    await _refresh_stats_message(guild_id)
    msg = _bi(lang, "✅ Main message has been refreshed.",
                   "✅ تم تحديث الرسالة الرئيسية.")
    await interaction.followup.send(msg, ephemeral=True)


@bot.tree.command(
    name="check_all",
    description="Full check: validate every cookie, back up + delete expired/dead accounts (Admin)",
)
async def check_all_cmd(interaction: discord.Interaction) -> None:
    lang = get_user_lang(interaction)
    if not is_admin(interaction.user.id):
        await interaction.response.send_message(TRANSLATIONS[lang]["not_admin"], ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)

    lock = _get_check_all_lock()
    if lock.locked():
        progress_msg = await interaction.followup.send(
            _bi(
                lang,
                "⏳ Another check is already running. Waiting for it to finish, then starting yours…",
                "⏳ يوجد فحص قيد التنفيذ بالفعل. سيبدأ فحصك بعد انتهائه…",
            ),
            ephemeral=True,
        )
    else:
        progress_msg = await interaction.followup.send(
            _bi(
                lang,
                f"🔄 Full check started (max {MAX_CONCURRENT_CHECKS} concurrent, "
                f"{QUICK_CHECK_ATTEMPTS} probe(s) per file, invalid verdicts re-confirmed "
                f"{CHECK_ALL_RECONFIRM}×)...",
                f"🔄 بدأ الفحص الكامل (حد أقصى {MAX_CONCURRENT_CHECKS} فحصاً متزامناً، "
                f"{QUICK_CHECK_ATTEMPTS} محاولة لكل ملف، وتأكيد النتائج غير الصالحة "
                f"{CHECK_ALL_RECONFIRM} مرة)…",
            ),
            ephemeral=True,
        )

    async def _progress(processed: int, total: int, elapsed: float) -> None:
        try:
            await progress_msg.edit(content=botcore.render_progress(processed, total, elapsed))
        except Exception:
            pass

    stats = await run_check_all_pipeline(progress_callback=_progress)
    if stats["total"] == 0:
        await progress_msg.edit(content=_bi(
            lang,
            "❌ No cookie files found to check.",
            "❌ لم يتم العثور على ملفات كوكيز للفحص.",
        ))
        return
    if interaction.guild:
        await _refresh_stats_message(interaction.guild.id)
    await progress_msg.edit(
        content=None, embed=_build_check_all_report_embed(stats, lang=lang), view=None
    )
    log.info(f"/check_all completed by {interaction.user}: {stats}")


def is_allowed_channel(interaction: discord.Interaction) -> bool:
    guild_id = interaction.guild.id if interaction.guild else None
    if guild_id is None:
        return False
    channel_id = config.get_channel_for_guild(guild_id)
    if channel_id is None:
        return False
    return interaction.channel_id == channel_id


def _guild_allowed(guild_id: Optional[int]) -> bool:
    if not guild_id:
        return False
    if not ALLOWED_GUILD_IDS:
        return True
    return guild_id in ALLOWED_GUILD_IDS


async def global_interaction_check(interaction: discord.Interaction) -> bool:
    if is_user_banned(interaction.user.id):
        attempts = record_ban_attempt(interaction.user.id)
        lang = get_user_lang(interaction)
        reason = ban_reason_for(interaction.user.id)
        msg = _bi(
            lang,
            f"🚫 You have been banned from using this bot. (Attempt #{attempts})\n"
            f"📋 Reason: {reason}",
            f"🚫 تم حظرك من استخدام هذا البوت. (المحاولة #{attempts})\n"
            f"📋 السبب: {reason}",
        )
        cmd_name = interaction.command.name if interaction.command else "?"
        log.warning(f"Banned user {interaction.user} tried /{cmd_name} – attempt #{attempts}")
        asyncio.create_task(
            _log_usage_event(
                interaction,
                _bi(lang, "🚫 Banned attempt", "🚫 محاولة محظورة"),
                f"Blocked /{cmd_name} (attempt #{attempts}) – {reason}",
                title=_bi(lang, "🚫 Ban Enforcement", "🚫 تطبيق الحظر"),
            )
        )
        await _reply_ephemeral(interaction, msg)
        return False

    guild_id = interaction.guild.id if interaction.guild else None
    if guild_id and is_server_banned(guild_id):
        lang = get_user_lang(interaction)
        msg = _bi(
            lang,
            "🚫 This server has been banned from using this bot due to a violation of the bot rules.",
            "🚫 تم حظر هذا السيرفر من استخدام البوت بسبب مخالفة قواعد البوت.",
        )
        cmd_name = interaction.command.name if interaction.command else "?"
        log.warning(f"Banned guild {guild_id} tried /{cmd_name} via {interaction.user}")
        asyncio.create_task(
            _log_usage_event(
                interaction,
                _bi(lang, "🚫 Banned server attempt", "🚫 محاولة من سيرفر محظور"),
                f"Blocked /{cmd_name} in a banned server",
                title=_bi(lang, "🚫 Ban Enforcement", "🚫 تطبيق الحظر"),
            )
        )
        await _reply_ephemeral(interaction, msg)
        return False

    if not _guild_allowed(guild_id):
        lang = get_user_lang(interaction)
        await _reply_ephemeral(interaction, TRANSLATIONS[lang]["wrong_guild"])
        return False

    return True


async def _sync_registries_once() -> None:
    global _vip_user_ids, _banned_user_ids, _banned_guild_ids, _admin_registry
    try:
        vip = await asyncio.to_thread(load_vip_users_from_github)
        banned_users = await asyncio.to_thread(load_banned_users_from_github)
        banned_servers = await asyncio.to_thread(load_banned_servers_from_github)
        admins = await asyncio.to_thread(load_admins_from_github)
    except Exception as exc:
        log.warning(f"Registry refresh failed: {exc}")
        return
    _vip_user_ids = set(vip)
    _banned_user_ids = set(banned_users)
    _banned_guild_ids = set(banned_servers)
    _admin_registry = dict(admins)


_registry_loop_started = False


async def _registry_refresh_loop() -> None:
    while True:
        await asyncio.sleep(REGISTRY_REFRESH_SECONDS)
        await _sync_registries_once()


@bot.event
async def on_ready() -> None:
    log.info("━" * 60)
    log.info(f"Logged in as : {bot.user}  (ID: {bot.user.id})")
    log.info(f"Bot version  : {BOT_VERSION}")
    log.info(f"Cookie check limit : {COOKIE_CHECK_LIMIT} per {COOKIE_CHECK_WINDOW_HOURS}h (non-VIP users)")
    log.info(f"Cleanup delay      : {CLEANUP_DELAY_SECONDS}s ({CLEANUP_DELAY_SECONDS // 60} min)")
    log.info(f"Tutorial video URL : {TUTORIAL_VIDEO_URL}")
    if ALLOWED_GUILD_IDS:
        log.info(f"Guild restriction : {ALLOWED_GUILD_IDS}")
    else:
        log.info("Guild restriction : NONE (global bot)")

    if COOKIES_GITHUB_REPO:
        log.info(f"Cookie source : GitHub → {COOKIES_GITHUB_REPO}/{COOKIES_GITHUB_PATH} [{COOKIES_GITHUB_BRANCH}]")
    else:
        log.info(f"Cookie source : Local → {COOKIES_FOLDER.resolve()}")

    if BACKUP_GITHUB_REPO:
        log.info(f"Backup repository : {BACKUP_GITHUB_REPO}/{BACKUP_GITHUB_PATH} [{BACKUP_GITHUB_BRANCH}]")
    else:
        log.info("Backup repository : not configured")

    await config.init_db()

    await _sync_registries_once()
    log.info(f"Ban list: {len(_banned_user_ids)} banned user(s)")
    log.info(f"Server ban list: {len(_banned_guild_ids)} banned server(s)")
    log.info(f"Admin list: {len(_admin_registry)} admin(s)")
    log.info(f"VIP list: {len(_vip_user_ids)} VIP user(s)")

    _load_setup_tracker()

    try:
        bot.add_view(MainMenuView())
        log.info("Registered persistent MainMenuView")
    except Exception as exc:
        log.warning(f"Could not register persistent MainMenuView: {exc}")

    if ALLOWED_GUILD_IDS:
        for gid in ALLOWED_GUILD_IDS:
            ch = config.get_channel_for_guild(gid)
            if ch:
                log.info(f"Guild {gid} → channel {ch}")
            else:
                log.warning(f"Guild {gid} → no channel configured (run /channel)")

    if GITHUB_REPO and GITHUB_FILE_PATH:
        log.info(f"GitHub log: {GITHUB_REPO}/{GITHUB_FILE_PATH}")
    log.info("━" * 60)

    bot.tree.interaction_check = global_interaction_check

    monitor.start()
    check_all_scheduler.start()
    global _registry_loop_started
    if not _registry_loop_started:
        _registry_loop_started = True
        asyncio.create_task(_registry_refresh_loop())

    if ALLOWED_GUILD_IDS:
        for guild_id in ALLOWED_GUILD_IDS:
            try:
                synced = await bot.tree.sync(guild=discord.Object(id=guild_id))
                log.info(f"Synced {len(synced)} command(s) to guild {guild_id}")
            except Exception as exc:
                log.error(f"Failed to sync commands to guild {guild_id}: {exc}")
    else:
        try:
            synced = await bot.tree.sync()
            log.info(f"Synced {len(synced)} command(s) globally")
        except Exception as exc:
            log.error(f"Failed to sync global commands: {exc}")

    guilds_to_refresh = ALLOWED_GUILD_IDS if ALLOWED_GUILD_IDS else [g.id for g in bot.guilds]
    for _gid in guilds_to_refresh:
        if config.get_channel_for_guild(_gid):
            try:
                await _refresh_stats_message(_gid)
            except Exception as _exc:
                log.warning(f"Startup stats refresh failed for guild {_gid}: {_exc}")


if __name__ == "__main__":
    COOKIES_FOLDER.mkdir(exist_ok=True)
    for folder in ("Fan", "Mega Fan", "Ultimate Fan"):
        (COOKIES_FOLDER / folder).mkdir(exist_ok=True)
    bot.run(DISCORD_BOT_TOKEN)
