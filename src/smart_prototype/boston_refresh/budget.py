"""Durable model-call ceiling, including retries and uncertain in-flight charges."""

import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from curb_utils.ai_client import GeminiOptions


class BudgetExceeded(RuntimeError):
    pass


class ModelBudget:
    # Conservative bound for one Flash request: 1M input + 65K output tokens.
    # Actual fixed one-image requests are much smaller. Unknown failed charges
    # retain this reservation; cached results never reserve another request.
    RESERVATION_USD = 1.10

    def __init__(self, path: Path, ceiling: float, initial_cost: float = 2.0) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path, self.ceiling = path, ceiling
        # The connection context ends the transaction. closing() releases the file.
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS total "
                "(id INTEGER PRIMARY KEY, amount REAL NOT NULL)"
            )
            conn.execute("INSERT OR IGNORE INTO total VALUES (1,?)", (initial_cost,))
            conn.execute(
                "CREATE TABLE IF NOT EXISTS requests "
                "(id TEXT PRIMARY KEY, cost REAL NOT NULL, status TEXT NOT NULL)"
            )

    async def reserve(self, options: GeminiOptions) -> str:
        if options.model != "gemini-3.8-flash" or datetime.now(UTC).year != 2026:
            raise BudgetExceeded("Verify the model price before starting more calls")
        ticket = uuid4().hex
        with closing(sqlite3.connect(self.path, timeout=30)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            total = conn.execute("SELECT amount FROM total WHERE id=1").fetchone()[0]
            if total + self.RESERVATION_USD > self.ceiling:
                raise BudgetExceeded(
                    "Model spending ceiling reached; progress preserved"
                )
            conn.execute(
                "UPDATE total SET amount=amount+? WHERE id=1", (self.RESERVATION_USD,)
            )
            conn.execute(
                "INSERT INTO requests VALUES (?,?,?)",
                (ticket, self.RESERVATION_USD, "reserved_or_unknown"),
            )
        return ticket

    async def record(self, ticket: str, usage) -> None:
        if usage is None:
            return
        payload = usage.model_dump(mode="json")
        # Missing usage is not a zero-cost response.
        if payload.get("prompt_token_count") is None:
            return
        cost = (
            (payload["prompt_token_count"] or 0) * 0.75
            + (
                (payload.get("candidates_token_count") or 0)
                + (payload.get("thoughts_token_count") or 0)
            )
            * 3.75
        ) / 1_000_000
        with closing(sqlite3.connect(self.path, timeout=30)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            previous = conn.execute(
                "SELECT cost,status FROM requests WHERE id=?", (ticket,)
            ).fetchone()
            if previous is None or previous[1] != "reserved_or_unknown":
                raise ValueError("Unknown or already settled model reservation")
            conn.execute(
                "UPDATE total SET amount=amount+? WHERE id=1", (cost - previous[0],)
            )
            conn.execute(
                "UPDATE requests SET cost=?,status='reported' WHERE id=?",
                (cost, ticket),
            )
        if cost > self.RESERVATION_USD:
            raise BudgetExceeded(
                "Provider usage exceeded the per-request bound; verify pricing"
            )

    def summary(self) -> dict:
        with closing(sqlite3.connect(self.path)) as conn:
            return {
                "ceiling_usd": self.ceiling,
                "accounted_usd": conn.execute(
                    "SELECT amount FROM total WHERE id=1"
                ).fetchone()[0],
                "unknown_or_inflight_requests": conn.execute(
                    "SELECT count(*) FROM requests WHERE status='reserved_or_unknown'"
                ).fetchone()[0],
                "pricing_source": "https://ai.google.dev/gemini-api/docs/pricing",
                "pricing_valid_through": "2026-12-31",
            }
