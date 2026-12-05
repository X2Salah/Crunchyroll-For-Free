from __future__ import annotations

import asyncio
import threading
from datetime import datetime, timedelta, timezone

import pytest

import botcore


def test_parse_record_handles_extra_fields_and_spaces():
    record_id, fields = botcore.parse_record(
        "  123456789012345678 | username=someone | reason=bot rule | banned_at=2026-01-02 03:04:05"
    )
    assert record_id == 123456789012345678
    assert fields["username"] == "someone"
    assert fields["reason"] == "bot rule"
    assert fields["banned_at"] == "2026-01-02 03:04:05"


def test_parse_record_ignores_comments_and_junk():
    assert botcore.parse_record("# comment") == (None, {})
    assert botcore.parse_record("") == (None, {})
    assert botcore.parse_record("not-an-id | a=1") == (None, {})


def test_build_record_sanitises_separator_and_newlines():
    line = botcore.build_record(42, {"reason": "a|b\nc", "note": None})
    assert line.startswith("42 | ")
    assert "|" not in line.split("|", 1)[1].replace(" | ", "")
    assert "\n" not in line
    assert "reason=a/b c" in line
    assert "note=" not in line


def test_round_trip():
    line = botcore.build_record(7, {"username": "x", "attempts": 2})
    assert botcore.parse_record(line) == (7, {"username": "x", "attempts": "2"})


@pytest.mark.parametrize(
    "value,expected",
    [("0", 0), ("5", 5), ("N/A", None), (None, None), ("", None), ("12 days", 12), (-3, -3)],
)
def test_parse_days_left(value, expected):
    assert botcore.parse_days_left(value) == expected


def test_zero_day_account_is_expired_and_invalid():
    info = {"days_left": "0", "plan": "Premium", "membership_status": "CURRENT_MEMBER"}
    assert botcore.account_is_expired(info)
    assert "expired" in botcore.invalid_reason(info)


def test_active_account_is_not_expired():
    info = {"days_left": "17", "plan": "Premium", "membership_status": "CURRENT_MEMBER"}
    assert not botcore.account_is_expired(info)
    assert not botcore.account_is_expired(None)
    assert not botcore.account_is_expired({"days_left": "N/A"})


def test_inactive_reason_mentions_status():
    info = {"days_left": "N/A", "plan": "N/A", "membership_status": "FORMER_MEMBER"}
    assert "former_member" in botcore.invalid_reason(info)


def test_text_cache_avoids_repeated_reads():
    calls = []

    def loader():
        calls.append(1)
        return f"payload-{len(calls)}"

    cache = botcore.TextCache(loader, ttl=60)
    assert cache.get() == "payload-1"
    assert cache.get() == "payload-1"
    assert len(calls) == 1
    assert cache.get(force=True) == "payload-2"
    cache.invalidate()
    assert cache.get() == "payload-3"


class _FakeFile:
    def __init__(self, text: str = "") -> None:
        self.text = text
        self.writes = 0

    def read(self) -> str:
        return self.text

    def write(self, text: str) -> bool:
        self.writes += 1
        self.text = text
        return True


def _registry(fake: _FakeFile, **kwargs) -> botcore.TextRegistry:
    return botcore.TextRegistry(
        name="test",
        read_text=fake.read,
        write_text=fake.write,
        ttl=0,
        **kwargs,
    )


def test_registry_add_contains_remove():
    fake = _FakeFile("# header\n\n1 | username=a\n")
    registry = _registry(fake)

    assert registry.contains(1)
    assert not registry.contains(2)

    assert registry.add(2, username="b", reason="spam")
    assert registry.contains(2)
    assert "# header" in fake.text
    assert "2 | username=b | reason=spam" in fake.text


    before = fake.text
    assert registry.add(2, username="ignored") is False
    assert fake.text == before
    assert registry.add(2, overwrite=True, username="c")
    assert registry.get(2)["username"] == "c"

    assert registry.remove(2)
    assert not registry.contains(2)
    assert registry.remove(2) is True


