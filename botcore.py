from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone, tzinfo
from typing import (
    Any,
    Awaitable,
    Callable,
    Dict,
    Iterable,
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
    Tuple,
)

__all__ = [
    "FIELD_SEP",
    "clean_field",
    "parse_record",
    "build_record",
    "parse_days_left",
    "account_is_expired",
    "invalid_reason",
    "humanize_seconds",
    "utcnow",
    "short_hash",
    "TextCache",
    "TextRegistry",
    "BulkCheckStats",
    "run_bulk_check",
    "render_progress",
    "summarize_usage",
    "format_summary_lines",
    "AccountVerdict",
    "UsageRecord",
    "build_usage_line",
    "parse_usage_line",
    "access_label",
    "status_is_success",
    "last_success_for_user",
    "cooldown_status",
    "env_bool",
    "env_int",
    "env_float",
]

log = logging.getLogger("BotCore")

FIELD_SEP = " | "
_ALL_SCOPES = ("", "all", "*")


def env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return bool(default)
    return str(raw).strip().lower() in {"1", "true", "yes", "on", "y"}


def env_int(name: str, default: int, *, minimum: Optional[int] = None) -> int:
    raw = os.environ.get(name)
    try:
        value = int(str(raw).strip()) if raw is not None and str(raw).strip() else int(default)
    except (TypeError, ValueError):
        value = int(default)
    if minimum is not None and value < minimum:
        value = minimum
    return value


def env_float(name: str, default: float, *, minimum: Optional[float] = None) -> float:
    raw = os.environ.get(name)
    try:
        value = float(str(raw).strip()) if raw is not None and str(raw).strip() else float(default)
    except (TypeError, ValueError):
        value = float(default)
    if minimum is not None and value < minimum:
        value = minimum
    return value


def clean_field(value: Any, *, max_len: int = 160) -> str:
    if value is None:
        return ""
    text = str(value).replace("\r", " ").replace("\n", " ")

    text = text.replace("|", "/")
    text = re.sub(r"\s+", " ", text).strip()
    if max_len and len(text) > max_len:
        text = text[: max_len - 1].rstrip() + "…"
    return text


def parse_record(line: str) -> Tuple[Optional[int], Dict[str, str]]:
    stripped = (line or "").strip()
    if not stripped or stripped.startswith("#"):
        return None, {}

    parts = [part.strip() for part in stripped.split("|")]
    try:
        record_id = int(parts[0])
    except (TypeError, ValueError):
        return None, {}

    fields: Dict[str, str] = {}
    for chunk in parts[1:]:
        if not chunk:
            continue
        if "=" in chunk:
            key, value = chunk.split("=", 1)
            key = key.strip().lower()
            if key:
                fields[key] = value.strip()
    return record_id, fields


def build_record(record_id: int, fields: Mapping[str, Any]) -> str:
    chunks = [str(int(record_id))]
    for key, value in fields.items():
        if value is None:
            continue
        cleaned = clean_field(value)
        if cleaned == "":
            continue
        chunks.append(f"{key}={cleaned}")
    return FIELD_SEP.join(chunks)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def short_hash(*parts: Any, length: int = 8) -> str:
    digest = hashlib.sha1("‖".join(str(p) for p in parts).encode("utf-8", "ignore"))
    return digest.hexdigest()[:length]


def humanize_seconds(seconds: Optional[float]) -> str:
    try:
        total = int(max(0, float(seconds or 0)))
    except (TypeError, ValueError):
        return "n/a"
    if total < 60:
        return f"{total}s"
    minutes, sec = divmod(total, 60)
    if minutes < 60:
        return f"{minutes}m {sec:02d}s"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours}h {minutes:02d}m"
    days, hours = divmod(hours, 24)
    return f"{days}d {hours:02d}h"


_DAYS_RE = re.compile(r"-?\d+")


_INACTIVE_STATUSES = frozenset(
    {
        "FORMER_MEMBER",
        "NEVER_MEMBER",
        "ANONYMOUS",
        "FORMER",
        "INACTIVE",
        "CANCELLED",
        "CANCELED",
        "EXPIRED",
        "ON_HOLD",
        "HOLD",
        "PAUSED",
        "FREE",
    }
)


