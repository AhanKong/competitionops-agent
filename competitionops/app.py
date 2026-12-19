"""CompetitionOps Agent: Planner / Executor / Auditor.

Dependency-free multi-agent system for competition operations.
Planner builds a daily plan respecting probe quota and sealed status;
Executor records single-variable probes (keep/sealed); Auditor runs a
preflight scan (extension, empty file, secret patterns, placeholders)
and keeps an append-only audit ledger in SQLite (competitions, probes,
submissions, audit).

    GET  /              dashboard (seeded demo data)
    GET  /api/plan      Planner daily plan
    GET  /api/audit     Auditor ledger
    POST /api/preflight Auditor preflight scan
    POST /api/probe     Executor probe recording

Honest scope: no LLM connected, no authentication, seeded demo data.
Run: python3 -m competitionops.app  (HOST/PORT, default port 8765)
"""

from __future__ import annotations

import html
import json
import os
import re
import sqlite3
from datetime import date, datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# Each planned probe may be attempted up to this many times.
ATTEMPT_MULT = 4

ALLOWED_EXTENSIONS = {
    ".py", ".md", ".txt", ".json", ".js", ".html", ".css",
    ".srt", ".toml", ".yml", ".yaml", ".gitignore",
}
ALLOWED_BASENAMES = {"Dockerfile", "LICENSE", ".gitignore"}

SECRET_PATTERNS = [
    ("aws-access-key", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("github-token", re.compile(r"gh[pousr]_[A-Za-z0-9_]{20,}")),
    ("openai-key", re.compile(r"sk-[A-Za-z0-9_-]{20,}")),
    ("private-key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("generic-secret", re.compile(
        r"(?i)(api[_-]?key|secret|password|passwd|token)\s*[:=]\s*['\"][^'\"]{8,}['\"]")),
]
PLACEHOLDER_PATTERNS = [
    ("todo", re.compile(r"\bTODO\b")),
    ("fixme", re.compile(r"\bFIXME\b")),
    ("placeholder", re.compile(r"(?i)\bplaceholder\b")),
    ("lorem", re.compile(r"(?i)lorem\s+ipsum")),
    ("tbd", re.compile(r"\bTBD\b")),
    ("xxx", re.compile(r"\bXXX\b")),
    ("changeme", re.compile(r"(?i)change[_-]?me")),
]

