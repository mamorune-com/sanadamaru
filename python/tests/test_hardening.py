"""Tests for v0.4 hardening: bait keys always ban, browser-named tools get caught on the second door,
doors ignore letter case and cover more credentials, and optional range blocking."""
import pytest

from sanadamaru import FORBIDDEN, Castle, Door
from sanadamaru.doors import TEXT

SECRET = "test-secret-0123456789abcdef"
PROBER = "5.6.7.8"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"


def make(**kw):
    kw.setdefault("secret", SECRET)
    kw.setdefault("ban", True)
    return Castle(**kw)


def ask(c, path, headers=None, query="", peer=PROBER, now=1000.0):
    return c.check(path=path, headers=headers or {}, query=query, peer=peer, now=now)


# ---------------------------------------------------------------- 1. a used bait key always bans

@pytest.mark.parametrize("extra", [{}, {"referer": "https://example.net/"}, {"sec-fetch-site": "same-origin"}])
def test_bait_key_in_a_header_bans_even_a_browser_name(extra):
    c = make()
    key = c.bait_key("env", "db")
    headers = {"user-agent": UA, "authorization": f"Bearer {key}", **extra}
    assert ask(c, "/api/admin", headers=headers) == FORBIDDEN
    assert c.report()["recent"][0]["banned"] is True
    assert ask(c, "/", now=1001.0) == FORBIDDEN


@pytest.mark.parametrize("extra", [{"origin": "https://evil.example"}, {"sec-fetch-site": "cross-site"}])
def test_bait_key_header_sent_by_another_site_does_not_ban_the_viewer(extra):
    # A page on another site can only add Authorization through a CORS request, which the browser marks
    c = make()
    key = c.bait_key("env", "db")
    assert ask(c, "/api", headers={"user-agent": UA, "x-api-key": key, **extra}) == FORBIDDEN
    assert c.report()["recent"][0]["banned"] is False
    assert ask(c, "/", now=1001.0) is None


def test_bait_key_in_basic_auth_counts_as_a_header():
    import base64
    c = make()
    key = c.bait_key("git", "deploy")
    basic = base64.b64encode(f"ci-deploy:{key}".encode()).decode()
    ask(c, "/api", headers={"user-agent": UA, "authorization": f"Basic {basic}"})
    assert c.report()["recent"][0]["banned"] is True


def test_bait_key_in_the_query_with_a_browser_name_follows_the_door_rule():
    # <img src="https://you/x?api_key=..."> on someone else's page could send this, so one hit is spared
    c = make()
    key = c.bait_key("env", "db")
    ask(c, "/x", query=f"api_key={key}", headers={"user-agent": UA})
    assert c.report()["recent"][0]["banned"] is False


# ---------------------------------------------------------------- 2. browser-named tools

def test_browser_name_is_banned_on_the_second_different_door():
    c = make()
    assert ask(c, "/.env", headers={"user-agent": UA}).status == 200
    assert c.report()["recent"][0]["banned"] is False
    assert ask(c, "/.git/config", headers={"user-agent": UA}, now=1010.0).status == 200
    assert c.report()["recent"][0]["banned"] is True
    assert ask(c, "/", now=1011.0) == FORBIDDEN


def test_same_door_twice_is_not_a_second_strike():
    c = make()
    ask(c, "/.env", headers={"user-agent": UA})
    ask(c, "/.env", headers={"user-agent": UA}, now=1001.0)
    assert ask(c, "/", now=1002.0) is None


def test_strikes_expire_after_ten_minutes():
    c = make()
    ask(c, "/.env", headers={"user-agent": UA})
    ask(c, "/.git/config", headers={"user-agent": UA}, now=1000.0 + 601)
    assert c.report()["recent"][0]["banned"] is False


def test_marked_page_loads_never_count_as_strikes():
    c = make()
    for i, path in enumerate(("/.env", "/.git/config", "/backup.sql")):
        ask(c, path, headers={"user-agent": UA, "sec-fetch-site": "cross-site"}, now=1000.0 + i)
    assert ask(c, "/", now=1010.0) is None


def test_browser_strikes_zero_keeps_the_old_behaviour():
    c = make(browser_strikes=0)
    for i, path in enumerate(("/.env", "/.git/config", "/backup.sql")):
        ask(c, path, headers={"user-agent": UA}, now=1000.0 + i)
    assert ask(c, "/", now=1010.0) is None


def test_strike_memory_is_capped():
    c = make(ban_max=3)
    for i in range(10):
        ask(c, "/.env", headers={"user-agent": UA}, peer=f"5.6.7.{i + 10}")
    assert len(c._strikes) <= 3


# ---------------------------------------------------------------- 3. more doors, any letter case

@pytest.mark.parametrize("path", ["/.ENV", "/.Env.Production", "/.GIT/config", "/WP-LOGIN.PHP"])
def test_doors_ignore_letter_case(path):
    c = make(ban=False)
    assert ask(c, path).status == 200


def test_records_use_the_door_as_written():
    c = make(ban=False)
    ask(c, "/.ENV")
    ask(c, "/.git/head")
    rep = c.report()
    assert rep["by_door"] == {"/.env": 1, "/.git/HEAD": 1}
    assert rep["recent"][0]["path"] == "/.git/head"     # the raw path as requested stays in the record


