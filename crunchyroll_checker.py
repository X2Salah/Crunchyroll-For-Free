"""
Crunchyroll cookie checker — Cloudflare-resistant edition.

Why the old checker reported healthy cookies as dead
----------------------------------------------------
1. It talked to Crunchyroll with plain ``requests``. The Python TLS/JA3
   fingerprint is instantly fingerprinted by Cloudflare, which answers with a
   managed challenge (HTML + 403) instead of forwarding the call to the API.
   The checker then reported "invalid cookie" for a perfectly good session.
2. ``extract_crunchyroll_enhanced_entries`` ran *first* and its ``etp_rt``
   pattern only accepted a bare UUID. Real ``etp_rt`` values look like
   ``v4|<hex>.<hex>`` or long opaque tokens, so the pattern missed and the
   "grab any UUID in the file" fallback happily returned the ``device_id``
   UUID as the ``etp_rt``. The token endpoint then replied ``invalid_grant``.

What this module does instead
-----------------------------
* Uses ``curl_cffi`` with browser impersonation (Chrome TLS + HTTP/2) so
  Cloudflare accepts the request. Falls back to ``requests`` only if
  ``curl_cffi`` is not installed.
* Parses cookies with a strict, ordered pipeline (Netscape → JSON →
  ``Cookie:`` header → fuzzy) and never invents an ``etp_rt`` value that
  belongs to another cookie.
* Separates *"cookie is invalid"* from *"we were blocked / rate limited"*.
  Blocked checks raise ``CloudflareBlockedError`` so the bot keeps the file
  instead of deleting a valid cookie.

Public API is unchanged: ``check_cookie_file``, ``check_cookie_content`` and
``quick_check_cookie_content`` keep their original signatures.
"""

import os
import re
import json
import base64
import time
import uuid
import logging
from datetime import datetime
from collections import OrderedDict
from typing import Optional, Dict, Any, Tuple, List

import requests
import pytz

try:  # pragma: no cover - optional dependency
    from curl_cffi import requests as cffi_requests

    HAS_CURL_CFFI = True
except Exception:  # pragma: no cover
    cffi_requests = None
    HAS_CURL_CFFI = False

try:
    from urllib3.exceptions import InsecureRequestWarning

    requests.packages.urllib3.disable_warnings(category=InsecureRequestWarning)
except Exception:  # pragma: no cover
    pass


log = logging.getLogger("crunchyroll_checker")

# ─── Endpoints / constants ─────────────────────────────────────────────
LOGIN_URL = "https://beta-api.crunchyroll.com/auth/v1/token"
CLIENT_ID = "y2arvjb0h0rgvtizlovy"
CLIENT_SECRET = "JVLvwdIpXvxU-qIBvT1M8oQTr1qlQJX2"
AUTH_BASIC = "Basic bm9haWhkZXZtXzZpeWcwYThsMHE6"

ME_URLS = (
    "https://www.crunchyroll.com/accounts/v1/me",
    "https://beta-api.crunchyroll.com/accounts/v1/me",
)
SUBSCRIPTION_URL_TEMPLATE = "https://www.crunchyroll.com/subs/v4/accounts/{account_id}/subscriptions"

ETP_ANONYMOUS_ID = "4c5fa964-9cda-4893-af0b-f514ada8250a"
DEFAULT_ETP_ANONYMOUS_ID = ETP_ANONYMOUS_ID
DEVICE_ID = "0ea0d167-3c2e-4aa1-874c-cb876bde12da"
DEFAULT_DEVICE_ID = DEVICE_ID

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36"
)

# Impersonation profiles tried in order. ``chrome`` is an alias that always
# maps to the newest supported Chrome build in the installed curl_cffi.
IMPERSONATE_TARGETS = ("chrome", "chrome136", "chrome131", "safari184")

LOGIN_REQUIRED_CR_COOKIES = ("etp_rt",)
OPTIONAL_CR_COOKIES = (
    "cf_clearance", "device_id", "session_id", "cr_exp", "c_locale",
    "ajs_anonymous_id", "OptanonConsent", "OptanonAlertBoxClosed",
)
ALL_CR_COOKIE_NAMES = set(LOGIN_REQUIRED_CR_COOKIES + OPTIONAL_CR_COOKIES)
CANONICAL_CR_COOKIE_NAMES = {name.lower(): name for name in ALL_CR_COOKIE_NAMES}

# Cloudflare-managed cookies are bound to the client IP / user agent that
# created them. Replaying them from a server usually makes things worse, so
# they are dropped unless explicitly requested.
DEFAULT_DROP_COOKIES = {"__cf_bm", "__cflb", "_cfuvid", "cf_ob_info", "cf_use_ob"}

CR_SEND_CF_CLEARANCE = os.environ.get("CR_SEND_CF_CLEARANCE", "0").strip() == "1"
CHECKER_PROXY = os.environ.get("CHECKER_PROXY", "").strip() or None
CHECKER_VERIFY = os.environ.get("CHECKER_VERIFY", "1").strip() != "0"
CHECKER_RETRIES = max(0, int(os.environ.get("CHECKER_RETRIES", "1") or 0))
CHECKER_TIMEOUT = int(os.environ.get("CHECKER_TIMEOUT", "12") or 12)
MAX_BUNDLES_CHECKED = max(1, int(os.environ.get("CHECKER_MAX_BUNDLES", "3") or 3))

# Total wall-clock budget per checked cookie. The bot wraps each call in
# asyncio.wait_for(QUICK_CHECK_TIMEOUT=20s / SCRIPT_TIMEOUT=60s), so staying
# under those numbers is what keeps the check "unknown" instead of "timed out".
CHECKER_QUICK_BUDGET = float(os.environ.get("CHECKER_QUICK_BUDGET", "16") or 16)
CHECKER_FULL_BUDGET = float(os.environ.get("CHECKER_FULL_BUDGET", "45") or 45)

BLOCK_BACKOFF_SECONDS = (0.6, 1.4, 2.8)