def parse_days_left(value: Any) -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value)
    match = _DAYS_RE.search(str(value))
    if not match:
        return None
    try:
        return int(match.group())
    except (TypeError, ValueError):
        return None


def account_is_expired(info: Optional[Mapping[str, Any]], *, threshold: int = 0) -> bool:
    if not isinstance(info, Mapping):
        return False
    days = parse_days_left(info.get("days_left"))
    return days is not None and days <= threshold


def invalid_reason(info: Optional[Mapping[str, Any]]) -> str:
    if not isinstance(info, Mapping) or not info:
        return "cookie unreadable or rejected by the service"
    if account_is_expired(info):
        days = parse_days_left(info.get("days_left"))
        return f"expired account ({days} day(s) left)"
    status = str(info.get("membership_status") or "").strip().upper()
    if status in _INACTIVE_STATUSES:
        return f"inactive membership ({status.lower()})"
    plan = str(info.get("plan") or "").strip()
    if plan in ("", "N/A", "None"):
        return "no active plan"
    return "account not usable"


@dataclass
class AccountVerdict:

    state: str
    info: Optional[Dict[str, Any]] = None
    reason: str = ""

    @property
    def is_valid(self) -> bool:
        return self.state == "valid"

    @property
    def is_unknown(self) -> bool:
        return self.state == "unknown"


class TextCache:

    def __init__(self, loader: Callable[[], str], *, ttl: float = 60.0) -> None:
        self._loader = loader
        self._ttl = max(0.0, float(ttl))
        self._lock = threading.RLock()
        self._value: Optional[str] = None
        self._loaded_at = 0.0

    def get(self, *, force: bool = False) -> str:
        with self._lock:
            fresh = (
                self._value is not None
                and (not self._ttl or (time.monotonic() - self._loaded_at) <= self._ttl)
            )
            if force or not fresh:
                try:
                    self._value = self._loader() or ""
                except Exception as exc:
                    log.warning("cache loader failed: %s", exc)
                    return self._value or ""
                self._loaded_at = time.monotonic()
            return self._value or ""

    def invalidate(self) -> None:
        with self._lock:
            self._value = None
            self._loaded_at = 0.0


