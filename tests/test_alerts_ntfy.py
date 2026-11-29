"""The ntfy client. Nothing here touches the network: every Ntfy gets a fake transport."""

from __future__ import annotations

import http.client
import json
import random
import string
import urllib.error
import urllib.request

import pytest

from paper2prod import kill
from paper2prod.alerts.ntfy import MAX_TEXT, Ntfy, NtfyError, scrub

SERVER = "https://ntfy.example.test"
TOPIC = "p2p-test_topic"


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("a test tried to open a real connection")

    monkeypatch.setattr(urllib.request, "urlopen", refuse)


class Transport:
    """Captures each request; answers with ``reply`` or raises ``error``."""

    def __init__(self, reply: bytes = b"", error: BaseException | None = None) -> None:
        self.requests: list[urllib.request.Request] = []
        self.timeouts: list[float] = []
        self.reply, self.error = reply, error

    def __call__(self, request: urllib.request.Request, timeout: float) -> bytes:
        self.requests.append(request)
        self.timeouts.append(timeout)
        if self.error is not None:
            raise self.error
        return self.reply

    @property
    def last(self) -> urllib.request.Request:
        return self.requests[-1]

    @property
    def body(self) -> dict:
        return json.loads(self.last.data)

    @property
    def raw(self) -> str:
        """The request body both as sent and decoded, to search for something that leaked."""
        return self.last.data.decode() + json.dumps(self.body, ensure_ascii=False)


def client(token: str | None = None, **kw) -> tuple[Ntfy, Transport]:
    transport = Transport(**kw)
    return Ntfy(SERVER, TOPIC, token, transport=transport), transport


# --- construction ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "server",
    ["http://ntfy.example.test", "http://10.0.0.5:8080", "ftp://ntfy.example.test", "", "ntfy.sh"],
)
def test_a_server_that_is_not_https_or_localhost_is_rejected(server):
    with pytest.raises(NtfyError):
        Ntfy(server, TOPIC, transport=Transport())


@pytest.mark.parametrize(
    "server",
    [SERVER, "http://localhost", "http://localhost:8080", "http://127.0.0.1:2586"],
)
def test_https_and_local_http_servers_are_accepted(server):
    assert Ntfy(server, TOPIC, transport=Transport()).server == server


@pytest.mark.parametrize(
    "server", ["http://localhost.example.test", "http://127.0.0.1.example.test:8080"]
)
def test_a_remote_http_server_whose_name_starts_like_localhost_is_rejected(server):
    with pytest.raises(NtfyError):
        Ntfy(server, TOPIC, transport=Transport())


def test_a_trailing_slash_is_stripped_from_the_server():
    ntfy = Ntfy(SERVER + "/", TOPIC, transport=Transport())
    assert ntfy.server == SERVER
    assert ntfy.ack_topic == TOPIC + "-ack"


@pytest.mark.parametrize(
    "topic", ["", "has space", "a/b", "a?b", "a.b", "tópico", "x" * 61, "a\nb", "a#b"]
)
def test_bad_topics_are_rejected(topic):
    with pytest.raises(NtfyError):
        Ntfy(SERVER, topic, transport=Transport())


@pytest.mark.parametrize("topic", ["a", "x" * 60, "Abc-123_z"])
def test_good_topics_are_accepted(topic):
    assert Ntfy(SERVER, topic, transport=Transport()).topic == topic


@pytest.mark.parametrize(
    "env",
    [
        {},
        {"NTFY_SERVER": SERVER},
        {"NTFY_TOPIC": TOPIC},
        {"NTFY_SERVER": "  ", "NTFY_TOPIC": TOPIC},
        {"NTFY_SERVER": SERVER, "NTFY_TOPIC": ""},
    ],
)
def test_from_env_needs_a_server_and_a_topic(env):
    with pytest.raises(NtfyError, match="NTFY_SERVER and NTFY_TOPIC"):
        Ntfy.from_env(env)


def test_from_env_reads_the_values_and_the_token_is_optional():
    plain = Ntfy.from_env({"NTFY_SERVER": f" {SERVER}/ ", "NTFY_TOPIC": f"{TOPIC} "})
    assert (plain.server, plain.topic, plain.token) == (SERVER, TOPIC, None)
    blank = Ntfy.from_env({"NTFY_SERVER": SERVER, "NTFY_TOPIC": TOPIC, "NTFY_TOKEN": "  "})
    assert blank.token is None
    with_token = Ntfy.from_env({"NTFY_SERVER": SERVER, "NTFY_TOPIC": TOPIC, "NTFY_TOKEN": "tk_1"})
    assert with_token.token == "tk_1"