COUNTRY_MAP = {
    "AF": "Afghanistan", "AL": "Albania", "DZ": "Algeria", "AD": "Andorra",
    "AO": "Angola", "AR": "Argentina", "AM": "Armenia", "AU": "Australia",
    "AT": "Austria", "AZ": "Azerbaijan", "BS": "Bahamas", "BH": "Bahrain",
    "BD": "Bangladesh", "BB": "Barbados", "BY": "Belarus", "BE": "Belgium",
    "BZ": "Belize", "BJ": "Benin", "BT": "Bhutan", "BO": "Bolivia",
    "BA": "Bosnia and Herzegovina", "BW": "Botswana", "BR": "Brazil",
    "BN": "Brunei", "BG": "Bulgaria", "BF": "Burkina Faso", "BI": "Burundi",
    "KH": "Cambodia", "CM": "Cameroon", "CA": "Canada", "CV": "Cape Verde",
    "KY": "Cayman Islands", "CF": "Central African Republic", "TD": "Chad",
    "CL": "Chile", "CN": "China", "CO": "Colombia", "KM": "Comoros",
    "CG": "Congo", "CD": "Democratic Republic of the Congo", "CR": "Costa Rica",
    "CI": "Ivory Coast", "HR": "Croatia", "CU": "Cuba", "CY": "Cyprus",
    "CZ": "Czech Republic", "DK": "Denmark", "DJ": "Djibouti", "DM": "Dominica",
    "DO": "Dominican Republic", "EC": "Ecuador", "EG": "Egypt", "SV": "El Salvador",
    "GQ": "Equatorial Guinea", "ER": "Eritrea", "EE": "Estonia", "SZ": "Eswatini",
    "ET": "Ethiopia", "FJ": "Fiji", "FI": "Finland", "FR": "France",
    "GA": "Gabon", "GM": "Gambia", "GE": "Georgia", "DE": "Germany",
    "GH": "Ghana", "GR": "Greece", "GD": "Grenada", "GT": "Guatemala",
    "GN": "Guinea", "GW": "Guinea-Bissau", "GY": "Guyana", "HT": "Haiti",
    "HN": "Honduras", "HU": "Hungary", "IS": "Iceland", "IN": "India",
    "ID": "Indonesia", "IR": "Iran", "IQ": "Iraq", "IE": "Ireland",
    "IL": "Israel", "IT": "Italy", "JM": "Jamaica", "JP": "Japan",
    "JO": "Jordan", "KZ": "Kazakhstan", "KE": "Kenya", "KI": "Kiribati",
    "KP": "North Korea", "KR": "South Korea", "KW": "Kuwait", "KG": "Kyrgyzstan",
    "LA": "Laos", "LV": "Latvia", "LB": "Lebanon", "LS": "Lesotho",
    "LR": "Liberia", "LY": "Libya", "LI": "Liechtenstein", "LT": "Lithuania",
    "LU": "Luxembourg", "MO": "Macau", "MK": "North Macedonia", "MG": "Madagascar",
    "MW": "Malawi", "MY": "Malaysia", "MV": "Maldives", "ML": "Mali",
    "MT": "Malta", "MH": "Marshall Islands", "MQ": "Martinique", "MR": "Mauritania",
    "MU": "Mauritius", "YT": "Mayotte", "MX": "Mexico", "FM": "Micronesia",
    "MD": "Moldova", "MC": "Monaco", "MN": "Mongolia", "ME": "Montenegro",
    "MS": "Montserrat", "MA": "Morocco", "MZ": "Mozambique", "MM": "Myanmar",
    "NA": "Namibia", "NR": "Nauru", "NP": "Nepal", "NL": "Netherlands",
    "NZ": "New Zealand", "NI": "Nicaragua", "NE": "Niger", "NG": "Nigeria",
    "NO": "Norway", "OM": "Oman", "PK": "Pakistan", "PW": "Palau",
    "PA": "Panama", "PG": "Papua New Guinea", "PY": "Paraguay", "PE": "Peru",
    "PH": "Philippines", "PL": "Poland", "PT": "Portugal", "PR": "Puerto Rico",
    "QA": "Qatar", "RO": "Romania", "RU": "Russia", "RW": "Rwanda",
    "RE": "Réunion", "ST": "São Tomé and Príncipe", "SA": "Saudi Arabia",
    "SN": "Senegal", "RS": "Serbia", "SC": "Seychelles", "SL": "Sierra Leone",
    "SG": "Singapore", "SK": "Slovakia", "SI": "Slovenia", "SB": "Solomon Islands",
    "SO": "Somalia", "ZA": "South Africa", "SS": "South Sudan", "ES": "Spain",
    "LK": "Sri Lanka", "SD": "Sudan", "SR": "Suriname", "SJ": "Svalbard and Jan Mayen",
    "SE": "Sweden", "CH": "Switzerland", "SY": "Syria", "TW": "Taiwan",
    "TJ": "Tajikistan", "TZ": "Tanzania", "TH": "Thailand", "TL": "Timor-Leste",
    "TG": "Togo", "TK": "Tokelau", "TO": "Tonga", "TT": "Trinidad and Tobago",
    "TN": "Tunisia", "TR": "Turkey", "TM": "Turkmenistan", "TC": "Turks and Caicos Islands",
    "TV": "Tuvalu", "UG": "Uganda", "UA": "Ukraine", "AE": "United Arab Emirates",
    "GB": "United Kingdom", "US": "United States", "UY": "Uruguay",
    "UZ": "Uzbekistan", "VU": "Vanuatu", "VE": "Venezuela", "VN": "Vietnam",
    "WF": "Wallis and Futuna", "EH": "Western Sahara", "YE": "Yemen",
    "ZM": "Zambia", "ZW": "Zimbabwe",
}


def get_country_name(code: str) -> str:
    return COUNTRY_MAP.get(code, code or "Unknown")


def format_display_date(value) -> str:
    if not value:
        return ""
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt.strftime("%B %d, %Y")
    except Exception:
        return str(value)


def format_member_since(value) -> str:
    if not value:
        return ""
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt.strftime("%B %Y")
    except Exception:
        return str(value)


def compute_days_left(expiry_date_str: Optional[str]) -> Optional[int]:
    if not expiry_date_str:
        return None
    expiry_str = str(expiry_date_str).strip()
    if not expiry_str:
        return None
    now = datetime.now(pytz.UTC)
    for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S.%f%z"):
        try:
            renewal_date = datetime.strptime(expiry_str.replace("Z", "+00:00"), fmt)
            return max(0, (renewal_date - now).days)
        except Exception:
            pass
    try:
        dt = datetime.fromisoformat(expiry_str.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=pytz.UTC)
        return max(0, (dt - now).days)
    except Exception:
        pass
    try:
        dt = datetime.strptime(expiry_str[:10], "%Y-%m-%d").replace(tzinfo=pytz.UTC)
        return max(0, (dt - now).days)
    except Exception:
        return None