class TextRegistry:

    def __init__(
        self,
        *,
        name: str,
        read_text: Callable[[], str],
        write_text: Callable[[str], bool],
        scope_field: Optional[str] = None,
        scope_value: str = "",
        ttl: float = 120.0,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        self.name = name
        self._read_text = read_text
        self._write_text = write_text
        self._scope_field = scope_field.lower() if scope_field else None
        self._scope_value = (scope_value or "").strip().lower()
        self._ttl = max(0.0, float(ttl))
        self.log = logger or log
        self._lock = threading.RLock()
        self._entries: Dict[int, Dict[str, str]] = {}
        self._comments: List[str] = []
        self._loaded = False
        self._loaded_at = 0.0


    @staticmethod
    def _parse(raw: str) -> Tuple[Dict[int, Dict[str, str]], List[str]]:
        entries: Dict[int, Dict[str, str]] = {}
        comments: List[str] = []
        for line in (raw or "").splitlines():
            if line.lstrip().startswith("#"):
                comments.append(line.rstrip())
                continue
            record_id, fields = parse_record(line)
            if record_id is None:
                continue
            entries[record_id] = fields
        return entries, comments

    def _stale(self) -> bool:
        if not self._loaded:
            return True
        return bool(self._ttl) and (time.monotonic() - self._loaded_at) > self._ttl

    def invalidate(self) -> None:
        with self._lock:
            self._loaded = False

    def entries(self, *, force: bool = False) -> Dict[int, Dict[str, str]]:
        with self._lock:
            if force or self._stale():
                try:
                    raw = self._read_text() or ""
                except Exception as exc:
                    self.log.warning("%s: read failed: %s", self.name, exc)
                    raw = ""
                self._entries, self._comments = self._parse(raw)
                self._loaded = True
                self._loaded_at = time.monotonic()
            return {rid: dict(fields) for rid, fields in self._entries.items()}

    def _in_scope(self, fields: Mapping[str, str]) -> bool:
        if not self._scope_field:
            return True
        scope = (fields.get(self._scope_field) or "all").strip().lower()
        return scope in _ALL_SCOPES or scope == self._scope_value

    def effective(self, *, force: bool = False) -> Dict[int, Dict[str, str]]:
        return {
            rid: fields
            for rid, fields in self.entries(force=force).items()
            if self._in_scope(fields)
        }

    def ids(self, *, force: bool = False) -> Set[int]:
        return set(self.effective(force=force).keys())

    def get(self, record_id: int) -> Optional[Dict[str, str]]:
        return self.effective().get(int(record_id))

    def contains(self, record_id: int) -> bool:
        return int(record_id) in self.effective()


    def _commit(self, entries: Dict[int, Dict[str, str]], comments: Sequence[str]) -> bool:
        lines: List[str] = list(comments)
        if lines and entries:
            lines.append("")
        lines.extend(build_record(rid, fields) for rid, fields in entries.items())
        text = "\n".join(lines) + ("\n" if lines else "")
        try:
            ok = bool(self._write_text(text))
        except Exception as exc:
            self.log.error("%s: write failed: %s", self.name, exc)
            return False
        if ok:
            self._entries = {rid: dict(f) for rid, f in entries.items()}
            self._loaded = True
            self._loaded_at = time.monotonic()
        return ok

    def add(self, record_id: int, /, *, overwrite: bool = False, **fields: Any) -> bool:
        record_id = int(record_id)
        with self._lock:
            entries = self.entries(force=True)
            if record_id in entries and not overwrite:
                return False
            merged = {} if record_id not in entries else dict(entries[record_id])
            for key, value in fields.items():
                if value is not None:
                    merged[str(key).lower()] = clean_field(value)
            entries[record_id] = merged
            return self._commit(entries, self._comments)

    def set(self, record_id: int, /, **fields: Any) -> bool:
        record_id = int(record_id)
        with self._lock:
            entries = self.entries(force=True)
            merged = dict(entries.get(record_id) or {})
            for key, value in fields.items():
                if value is None:
                    merged.pop(str(key).lower(), None)
                else:
                    merged[str(key).lower()] = clean_field(value)
            entries[record_id] = merged
            return self._commit(entries, self._comments)

    def update(self, record_id: int, /, **fields: Any) -> bool:
        record_id = int(record_id)
        with self._lock:
            entries = self.entries(force=True)
            if record_id not in entries:
                return False
            merged = dict(entries[record_id])
            changed = False
            for key, value in fields.items():
                key = str(key).lower()
                cleaned = clean_field(value)
                if merged.get(key) != cleaned:
                    merged[key] = cleaned
                    changed = True
            if not changed:
                return True
            entries[record_id] = merged
            return self._commit(entries, self._comments)

    def remove(self, record_id: int) -> bool:
        record_id = int(record_id)
        with self._lock:
            entries = self.entries(force=True)
            if record_id not in entries:
                return True
            entries.pop(record_id, None)
            return self._commit(entries, self._comments)


@dataclass
class BulkCheckStats:
    total: int = 0
    valid: int = 0
    invalid: int = 0
    expired: int = 0
    inactive: int = 0
    unknown: int = 0
    backup_success: int = 0
    backup_failed: int = 0
    deleted: int = 0
    delete_failed: int = 0
    duration: float = 0.0
    per_folder: Dict[str, int] = field(default_factory=dict)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "total": self.total,
            "valid": self.valid,
            "invalid": self.invalid,
            "expired": self.expired,
            "inactive": self.inactive,
            "unknown": self.unknown,
            "backup_success": self.backup_success,
            "backup_failed": self.backup_failed,
            "deleted": self.deleted,
            "delete_failed": self.delete_failed,
            "duration": round(self.duration, 2),
            "per_folder": dict(self.per_folder),
        }