def test_from_env_still_validates_the_server():
    with pytest.raises(NtfyError):
        Ntfy.from_env({"NTFY_SERVER": "http://ntfy.example.test", "NTFY_TOPIC": TOPIC})


# --- publish --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("level", "priority", "tags"),
    [("critical", 5, ["rotating_light"]), ("warning", 3, ["warning"]), ("info", 2, [])],
)
def test_publish_posts_json_to_the_server_root(level, priority, tags):
    ntfy, transport = client()
    ntfy.publish(level, "PAPER something", "what happened")
    request = transport.last
    assert request.full_url == SERVER + "/"
    assert request.get_method() == "POST"
    assert request.get_header("Content-type") == "application/json"
    assert transport.timeouts == [ntfy.timeout]
    assert transport.body == {
        "topic": TOPIC,
        "title": "PAPER something",
        "message": "what happened",
        "priority": priority,
        "tags": tags,
    }


def test_a_critical_alert_with_an_id_carries_one_acknowledge_button():
    ntfy, transport = client()
    ntfy.publish("critical", "PAPER gateway down", "text", alert_id="2026-11-27-gateway")
    assert transport.body["actions"] == [
        {
            "action": "http",
            "label": "Acknowledge",
            "url": f"{SERVER}/{TOPIC}-ack",
            "method": "POST",
            "body": "2026-11-27-gateway",
            "clear": True,
        }
    ]


def test_a_critical_alert_without_an_id_has_no_button():
    ntfy, transport = client()
    ntfy.publish("critical", "PAPER x", "text")
    assert "actions" not in transport.body
    ntfy.publish("critical", "PAPER x", "text", alert_id="")
    assert "actions" not in transport.body


@pytest.mark.parametrize("level", ["warning", "info"])
@pytest.mark.parametrize("token", [None, "tk_secret"])
def test_warning_and_info_never_carry_actions(level, token):
    ntfy, transport = client(token)
    ntfy.publish(level, "PAPER x", "text", alert_id="2026-11-27-3")
    assert "actions" not in transport.body


def test_the_main_token_authorises_the_request_and_never_rides_in_the_notification():
    """Everyone who can read the topic sees what is inside an action button."""
    ntfy, transport = client("tk_secret")
    ntfy.publish("critical", "PAPER x", "text", alert_id="id-1")
    assert transport.last.get_header("Authorization") == "Bearer tk_secret"
    (action,) = transport.body["actions"]
    assert "headers" not in action and "tk_secret" not in transport.raw


def test_only_a_separate_ack_token_is_put_on_the_button():
    ntfy, transport = client("tk_secret")
    ntfy.ack_token = "tk_ack_only"
    ntfy.publish("critical", "PAPER x", "text", alert_id="id-1")
    (action,) = transport.body["actions"]
    assert action["headers"] == {"Authorization": "Bearer tk_ack_only"}
    assert "tk_secret" not in transport.raw
    env = {"NTFY_SERVER": "https://ntfy.example.test", "NTFY_TOPIC": "t", "NTFY_ACK_TOKEN": "a"}
    assert Ntfy.from_env(env).ack_token == "a" and Ntfy.from_env(env).token is None


def test_without_a_token_neither_the_request_nor_the_button_authorises():
    ntfy, transport = client()
    ntfy.publish("critical", "PAPER x", "text", alert_id="id-1")
    assert transport.last.get_header("Authorization") is None
    assert not any(k.lower() == "authorization" for k, _ in transport.last.header_items())
    (action,) = transport.body["actions"]
    assert "headers" not in action


def test_long_text_is_cut_and_empty_text_falls_back_to_the_title():
    ntfy, transport = client()
    ntfy.publish("info", "PAPER t", "x" * 10_000)
    assert transport.body["message"] == "x" * 3500
    assert MAX_TEXT == 3500
    ntfy.publish("info", "PAPER t", "y" * 3500)
    assert len(transport.body["message"]) == 3500
    ntfy.publish("info", "PAPER the title", "")
    assert transport.body["message"] == "PAPER the title"
    ntfy.publish("info", "T" * 1000, "text")
    assert len(transport.body["title"]) <= 3500