# ─── Errors ────────────────────────────────────────────────────────────
class CrunchyrollCheckError(RuntimeError):
    """Base class for "we could not finish the check" conditions.

    These are deliberately *not* "the cookie is invalid". Callers must keep
    the cookie file when this family of errors is raised.
    """


class CloudflareBlockedError(CrunchyrollCheckError):
    """Cloudflare challenged or rate-limited us (403/429/challenge page)."""


class NetworkError(CrunchyrollCheckError):
    """Transport level failure (DNS, TLS, timeout, reset...)."""


class UpstreamError(CrunchyrollCheckError):
    """Crunchyroll returned 5xx / an unexpected payload."""


# ─── Extraction Helpers ────────────────────────────────────────────────
def split_netscape_cookie_columns(line: str) -> List[str]:
    stripped = line.strip()
    if not stripped:
        return []
    if stripped.startswith("#") and not stripped.startswith("#HttpOnly_"):
        return []
    if stripped.startswith("#HttpOnly_"):
        stripped = stripped[len("#HttpOnly_"):]
    if not stripped:
        return []
    parts = stripped.split("\t")
    if len(parts) >= 7:
        return parts[:6] + ["\t".join(parts[6:])]
    parts = re.split(r"\s+", stripped, maxsplit=6)
    return parts if len(parts) >= 7 else []


def is_netscape_cookie_line(line: str) -> bool:
    parts = split_netscape_cookie_columns(line)
    if len(parts) < 7:
        return False
    if parts[1].upper() not in ("TRUE", "FALSE"):
        return False
    if parts[3].upper() not in ("TRUE", "FALSE"):
        return False
    return bool(re.match(r"^-?\d+(?:\.\d+)?$", parts[4].strip()))


def canonicalize_cr_cookie_name(name: str) -> str:
    normalized = str(name or "").strip()
    return CANONICAL_CR_COOKIE_NAMES.get(normalized.lower(), normalized)


def is_crunchyroll_domain(domain: str) -> bool:
    normalized = str(domain or "").strip()
    if normalized.startswith("#HttpOnly_"):
        normalized = normalized[len("#HttpOnly_"):]
    return "crunchyroll.com" in normalized.lower()


def is_crunchyroll_cookie_entry(domain: str, name: str) -> bool:
    return is_crunchyroll_domain(domain) or canonicalize_cr_cookie_name(name) in ALL_CR_COOKIE_NAMES


def build_netscape_cookie_entry(domain, tail_match, path, secure, expires, name, value, position):
    normalized_expires = str(expires or 0).strip()
    if re.fullmatch(r"-?\d+\.\d+", normalized_expires):
        try:
            normalized_expires = str(int(float(normalized_expires)))
        except Exception:
            pass
    return {
        "domain": str(domain or "").replace("#HttpOnly_", "", 1),
        "tail_match": "TRUE" if str(tail_match).upper() == "TRUE" else "FALSE",
        "path": str(path or "/"),
        "secure": "TRUE" if str(secure).upper() == "TRUE" else "FALSE",
        "expires": normalized_expires or "0",
        "name": canonicalize_cr_cookie_name(name),
        "value": str(value or ""),
        "position": position,
    }


def extract_crunchyroll_netscape_entries(raw_text: str) -> List[dict]:
    entries = []
    for index, line in enumerate(raw_text.splitlines()):
        if not is_netscape_cookie_line(line):
            continue
        parts = split_netscape_cookie_columns(line)
        if len(parts) < 7:
            continue
        domain, name = parts[0], canonicalize_cr_cookie_name(parts[5])
        if not is_crunchyroll_cookie_entry(domain, name):
            continue
        entries.append(build_netscape_cookie_entry(
            domain, parts[1], parts[2], parts[3], parts[4], name, parts[6], index,
        ))
    return entries


def extract_crunchyroll_json_entries(content: str) -> List[dict]:
    try:
        data = json.loads(content)
    except Exception:
        return []
    if isinstance(data, dict):
        if isinstance(data.get("cookies"), list):
            data = data["cookies"]
        elif isinstance(data.get("items"), list):
            data = data["items"]
        else:
            data = [data]
    if not isinstance(data, list):
        return []
    entries = []
    for index, cookie in enumerate(data):
        if not isinstance(cookie, dict):
            continue
        domain = cookie.get("domain", "")
        name = canonicalize_cr_cookie_name(cookie.get("name", ""))
        if not is_crunchyroll_cookie_entry(domain, name):
            continue
        entries.append(build_netscape_cookie_entry(
            domain,
            "TRUE" if str(domain).startswith(".") else "FALSE",
            cookie.get("path", "/"),
            "TRUE" if cookie.get("secure", False) else "FALSE",
            cookie.get("expirationDate", cookie.get("expiration", 0)),
            name,
            cookie.get("value", ""),
            index,
        ))
    return entries


# Only the *labelled* form is accepted here: ``etp_rt=<value>`` or
# ``"etp_rt": "<value>"``. Values may contain ``|``, ``.``, ``%`` etc. because
# real ``etp_rt`` cookies are opaque tokens, not bare UUIDs.
_LABELLED_COOKIE_RE = re.compile(
    rf"(?<![\w.-])(?P<name>{'|'.join(sorted((re.escape(n) for n in ALL_CR_COOKIE_NAMES), key=len, reverse=True))})"
    r"(?![\w.-])"
    r"['\"]?\s*[=:]\s*"
    r"(?P<value>\"[^\"]*\"|'[^']*'|[^\s;,]+)",
    re.IGNORECASE,
)


def extract_crunchyroll_raw_entries(raw_text: str) -> List[dict]:
    """Parse ``Cookie: a=b; c=d`` style pastes and raw request dumps."""
    entries: List[dict] = []
    seen: set = set()
    for index, match in enumerate(_LABELLED_COOKIE_RE.finditer(raw_text or "")):
        name = canonicalize_cr_cookie_name(match.group("name"))
        value = match.group("value").strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        value = value.rstrip(",}]").strip()
        if not name or not value:
            continue
        # Collapse exact repeats only. Two *different* etp_rt values are two
        # separate accounts and must both stay checkable.
        if (name, value) in seen:
            continue
        seen.add((name, value))
        entries.append(build_netscape_cookie_entry(
            ".crunchyroll.com", "TRUE", "/", "TRUE", "0", name, value, index,
        ))
    return entries