def test_doors_differing_only_in_case_are_refused():
    d = Door("x", TEXT, lambda key: "x\n")
    with pytest.raises(ValueError):
        Castle(secret=SECRET, doors={"/secret.txt": d, "/SECRET.txt": d})


@pytest.mark.parametrize("path,marker,needle", [
    ("/.aws/credentials", "aws", b"aws_secret_access_key = app_live_"),
    ("/.npmrc", "npmrc", b"_authToken=app_live_"),
    ("/.vscode/sftp.json", "sftp", b'"password": "app_live_'),
    ("/.docker/config.json", "docker", b'"auth": "'),
    ("/docker-compose.yml", "compose", b"POSTGRES_PASSWORD: app_live_"),
    ("/.env.staging", "env", b"DB_PASSWORD=app_live_"),
])
def test_new_credential_doors(path, marker, needle):
    c = make(ban=False)
    r = ask(c, path)
    assert r.status == 200 and needle in r.body
    assert c.report()["recent"][0]["marker"] == marker


def test_new_doors_do_not_imitate_other_companies():
    c = make(ban=False)
    body = ask(c, "/.aws/credentials").body
    assert b"AKIA" not in body and b"ASIA" not in body


def test_docker_registry_key_is_caught_when_replayed():
    import base64, json
    c = make()
    auth = json.loads(ask(c, "/.docker/config.json", headers={"sec-fetch-site": "cross-site"}).body)["auths"]["registry.internal"]["auth"]
    assert ask(c, "/v2/", headers={"authorization": f"Basic {auth}"}, peer="9.9.9.9") == FORBIDDEN
    e = c.report()["recent"][0]
    assert (e["kind"], e["marker"], e["slot"]) == ("bait_key", "docker", "registry")


# ---------------------------------------------------------------- 4. range blocking (opt-in)

def test_range_ban_is_off_by_default():
    c = make()
    for i in range(5):
        ask(c, "/.env", peer=f"5.6.7.{i + 10}")
    assert ask(c, "/", peer="5.6.7.200", now=1001.0) is None
    assert c.report()["banned_ranges_now"] == 0


def test_range_ban_blocks_the_range_after_enough_addresses():
    c = make(range_ban=3)
    ask(c, "/.env", peer="5.6.7.10")
    ask(c, "/.env", peer="5.6.7.11")
    assert ask(c, "/", peer="5.6.7.200", now=1001.0) is None      # two addresses are not enough
    ask(c, "/.env", peer="5.6.7.12")
    assert c.report()["recent"][0]["banned_range"] == "5.6.7.0/24"
    assert ask(c, "/", peer="5.6.7.200", now=1001.0) == FORBIDDEN
    assert ask(c, "/", peer="5.6.8.1", now=1001.0) is None        # the next range is untouched
    assert ask(c, "/health", peer="5.6.7.200", now=1001.0) is None  # lifelines stay open
    assert ask(c, "/", peer="5.6.7.200", now=1000.0 + 86401) is None  # and it expires


def test_range_ban_ipv6_uses_slash_64():
    c = make(range_ban=2)
    ask(c, "/.env", peer="2a01:4f8:1:2::10")
    ask(c, "/.env", peer="2a01:4f8:1:2::11")
    assert ask(c, "/", peer="2a01:4f8:1:2:ffff::1", now=1001.0) == FORBIDDEN
    assert ask(c, "/", peer="2a01:4f8:1:3::1", now=1001.0) is None


def test_range_ban_never_touches_trusted_proxies_or_cloudflare():
    c = make(range_ban=2, client_ip="x-forwarded-for", trusted_proxies=["10.0.0.0/8", "5.6.7.128/25"])
    for ip in ("5.6.7.10", "5.6.7.11"):
        ask(c, "/.env", headers={"x-forwarded-for": ip}, peer="10.0.0.2")
    assert c.report()["recent"][0]["banned_range"] == ""
    assert ask(c, "/", headers={"x-forwarded-for": "5.6.7.20"}, peer="10.0.0.2", now=1001.0) is None


@pytest.mark.parametrize("bad", [-1, 1])
def test_range_ban_must_be_off_or_at_least_two(bad):
    with pytest.raises(ValueError):
        make(range_ban=bad)


def test_range_ban_is_shared_through_the_store():
    class Mem:
        def __init__(self):
            self.bans = {}

        def save_event(self, event):
            pass

        def ban(self, ip, until):
            self.bans[ip] = until

        def ban_until(self, ip):
            return self.bans.get(ip)

    store = Mem()
    a = make(range_ban=2, store=store)
    ask(a, "/.env", peer="5.6.7.10")
    ask(a, "/.env", peer="5.6.7.11")
    assert "5.6.7.0/24" in store.bans
    b = make(range_ban=2, store=store)                              # another server
    assert ask(b, "/", peer="5.6.7.99", now=1001.0) == FORBIDDEN


def test_from_env_reads_the_new_settings():
    c = Castle.from_env({"SANADAMARU_SECRET": SECRET, "SANADAMARU_BROWSER_STRIKES": "3", "SANADAMARU_RANGE_BAN": "4"})
    assert (c.browser_strikes, c.range_ban) == (3, 4)