async def run_bulk_check(
    *,
    files: Mapping[str, Sequence[Tuple[str, str]]],
    check: Callable[[str, str], Awaitable[Optional[Tuple[bool, Optional[Dict[str, Any]]]]]],
    on_invalid: Callable[
        [str, str, str, Optional[Dict[str, Any]], str], Awaitable[Tuple[bool, bool]]
    ],
    concurrency: int = 8,
    reconfirm: int = 1,
    progress: Optional[Callable[[int, int, float], Awaitable[None]]] = None,
    progress_every: int = 5,
    backup_concurrency: int = 1,
    logger: Optional[logging.Logger] = None,
) -> Dict[str, Any]:
    log_ = logger or log
    started = time.monotonic()

    stats = BulkCheckStats(total=sum(len(v) for v in files.values()))
    stats.per_folder = {str(folder): len(items) for folder, items in files.items()}
    if not stats.total:
        return stats.as_dict()

    semaphore = asyncio.Semaphore(max(1, int(concurrency)))
    backup_semaphore = asyncio.Semaphore(max(1, int(backup_concurrency)))
    stats_lock = asyncio.Lock()
    processed = 0

    async def _probe(filename: str, content: str) -> Optional[Tuple[bool, Optional[Dict[str, Any]]]]:
        try:
            return await check(filename, content)
        except Exception as exc:
            log_.warning("check raised for %s: %s", filename, exc)
            return None

    async def _worker(folder: str, filename: str, content: str) -> None:
        nonlocal processed

        async with semaphore:
            verdict = await _probe(filename, content)
            state: str
            info: Optional[Dict[str, Any]] = None
            reason = ""

            if verdict is None:
                state = "unknown"
            else:
                ok, info = verdict


                if account_is_expired(info):
                    state = "invalid"
                elif ok:
                    state = "valid"
                else:
                    state = "invalid"
                    for _ in range(max(0, int(reconfirm))):
                        again = await _probe(filename, content)
                        if again is None:
                            state = "unknown"
                            break
                        if again[0]:
                            state = "valid"
                            info = again[1]
                            break
                    if state == "invalid":
                        reason = invalid_reason(info)

            backup_ok = deleted = False
            if state == "invalid":
                if not reason:
                    reason = invalid_reason(info)
                async with backup_semaphore:
                    try:
                        backup_ok, deleted = await on_invalid(
                            folder, filename, content, info, reason
                        )
                    except Exception as exc:
                        log_.error("backup/delete failed for %s/%s: %s", folder, filename, exc)
                        backup_ok, deleted = False, False

            async with stats_lock:
                processed += 1
                snapshot = processed
                if state == "valid":
                    stats.valid += 1
                elif state == "unknown":
                    stats.unknown += 1
                else:
                    stats.invalid += 1
                    if account_is_expired(info):
                        stats.expired += 1
                    else:
                        stats.inactive += 1
                    if backup_ok:
                        stats.backup_success += 1
                        if deleted:
                            stats.deleted += 1
                        else:
                            stats.delete_failed += 1
                    else:
                        stats.backup_failed += 1
                elapsed = time.monotonic() - started

        if (
            progress is not None
            and (snapshot % max(1, int(progress_every)) == 0 or snapshot == stats.total)
        ):
            try:
                await progress(snapshot, stats.total, elapsed)
            except Exception:
                pass

    tasks = [
        asyncio.create_task(_worker(folder, filename, content))
        for folder, items in files.items()
        for filename, content in items
    ]
    if tasks:
        await asyncio.gather(*tasks)

    stats.duration = time.monotonic() - started
    return stats.as_dict()


def render_progress(processed: int, total: int, elapsed: float, *, width: int = 12) -> str:
    total = max(1, int(total))
    processed = max(0, min(int(processed), total))
    ratio = processed / total
    filled = int(round(ratio * width))
    bar = "█" * filled + "░" * (width - filled)
    percent = int(round(ratio * 100))
    if processed and elapsed > 0 and processed < total:
        remaining = (elapsed / processed) * (total - processed)
        eta = f" • ETA {humanize_seconds(remaining)}"
    elif processed >= total:
        eta = f" • {humanize_seconds(elapsed)}"
    else:
        eta = ""
    return f"🔄 `{bar}` **{percent}%** — {processed}/{total} files{eta}"