def extract_crunchyroll_enhanced_entries(content: str, filename: Optional[str] = None) -> List[dict]:
    """Fuzzy last-resort extractor.

    Only used when the strict parsers found nothing. It never guesses an
    ``etp_rt`` from a bare UUID unless that label is present in the text (or
    the UUID is the file name, which is how the cookie stores are laid out).
    """
    found: Dict[str, List[str]] = {}

    def add(name: str, value: str) -> None:
        value = str(value or "").strip()
        if not name or not value:
            return
        name = canonicalize_cr_cookie_name(name)
        bucket = found.setdefault(name, [])
        if value not in bucket:
            bucket.append(value)

    # Labelled matches first — these are trustworthy.
    for match in _LABELLED_COOKIE_RE.finditer(content or ""):
        name = canonicalize_cr_cookie_name(match.group("name"))
        value = match.group("value").strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        value = value.rstrip(",}]").strip()
        if name == "etp_rt" and len(value) < 8:
            continue
        add(name, value)

    # etp_jwt is a JWT that carries the real identifiers in its payload.
    for pat in (r"etp_jwt[=\s]+([^\s;,]+)", r'etp_jwt["\']?\s*:\s*["\']([^"\']+)'):
        for match in re.finditer(pat, content or "", re.IGNORECASE):
            jwt = match.group(1).strip()
            if not jwt.startswith("eyJ") or "." not in jwt:
                continue
            try:
                payload = jwt.split(".")[1]
                payload += "=" * (-len(payload) % 4)
                data = json.loads(base64.urlsafe_b64decode(payload))
                for k_in, k_out in (
                    ("rt_id", "etp_rt"),
                    ("anonymous_id", "ajs_anonymous_id"),
                    ("device_id", "device_id"),
                    ("etp_user_id", "etp_user_id"),
                ):
                    if data.get(k_in):
                        add(k_out, str(data[k_in]))
            except Exception:
                pass

    if "etp_rt" not in found:
        # Cookie-store convention: the file name *is* the etp_rt UUID.
        if filename:
            match = re.search(
                r"([a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12})",
                filename,
                re.IGNORECASE,
            )
            if match:
                add("etp_rt", match.group(1))

    # Drop values that were harvested for one name but in fact belong to
    # another (this is exactly the device_id -> etp_rt mix-up).
    etp_values = found.get("etp_rt", [])
    borrowed = set()
    for name, values in found.items():
        if name != "etp_rt":
            borrowed.update(values)
    if etp_values and any(v in borrowed for v in etp_values):
        found["etp_rt"] = [v for v in etp_values if v not in borrowed]

    entries = []
    for name, values in found.items():
        for idx, val in enumerate(values):
            entries.append(build_netscape_cookie_entry(
                ".crunchyroll.com", "TRUE", "/", "TRUE", "0", name, val, idx,
            ))
    return entries


def cookies_dict_from_entries(entries: List[dict]) -> Dict[str, str]:
    return {e["name"]: e.get("value", "") for e in entries if e.get("name")}


def build_cookie_bundles_from_entries(entries: List[dict]) -> List[dict]:
    if not entries:
        return []
    by_name: Dict[str, List[dict]] = {}
    seen_values: Dict[str, set] = {}
    for entry in entries:
        name = entry["name"]
        value = entry.get("value", "")
        bucket = seen_values.setdefault(name, set())
        if value in bucket:
            continue
        bucket.add(value)
        by_name.setdefault(name, []).append(entry)
    if not by_name:
        return []
    bundle_count = len(by_name.get("etp_rt", [])) or max(len(v) for v in by_name.values())
    bundles = []
    for i in range(bundle_count):
        selected = []
        for name_entries in by_name.values():
            if i < len(name_entries):
                selected.append(name_entries[i])
            elif len(name_entries) == 1:
                selected.append(name_entries[0])
        if not selected:
            continue
        selected.sort(key=lambda x: x.get("position", 0))
        bundles.append({
            "index": i + 1,
            "total": bundle_count,
            "entries": selected,
            "cookies": cookies_dict_from_entries(selected),
        })
    return bundles


def extract_crunchyroll_cookie_bundles(content: str, filename: Optional[str] = None) -> List[dict]:
    """Strict-first extraction pipeline.

    Order matters: the structured formats are unambiguous, so they must win
    over the fuzzy heuristics.
    """
    if not content:
        return []
    for extractor in (
        extract_crunchyroll_netscape_entries,
        extract_crunchyroll_json_entries,
        extract_crunchyroll_raw_entries,
    ):
        bundles = build_cookie_bundles_from_entries(extractor(content))
        if bundles and any("etp_rt" in b["cookies"] for b in bundles):
            return bundles
    return build_cookie_bundles_from_entries(
        extract_crunchyroll_enhanced_entries(content, filename)
    )


def extract_cookies_dict(content: str, filename: Optional[str] = None) -> OrderedDict:
    bundles = extract_crunchyroll_cookie_bundles(content, filename=filename)
    if bundles:
        return OrderedDict(bundles[0]["cookies"])
    return OrderedDict()


def has_required_crunchyroll_cookies(cookie_dict: dict) -> bool:
    return isinstance(cookie_dict, dict) and bool(cookie_dict.get("etp_rt"))


# ─── Cookie header / session plumbing ──────────────────────────────────
def normalize_cookie_domain(domain: str) -> str:
    domain = str(domain or "").strip()
    if domain.startswith("#HttpOnly_"):
        domain = domain[len("#HttpOnly_"):]
    return domain[1:] if domain.startswith(".") else domain


def build_cookie_header(cookies_dict: dict) -> str:
    pairs = []
    for name, value in (cookies_dict or {}).items():
        name = str(name or "").strip()
        value = str(value or "").strip()
        if not name or not value:
            continue
        if name in DEFAULT_DROP_COOKIES:
            continue
        if name == "cf_clearance" and not CR_SEND_CF_CLEARANCE:
            continue
        pairs.append(f"{name}={value}")
    return "; ".join(pairs)