def test_registry_scope_filters_other_bots():
    fake = _FakeFile(
        "1 | service=all\n2 | service=netflix\n3 | service=claude\n4 |\n"
    )
    netflix = _registry(fake, scope_field="service", scope_value="netflix")
    assert netflix.ids() == {1, 2, 4}
    claude = _registry(fake, scope_field="service", scope_value="claude")
    assert claude.ids() == {1, 3, 4}


def test_registry_update_preserves_unrelated_fields():
    fake = _FakeFile("9 | username=z | attempts=0 | banned_at=then\n")
    registry = _registry(fake)
    assert registry.update(9, attempts=4)
    fields = registry.get(9)
    assert fields["attempts"] == "4"
    assert fields["username"] == "z"
    assert fields["banned_at"] == "then"
    assert registry.update(404, attempts=1) is False


def test_registry_concurrent_adds_do_not_lose_records():
    fake = _FakeFile("")
    registry = botcore.TextRegistry(
        name="concurrent",
        read_text=fake.read,
        write_text=fake.write,
        ttl=0,
    )

    def worker(start: int) -> None:
        for offset in range(10):
            registry.add(start + offset, username=f"u{start + offset}")

    threads = [threading.Thread(target=worker, args=(base,)) for base in (100, 200, 300)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(registry.ids()) == 30


def _run(coro):
    return asyncio.run(coro)


def test_bulk_check_handles_valid_invalid_unknown_and_expired():
    files = {
        "Premium": [("1.txt", "good"), ("2.txt", "bad"), ("3.txt", "flaky"), ("4.txt", "zero")],
        "Basic": [("5.txt", "good")],
    }

    async def check(filename, content):
        return {
            "1.txt": (True, {"days_left": "20", "plan": "Premium"}),
            "2.txt": (False, {"days_left": "N/A", "membership_status": "FORMER_MEMBER"}),
            "3.txt": None,
            "4.txt": (True, {"days_left": "0", "plan": "Premium"}),
            "5.txt": (True, {"days_left": "9", "plan": "Basic"}),
        }[filename]

    handled = []

    async def on_invalid(folder, filename, content, info, reason):
        handled.append((folder, filename, reason))
        return True, True

    stats = _run(
        botcore.run_bulk_check(
            files=files,
            check=check,
            on_invalid=on_invalid,
            concurrency=4,
            reconfirm=1,
        )
    )

    assert stats["total"] == 5
    assert stats["valid"] == 2
    assert stats["unknown"] == 1
    assert stats["invalid"] == 2
    assert stats["expired"] == 1
    assert stats["inactive"] == 1
    assert stats["backup_success"] == 2
    assert stats["deleted"] == 2
    assert stats["per_folder"] == {"Premium": 4, "Basic": 1}
    assert {name for _, name, _ in handled} == {"2.txt", "4.txt"}
    assert any("expired" in reason for _, name, reason in handled if name == "4.txt")


def test_bulk_check_reconfirms_before_deleting():
    files = {"Free": [("1.txt", "x")]}
    calls = {"n": 0}

    async def check(filename, content):
        calls["n"] += 1
        if calls["n"] == 1:
            return False, {"days_left": "N/A"}
        return True, {"days_left": "3"}

    async def on_invalid(*args, **kwargs):
        raise AssertionError("must not invalidate a cookie that passes on recheck")

    stats = _run(
        botcore.run_bulk_check(
            files=files, check=check, on_invalid=on_invalid, concurrency=1, reconfirm=1
        )
    )
    assert stats["valid"] == 1
    assert stats["invalid"] == 0
    assert calls["n"] == 2


def test_bulk_check_unknown_never_deletes():
    files = {"Free": [("1.txt", "x")]}

    async def check(filename, content):
        return None

    async def on_invalid(*args, **kwargs):
        raise AssertionError("unknown verdicts must keep the file")

    stats = _run(
        botcore.run_bulk_check(
            files=files, check=check, on_invalid=on_invalid, concurrency=2, reconfirm=2
        )
    )
    assert stats["unknown"] == 1
    assert stats["invalid"] == 0
    assert stats["backup_failed"] == 0


def test_bulk_check_progress_and_empty_input():
    async def check(filename, content):
        return True, {}

    async def on_invalid(*args, **kwargs):
        return True, True

    seen = []

    async def progress(processed, total, elapsed):
        seen.append((processed, total))

    stats = _run(
        botcore.run_bulk_check(
            files={"Empty": []},
            check=check,
            on_invalid=on_invalid,
            progress=progress,
        )
    )
    assert stats["total"] == 0
    assert seen == []


class _Entry:
    def __init__(self, ts, user_id, status, server_id=1, user="u", server="s"):
        self.timestamp = ts
        self.user_id = user_id
        self.status = status
        self.server_id = server_id
        self.user = user
        self.server = server


def test_summarize_usage_counts_and_filters():
    now = datetime.now(timezone.utc)
    entries = [
        _Entry(now, 1, "✅ Success"),
        _Entry(now, 1, "✅ Success"),
        _Entry(now - timedelta(hours=2), 2, "❌ Failure"),
        _Entry(now - timedelta(days=10), 3, "✅ Success"),
        _Entry(now - timedelta(hours=1), 4, "Error", server_id=2),
    ]

    summary = botcore.summarize_usage(entries, since=now - timedelta(days=1))
    assert summary["total"] == 4
    assert summary["success"] == 2
    assert summary["failure"] == 2
    assert summary["unique_users"] == 3
    assert summary["unique_servers"] == 2
    assert summary["top_users"][0]["user_id"] == 1

    server_two = botcore.summarize_usage(entries, guild_id=2)
    assert server_two["total"] == 1
    assert server_two["unique_users"] == 1


def test_summarize_empty():
    summary = botcore.summarize_usage([])
    assert summary["total"] == 0
    assert summary["success_rate"] == 0.0
    assert summary["by_day"] == {}


def test_humanize_seconds():
    assert botcore.humanize_seconds(0) == "0s"
    assert botcore.humanize_seconds(90) == "1m 30s"
    assert botcore.humanize_seconds(3725) == "1h 02m"
    assert botcore.humanize_seconds(None) == "0s"


def test_render_progress_contains_percentage():
    line = botcore.render_progress(5, 10, 12.0)
    assert "50%" in line and "5/10" in line


def test_usage_line_round_trip():
    line = botcore.build_usage_line(
        timestamp="2026-12-04 21:03:11",
        user="someone",
        display_name="Some One",
        user_id=123456789012345678,
        server="My Server",
        server_id=987654321098765432,
        channel="netflix",
        status="✅ Success",
        result="Link generated",
        plan="Premium",
        days_left="17",
        device="PC",
        language="English 🇬🇧",
        files_used="12.txt",
        access="👑 VIP – unlimited",
        folder="uhd",
    )
    record = botcore.parse_usage_line(line)
    assert record is not None
    assert record.user == "someone"
    assert record.display_name == "Some One"
    assert record.user_id == 123456789012345678
    assert record.server == "My Server"
    assert record.server_id == 987654321098765432
    assert record.channel == "netflix"
    assert record.plan == "Premium"
    assert record.days_left == "17"
    assert record.status == "✅ Success"
    assert record.result == "Link generated"
    assert record.access.startswith("👑")
    assert record.folder == "uhd"
    assert record.success


def test_legacy_usage_line_without_access_or_days_left_parses():

    line = (
        "[2026-07-16 21:00:25 EGY] 👤 User: luffy.dmonkey (Display: YHWACH) | "
        "🆔 ID: 1462849015736434900 | 🎁 Plan: Ultimate Fan | 💻 Device: Phone | "
        "🏠 Server: For Free (ID: 1502435995101167616) | 💬 Channel: #crunchy | "
        "🔎 Result: Cookie generated | 🌐 Language: Arabic 🇸🇦 | "
        "📄 Files Used: (1).txt | 📊 Status: ✅ Success"
    )
    record = botcore.parse_usage_line(line)
    assert record is not None
    assert record.user_id == 1462849015736434900
    assert record.days_left == "N/A"
    assert record.access == "Standard"
    assert record.server_id == 1502435995101167616
    assert record.timestamp == datetime(2026, 7, 16, 21, 0, 25)


def test_dm_usage_line_parses():
    line = (
        "[2026-07-16 21:00:25 EGY] 👤 User: u (Display: U) | 🆔 ID: 5 | "
        "🎁 Plan: N/A | ⏸️ Days Left: N/A | 💻 Device: PC | 🏠 Server: DM (ID: 0) | "
        "💬 Channel: #N/A | 🔎 Result: x | 🌐 Language: English 🇬🇧 | "
        "📄 Files Used: N/A | 📊 Status: ❌ Failure"
    )
    record = botcore.parse_usage_line(line)
    assert record is not None
    assert record.server == "DM"
    assert record.server_id == 0
    assert not record.success


def test_usage_line_sanitises_pipes():
    line = botcore.build_usage_line(
        timestamp="2026-01-01 00:00:00",
        user="u",
        user_id=1,
        server="S",
        server_id=2,
        status="✅ Success",
        result="a | b | c",
    )
    record = botcore.parse_usage_line(line)
    assert record is not None
    assert record.status == "✅ Success"
    assert record.result == "a / b / c"


def test_status_and_access_helpers():
    assert botcore.status_is_success("✅ Success")
    assert botcore.status_is_success("success")
    assert not botcore.status_is_success("❌ Failure")
    assert "VIP" in botcore.access_label(is_vip=True)
    assert "Admin" in botcore.access_label(is_admin=True)
    assert "Standard" in botcore.access_label()


def test_last_success_ignores_cookie_checks_for_cooldown():
    lines = [
        botcore.build_usage_line(
            timestamp="2026-12-04 10:00:00", user="u", user_id=7,
            server="s", server_id=1, status="✅ Success",
            result="Cookie check passed", access="👤 Standard",
        ),
        botcore.build_usage_line(
            timestamp="2026-12-04 09:00:00", user="u", user_id=7,
            server="s", server_id=1, status="✅ Success",
            result="Link generated", access="👤 Standard",
        ),
    ]
    raw = "".join(lines)
    last = botcore.last_success_for_user(raw, 7)
    assert last == datetime(2026, 12, 4, 9, 0, 0)


def test_cooldown_status_respects_exemption():
    on_cooldown, remaining = botcore.cooldown_status("", 1, 24, exempt=True)
    assert on_cooldown is False and remaining == 0.0


def test_bulk_check_calls_check_with_filename_first():
    seen = []

    async def check(filename, content):
        seen.append((filename, content))
        return True, {"days_left": "5"}

    async def on_invalid(*args, **kwargs):
        raise AssertionError("valid file must not be invalidated")

    stats = _run(
        botcore.run_bulk_check(
            files={"Premium": [("a.txt", "COOKIE-BODY")]},
            check=check,
            on_invalid=on_invalid,
            concurrency=1,
        )
    )
    assert seen == [("a.txt", "COOKIE-BODY")]
    assert stats["valid"] == 1


def test_bulk_check_counts_expired_separately_from_inactive():
    files = {"Premium": [("zero.txt", "zero")]}

    async def check(filename, content):
        return True, {"days_left": "0", "plan": "Premium"}

    async def on_invalid(folder, filename, content, info, reason):
        assert "expired" in reason
        return True, True

    stats = _run(
        botcore.run_bulk_check(
            files=files, check=check, on_invalid=on_invalid, concurrency=1, reconfirm=0
        )
    )
    assert stats["expired"] == 1
    assert stats["inactive"] == 0
    assert stats["invalid"] == 1