_TS_SUFFIXES = (" EGY", " UTC", " EET", " GMT")


def _usage_key(label: str) -> str:
    text = re.sub(r"[^A-Za-z ]+", " ", str(label or ""))
    return re.sub(r"\s+", " ", text).strip().lower()


def _parse_usage_timestamp(raw: str) -> Optional[datetime]:
    text = str(raw or "").strip()
    for suffix in _TS_SUFFIXES:
        if text.upper().endswith(suffix):
            text = text[: -len(suffix)].strip()
            break
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


@dataclass
class UsageRecord:

    timestamp: Optional[datetime] = None
    user: str = "N/A"
    display_name: str = "N/A"
    user_id: int = 0
    server: str = "DM"
    server_id: int = 0
    channel: str = "N/A"
    language: str = "N/A"
    device: str = "N/A"
    plan: str = "N/A"
    days_left: str = "N/A"
    files_used: str = "N/A"
    result: str = "N/A"
    status: str = "N/A"
    access: str = "Standard"
    folder: str = ""

    @property
    def success(self) -> bool:
        return status_is_success(self.status)

    @classmethod
    def from_line(cls, line: str) -> Optional["UsageRecord"]:
        text = (line or "").strip()
        if not text.startswith("["):
            return None
        head, sep, rest = text.partition("]")
        if not sep:
            return None
        record = cls(timestamp=_parse_usage_timestamp(head.lstrip("[")))

        fields: Dict[str, str] = {}
        for chunk in rest.split("|"):
            chunk = chunk.strip()
            if not chunk or ":" not in chunk:
                continue
            label, value = chunk.split(":", 1)
            key = _usage_key(label)
            if key:
                fields[key] = value.strip()

        user_raw = fields.get("user", "")
        match = re.match(r"^(?P<name>.*?)\s*\(Display:\s*(?P<display>.*?)\)\s*$", user_raw)
        if match:
            record.user = match.group("name").strip() or "N/A"
            record.display_name = match.group("display").strip() or record.user
        elif user_raw:
            record.user = record.display_name = user_raw

        try:
            record.user_id = int(fields.get("id", "0") or 0)
        except ValueError:
            record.user_id = 0

        server_raw = fields.get("server", "")
        match = re.match(r"^(?P<name>.*?)\s*\(ID:\s*(?P<sid>[^)]+)\)\s*$", server_raw)
        if match:
            record.server = match.group("name").strip() or "DM"
            try:
                record.server_id = int(match.group("sid").strip())
            except ValueError:
                record.server_id = 0
        elif server_raw:
            record.server = server_raw

        record.channel = fields.get("channel", "N/A").lstrip("#").strip() or "N/A"
        record.language = fields.get("language", "N/A") or "N/A"
        record.device = fields.get("device", "N/A") or "N/A"
        record.plan = fields.get("plan", "N/A") or "N/A"
        record.days_left = fields.get("days left", "N/A") or "N/A"
        record.files_used = fields.get("files used", "N/A") or "N/A"
        record.result = fields.get("result", "N/A") or "N/A"
        record.status = fields.get("status", "N/A") or "N/A"
        record.access = fields.get("access", "Standard") or "Standard"
        record.folder = fields.get("folder", "") or ""
        return record


def parse_usage_line(line: str) -> Optional[UsageRecord]:
    return UsageRecord.from_line(line)


