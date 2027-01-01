"""Cloud API and persistent local storage for the packing-box QC station."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator
from urllib.parse import urlsplit

import requests


CONFIG_PATH = Path(__file__).with_name("qc_device_config.json")
REQUEST_TIMEOUT = (5, 30)


class QCDeviceClientError(RuntimeError):
    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class QCSyncResult:
    uploaded_count: int
    pending_count: int
    error: str | None
    uploaded_batch_ids: tuple[str, ...]


def measurement_timestamp_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _load_config(path: Path) -> dict[str, str]:
    try:
        with path.open(encoding="utf-8") as config_file:
            config = json.load(config_file)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise QCDeviceClientError(f"Could not read QC device config: {exc}") from exc

    if not isinstance(config, dict) or any(not isinstance(value, str) for value in config.values()):
        raise QCDeviceClientError("QC device config must contain string settings in a JSON object.")
    return config


def _server_base(value: str) -> str:
    try:
        url = urlsplit(value if "://" in value else f"https://{value}")
        host = url.hostname
        port = url.port
    except ValueError as exc:
        raise QCDeviceClientError("Check WIDTH_DEVICE_API_BASE in qc_device_config.json.") from exc

    if url.scheme not in ("http", "https") or not host or url.username is not None or any(
        character.isspace() for character in url.netloc
    ):
        raise QCDeviceClientError("Check WIDTH_DEVICE_API_BASE in qc_device_config.json.")

    if url.scheme == "http" and host.endswith(".vercel.app"):
        url = url._replace(scheme="https", netloc=host if port == 80 else url.netloc)

    path = url.path.rstrip("/")
    if path == "/qc-width-tracker":
        path = ""
    return url._replace(path=path, query="", fragment="").geturl()


class QCDeviceClient:
    """Keep the article cache and unacknowledged batches in a local SQLite file."""

    def __init__(self, config_path: Path = CONFIG_PATH) -> None:
        config_path = Path(config_path)
        config = _load_config(config_path)
        self.api_base = (
            os.getenv("WIDTH_DEVICE_API_BASE", "").strip()
            or config.get("WIDTH_DEVICE_API_BASE", "").strip()
            or "http://localhost:3000"
        )
        self.device_token = os.getenv("WIDTH_DEVICE_TOKEN", "").strip() or config.get("WIDTH_DEVICE_TOKEN", "").strip()
        database_name = os.getenv("WIDTH_QC_DB_PATH") or config.get("WIDTH_QC_DB_PATH")
        self.database_path = config_path.parent / Path(database_name or "qc_width_tracker.sqlite3").expanduser()
        self._sync_lock = threading.Lock()

        try:
            self.database_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise QCDeviceClientError(f"Could not create QC storage directory: {exc}") from exc

        with self._database() as database:
            database.executescript("""
                CREATE TABLE IF NOT EXISTS qc_articles (
                    id TEXT PRIMARY KEY NOT NULL,
                    article_number TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS qc_pending_batches (
                    client_batch_id TEXT PRIMARY KEY NOT NULL,
                    payload TEXT NOT NULL
                );
            """)

    @contextmanager
    def _database(self) -> Iterator[sqlite3.Connection]:
        try:
            database = sqlite3.connect(self.database_path)
            try:
                with database:
                    yield database
            finally:
                database.close()
        except sqlite3.Error as exc:
            raise QCDeviceClientError(f"QC local storage error: {exc}") from exc

    def _request_json(self, method: str, endpoint: str, payload: dict | None = None) -> dict:
        if not self.device_token:
            raise QCDeviceClientError("WIDTH_DEVICE_TOKEN is required for cloud sync.")

        api_base = _server_base(self.api_base)
        operation = "Article download" if method == "GET" else "Batch upload"
        try:
            response = requests.request(
                method,
                f"{api_base}{endpoint}",
                headers={"Authorization": f"Bearer {self.device_token}"},
                json=payload,
                timeout=REQUEST_TIMEOUT,
                allow_redirects=False,
            )
        except requests.RequestException as exc:
            raise QCDeviceClientError("Could not reach the QC server. Check the connection and server address.") from exc

        try:
            body = response.json()
        except ValueError:
            body = None

        if response.status_code != 200:
            reason = body.get("message") if isinstance(body, dict) else None
            message = f"{operation} failed (HTTP {response.status_code})."
            if isinstance(reason, str) and reason.strip():
                message = f"{message} {reason}"
            elif response.status_code == 400 or 300 <= response.status_code < 400:
                message = f"{message} Check WIDTH_DEVICE_API_BASE in qc_device_config.json."
            raise QCDeviceClientError(message, response.status_code)
        if not isinstance(body, dict):
            raise QCDeviceClientError("QC server returned an invalid response.")

        return body

    def cached_articles(self) -> list[dict[str, str]]:
        with self._database() as database:
            rows = database.execute("SELECT id, article_number FROM qc_articles ORDER BY article_number").fetchall()
        return [{"id": article_id, "article_number": number} for article_id, number in rows]

    def refresh_articles(self) -> list[dict[str, str]]:
        response = self._request_json("GET", "/api/device/qc/articles")
        articles = response.get("articles")
        if not isinstance(articles, list):
            raise QCDeviceClientError("QC server returned an invalid article list.")

        rows = []
        for article in articles:
            if not isinstance(article, dict):
                raise QCDeviceClientError("QC server returned an invalid article.")
            article_id, number = article.get("id"), article.get("article_number")
            if not isinstance(article_id, str) or not article_id or not isinstance(number, str) or not number:
                raise QCDeviceClientError("QC server returned an invalid article.")
            rows.append((article_id, number))

        with self._database() as database:
            database.execute("DELETE FROM qc_articles")
            database.executemany("INSERT INTO qc_articles (id, article_number) VALUES (?, ?)", rows)
        return self.cached_articles()

    def enqueue_batch(
        self,
        article_id: str,
        batch_number: str,
        measurements: list[dict],
        client_batch_id: str | None = None,
    ) -> str:
        """Commit a batch to disk before the operator's working copy is cleared."""
        if not article_id or not batch_number or not measurements:
            raise QCDeviceClientError("An article, batch number and at least one measurement are required.")

        client_batch_id = client_batch_id or str(uuid.uuid4())
        payload = {
            "client_batch_id": client_batch_id,
            "article_id": article_id,
            "batch_number": batch_number,
            "measurements": measurements,
        }
        try:
            serialized = json.dumps(payload, allow_nan=False, sort_keys=True)
        except (TypeError, ValueError) as exc:
            raise QCDeviceClientError("QC batch contains an invalid measurement.") from exc

        with self._database() as database:
            insert = database.execute(
                """INSERT INTO qc_pending_batches (client_batch_id, payload) VALUES (?, ?)
                   ON CONFLICT (client_batch_id) DO NOTHING""",
                (client_batch_id, serialized),
            )
            if insert.rowcount == 0:
                (queued_payload,) = database.execute(
                    "SELECT payload FROM qc_pending_batches WHERE client_batch_id = ?",
                    (client_batch_id,),
                ).fetchone()
                if queued_payload != serialized:
                    raise QCDeviceClientError("This QC batch ID is already queued with different measurements.")
        return client_batch_id

    def pending_count(self) -> int:
        with self._database() as database:
            (count,) = database.execute("SELECT COUNT(*) FROM qc_pending_batches").fetchone()
        return count

    def sync_pending(self) -> QCSyncResult:
        """Attempt each queued batch and retain it until the server confirms it."""
        with self._sync_lock:
            return self._sync_pending()

    def _sync_pending(self) -> QCSyncResult:
        with self._database() as database:
            batch_ids = database.execute("SELECT client_batch_id FROM qc_pending_batches ORDER BY rowid").fetchall()

        uploaded = []
        error = None
        for (batch_id,) in batch_ids:
            with self._database() as database:
                row = database.execute(
                    "SELECT payload FROM qc_pending_batches WHERE client_batch_id = ?", (batch_id,)
                ).fetchone()
            if row is None:
                continue

            payload = json.loads(row[0])
            try:
                receipt = self._request_json("POST", "/api/device/qc/batches", payload)
                if (
                    receipt.get("success") is not True
                    or receipt.get("client_batch_id") != batch_id
                    or receipt.get("rows_stored") != len(payload["measurements"])
                ):
                    raise QCDeviceClientError("QC server did not confirm the saved measurements.")
            except QCDeviceClientError as exc:
                error = error or str(exc)
                if exc.status_code in (400, 404, 409, 413, 422):
                    continue
                break

            with self._database() as database:
                database.execute("DELETE FROM qc_pending_batches WHERE client_batch_id = ?", (batch_id,))
            uploaded.append(batch_id)

        return QCSyncResult(
            uploaded_count=len(uploaded),
            pending_count=self.pending_count(),
            error=error,
            uploaded_batch_ids=tuple(uploaded),
        )
