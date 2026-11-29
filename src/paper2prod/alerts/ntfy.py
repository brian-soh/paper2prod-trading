"""The ntfy client: publish an alert, and read back which critical ones were acknowledged.

Nothing here knows about trading. Every outgoing text passes through ``scrub``, so an account
ID can't leave the machine even if it sits inside an error message.

The server, topic and optional token come from the environment (``NTFY_SERVER``, ``NTFY_TOPIC``,
``NTFY_TOKEN``), never from the repo: on a public server, whoever knows the topic can read it.
"""

from __future__ import annotations

import json
import os
import re
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

PRIORITY = {"critical": 5, "warning": 3, "info": 2}  # ntfy: 5 max, 3 default, 2 no sound
TAGS = {"critical": ["rotating_light"], "warning": ["warning"], "info": []}
_TOPIC = re.compile(r"[-_A-Za-z0-9]{1,60}")
# An IBKR account ID (paper DU…, live U…, and the advisor and institution prefixes), wherever it
# sits: beside punctuation, an underscore, or inside a file name. Also an already-masked one
# that still shows its last digits.
_ACCOUNT = re.compile(r"(?<![0-9])(DU|DF|DI|U|F|I)(?:\d{4,}|•+\d+)(?![0-9])", re.IGNORECASE)
MAX_TEXT = 3500  # ntfy treats messages over 4,096 bytes as attachments
LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")


class NtfyError(Exception):
    """ntfy isn't configured, or it couldn't be reached."""


def scrub(text: str) -> str:
    """Mask anything shaped like an IBKR account ID."""
    return _ACCOUNT.sub(lambda m: m.group(1) + "•••", str(text))


def _dotenv(path: Path) -> dict[str, str]:
    """The NTFY_* lines of a .env file. Nothing else in it is read."""
    out: dict[str, str] = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for line in lines:
        name, sep, value = line.partition("=")
        name = name.strip().removeprefix("export ").strip()
        if sep and name.startswith("NTFY_"):
            out[name] = value.split(" #", 1)[0].strip().strip("'\"")
    return out


def _fit(text: str, limit: int) -> str:
    """Cut to at most ``limit`` bytes of UTF-8, never in the middle of a character."""
    return text.encode("utf-8")[:limit].decode("utf-8", "ignore")


def _send(request: urllib.request.Request, timeout: float) -> bytes:
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


@dataclass
class Ntfy:
    server: str
    topic: str
    token: str | None = None
    # A token that may only write to the ack topic, if the server needs one for the phone's
    # Acknowledge button. It is the only credential ever put inside a notification.
    ack_token: str | None = None
    timeout: float = 10.0
    transport: Callable[[urllib.request.Request, float], bytes] = _send

    def __post_init__(self) -> None:
        self.server = self.server.rstrip("/")
        try:
            url = urllib.parse.urlsplit(self.server)
            host = url.hostname
        except ValueError:
            url, host = None, None
        local = url is not None and url.scheme == "http" and host in LOCAL_HOSTS
        if not host or not (url.scheme == "https" or local):
            raise NtfyError("NTFY_SERVER must be an https:// address (or http://localhost)")
        if not _TOPIC.fullmatch(self.topic or ""):
            raise NtfyError("NTFY_TOPIC must be 1-60 letters, digits, - or _")

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None, env_file: Path | None = None) -> Ntfy:
        """From the environment, or else from the project's ``.env`` file (gitignored)."""
        if env is None:
            env = _dotenv(env_file or Path(".env")) | dict(os.environ)
        server, topic = env.get("NTFY_SERVER", "").strip(), env.get("NTFY_TOPIC", "").strip()
        if not server or not topic:
            raise NtfyError(
                "set NTFY_SERVER and NTFY_TOPIC in .env (see .env.example) before sending alerts"
            )
        return cls(
            server,
            topic,
            env.get("NTFY_TOKEN", "").strip() or None,
            env.get("NTFY_ACK_TOKEN", "").strip() or None,
        )

    @property
    def ack_topic(self) -> str:
        return f"{self.topic}-ack"

    def _request(self, url: str, body: bytes | None = None) -> bytes:
        headers = {"Content-Type": "application/json"} if body is not None else {}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        request = urllib.request.Request(
            url, data=body, headers=headers, method="POST" if body is not None else "GET"
        )
        try:
            return self.transport(request, self.timeout)
        except Exception as exc:  # unreachable, refused, cut short: all the same to a caller
            raise NtfyError(f"ntfy couldn't be reached: {type(exc).__name__}: {exc}") from exc

    def publish(self, level: str, title: str, text: str, *, alert_id: str | None = None) -> None:
        """Send one alert. A critical one with an ``alert_id`` carries an Acknowledge button,
        which posts that ID to the ack topic."""
        message: dict[str, Any] = {
            "topic": self.topic,
            "title": _fit(scrub(title), 200),
            "message": _fit(scrub(text), MAX_TEXT) or _fit(scrub(title), 200),
            "priority": PRIORITY[level],
            "tags": TAGS[level],
        }
        if level == "critical" and alert_id:
            action: dict[str, Any] = {
                "action": "http",
                "label": "Acknowledge",
                "url": f"{self.server}/{self.ack_topic}",
                "method": "POST",
                "body": alert_id,
                "clear": True,
            }
            # Never the main token: everyone who can read the topic sees what is in an action.
            if self.ack_token:
                action["headers"] = {"Authorization": f"Bearer {self.ack_token}"}
            message["actions"] = [action]
        self._request(f"{self.server}/", json.dumps(message).encode())

    def acknowledged(self, since: str) -> tuple[set[str], str]:
        """Alert IDs acknowledged since ``since`` (a message ID, or a duration such as "12h"),
        and the value to pass next time."""
        raw = self._request(f"{self.server}/{self.ack_topic}/json?poll=1&since={since}")
        ids: set[str] = set()
        for line in raw.decode("utf-8", "replace").splitlines():
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict) and item.get("event") == "message":
                ids.add(str(item.get("message", "")).strip())
                since = str(item.get("id") or since)
        return ids, since