def _format_ts(value: Any) -> str:
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    return str(value or "").strip() or datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def build_usage_line(
    *,
    timestamp: Any,
    user: Any,
    user_id: Any,
    server: Any = "DM",
    server_id: Any = 0,
    channel: Any = "N/A",
    status: Any = "N/A",
    result: Any = "N/A",
    plan: Any = "N/A",
    days_left: Any = "N/A",
    device: Any = "N/A",
    language: Any = "N/A",
    files_used: Any = "N/A",
    access: Any = "Standard",
    folder: Any = "",
    display_name: Any = None,
) -> str:
    display = display_name if display_name not in (None, "") else user
    safe_channel = str(channel or "N/A")
    if safe_channel.startswith("#"):
        safe_channel = safe_channel[1:]
    parts = [
        f"[{_format_ts(timestamp)} EGY]",
        f"👤 User: {clean_field(user, max_len=80)} (Display: {clean_field(display, max_len=80)})",
        f"🆔 ID: {clean_field(user_id, max_len=32)}",
        f"🎁 Plan: {clean_field(plan, max_len=48)}",
        f"⏸️ Days Left: {clean_field(days_left, max_len=16)}",
        f"💻 Device: {clean_field(device, max_len=16)}",
        f"🏠 Server: {clean_field(server, max_len=80)} (ID: {clean_field(server_id, max_len=32)})",
        f"💬 Channel: #{clean_field(safe_channel, max_len=80)}",
        f"🔎 Result: {clean_field(result, max_len=200)}",
    ]
    if str(access or "").strip():
        parts.append(f"👑 Access: {clean_field(access, max_len=32)}")
    parts.append(f"🌐 Language: {clean_field(language, max_len=32)}")
    parts.append(f"📄 Files Used: {clean_field(files_used, max_len=120)}")
    if str(folder or "").strip():
        parts.append(f"📁 Folder: {clean_field(folder, max_len=48)}")
    parts.append(f"📊 Status: {clean_field(status, max_len=64)}")
    return FIELD_SEP.join(parts) + "\n"


def status_is_success(status: Any) -> bool:
    text = str(status or "")
    return "✅" in text or "success" in text.lower()


def access_label(*, is_vip: bool = False, is_admin: bool = False, lang: str = "en") -> str:
    ar = lang == "ar"
    if is_vip:
        return "👑 VIP – غير محدود" if ar else "👑 VIP – unlimited"
    if is_admin:
        return "🛡️ مسؤول" if ar else "🛡️ Admin"
    return "👤 عادي" if ar else "👤 Standard"


def last_success_for_user(
    raw: str,
    user_id: int,
    *,
    tz: Optional[tzinfo] = None,
    skip_results: Sequence[str] = ("check", "info"),
) -> Optional[datetime]:
    try:
        wanted = int(user_id)
    except (TypeError, ValueError):
        return None
    needle = f"🆔 ID: {wanted}"
    latest: Optional[datetime] = None
    for line in (raw or "").splitlines():
        if needle not in line:
            continue
        record = parse_usage_line(line)
        if record is None or record.user_id != wanted or not record.success:
            continue
        result = record.result.lower()
        if any(marker in result for marker in skip_results):
            continue
        ts = record.timestamp
        if ts is None:
            continue
        if tz is not None:
            ts = ts.replace(tzinfo=tz) if ts.tzinfo is None else ts.astimezone(tz)
        if latest is None or ts > latest:
            latest = ts
    return latest


def cooldown_status(
    raw: str,
    user_id: int,
    hours: float,
    *,
    tz: Optional[tzinfo] = None,
    exempt: bool = False,
) -> Tuple[bool, float]:
    if exempt:
        return False, 0.0
    last = last_success_for_user(raw, user_id, tz=tz)
    if last is None:
        return False, 0.0
    now = datetime.now(tz) if tz is not None else datetime.now(timezone.utc)
    if last.tzinfo is None:
        last = last.replace(tzinfo=now.tzinfo)
    elif now.tzinfo is not None:
        last = last.astimezone(now.tzinfo)
    elapsed_hours = (now - last).total_seconds() / 3600.0
    if elapsed_hours < float(hours):
        return True, max(0.0, float(hours) - elapsed_hours)
    return False, 0.0


def _entry_ts(entry: Any, tz: Optional[tzinfo] = None) -> Optional[datetime]:
    value = getattr(entry, "timestamp", None)
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=tz or timezone.utc)
        return value.astimezone(tz) if tz else value
    return None


def _entry_status(entry: Any) -> str:
    return str(getattr(entry, "status", "") or "")