def apply_cookies_to_session(
    session,
    cookies_dict: dict,
    entries: Optional[List[dict]] = None,
) -> None:
    """Attach the account cookies as a single explicit ``Cookie`` header.

    Deliberately *not* written into the jar: ``curl_cffi`` prepends jar cookies
    to an explicit header, so mirroring the same names into both would send
    ``etp_rt=...; etp_rt=...`` and some gateways reject the duplicate. The jar
    is left free for Cloudflare's own response cookies (``__cf_bm`` etc.),
    which then ride along automatically on subsequent requests.
    """
    header = build_cookie_header(cookies_dict)
    if header:
        session.headers["Cookie"] = header


def get_device_id(cookies_dict: dict) -> str:
    return cookies_dict.get("device_id") or str(uuid.uuid4())


def get_etp_anonymous_id(cookies_dict: dict) -> str:
    return cookies_dict.get("ajs_anonymous_id") or DEFAULT_ETP_ANONYMOUS_ID


def _browser_headers() -> Dict[str, str]:
    return {
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Origin": "https://www.crunchyroll.com",
        "Referer": "https://www.crunchyroll.com/account/membership",
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "same-site",
    }


def build_auth_headers(
    cookies_dict: dict,
    token: Optional[str] = None,
    user_agent: Optional[str] = None,
) -> Dict[str, str]:
    headers = _browser_headers()
    if user_agent:
        headers["User-Agent"] = user_agent
    headers["Etp-Anonymous-Id"] = get_etp_anonymous_id(cookies_dict)
    if token:
        headers["Authorization"] = f"Bearer {token}"
    else:
        headers["Authorization"] = AUTH_BASIC
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    return headers


CHALLENGE_MARKERS = (
    "just a moment",
    "cf-challenge",
    "_cf_chl_opt",
    "challenge-platform",
    "attention required",
    "enable javascript and cookies",
    "checking your browser",
)


def _header_get(headers, key: str) -> str:
    try:
        for k, v in headers.items():
            if str(k).lower() == key.lower():
                return str(v)
    except Exception:
        pass
    return ""


def _looks_like_challenge(status: int, headers, body: str) -> bool:
    if _header_get(headers, "cf-mitigated").lower() in ("challenge", "managed_challenge"):
        return True
    content_type = _header_get(headers, "content-type").lower()
    sample = (body or "")[:6000].lower()
    if "text/html" in content_type:
        return True
    if status == 403 and any(marker in sample for marker in CHALLENGE_MARKERS):
        return True
    if any(marker in sample for marker in CHALLENGE_MARKERS):
        return True
    return False


def _response_text(response) -> str:
    try:
        return response.text or ""
    except Exception:
        try:
            return (response.content or b"").decode("utf-8", "replace")
        except Exception:
            return ""


class CrunchyrollHTTP:
    """Small transport wrapper with browser impersonation + block detection."""

    def __init__(
        self,
        cookies_dict: dict,
        entries: Optional[List[dict]] = None,
        proxy=None,
        timeout: int = CHECKER_TIMEOUT,
        deadline: Optional[float] = None,
    ) -> None:
        self.cookies_dict = cookies_dict or {}
        self.entries = entries
        self.proxy = proxy or CHECKER_PROXY
        self.timeout = timeout
        self.deadline = deadline
        self._impersonate_index = 0
        self._warmed_up = False
        self.transport = "requests"
        self._session = self._new_session()

    # -- deadline --------------------------------------------------------
    def _remaining(self) -> Optional[float]:
        if self.deadline is None:
            return None
        return self.deadline - time.monotonic()

    def _effective_timeout(self) -> float:
        remaining = self._remaining()
        if remaining is None:
            return float(self.timeout)
        return max(1.0, min(float(self.timeout), remaining))

    # -- session handling ------------------------------------------------
    def _new_session(self):
        if HAS_CURL_CFFI:
            target = IMPERSONATE_TARGETS[self._impersonate_index % len(IMPERSONATE_TARGETS)]
            try:
                session = cffi_requests.Session(impersonate=target)
                self.transport = f"curl_cffi:{target}"
            except Exception:
                session = cffi_requests.Session()
                self.transport = "curl_cffi"
        else:
            session = requests.Session()
            self.transport = "requests"
        session.headers.update(_browser_headers())
        if not HAS_CURL_CFFI:
            session.headers["User-Agent"] = USER_AGENT
        apply_cookies_to_session(session, self.cookies_dict, self.entries)
        return session

    def _rotate_impersonation(self) -> None:
        self._impersonate_index += 1
        self._warmed_up = False
        try:
            self._session.close()
        except Exception:
            pass
        self._session = self._new_session()

    def warm_up(self) -> None:
        """Visit the site once so Cloudflare can set its bot-management cookies.

        A cold session that goes straight to the API is the single biggest
        trigger for a managed challenge; landing on the homepage first and
        letting the jar absorb ``__cf_bm`` makes the following API call look
        like a normal returning visitor.

        The request is deliberately *anonymous*: sending the account's
        ``etp_rt`` to the web frontend can rotate the refresh token and
        invalidate the very cookie we are testing.
        """
        saved_cookie = self._session.headers.pop("Cookie", None)
        try:
            self._session.get(
                "https://www.crunchyroll.com/",
                headers={
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Sec-Fetch-Dest": "document",
                    "Sec-Fetch-Mode": "navigate",
                    "Sec-Fetch-Site": "none",
                    "Upgrade-Insecure-Requests": "1",
                },
                timeout=self._effective_timeout(),
                proxies=self.proxy,
                verify=CHECKER_VERIFY,
                allow_redirects=True,
            )
        except Exception as exc:
            log.debug(f"Warm-up skipped: {type(exc).__name__}: {exc}")
        finally:
            if saved_cookie is not None:
                self._session.headers["Cookie"] = saved_cookie

    # -- request ---------------------------------------------------------
    def request(self, method: str, url: str, headers: Optional[dict] = None, data=None):
        if not self._warmed_up:
            self._warmed_up = True
            self.warm_up()

        last_error: Optional[Exception] = None
        attempts = CHECKER_RETRIES + 1
        for attempt in range(attempts):
            remaining = self._remaining()
            if remaining is not None and remaining <= 1.0:
                raise NetworkError(f"Time budget exhausted before {method} {url}")
            try:
                response = self._session.request(
                    method,
                    url,
                    headers=headers,
                    data=data,
                    timeout=self._effective_timeout(),
                    proxies=self.proxy,
                    verify=CHECKER_VERIFY,
                    allow_redirects=True,
                )
            except Exception as exc:  # transport level
                last_error = exc
                if attempt + 1 < attempts and self._can_retry(attempt):
                    self._rotate_impersonation()
                    continue
                raise NetworkError(f"{type(exc).__name__}: {exc}") from exc

            status = int(getattr(response, "status_code", 0) or 0)
            body = _response_text(response)

            if _looks_like_challenge(status, response.headers, body):
                last_error = CloudflareBlockedError(
                    f"Cloudflare challenge on {url} (HTTP {status})"
                )
                log.warning(f"{last_error} [transport={self.transport}]")
                if attempt + 1 < attempts and self._can_retry(attempt):
                    self._rotate_impersonation()
                    continue
                raise last_error

            if status in (429, 503, 520, 521, 522):
                last_error = CloudflareBlockedError(
                    f"Rate limited / unavailable on {url} (HTTP {status})"
                )
                log.warning(f"{last_error} [transport={self.transport}]")
                if attempt + 1 < attempts and self._can_retry(attempt):
                    self._rotate_impersonation()
                    continue
                raise last_error

            return response
        raise last_error or NetworkError(f"Request failed: {url}")

    def _can_retry(self, attempt: int) -> bool:
        """Back off, but only if the retry still fits in the time budget."""
        if CHECKER_RETRIES <= attempt:
            return False
        pause = BLOCK_BACKOFF_SECONDS[min(attempt, len(BLOCK_BACKOFF_SECONDS) - 1)]
        remaining = self._remaining()
        if remaining is not None and remaining < pause + 3.0:
            return False
        time.sleep(pause)
        return True

    @staticmethod
    def json_or_none(response) -> Optional[dict]:
        try:
            data = response.json()
        except Exception:
            return None
        return data if isinstance(data, (dict, list)) else None


