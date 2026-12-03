"""The core of sanadamaru: decoy doors, marked bait keys, records and alerts, and blocking.

It does not depend on any web framework (FastAPI, Flask and so on). The adapters are asgi.py and wsgi.py.
When porting to another language, copy the flow of Castle.check (docs/en/how-it-works.md).
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import logging
import os
import re
import secrets
import threading
import time
import unicodedata
from collections import deque
from typing import Callable, Deque, Dict, List, Mapping, NamedTuple, Optional, Protocol, Sequence, Tuple, Union
from urllib.parse import unquote_plus

from . import netaddr
from ._version import __version__
from .doors import NAME_PATTERN, Door, default_doors

logger = logging.getLogger("sanadamaru")

DEFAULT_KEY_PREFIX = "app_live_"
DEFAULT_KEY_HEADERS = ("authorization", "x-api-key", "x-admin-key", "x-auth-token", "x-access-token")
DEFAULT_NEVER_BLOCK = ("/health",)
CLIENT_IP_MODES = ("direct", "cloudflare", "x-forwarded-for")

# Prefixes of other companies' real keys. Bait keys that look like these would confuse their scanners and incident response (rule 4 in docs/en/lines.md).
FOREIGN_KEY_PREFIXES = (
    "AKIA", "ASIA",                                    # AWS
    "AIza",                                            # Google
    "sk_live_", "sk_test_", "rk_live_", "rk_test_",    # Stripe
    "pk_live_", "pk_test_", "whsec_",
    "ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github_pat_",   # GitHub
    "glpat-",                                          # GitLab
    "xoxa-", "xoxb-", "xoxp-", "xoxr-",                # Slack
    "sk-",                                             # OpenAI, Anthropic and others
    "SG.",                                             # SendGrid
    "npm_",                                            # npm
    "hf_",                                             # Hugging Face
)

_KEY_PREFIX_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{1,31}")
_TOKEN_HEX = 32              # length of a bait key after its prefix (hex characters)
_SCAN_LIMIT = 16384          # how far to search for bait keys in one value (so huge requests stay cheap)
# Character categories never written to records: control characters (Cc), invisible formatting characters
# (Cf, such as U+202E which reverses text direction), line and paragraph separators (Zl, Zp) and lone surrogates (Cs)
_UNSAFE_CATEGORIES = frozenset(("Cc", "Cf", "Zl", "Zp", "Cs"))
_DOOR_HEADERS = (("x-content-type-options", "nosniff"), ("cache-control", "no-store"))


class Reply(NamedTuple):
    """A response sanadamaru returns itself. When Castle.check returns None, the request goes on to your real endpoints."""

    status: int
    content_type: str
    body: bytes
    headers: Tuple[Tuple[str, str], ...] = ()


FORBIDDEN = Reply(403, "text/plain; charset=utf-8", b"forbidden", (("cache-control", "no-store"),))


def _unsafe(ch: str) -> bool:
    return unicodedata.category(ch) in _UNSAFE_CATEGORIES


def _clean(value: object, limit: int) -> str:
    """Before recording, replace line breaks, control characters, direction-changing characters and so on with "?" and cap the length (so records cannot be forged)."""
    text = ("" if value is None else str(value))[:limit]
    return "".join("?" if _unsafe(ch) else ch for ch in text)


_STRIKE_WINDOW = 600.0       # seconds in which an unmarked browser-named source's door hits are counted (browser_strikes)


def _page_signal(headers: Mapping[str, str]) -> str:
    """What the browser's marks say about where a request came from.

    "page": the browser marked it as loaded by a page (Sec-Fetch-Site other than none, Referer or Origin).
    "typed": Sec-Fetch-Site is none, so the address was typed in or opened from a bookmark (a page cannot produce this).
    "ua": no marks at all, but the user agent names itself a browser (`Mozilla/…`). See _from_web_page.
    "": no marks and no browser name (curl, scripts and so on).
    """
    site = (headers.get("sec-fetch-site") or "").strip().lower()
    if site and site != "none":
        return "page"
    if headers.get("referer") or headers.get("origin"):
        return "page"
    if site == "none":
        return "typed"
    return "ua" if (headers.get("user-agent") or "").lstrip().lower().startswith("mozilla/") else ""


def _cross_origin(headers: Mapping[str, str]) -> bool:
    """Whether a request was sent by a page on another site. Such requests always carry Origin or a cross-site Sec-Fetch-Site."""
    site = (headers.get("sec-fetch-site") or "").strip().lower()
    return site in ("cross-site", "same-site") or bool(headers.get("origin"))


def _from_web_page(headers: Mapping[str, str]) -> bool:
    """Whether a request may have come from something embedded in a page (someone else's or your own).

    Browsers send `Sec-Fetch-Site` (cross-site, same-site, same-origin) when loading images, scripts and links.
    It is `none` only when the address was typed in. Older browsers do not send `Sec-Fetch-*`, so `Referer` and `Origin` are checked too.

    However, loads of http:// addresses carry no `Sec-Fetch-*`, and a page with `referrerpolicy="no-referrer"`
    sends no `Referer`. So when there are no marks at all but the user agent identifies itself as a browser (`Mozilla/…`),
    we cannot rule out a page load, and the source is not blocked. Tools that fake a browser user agent escape blocking,
    but are still recorded. We choose not to catch uninvolved visitors (rule 5 in docs/en/lines.md).
    """
    return _page_signal(headers) in ("page", "ua")


def _norm(path: str) -> str:
    """Normalize a path (`//` becomes `/`, a trailing `/` is removed)."""
    p = re.sub(r"/{2,}", "/", path or "/")
    if len(p) > 1 and p.endswith("/"):
        p = p.rstrip("/") or "/"
    return p


def _under(path: str, bases: Sequence[str]) -> bool:
    for b in bases:
        if path == b or path.startswith(b + "/"):
            return True
    return False


def _check_name(kind: str, value: str) -> None:
    if not isinstance(value, str) or not NAME_PATTERN.fullmatch(value):
        raise ValueError(f"{kind} must be up to 32 lowercase letters, digits, _ or -: {value!r}")


class Store(Protocol):
    """Where records and blocks can also be kept, outside this process's memory. Optional.

    sanadamaru works without one. A store lets records survive a restart and lets several processes or
    servers share blocks. The store only keeps what sanadamaru decided: it never decides who is blocked.

    - save_event(event): called once for every record, with the full record (including the full source address).
    - ban(ip, until): called when a source is blocked. until is the expiry in epoch seconds.
    - ban_until(ip): the expiry for a source blocked elsewhere, or None. Only asked about addresses that may be
      blocked (never Cloudflare's own or non-public addresses), and only when blocking is on.
    With range_ban on, ban() and ban_until() are also called with a range such as "203.0.113.0/24" or
    "2001:db8:1:2::/64". Keep it as a plain string key, like an address.

    If a store raises, sanadamaru logs a warning and carries on from memory. A failing store never blocks anyone.
    """

    def save_event(self, event: dict) -> None: ...

    def ban(self, ip: str, until: float) -> None: ...

    def ban_until(self, ip: str) -> Optional[float]: ...


class Castle:
    """The outpost that holds the decoy doors and bait keys. Share one Castle across the whole app.

    Every setting has a safe default. Blocking (ban) is off by default.
    """

    def __init__(
        self,
        *,
        secret: Union[str, bytes, None] = None,
        doors: Optional[Mapping[str, Door]] = None,
        key_prefix: str = DEFAULT_KEY_PREFIX,
        key_headers: Sequence[str] = DEFAULT_KEY_HEADERS,
        ban: bool = False,
        ban_seconds: int = 86400,
        client_ip: str = "direct",
        trusted_hops: int = 1,
        never_block: Sequence[str] = DEFAULT_NEVER_BLOCK,
        trusted_proxies: Sequence[str] = (),
        alert: Optional[Callable[[dict], None]] = None,
        alert_cooldown: float = 3600.0,
        log_max: int = 500,
        ban_max: int = 10000,
        log_per_minute: int = 60,
        store: Optional[Store] = None,
        browser_strikes: int = 2,
        range_ban: int = 0,
    ) -> None:
        # Refuse to start with a wrong setting (finding out after it runs could catch uninvolved people)
        if client_ip not in CLIENT_IP_MODES:
            raise ValueError(f"client_ip must be one of {', '.join(CLIENT_IP_MODES)}: {client_ip!r}")
        if int(trusted_hops) < 1:
            raise ValueError("trusted_hops must be 1 or more (the number of proxies in front of the app)")
        if not isinstance(key_prefix, str) or not _KEY_PREFIX_PATTERN.fullmatch(key_prefix):
            raise ValueError(f"key_prefix must be 2 to 32 letters, digits, _, . or -: {key_prefix!r}")
        for foreign in FOREIGN_KEY_PREFIXES:
            if key_prefix.startswith(foreign):
                raise ValueError(f"key_prefix {key_prefix!r} looks like another company's key format ({foreign}…). "
                                 "Make it look like your own service's keys (see rule 4 in docs/en/lines.md)")
        if int(ban_seconds) <= 0 or int(log_max) <= 0 or int(ban_max) <= 0 or int(log_per_minute) <= 0:
            raise ValueError("ban_seconds, log_max, ban_max and log_per_minute must be 1 or more")
        if int(browser_strikes) < 0 or int(range_ban) < 0 or int(range_ban) == 1:
            raise ValueError("browser_strikes must be 0 or more, and range_ban 0 (off) or 2 or more")
        if isinstance(trusted_proxies, str):
            raise ValueError("trusted_proxies must be a list of ranges (for example [\"10.0.0.0/8\"])")
        proxies = netaddr.networks(trusted_proxies)
        lifelines: List[str] = []
        for p in never_block:
            if not isinstance(p, str) or not p.startswith("/") or _norm(p) == "/":
                raise ValueError(f"never_block paths must not be \"/\": {p!r}")
            lifelines.append(_norm(p))

        if secret is None:
            self._secret = secrets.token_bytes(32)
            self.secret_is_ephemeral = True
            logger.warning("[sanadamaru] no secret is set. Bait keys will change on every start, and keys taken before a restart "
                           "cannot be matched (set SANADAMARU_SECRET)")
        else:
            raw = secret.encode("utf-8") if isinstance(secret, str) else bytes(secret)
            if len(raw) < 16:
                raise ValueError('secret must be at least 16 bytes (to make one: '
                                 'python -c "import secrets; print(secrets.token_hex(32))")')
            self._secret = raw
            self.secret_is_ephemeral = False

        self.key_prefix = key_prefix
        self.key_headers = tuple(h.lower() for h in key_headers)
        self.ban = bool(ban)
        self.ban_seconds = int(ban_seconds)
        self.client_ip_mode = client_ip
        self.trusted_hops = int(trusted_hops)
        self.trusted_proxies = proxies
        self.never_block = tuple(lifelines)
        self.alert = alert
        self.alert_cooldown = float(alert_cooldown)
        self.store = store
        self._store_warned_at = -1e18

        self._lock = threading.Lock()
        self._log: Deque[dict] = deque(maxlen=int(log_max))
        self._ban_max = int(ban_max)
        self._banned: Dict[str, float] = {}                 # source address -> block expiry (epoch seconds)
        self.browser_strikes = int(browser_strikes)
        self._strikes: Dict[str, Tuple[float, frozenset]] = {}   # unmarked browser-named source -> (first hit, door paths)
        self.range_ban = int(range_ban)
        self._range_members: Dict[str, Dict[str, float]] = {}    # range -> {blocked address in it: expiry}
        self._banned_ranges: Dict[str, float] = {}               # range -> block expiry
        self._alert_last: Dict[Tuple[str, str], float] = {}
        self._totals = {"door": 0, "bait_key": 0}
        self._by_door: Dict[str, int] = {}
        self._bait_by_marker: Dict[str, int] = {}
        self._blocked = 0
        self._log_per_minute = int(log_per_minute)
        self._log_window = 0.0               # start of the minute in which log lines are counted
        self._log_lines = 0                  # log lines written in that minute
        self._log_suppressed = 0             # lines counted but not written (reported on the next line)
        self._log_suppressed_total = 0
        self._warned_unknown_ip = False
        self._keys: Dict[str, Tuple[str, str]] = {}        # bait key -> (marker, field)
        self._key_pattern = re.compile(re.escape(key_prefix) + "[0-9a-f]{%d}" % _TOKEN_HEX)
        self._doors: Dict[str, Tuple[str, Reply, str]] = {}   # lowercased path -> (marker, reply, path as written)
        for path, door in (default_doors() if doors is None else doors).items():
            self._add_door(path, door)

    # ------------------------------------------------------------------
    # Building from environment variables
    # ------------------------------------------------------------------
    @classmethod
    def from_env(cls, environ: Optional[Mapping[str, str]] = None, **overrides) -> "Castle":
        """Build from SANADAMARU_* environment variables. Settings passed in overrides take precedence.

        SANADAMARU_SECRET, SANADAMARU_BAN (1 = on), SANADAMARU_BAN_SECONDS, SANADAMARU_CLIENT_IP,
        SANADAMARU_TRUSTED_HOPS, SANADAMARU_TRUSTED_PROXIES (comma-separated ranges), SANADAMARU_KEY_PREFIX,
        SANADAMARU_NEVER_BLOCK (comma-separated, added to /health), SANADAMARU_LOG_PER_MINUTE,
        SANADAMARU_BROWSER_STRIKES, SANADAMARU_RANGE_BAN
        """
        env = os.environ if environ is None else environ
        kw: dict = {}
        if env.get("SANADAMARU_SECRET"):
            kw["secret"] = env["SANADAMARU_SECRET"]
        if env.get("SANADAMARU_BAN"):
            kw["ban"] = env["SANADAMARU_BAN"].strip() == "1"
        if env.get("SANADAMARU_BAN_SECONDS"):
            kw["ban_seconds"] = int(env["SANADAMARU_BAN_SECONDS"])
        if env.get("SANADAMARU_CLIENT_IP"):
            kw["client_ip"] = env["SANADAMARU_CLIENT_IP"].strip()
        if env.get("SANADAMARU_TRUSTED_HOPS"):
            kw["trusted_hops"] = int(env["SANADAMARU_TRUSTED_HOPS"])
        if env.get("SANADAMARU_TRUSTED_PROXIES"):
            kw["trusted_proxies"] = tuple(p.strip() for p in env["SANADAMARU_TRUSTED_PROXIES"].split(",") if p.strip())
        if env.get("SANADAMARU_LOG_PER_MINUTE"):
            kw["log_per_minute"] = int(env["SANADAMARU_LOG_PER_MINUTE"])
        if env.get("SANADAMARU_BROWSER_STRIKES"):
            kw["browser_strikes"] = int(env["SANADAMARU_BROWSER_STRIKES"])
        if env.get("SANADAMARU_RANGE_BAN"):
            kw["range_ban"] = int(env["SANADAMARU_RANGE_BAN"])
        if env.get("SANADAMARU_KEY_PREFIX"):
            kw["key_prefix"] = env["SANADAMARU_KEY_PREFIX"].strip()
        if env.get("SANADAMARU_NEVER_BLOCK"):
            extra = [p.strip() for p in env["SANADAMARU_NEVER_BLOCK"].split(",") if p.strip()]
            kw["never_block"] = tuple(DEFAULT_NEVER_BLOCK) + tuple(extra)
        kw.update(overrides)
        return cls(**kw)

    # ------------------------------------------------------------------
    # Doors and bait keys
    # ------------------------------------------------------------------
    def _add_door(self, path: str, door: Door) -> None:
        if not isinstance(door, Door):
            raise TypeError(f"the door for {path!r} must be a Door")
        if (not isinstance(path, str) or not path.startswith("/") or any(c in path for c in "?# ")
                or any(_unsafe(c) for c in path)):
            raise ValueError(f"invalid door path: {path!r}")
        p = _norm(path)
        if p == "/":
            raise ValueError("\"/\" cannot be a door (every user would touch it)")
        if _under(p, self.never_block):
            raise ValueError(f"door {path} overlaps a never_block path")
        if p.lower() in self._doors and self._doors[p.lower()][2] != p:
            raise ValueError(f"door {path} differs from another door only in letter case (doors ignore case)")
        body = door.template(self._key_maker(door.marker))
        if not isinstance(body, str):
            raise TypeError(f"the template of the door for {path!r} must return a string")
        # doors match whatever the letter case (/.ENV is the same door as /.env)
        self._doors[p.lower()] = (door.marker, Reply(200, door.content_type, body.encode("utf-8"), _DOOR_HEADERS), p)

    def _key_maker(self, marker: str) -> Callable[..., str]:
        def key(slot: str = "key") -> str:
            return self.bait_key(marker, slot)
        return key

    def bait_key(self, marker: str, slot: str = "key") -> str:
        """Make the bait key for a marker and field, and add it to the list of keys to watch for.

        With the same secret it always returns the same key (a real config file does not change between reads either).
        Keys you plant outside the doors (in a fake document, for example) can be made here too, so you notice when they are used.
        """
        _check_name("marker", marker)
        _check_name("field name", slot)
        mac = hmac.new(self._secret, f"sanadamaru/v1\x00{marker}\x00{slot}".encode("utf-8"), hashlib.sha256)
        key = self.key_prefix + mac.hexdigest()[:_TOKEN_HEX]
        with self._lock:
            self._keys[key] = (marker, slot)
        return key

    @property
    def doors(self) -> List[Tuple[str, str]]:
        """List of (path, marker) pairs."""
        return sorted((p, m) for m, _, p in self._doors.values())

    # ------------------------------------------------------------------
    # Checking one request
    # ------------------------------------------------------------------
    def check(
        self,
        *,
        path: str,
        headers: Mapping[str, str],
        query: str = "",
        peer: Optional[str] = "",
        method: str = "GET",
        now: Optional[float] = None,
    ) -> Optional[Reply]:
        """Check one request. Returns a Reply when sanadamaru answers, or None to pass the request to your real endpoints.

        headers is {name: value} with lowercase names. query is everything after `?` (still URL-encoded). peer is the direct peer's address.
        Order of checks: (1) is the source blocked, (2) is this a decoy door, (3) was a bait key presented.
        never_block paths are not stopped at (1) and not refused at (3).
        """
        now = time.time() if now is None else now
        p = _norm(path)
        ip = netaddr.client_ip(self.client_ip_mode, headers, peer, self.trusted_hops, self.trusted_proxies)
        if not ip and peer and not self._warned_unknown_ip and self.client_ip_mode != "direct":
            self._warned_unknown_ip = True
            logger.warning("[sanadamaru] could not determine the client address, so this source cannot be banned "
                           "(decoy doors and bait keys still answer as usual; check client_ip, trusted_hops and "
                           "trusted_proxies: docs/en/deploy.md)")
        lifeline = _under(p, self.never_block)
        if self.ban and not lifeline and self._is_banned(ip, now):
            with self._lock:
                self._blocked += 1
            return FORBIDDEN
        door = self._doors.get(p.lower())
        if door is not None:
            marker, reply, canonical = door
            self._record("door", path, canonical, marker, "", ip, headers, method, now)
            return reply
        hit = self._find_key(headers, query)
        if hit is not None:
            marker, slot, where = hit
            self._record("bait_key", path, p, marker, slot, ip, headers, method, now, where)
            return None if lifeline else FORBIDDEN
        return None

    def _find_key(self, headers: Mapping[str, str], query: str) -> Optional[Tuple[str, str, str]]:
        """Find a bait key. Returns (marker, field, where), where is "header" or "query"."""
        values = [("header", v) for v in (headers.get(name) for name in self.key_headers) if v]
        auth = headers.get("authorization") or ""
        if "authorization" in self.key_headers and auth[:6].lower() == "basic ":
            raw = auth[6:].strip()[:_SCAN_LIMIT]
            raw += "=" * (-len(raw) % 4)
            try:
                values.append(("header", base64.b64decode(raw).decode("utf-8", "replace")))
            except (binascii.Error, ValueError):
                pass
        if query:
            values.append(("query", unquote_plus(query[:_SCAN_LIMIT])))
        for where, value in values:
            value = value[:_SCAN_LIMIT]
            if self.key_prefix not in value:
                continue
            for m in self._key_pattern.finditer(value):
                hit = self._keys.get(m.group(0))
                if hit is not None:
                    return hit[0], hit[1], where
        return None

    # ------------------------------------------------------------------
    # Records, alerts and blocking
    # ------------------------------------------------------------------
    def _record(self, kind: str, raw_path: str, path: str, marker: str, slot: str, ip: str,
                headers: Mapping[str, str], method: str, now: float, where: str = "") -> dict:
        signal = _page_signal(headers)
        event = {
            "at": int(now),
            "kind": kind,
            "method": _clean(method, 10),
            "path": _clean(raw_path, 120),
            "marker": marker,
            "slot": slot,
            "ip": ip,
            "ip_prefix": netaddr.prefix(ip),
            "ua": _clean(headers.get("user-agent"), 120),
            "from_page": signal in ("page", "ua"),
            "banned": False,
            "banned_range": "",
        }
        ban_until: Optional[float] = None
        range_until: Optional[float] = None
        with self._lock:
            # A load embedded in a page is not necessarily the visitor's own action, so do not block it (rule 5 in docs/en/lines.md)
            if self.ban and netaddr.banable(ip) and self._deliberate_locked(kind, where, signal, headers, ip, path, now):
                event["banned"] = self._ban_locked(ip, now)
                if event["banned"]:
                    ban_until = self._banned[ip]
                    event["banned_range"] = self._range_ban_locked(ip, now)
                    if event["banned_range"]:
                        range_until = self._banned_ranges[event["banned_range"]]
            self._log.append(event)
            self._totals[kind] += 1
            if kind == "door":
                self._by_door[path] = self._by_door.get(path, 0) + 1
            else:
                self._bait_by_marker[marker] = self._bait_by_marker.get(marker, 0) + 1
            emit, skipped = self._log_slot_locked(now)
        if emit:
            logger.warning("[sanadamaru] %s path=%s marker=%s%s from=%s%s%s%s", kind, event["path"], marker,
                           f" slot={slot}" if slot else "", event["ip_prefix"] or "?",
                           " from_page" if event["from_page"] else "",
                           (" banned range=" + event["banned_range"]) if event["banned_range"]
                           else (" banned" if event["banned"] else ""),
                           f" (+{skipped} not logged)" if skipped else "")
        if self.store is not None:
            self._call_store("save_event", dict(event))
            if ban_until is not None:
                self._call_store("ban", ip, ban_until)
            if range_until is not None:
                self._call_store("ban", event["banned_range"], range_until)
        self._maybe_alert(event, now)
        return event

    def _call_store(self, name: str, *args):
        try:
            return getattr(self.store, name)(*args)
        except Exception as e:   # a failing store never stops the defense, and never blocks anyone
            now = time.time()
            with self._lock:
                warn = now - self._store_warned_at >= 60
                if warn:
                    self._store_warned_at = now
            if warn:
                logger.warning("[sanadamaru] the store failed (%s: %s); carrying on from memory", name, type(e).__name__)
            return None

    def _log_slot_locked(self, now: float) -> Tuple[bool, int]:
        """Whether a log line may be written. Up to log_per_minute lines per minute (so repeated requests cannot flood your logs).

        Lines not written are counted and the next line ends with "(+N not logged)". The count also appears in report().
        """
        if now - self._log_window >= 60 or now < self._log_window:
            self._log_window = now
            self._log_lines = 0
        if self._log_lines >= self._log_per_minute:
            self._log_suppressed += 1
            self._log_suppressed_total += 1
            return False, 0
        self._log_lines += 1
        skipped, self._log_suppressed = self._log_suppressed, 0
        return True, skipped

    def _maybe_alert(self, event: dict, now: float) -> None:
        if self.alert is None:
            return
        k = (event["kind"], event["marker"])
        with self._lock:
            last = self._alert_last.get(k)
            if last is not None and now - last < self.alert_cooldown:
                return
            self._alert_last[k] = now
        payload = {k2: v for k2, v in event.items() if k2 != "ip"}   # alerts get only the first part of the address
        try:
            self.alert(payload)
        except Exception as e:   # a failed alert never stops the defense
            logger.warning("[sanadamaru] failed to send an alert: %s", type(e).__name__)

    def _deliberate_locked(self, kind: str, where: str, signal: str, headers: Mapping[str, str],
                           ip: str, path: str, now: float) -> bool:
        """Whether this hit was the source's own choice, so the source may be blocked (rule 5 in docs/en/lines.md).

        - A bait key sent in a header (Authorization, X-API-Key and so on) was put there on purpose. A page on another
          site cannot add these headers without the browser marking the request (Origin or a cross-site Sec-Fetch-Site),
          so only such marked requests are spared. Bait keys in the query string follow the rules for doors below.
        - The browser marked the request as loaded by a page: not deliberate.
        - No marks, but the user agent names itself a browser: a page on an http:// address with no referrer can look
          like this, but tools that only borrow a browser's name do too. One door is spared; touching browser_strikes
          different doors within 10 minutes is not something a page load does by accident, so the source is blocked.
        - Anything else (typed in, curl, scripts): deliberate.
        """
        if kind == "bait_key" and where == "header":
            return not _cross_origin(headers)
        if signal == "page":
            return False
        if signal != "ua":
            return True
        if self.browser_strikes <= 0:
            return False
        first, paths = self._strikes.get(ip, (now, frozenset()))
        if now - first > _STRIKE_WINDOW or now < first:
            first, paths = now, frozenset()
        paths = paths | {path}
        if len(paths) >= self.browser_strikes:
            self._strikes.pop(ip, None)
            return True
        if ip not in self._strikes and len(self._strikes) >= self._ban_max:
            for k in [k for k, (t, _) in self._strikes.items() if now - t > _STRIKE_WINDOW]:
                del self._strikes[k]
            if len(self._strikes) >= self._ban_max:
                return False   # rotating addresses cannot exhaust memory; when full, nobody is blocked by this rule
        self._strikes[ip] = (first, paths)
        return False

    def _range_ban_locked(self, ip: str, now: float) -> str:
        """After blocking ip, block its whole range if range_ban addresses in it are now blocked. Returns the range, or ""."""
        if self.range_ban < 2:
            return ""
        net = netaddr.range_of(ip)
        if not net or not netaddr.range_banable(net, self.trusted_proxies):
            return ""
        members = self._range_members.get(net)
        if members is None:
            if len(self._range_members) >= self._ban_max:
                for k in [k for k, m in self._range_members.items() if all(t <= now for t in m.values())]:
                    del self._range_members[k]
                if len(self._range_members) >= self._ban_max:
                    return ""
            members = self._range_members[net] = {}
        for k in [k for k, t in members.items() if t <= now]:
            del members[k]
        members[ip] = now + self.ban_seconds
        if len(members) < self.range_ban:
            return ""
        if net not in self._banned_ranges and len(self._banned_ranges) >= self._ban_max:
            for k in [k for k, t in self._banned_ranges.items() if t <= now]:
                del self._banned_ranges[k]
            if len(self._banned_ranges) >= self._ban_max:
                return ""
        self._banned_ranges[net] = now + self.ban_seconds
        return net

    def _ban_locked(self, ip: str, now: float) -> bool:
        if ip not in self._banned and len(self._banned) >= self._ban_max:
            for k in [k for k, t in self._banned.items() if t <= now]:
                del self._banned[k]
            if len(self._banned) >= self._ban_max:
                return False   # rotating addresses cannot exhaust memory
        self._banned[ip] = now + self.ban_seconds
        return True

    def _is_banned(self, ip: str, now: float) -> bool:
        if not ip:
            return False
        net = netaddr.range_of(ip) if self.range_ban >= 2 else ""
        with self._lock:
            until = self._banned.get(ip)
            if until is not None:
                if until > now:
                    return True
                del self._banned[ip]
            if net:
                until = self._banned_ranges.get(net)
                if until is not None:
                    if until > now:
                        return True
                    del self._banned_ranges[net]
        if self.store is None or not netaddr.banable(ip):
            return False
        if self._shared_ban(ip, now, self._banned):
            return True
        return bool(net) and netaddr.range_banable(net, self.trusted_proxies) and self._shared_ban(net, now, self._banned_ranges)

    def _shared_ban(self, key: str, now: float, cache: Dict[str, float]) -> bool:
        """Ask the store whether key (an address or a range) is blocked elsewhere, and remember the answer."""
        shared = self._call_store("ban_until", key)
        if not isinstance(shared, (int, float)) or isinstance(shared, bool) or shared <= now:
            return False
        shared = min(float(shared), now + self.ban_seconds)   # a store cannot block for longer than ban_seconds
        with self._lock:
            if key in cache or len(cache) < self._ban_max:
                cache[key] = shared
        return True

    # ------------------------------------------------------------------
    # Reports
    # ------------------------------------------------------------------
    def report(self, now: Optional[float] = None) -> dict:
        """Counts and the 50 most recent records (newest first). Contains full source addresses, so only serve it behind an admin key."""
        now = time.time() if now is None else now
        with self._lock:
            log = list(self._log)
            return {
                "version": __version__,
                "ban_enabled": self.ban,
                "ban_seconds": self.ban_seconds,
                "client_ip": self.client_ip_mode,
                "secret_is_ephemeral": self.secret_is_ephemeral,
                "banned_now": sum(1 for t in self._banned.values() if t > now),
                "banned_ranges_now": sum(1 for t in self._banned_ranges.values() if t > now),
                "blocked": self._blocked,
                "log_lines_not_written": self._log_suppressed_total,
                "total": dict(self._totals),
                "by_door": dict(self._by_door),
                "bait_key_by_marker": dict(self._bait_by_marker),
                "sources": len({e["ip"] for e in log if e["ip"]}),
                "recent": [dict(e) for e in reversed(log[-50:])],
            }

    def reset(self) -> None:
        """Clear records and blocks (for tests). Bait keys and doors stay."""
        with self._lock:
            self._log.clear()
            self._banned.clear()
            self._strikes.clear()
            self._range_members.clear()
            self._banned_ranges.clear()
            self._alert_last.clear()
            self._totals = {"door": 0, "bait_key": 0}
            self._by_door.clear()
            self._bait_by_marker.clear()
            self._blocked = 0
            self._log_window = 0.0
            self._log_lines = 0
            self._log_suppressed = 0
            self._log_suppressed_total = 0


def log_alert(event: dict) -> None:
    """Log an alert at ERROR level. Tools such as Sentry pick up ERROR logs, so passing this as alert gets it to the people who run the service."""
    what = "a bait key was used" if event.get("kind") == "bait_key" else "a decoy door was touched"
    logger.error("[sanadamaru] ALERT: %s path=%s marker=%s from=%s", what, event.get("path"),
                 event.get("marker"), event.get("ip_prefix") or "?")