def test_a_long_non_ascii_message_stays_under_the_ntfy_byte_limit():
    ntfy, transport = client()
    ntfy.publish("info", "PAPER t", "·" * 5000)
    assert len(transport.body["message"].encode("utf-8")) <= 4096


@pytest.mark.parametrize(
    "error",
    [
        urllib.error.URLError("no route"),
        urllib.error.HTTPError(SERVER, 500, "boom", None, None),  # type: ignore[arg-type]
        OSError("network down"),
        ConnectionResetError("reset"),
        TimeoutError("timed out"),
    ],
)
def test_a_failing_transport_is_always_an_ntfy_error(error):
    ntfy, _ = client(error=error)
    with pytest.raises(NtfyError, match="couldn't be reached"):
        ntfy.publish("critical", "PAPER x", "text", alert_id="id")
    with pytest.raises(NtfyError):
        ntfy.acknowledged("12h")


def test_a_reply_cut_short_is_an_ntfy_error_too():
    ntfy, _ = client(error=http.client.IncompleteRead(b""))
    with pytest.raises(NtfyError):
        ntfy.publish("critical", "PAPER x", "text", alert_id="id")


# --- scrub ----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("account", "digits"),
    [("DU1234567", "1234567"), ("U7654321", "7654321"), ("DF123456", "123456"), ("U1234", "1234")],
)
def test_scrub_masks_account_ids_inside_any_text(account, digits):
    for text in (
        account,
        f"account {account} is not the paper account",
        f"({account})",
        f"'{account}',",
        f"account={account};",
        f"x\n{account}\ty",
        f"{account}.",
        f"ibkr.paper.account_id is {account}, but",
    ):
        out = scrub(text)
        assert account not in out
        assert digits not in out
        assert "•••" in out


@pytest.mark.parametrize(
    "text",
    [
        "BUY 100 SPY at 587.25",
        "USD 1200.00 settled, US$1234567.89 unsettled",
        "U+0041 is the letter A",
        "session 2026-11-27, seq 12345678",
        "order O-20261127-000123 filled 1500 of 1500",
        "DU, DF and U are prefixes; U123 is too short",
        "QQQ IWM UPS DUK 12345",
        "",
    ],
)
def test_scrub_leaves_ordinary_words_and_numbers_alone(text):
    assert scrub(text) == text


def test_scrub_accepts_non_strings():
    assert scrub(12345678) == "12345678"  # type: ignore[arg-type]
    assert scrub(None) == "None"  # type: ignore[arg-type]


def test_published_title_and_message_never_carry_an_account_id():
    ntfy, transport = client()
    ntfy.publish(
        "critical",
        "PAPER wrong account DU1234567",
        "configured U7654321; the gateway reports DF123456 and DU1234567",
        alert_id="id-1",
    )
    for digits in ("1234567", "7654321", "123456"):
        assert digits not in transport.raw
    assert transport.body["title"].startswith("PAPER wrong account DU")
    # an empty message falls back to the title, which must be scrubbed on that path as well
    ntfy.publish("warning", "PAPER U7654321", "")
    assert "7654321" not in transport.raw


def test_an_account_id_straddling_the_length_cut_is_still_masked():
    ntfy, transport = client()
    ntfy.publish("info", "t" * 195 + " DU1234567", "m" * 3495 + " DU7654321 tail")
    for digits in ("1234", "7654", "123", "765"):
        assert digits not in transport.raw


def test_property_account_shaped_tokens_never_survive_publish():
    rng = random.Random(20261127)
    words = ["BUY", "SPY", "at", "587.25", "USD", "1200.00", "blocked:", "U+0041", "seq", "42"]
    seps = [" ", ", ", "; ", ": ", "\n", " (", ") ", "'", '"', "=", "/", ".", "-", "|", "[", "]"]
    for _ in range(400):
        accounts = [
            rng.choice(["DU", "DF", "U"])
            + "".join(rng.choice(string.digits) for _ in range(rng.randint(4, 10)))
            for _ in range(rng.randint(1, 4))
        ]
        parts: list[str] = []
        for account in accounts:
            parts += [rng.choice(words) for _ in range(rng.randint(0, 5))]
            parts.append(account)
        parts += [rng.choice(words) for _ in range(rng.randint(0, 5))]
        text = rng.choice(seps).join(parts) if rng.random() < 0.5 else ""
        if not text:
            text = "".join(p + rng.choice(seps) for p in parts)
        ntfy, transport = client()
        ntfy.publish(rng.choice(["critical", "warning", "info"]), text, text, alert_id="id")
        for account in accounts:
            digits = account.lstrip("DUF")
            assert account not in transport.raw, text
            assert digits not in transport.raw, text