# ─── Auth / API Logic ──────────────────────────────────────────────────
def _classify_token_failure(status: int, body: str) -> Optional[str]:
    """Return a short reason string when the response means "bad cookie"."""
    sample = (body or "").lower()
    if status in (400, 401, 403):
        if "invalid_grant" in sample:
            return "invalid_grant"
        if "missing_required_field" in sample:
            return "missing_required_field"
        if "invalid_request" in sample:
            return "invalid_request"
        if "invalid_client" in sample:
            return "invalid_client"
        return f"http_{status}"
    return None


def get_access_token_from_cookies(
    cookies_dict: dict,
    entries=None,
    proxy=None,
    timeout: int = CHECKER_TIMEOUT,
    deadline: Optional[float] = None,
    client: Optional["CrunchyrollHTTP"] = None,
) -> Optional[dict]:
    client = client or CrunchyrollHTTP(
        cookies_dict, entries=entries, proxy=proxy, timeout=timeout, deadline=deadline
    )
    payload = (
        f"device_id={get_device_id(cookies_dict)}"
        "&device_type=Chrome%20on%20Windows"
        "&grant_type=etp_rt_cookie"
    )
    headers = build_auth_headers(
        cookies_dict,
        user_agent=None if HAS_CURL_CFFI else USER_AGENT,
    )
    response = client.request("POST", LOGIN_URL, headers=headers, data=payload)
    status = int(response.status_code)
    body = _response_text(response)

    if status == 200:
        data = client.json_or_none(response)
        if not isinstance(data, dict):
            raise UpstreamError("Token endpoint returned a non-JSON body")
        token = data.get("access_token")
        if not token:
            return None
        expires_in = data.get("expires_in")
        expires_at = None
        if isinstance(expires_in, (int, float)):
            expires_at = datetime.now().timestamp() + float(expires_in)
        return {
            "access_token": token,
            "expires_in": expires_in,
            "expires_at": expires_at,
            "transport": client.transport,
        }

    reason = _classify_token_failure(status, body)
    if reason == "missing_required_field":
        # Our extraction produced an empty/blank etp_rt, not an expired one.
        log.warning("Crunchyroll rejected the request: etp_rt was not forwarded")
        return None
    if reason:
        log.info(f"Cookie rejected by token endpoint: {reason} (HTTP {status})")
        return None

    if status >= 500:
        raise UpstreamError(f"Token endpoint returned HTTP {status}")
    return None


def _walk_json(node, key_names: set) -> list:
    found = []
    if isinstance(node, dict):
        for k, v in node.items():
            if k in key_names and v not in (None, "", [], {}):
                found.append(v)
            found.extend(_walk_json(v, key_names))
    elif isinstance(node, list):
        for item in node:
            found.extend(_walk_json(item, key_names))
    return found


def _empty_subscription(country: str = "Unknown") -> dict:
    return {
        "is_free": True,
        "payment_method": "Unknown",
        "subscription": "Free",
        "plan_label": "Free",
        "plan_code": "free",
        "free_trial": False,
        "on_hold": False,
        "expiration_date": "",
        "country": country,
        "price": "",
        "is_cancelled": False,
        "status": "free",
        "days_left": "N/A",
    }


