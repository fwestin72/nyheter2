"""Gemensam testmiljö: ingen riktig RSS, inget riktigt API och ingen riktig SMTP.

Miljövariablerna måste sättas innan app.config importeras, eftersom config läser dem vid import.
"""
import datetime as dt
import json
import os
import tempfile

_tmp = tempfile.mkdtemp(prefix="nyhetsapp-test-")
_feeds = os.path.join(_tmp, "feeds.txt")
with open(_feeds, "w", encoding="utf-8") as f:
    f.write("Test | Sverige | https://example.invalid/rss\n")

os.environ.update(
    DB_PATH=os.path.join(_tmp, "start.db"),
    FEEDS_FILE=_feeds,
    SMTP_HOST="smtp.invalid",
    MAIL_FROM="Nyheter <nyheter@example.invalid>",
    MAIL_TO="admin@example.invalid",
    POP3_HOST="",
    CLAUDE_MODEL="claude-haiku-5-5",
    CLUSTER_MODEL="",
    WRITE_MODEL="",
    MAX_STORIES="3",
)
os.environ.pop("ANTHROPIC_API_KEY", None)

import anthropic  # noqa: E402
import pytest  # noqa: E402

try:  # Anthropic-SDK 2.x använder httpx2, äldre versioner httpx
    import httpx2 as httpx  # noqa: E402
except ImportError:  # pragma: no cover
    import httpx  # noqa: E402

from app import config, db, mailer, pipeline  # noqa: E402

CLUSTER_OK = "Sverige | Händelse A | 1, 2\nEuropa | Händelse B | 3, 4\nVärlden | Händelse C | 5, 6"
STORY_OK = "RUBRIK: En rubrik\nTEXT:\nDet här är en tillräckligt lång nyhetstext om händelsen som hänt i dag."


def ok(text):
    return lambda: httpx.Response(200, json={
        "id": "msg_test", "type": "message", "role": "assistant", "model": "claude-haiku-5-5",
        "content": [{"type": "text", "text": text}], "stop_reason": "end_turn", "stop_sequence": None,
        "usage": {"input_tokens": 100, "output_tokens": 20},
    })


def err(status, etype, code=None):
    e = {"type": etype, "message": "testfel"}
    if code:
        e["details"] = {"error_code": code}
    return lambda: httpx.Response(status, json={"type": "error", "error": e})


BILLING = err(402, "billing_error")
SPEND_LIMIT = err(429, "rate_limit_error", "enforced_spend_limit_reached")
BAD_REQUEST = err(400, "invalid_request_error")


class FakeSMTP:
    def __init__(self, sent):
        self.sent = sent

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def send_message(self, msg):
        self.sent.append((msg["To"], msg["Subject"]))


def _fake_fetch(conn, feeds, hours):
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    for i in range(1, 9):
        conn.execute(
            "INSERT OR IGNORE INTO articles(id, source, region, url, title, summary, published, fetched_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (i, f"Källa{i}", "Sverige", f"https://example.invalid/{i}", f"Rubrik {i}", "Ingress", now, now),
        )
    conn.commit()


class App:
    """Styr de falska API-svaren och samlar upp skickade mejl och API-anrop."""

    def __init__(self, monkeypatch):
        self.sent = []
        self.calls = []
        self.prompts = []  # (typ, prompt) för varje API-anrop
        self.bodies = []   # (typ, hela JSON-anropet) för varje API-anrop
        self._mp = monkeypatch
        monkeypatch.setattr(mailer, "_smtp", lambda: FakeSMTP(self.sent))
        monkeypatch.setattr(pipeline, "fetch_feeds", _fake_fetch)
        monkeypatch.setattr(pipeline, "article_body", lambda conn, a: "Brödtext om händelsen. " * 5)

    def feeds(self, ok_count, failed_count):
        """Låter hämtningen rapportera så många fungerande respektive trasiga flöden i feed_status."""
        def fetch(conn, feeds, hours):
            _fake_fetch(conn, feeds, hours)
            now = db.now_utc()
            for i in range(ok_count + failed_count):
                bad = i >= ok_count
                conn.execute(
                    "INSERT OR REPLACE INTO feed_status(url, source, last_checked, ok, items, error) VALUES (?,?,?,?,?,?)",
                    (f"https://example.invalid/feed{i}", f"Flöde{i}", now, 0 if bad else 1, 0 if bad else 5,
                     "403 Forbidden" if bad else None),
                )
            conn.commit()

        self._mp.setattr(pipeline, "fetch_feeds", fetch)

    def api(self, cluster, write):
        """Sätter vad API:t svarar på grupperingsanropet respektive skrivanropen."""
        def handler(request):
            body = json.loads(request.content)
            prompt = body["messages"][0]["content"]
            is_cluster = "Gruppera artiklar" in prompt
            self.calls.append("cluster" if is_cluster else "write")
            self.prompts.append(("cluster" if is_cluster else "write", prompt))
            self.bodies.append(("cluster" if is_cluster else "write", body))
            return (cluster if is_cluster else write)()

        self._mp.setattr(pipeline, "_client", lambda: anthropic.Anthropic(
            api_key="test", max_retries=0, http_client=httpx.Client(transport=httpx.MockTransport(handler))))

    def run(self):
        """Kör en körning och returnerar raden i runs."""
        self.sent.clear()
        self.calls.clear()
        self.prompts.clear()
        self.bodies.clear()
        pipeline.run_once()
        with db.connect() as conn:
            return dict(conn.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 1").fetchone())


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "nyheter.db"))
    db.init()
    return App(monkeypatch)