@pytest.mark.parametrize(
    ("text", "digits"),
    [
        ("no file named account_DU1234567 in the folder", "1234567"),
        ("could not read U7654321_statement.csv", "7654321"),
        ("client id paper2prod_DF123456_kill", "123456"),
    ],
)
def test_an_account_id_next_to_an_underscore_is_masked(text, digits):
    ntfy, transport = client()
    ntfy.publish("critical", "PAPER the node stopped", text, alert_id="id")
    assert digits not in transport.raw


def test_the_kill_reports_masked_account_keeps_no_digits_once_published():
    ntfy, transport = client()
    ntfy.publish("critical", "PAPER kill fired", f"account: paper account {kill.mask('DU1234567')}")
    assert "4567" not in transport.raw


# --- acknowledged ---------------------------------------------------------------------------------


def lines(*items) -> bytes:
    return "\n".join(i if isinstance(i, str) else json.dumps(i) for i in items).encode() + b"\n"


def test_acknowledged_returns_message_bodies_and_the_last_message_id():
    reply = lines(
        {"id": "o1", "event": "open", "topic": TOPIC + "-ack"},
        {"id": "m1", "event": "message", "message": "2026-11-27-heartbeat"},
        {"id": "k1", "event": "keepalive"},
        "this is not json {",
        {"id": "m2", "event": "message", "message": " kill-2026-11-27T15:00:00+00:00 \n"},
        {"id": "k2", "event": "keepalive", "message": "not-an-ack"},
        ["a", "list"],
        "",
    )
    ntfy, transport = client(reply=reply)
    ids, since = ntfy.acknowledged("12h")
    assert ids == {"2026-11-27-heartbeat", "kill-2026-11-27T15:00:00+00:00"}
    assert since == "m2"
    request = transport.last
    assert request.full_url == f"{SERVER}/{TOPIC}-ack/json?poll=1&since=12h"
    assert request.get_method() == "GET"
    assert request.data is None


def test_acknowledged_passes_the_previous_id_as_since():
    ntfy, transport = client(reply=lines({"id": "m9", "event": "message", "message": "a"}))
    assert ntfy.acknowledged("m2") == ({"a"}, "m9")
    assert transport.last.full_url.endswith("/json?poll=1&since=m2")


@pytest.mark.parametrize("reply", [b"", b"\n\n", lines({"id": "k", "event": "keepalive"})])
def test_acknowledged_with_nothing_new_keeps_since(reply):
    ntfy, _ = client(reply=reply)
    assert ntfy.acknowledged("m2") == (set(), "m2")


def test_acknowledged_sends_the_token_and_survives_bad_bytes():
    ntfy, transport = client("tk_secret", reply=b"\xff\xfe\n" + lines({"event": "message"}))
    ids, since = ntfy.acknowledged("m2")
    assert since == "m2"  # a message without an id doesn't move the position
    assert ids == {""}
    assert transport.last.get_header("Authorization") == "Bearer tk_secret"


def test_the_server_and_topic_are_read_from_the_dotenv_file_when_not_in_the_environment(
    tmp_path, monkeypatch
):
    for name in ("NTFY_SERVER", "NTFY_TOPIC", "NTFY_TOKEN", "NTFY_ACK_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text(
        "TWS_PASSWORD_PAPER=not-for-us\n"
        "NTFY_SERVER=https://ntfy.example.test   # my server\n"
        'export NTFY_TOPIC="p2p-test-topic"\n'
        "NTFY_TOKEN=\n"
    )
    ntfy = Ntfy.from_env(env_file=env_file)
    assert (ntfy.server, ntfy.topic, ntfy.token) == (
        "https://ntfy.example.test",
        "p2p-test-topic",
        None,
    )
    monkeypatch.setenv("NTFY_TOPIC", "from-the-environment")  # the environment wins
    assert Ntfy.from_env(env_file=env_file).topic == "from-the-environment"
    with pytest.raises(NtfyError):
        Ntfy.from_env(env_file=tmp_path / "missing")