def parse_subscription_response(data: dict) -> dict:
    result = {
        "is_free": False, "payment_method": "Unknown", "subscription": "Unknown",
        "plan_label": "Unknown", "plan_code": "Unknown", "free_trial": False,
        "on_hold": False, "expiration_date": "Unknown", "country": "Unknown",
        "price": "", "is_cancelled": False, "status": "Unknown", "days_left": "N/A",
    }
    text = json.dumps(data)
    if '"containerType":"free"' in text or '"containerType": "free"' in text:
        result.update(is_free=True, subscription="Free", plan_label="Free", plan_code="free")
        return result

    subs = data.get("subscriptions", [])
    if not subs:
        found = _walk_json(data, {"subscriptions"})
        subs = found[0] if found and isinstance(found[0], list) else (found or [data])
    if not subs:
        result.update(is_free=True, plan_label="Free", plan_code="free")
        return result

    sub = subs[0] if isinstance(subs, list) else subs

    # A subscription object that has no plan information means "free tier".
    if not any(key in sub for key in ("plan", "planId", "nextRenewalDate", "product", "tier")):
        country = sub.get("countryCode") or sub.get("country", "") or "Unknown"
        return _empty_subscription(country)

    result["status"] = sub.get("status", "Unknown")
    result["country"] = sub.get("countryCode") or sub.get("country", "")

    plan_obj = sub.get("plan", {}) or {}
    tier = plan_obj.get("tier", {}) or {}
    plan_code = tier.get("value", "")
    plan_label = tier.get("text", "") or (plan_obj.get("name", {}) or {}).get("value", "")
    plan_label = plan_label.replace("cr_", "").replace("_", " ").title()
    if not plan_code:
        plan_code = plan_label.lower().replace(" ", "_")

    result["plan_code"] = plan_code
    result["plan_label"] = plan_label
    result["is_free"] = plan_code == "free" or result["status"] == "free" or "free" in plan_label.lower()

    next_renewal = sub.get("nextRenewalDate", "")
    if next_renewal:
        result["expiration_date"] = next_renewal
        try:
            dt = datetime.strptime(next_renewal.replace("Z", "+00:00"), "%Y-%m-%dT%H:%M:%S%z")
            result["days_left"] = max(0, (dt - datetime.now(pytz.UTC)).days)
        except Exception:
            pass

    result["free_trial"] = bool(sub.get("activeFreeTrial", False))
    result["on_hold"] = bool(sub.get("onHold", False))
    result["is_cancelled"] = bool(sub.get("cancelled", False) or sub.get("canceled", False))
    result["price"] = str((sub.get("price", {}) or {}).get("amount", ""))
    result["payment_method"] = (sub.get("paymentMethod", {}) or {}).get("source", "Unknown")

    if not plan_label or plan_label == "Unknown":
        result.update(is_free=True, plan_label="Free", plan_code="free")
    return result


def get_account_info_from_token(
    token: str,
    cookies_dict: dict,
    entries=None,
    proxy=None,
    timeout: int = CHECKER_TIMEOUT,
    client: Optional[CrunchyrollHTTP] = None,
) -> Optional[dict]:
    client = client or CrunchyrollHTTP(cookies_dict, entries=entries, proxy=proxy, timeout=timeout)
    headers = build_auth_headers(
        cookies_dict,
        token=token,
        user_agent=None if HAS_CURL_CFFI else USER_AGENT,
    )
    for base_url in ME_URLS:
        response = client.request("GET", base_url, headers=headers)
        status = int(response.status_code)
        if status == 200:
            data = client.json_or_none(response)
            if not isinstance(data, dict):
                raise UpstreamError("Account endpoint returned a non-JSON body")
            ext = data.get("external_id") or data.get("account_id")
            return {
                "account_id": data.get("account_id") or ext,
                "external_id": ext,
                "email": data.get("email"),
                "username": data.get("username"),
                "created": data.get("created"),
                "verified": data.get("email_verified", False),
                "has_password": data.get("has_password", False),
            }
        if status in (401, 403):
            # Token was rejected -> expired / revoked cookie.
            log.info(f"Token rejected on /me (HTTP {status})")
            return None
        if status == 404:
            continue
        if status >= 500:
            raise UpstreamError(f"Account endpoint returned HTTP {status}")
    return None


def get_subscription_details(
    token: str,
    account_id: str,
    cookies_dict: dict,
    entries=None,
    proxy=None,
    timeout: int = CHECKER_TIMEOUT,
    client: Optional[CrunchyrollHTTP] = None,
) -> Optional[dict]:
    client = client or CrunchyrollHTTP(cookies_dict, entries=entries, proxy=proxy, timeout=timeout)
    headers = build_auth_headers(
        cookies_dict,
        token=token,
        user_agent=None if HAS_CURL_CFFI else USER_AGENT,
    )
    url = SUBSCRIPTION_URL_TEMPLATE.format(account_id=account_id)
    response = client.request("GET", url, headers=headers)
    status = int(response.status_code)

    if status == 200:
        data = client.json_or_none(response)
        if not isinstance(data, dict):
            raise UpstreamError("Subscription endpoint returned a non-JSON body")
        return parse_subscription_response(data)

    if status == 404:
        # REST semantics: the account exists but has no subscription record.
        return _empty_subscription()

    # The token was already proven valid by /me, so a rejection here is not
    # proof that the cookie is dead. Report "unknown" (keep the file) instead
    # of letting the caller delete a possibly-good premium cookie.
    raise UpstreamError(f"Subscription endpoint returned HTTP {status}")


def derive_plan_info(sub_info: dict) -> Tuple[str, str]:
    if not sub_info or sub_info.get("is_free"):
        return "free", "Free"
    code = str(sub_info.get("plan_code", "")).lower()
    label = sub_info.get("plan_label", "Unknown")
    if "ultimate" in code or "ultimate" in label.lower():
        return "ultimate_fan", "Ultimate Fan"
    if "mega" in code or "mega" in label.lower():
        return "mega_fan", "Mega Fan"
    if "fan" in code or "fan" in label.lower() or "premium" in code:
        return "fan", "Fan"
    return code or "unknown", label or "Unknown"


def _build_info(account: dict, sub: dict, cookie_content: str) -> Dict[str, Any]:
    plan_key, plan_display = derive_plan_info(sub)
    raw_days = sub.get("days_left")
    if isinstance(raw_days, int):
        days_left_display: Any = raw_days
    elif str(raw_days).isdigit():
        days_left_display = int(raw_days)
    elif raw_days in (None, "N/A"):
        days_left_display = "N/A"
    else:
        days_left_display = raw_days

    return {
        "name": account.get("username") or "Unknown",
        "email": account.get("email") or "Unknown",
        "country": get_country_name(sub.get("country", "Unknown")),
        "plan": plan_display,
        "plan_code": plan_key,
        "member_since": format_member_since(account.get("created")),
        "next_billing": format_display_date(sub.get("expiration_date")),
        "days_left": days_left_display,
        "phone": "N/A",
        "profiles": "N/A",
        "membership_status": "Free" if sub.get("is_free") else "Premium",
        "payment_method": sub.get("payment_method", "N/A"),
        "price": sub.get("price", ""),
        "free_trial": bool(sub.get("free_trial", False)),
        "on_hold": bool(sub.get("on_hold", False)),
        "status": sub.get("status", "Unknown"),
        "verified": bool(account.get("verified", False)),
        "has_password": bool(account.get("has_password", False)),
        "created": account.get("created"),
        "expiration_date_raw": sub.get("expiration_date"),
        "raw_cookies": cookie_content,
    }