def _is_success(status: str) -> bool:
    return status_is_success(status)


def summarize_usage(
    entries: Iterable[Any],
    *,
    guild_id: Optional[int] = None,
    since: Optional[datetime] = None,
    top: int = 5,
    tz: Optional[tzinfo] = None,
) -> Dict[str, Any]:
    total = success = 0
    users: Dict[int, Dict[str, Any]] = {}
    servers: Dict[int, Dict[str, Any]] = {}
    by_day: Dict[str, int] = {}
    by_access: Dict[str, int] = {}

    for entry in entries:
        ts = _entry_ts(entry, tz)
        if ts is None:
            continue
        if since is not None:
            try:
                if ts < since:
                    continue
            except TypeError:
                continue

        entry_guild = int(getattr(entry, "server_id", 0) or 0)
        if guild_id is not None and entry_guild != int(guild_id):
            continue

        ok = _is_success(_entry_status(entry))
        total += 1
        success += 1 if ok else 0

        access = str(getattr(entry, "access", "") or "Standard").strip()
        by_access[access] = by_access.get(access, 0) + 1

        uid = int(getattr(entry, "user_id", 0) or 0)
        if uid:
            bucket = users.setdefault(
                uid,
                {
                    "user_id": uid,
                    "name": str(getattr(entry, "user", "") or uid),
                    "total": 0,
                    "success": 0,
                    "last": ts,
                },
            )
            bucket["total"] += 1
            bucket["success"] += 1 if ok else 0
            if ts > bucket["last"]:
                bucket["last"] = ts

        if entry_guild:
            bucket = servers.setdefault(
                entry_guild,
                {
                    "server_id": entry_guild,
                    "name": str(getattr(entry, "server", "") or entry_guild),
                    "total": 0,
                    "success": 0,
                    "users": set(),
                },
            )
            bucket["total"] += 1
            bucket["success"] += 1 if ok else 0
            if uid:
                bucket["users"].add(uid)

        try:
            day = ts.date().isoformat()
        except Exception:
            day = "unknown"
        by_day[day] = by_day.get(day, 0) + 1

    top_users = sorted(
        users.values(), key=lambda item: (item["total"], item["last"]), reverse=True
    )[: max(1, int(top))]
    top_servers = sorted(
        servers.values(), key=lambda item: item["total"], reverse=True
    )[: max(1, int(top))]

    return {
        "total": total,
        "success": success,
        "failure": total - success,
        "success_rate": round((success / total) * 100, 1) if total else 0.0,
        "unique_users": len(users),
        "unique_servers": len(servers),
        "by_day": dict(sorted(by_day.items())),
        "by_access": dict(sorted(by_access.items(), key=lambda kv: kv[1], reverse=True)),
        "top_users": [
            {k: v for k, v in user.items() if k != "last"} | {"last": user["last"]}
            for user in top_users
        ],
        "top_servers": [
            {**{k: v for k, v in server.items() if k != "users"}, "users": len(server["users"])}
            for server in top_servers
        ],
    }


def format_summary_lines(
    summary: Mapping[str, Any], *, limit: int = 7, lang: str = "en"
) -> List[str]:
    ar = lang == "ar"
    lines = [
        f"📨 **{'الطلبات' if ar else 'Requests'}:** {summary.get('total', 0)}",
        f"✅ **{'الناجحة' if ar else 'Success'}:** {summary.get('success', 0)} "
        f"({summary.get('success_rate', 0)}%)",
        f"❌ **{'الفاشلة' if ar else 'Failed'}:** {summary.get('failure', 0)}",
        f"👥 **{'المستخدمون' if ar else 'Unique users'}:** {summary.get('unique_users', 0)}",
        f"🏠 **{'السيرفرات' if ar else 'Servers'}:** {summary.get('unique_servers', 0)}",
    ]
    by_day = summary.get("by_day") or {}
    if by_day:
        recent = list(by_day.items())[-limit:]
        lines.append(
            f"📅 **{'يومياً' if ar else 'Daily'}:** "
            + " · ".join(f"{day[5:]}={count}" for day, count in recent)
        )
    return lines