# Active quotas sum to 14; including the sealed contest the gross
# quota is 15, but a sealed competition is never scheduled.
SEED_COMPETITIONS = [
    ("demo-hackathon", "Demo Hackathon", "Devpost", "2026-12-31", 8, "active"),
    ("demo-challenge", "Demo Challenge", "Devpost", "2027-01-15", 6, "active"),
    ("sealed-contest", "Sealed Contest", "Devpost", "2026-12-20", 1, "sealed"),
]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Ledger:
    """SQLite ledger: competitions / probes / submissions / audit."""

    def __init__(self, db_path: str | Path = ":memory:"):
        self.conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS competitions (
                id TEXT PRIMARY KEY, name TEXT NOT NULL,
                platform TEXT NOT NULL DEFAULT '',
                deadline TEXT NOT NULL DEFAULT '',
                quota INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'active');
            CREATE TABLE IF NOT EXISTS probes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                competition_id TEXT NOT NULL REFERENCES competitions(id),
                variable TEXT NOT NULL, value TEXT NOT NULL,
                outcome TEXT NOT NULL CHECK (outcome IN ('keep', 'sealed')),
                created_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS submissions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                competition_id TEXT NOT NULL REFERENCES competitions(id),
                title TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'draft',
                created_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                actor TEXT NOT NULL, action TEXT NOT NULL,
                details TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL);
            """)
        self.conn.commit()
        self.seed_demo()

    def seed_demo(self) -> None:
        if self.conn.execute("SELECT COUNT(*) FROM competitions").fetchone()[0]:
            return
        self.conn.executemany(
            "INSERT INTO competitions VALUES (?, ?, ?, ?, ?, ?)",
            SEED_COMPETITIONS)
        self.conn.execute(
            "INSERT INTO submissions (competition_id, title, status, created_at)"
            " VALUES (?, ?, ?, ?)",
            ("demo-hackathon", "CompetitionOps Agent", "draft", _now()))
        self.conn.commit()
        self.log("system", "seed_demo", {"competitions": len(SEED_COMPETITIONS)})

    def log(self, actor: str, action: str, details: dict | None = None) -> None:
        self.conn.execute(
            "INSERT INTO audit (actor, action, details, created_at)"
            " VALUES (?, ?, ?, ?)",
            (actor, action, json.dumps(details or {}), _now()))
        self.conn.commit()

    def competitions(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM competitions ORDER BY deadline, id").fetchall()
        return [dict(r) for r in rows]

    def get_competition(self, competition_id: str) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM competitions WHERE id = ?",
            (competition_id,)).fetchone()
        return dict(row) if row else None

    def probe_count(self, competition_id: str) -> int:
        return self.conn.execute(
            "SELECT COUNT(*) FROM probes WHERE competition_id = ?",
            (competition_id,)).fetchone()[0]

    def audit_entries(self, limit: int = 100) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM audit ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        entries = []
        for r in rows:
            entry = dict(r)
            try:
                entry["details"] = json.loads(entry["details"])
            except (TypeError, ValueError):
                pass
            entries.append(entry)
        return entries

    def close(self) -> None:
        self.conn.close()


class Planner:
    """Daily plan respecting quota; sealed competitions get none."""

    def __init__(self, ledger: Ledger):
        self.ledger = ledger

    def daily_plan(self, on: date | None = None) -> dict:
        on = on or date.today()
        items = []
        for comp in self.ledger.competitions():
            used = self.ledger.probe_count(comp["id"])
            sealed = comp["status"] == "sealed"
            quota = 0 if sealed else int(comp["quota"])
            remaining = max(quota - used, 0)
            if sealed:
                action = "sealed: no probes scheduled"
            elif remaining:
                action = "run %d single-variable probe(s)" % remaining
            else:
                action = "quota exhausted: review kept probes"
            items.append({
                "competition_id": comp["id"], "name": comp["name"],
                "platform": comp["platform"], "deadline": comp["deadline"],
                "status": comp["status"], "sealed": sealed,
                "quota": quota, "gross_quota": int(comp["quota"]),
                "used": used, "remaining": remaining,
                "attempts": remaining * ATTEMPT_MULT, "action": action,
            })
        plan = {
            "date": on.isoformat(), "items": items,
            "total_quota": sum(i["quota"] for i in items),
            "gross_quota": sum(i["gross_quota"] for i in items),
            "total_remaining": sum(i["remaining"] for i in items),
            "attempt_mult": ATTEMPT_MULT,
            "total_attempts": sum(i["attempts"] for i in items),
        }
        self.ledger.log("planner", "daily_plan",
                        {"date": plan["date"],
                         "total_remaining": plan["total_remaining"]})
        return plan


class Executor:
    """Records probes; each probe changes exactly one variable."""

    def __init__(self, ledger: Ledger):
        self.ledger = ledger

    def record_probe(self, competition_id: str, variable=None, value=None,
                     outcome: str = "keep", changes: dict | None = None) -> dict:
        if changes is not None:
            if not isinstance(changes, dict) or len(changes) != 1:
                raise ValueError("a probe must change exactly one variable")
            variable, value = next(iter(changes.items()))
        if isinstance(variable, (list, tuple, dict)):
            if len(variable) != 1:
                raise ValueError("a probe must change exactly one variable")
            variable = (next(iter(variable)) if isinstance(variable, dict)
                        else variable[0])
        if not variable or not isinstance(variable, str):
            raise ValueError("a probe must name exactly one variable")
        if value is None:
            raise ValueError("a probe must give the new value for its variable")
        if outcome not in ("keep", "sealed"):
            raise ValueError("outcome must be 'keep' or 'sealed'")
        comp = self.ledger.get_competition(competition_id)
        if comp is None:
            raise ValueError("unknown competition: %s" % competition_id)
        if comp["status"] == "sealed":
            raise ValueError("competition is sealed: %s" % competition_id)
        if self.ledger.probe_count(competition_id) >= int(comp["quota"]):
            raise ValueError("probe quota exhausted for %s" % competition_id)
        cur = self.ledger.conn.execute(
            "INSERT INTO probes (competition_id, variable, value, outcome,"
            " created_at) VALUES (?, ?, ?, ?, ?)",
            (competition_id, variable, str(value), outcome, _now()))
        self.ledger.conn.commit()
        probe = {"id": cur.lastrowid, "competition_id": competition_id,
                 "variable": variable, "value": str(value), "outcome": outcome}
        self.ledger.log("executor", "record_probe", probe)
        return probe


class Auditor:
    """Preflight scan over all candidate files, plus the audit ledger."""

    def __init__(self, ledger: Ledger):
        self.ledger = ledger

    def preflight(self, files) -> dict:
        if isinstance(files, dict):
            files = files.get("files") or [files]
        if not isinstance(files, list) or not files:
            raise ValueError("preflight needs a non-empty list of files")
        issues = []
        for item in files:
            if isinstance(item, str):
                item = {"name": item, "content": ""}
            name = str(item.get("name") or item.get("path") or "")
            content = item.get("content")
            if content is None:
                content = item.get("text") or ""
            content = str(content)
            base, suffix = Path(name).name, Path(name).suffix.lower()
            if base not in ALLOWED_BASENAMES and suffix not in ALLOWED_EXTENSIONS:
                issues.append({"file": name, "rule": "extension",
                               "detail": "disallowed extension: %s"
                                         % (suffix or "(none)")})
            if not content.strip():
                issues.append({"file": name, "rule": "empty",
                               "detail": "file is empty"})
                continue
            for rule, pattern in SECRET_PATTERNS:
                if pattern.search(content):
                    issues.append({"file": name, "rule": "secret",
                                   "detail": "possible secret (%s)" % rule})
            for rule, pattern in PLACEHOLDER_PATTERNS:
                if pattern.search(content):
                    issues.append({"file": name, "rule": "placeholder",
                                   "detail": "placeholder marker (%s)" % rule})
        result = {"ok": not issues, "checked": len(files), "issues": issues}
        self.ledger.log("auditor", "preflight",
                        {"checked": len(files), "ok": result["ok"],
                         "issues": len(issues)})
        return result

    def audit(self) -> dict:
        return {"entries": self.ledger.audit_entries()}


class CompetitionOps:
    """Facade wiring Planner, Executor and Auditor over one Ledger."""

    def __init__(self, db_path: str | Path = ":memory:"):
        self.ledger = Ledger(db_path)
        self.planner = Planner(self.ledger)
        self.executor = Executor(self.ledger)
        self.auditor = Auditor(self.ledger)

    def daily_plan(self, on: date | None = None) -> dict:
        return self.planner.daily_plan(on)

    def record_probe(self, *args, **kwargs) -> dict:
        return self.executor.record_probe(*args, **kwargs)

    def preflight(self, files) -> dict:
        return self.auditor.preflight(files)

    def audit(self) -> dict:
        return self.auditor.audit()


def make_handler(app: CompetitionOps):
    class Handler(BaseHTTPRequestHandler):
        def _send(self, status, body, content_type):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status, payload):
            self._send(status, json.dumps(payload).encode(),
                       "application/json; charset=utf-8")

        def _read_json(self):
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            return json.loads(raw.decode() or "{}")

        def do_GET(self):  # noqa: N802 - stdlib handler API
            path = self.path.split("?", 1)[0]
            if path == "/api/plan":
                self._json(200, app.daily_plan())
            elif path == "/api/audit":
                self._json(200, app.audit())
            elif path == "/":
                plan = app.daily_plan()
                rows = "".join(
                    "<li>%s (%s) - quota %d, remaining %d - %s</li>" % (
                        html.escape(i["name"]), html.escape(i["status"]),
                        i["quota"], i["remaining"], html.escape(i["action"]))
                    for i in plan["items"])
                page = ("<!doctype html><title>CompetitionOps Agent</title>"
                        "<h1>CompetitionOps Agent</h1>"
                        "<p>Planner / Executor / Auditor. Seeded demo data; "
                        "no LLM connected, no authentication.</p>"
                        "<ul>%s</ul>" % rows)
                self._send(200, page.encode(), "text/html; charset=utf-8")
            else:
                self._json(404, {"error": "not found: %s" % path})

        def do_POST(self):  # noqa: N802 - stdlib handler API
            path = self.path.split("?", 1)[0]
            try:
                payload = self._read_json()
                if path == "/api/preflight":
                    self._json(200, app.preflight(payload))
                elif path == "/api/probe":
                    probe = app.record_probe(
                        payload.get("competition_id")
                        or payload.get("competition"),
                        variable=payload.get("variable"),
                        value=payload.get("value"),
                        outcome=payload.get("outcome", "keep"),
                        changes=payload.get("changes"))
                    self._json(201, {"probe": probe})
                else:
                    self._json(404, {"error": "not found: %s" % path})
            except (ValueError, TypeError, json.JSONDecodeError) as exc:
                self._json(400, {"error": str(exc)})

        def log_message(self, *args):
            pass

    return Handler


def main() -> None:
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8765"))
    db_path = os.environ.get("COMPOPS_DB", "/tmp/compops.db")
    app = CompetitionOps(db_path)
    server = ThreadingHTTPServer((host, port), make_handler(app))
    print("CompetitionOps Agent listening on %s:%d" % (host, port), flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