def _authenticate_bundle(
    bundle: dict,
    proxy=None,
    timeout: int = CHECKER_TIMEOUT,
    deadline: Optional[float] = None,
):
    """Run the 3-step auth flow for one cookie bundle.

    A single ``CrunchyrollHTTP`` client is reused for all three calls so the
    TLS session and any cookies Cloudflare hands back stay consistent.

    Returns ``(account, subscription, token_data)`` or ``None`` when the
    cookie itself is invalid. Raises on blocks / transient failures.
    """
    cookies_dict = bundle.get("cookies") or {}
    entries = bundle.get("entries")
    client = CrunchyrollHTTP(
        cookies_dict, entries=entries, proxy=proxy, timeout=timeout, deadline=deadline
    )
    try:
        token_data = get_access_token_from_cookies(
            cookies_dict, entries=entries, timeout=timeout, client=client
        )
        if not token_data:
            return None
        account = get_account_info_from_token(
            token_data["access_token"], cookies_dict, entries=entries, client=client
        )
        if not account or not account.get("account_id"):
            return None
        sub = get_subscription_details(
            token_data["access_token"],
            account["account_id"],
            cookies_dict,
            entries=entries,
            client=client,
        )
        if not sub:
            return None
        return account, sub, token_data
    finally:
        try:
            client._session.close()
        except Exception:
            pass


# ─── Public API ────────────────────────────────────────────────────────
def check_cookie_content(
    content: str,
    filename: Optional[str] = None,
    proxy=None,
) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    """Full check. Returns ``(None, info)`` when the cookie is valid.

    Raises ``CloudflareBlockedError`` / ``NetworkError`` / ``UpstreamError``
    when the check could not be completed — callers must NOT treat those as
    "invalid cookie".
    """
    if not content:
        return None, None
    bundles = extract_crunchyroll_cookie_bundles(content, filename=filename)
    if not bundles:
        return None, None

    usable = [b for b in bundles if has_required_crunchyroll_cookies(b.get("cookies") or {})]
    if not usable:
        return None, None

    deadline = time.monotonic() + CHECKER_FULL_BUDGET
    last_block: Optional[Exception] = None
    for bundle in usable[:MAX_BUNDLES_CHECKED]:
        try:
            result = _authenticate_bundle(bundle, proxy=proxy, deadline=deadline)
        except CloudflareBlockedError as exc:
            # A block says nothing about the cookie itself: try the next
            # bundle, then surface the block.
            last_block = exc
            continue
        except NetworkError as exc:
            # Transport failures are "unknown", never "invalid".
            if last_block is not None:
                raise last_block
            raise exc
        if result is None:
            continue
        account, sub, _token = result
        return None, _build_info(account, sub, content)

    if last_block is not None:
        raise last_block
    return None, None


def check_cookie_file(file_path: str, proxy=None) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    try:
        with open(file_path, "r", encoding="utf-8", errors="replace") as handle:
            content = handle.read()
        filename = os.path.basename(file_path)
    except Exception:
        return None, None
    return check_cookie_content(content, filename=filename, proxy=proxy)


def quick_check_cookie_content(
    content: str,
    filename: Optional[str] = None,
    proxy=None,
) -> Tuple[bool, Optional[Dict[str, Any]]]:
    """Cheap "is this premium?" probe used by the bulk scanner.

    Returns ``(is_premium, account_info)``. Raises the ``CrunchyrollCheckError``
    family when the check could not be completed (blocked / network), which the
    caller treats as "unknown — keep the file".
    """
    if not content:
        return False, None
    bundles = extract_crunchyroll_cookie_bundles(content, filename=filename)
    if not bundles:
        return False, None
    usable = [b for b in bundles if has_required_crunchyroll_cookies(b.get("cookies") or {})]
    if not usable:
        return False, None

    deadline = time.monotonic() + CHECKER_QUICK_BUDGET
    last_block: Optional[Exception] = None
    for bundle in usable[:MAX_BUNDLES_CHECKED]:
        try:
            result = _authenticate_bundle(bundle, proxy=proxy, deadline=deadline)
        except CloudflareBlockedError as exc:
            last_block = exc
            continue
        except NetworkError as exc:
            if last_block is not None:
                raise last_block
            raise exc
        if result is None:
            continue
        account, sub, _token = result
        account = dict(account or {})
        is_free = bool(sub.get("is_free"))
        account["is_free"] = is_free
        account["plan_label"] = sub.get("plan_label", "Free" if is_free else "Unknown")
        return (not is_free), account

    if last_block is not None:
        raise last_block
    return False, None


def describe_cookie(content: str, filename: Optional[str] = None) -> Dict[str, Any]:
    """Debug helper: what did the extractor find, and how would it be sent?"""
    bundles = extract_crunchyroll_cookie_bundles(content, filename=filename)
    return {
        "bundles": [
            {
                "index": bundle["index"],
                "cookies": {k: (v[:24] + "…" if len(v) > 24 else v) for k, v in bundle["cookies"].items()},
                "has_etp_rt": "etp_rt" in bundle["cookies"],
            }
            for bundle in bundles
        ],
        "cookie_header": build_cookie_header(bundles[0]["cookies"]) if bundles else "",
        "transport": "curl_cffi" if HAS_CURL_CFFI else "requests",
    }


if __name__ == "__main__":
    import sys

    if len(sys.argv) < 2:
        print("usage: python crunchyroll_checker.py <cookie-file-or-string> [--debug]")
        raise SystemExit(1)

    arg = sys.argv[1]
    debug = "--debug" in sys.argv[2:]
    if os.path.isfile(arg):
        with open(arg, "r", encoding="utf-8", errors="replace") as fh:
            payload = fh.read()
        name = os.path.basename(arg)
    else:
        payload = arg
        name = None

    if debug:
        print(json.dumps(describe_cookie(payload, name), indent=2))

    try:
        _, info = check_cookie_content(payload, filename=name)
    except CrunchyrollCheckError as exc:
        print(f"⚠️  Check could not complete (cookie NOT invalidated): {exc}")
        raise SystemExit(2)

    if not info:
        print("❌ Could not authenticate cookie (invalid / expired)")
        raise SystemExit(1)

    if info.get("membership_status") == "Premium":
        print("✅ Valid Crunchyroll Premium account:")
        for key, value in info.items():
            if key != "raw_cookies":
                print(f"{key}: {value}")
    else:
        print("❌ Account is not premium (free)")
        raise SystemExit(1)
