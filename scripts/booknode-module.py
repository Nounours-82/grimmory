#!/usr/bin/env python3
"""Service Booknode compagnon pour Grimmory, accessible via le relais Grimmory."""

import argparse
from collections import defaultdict
from contextlib import contextmanager, closing
from dataclasses import dataclass, field
from functools import lru_cache
from hmac import compare_digest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import import_module
import json
import os
from pathlib import Path
import re
import sqlite3
from threading import RLock, Thread
from time import monotonic, sleep
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from uuid import uuid4

booknode = import_module("update-booknode-series")


class RequestError(ValueError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class Catalogue:
    def __init__(self, path):
        self.path = path
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS links (
                    book_id INTEGER PRIMARY KEY,
                    status TEXT NOT NULL,
                    book_url TEXT,
                    series_url TEXT,
                    scanned_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS preferences (
                    user_id INTEGER PRIMARY KEY,
                    mode TEXT NOT NULL
                );
                """)

    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    def links(self):
        with self.connect() as db:
            return {row["book_id"]: dict(row) for row in db.execute("SELECT * FROM links")}

    def save_link(self, book_id, status, book_url=None, series_url=None):
        with self.connect() as db:
            db.execute("""
                INSERT INTO links (book_id, status, book_url, series_url) VALUES (?, ?, ?, ?)
                ON CONFLICT (book_id) DO UPDATE SET status = excluded.status,
                    book_url = excluded.book_url, series_url = excluded.series_url,
                    scanned_at = CURRENT_TIMESTAMP
                """, (book_id, status, book_url, series_url))

    def forget_link(self, book_id):
        with self.connect() as db:
            db.execute("DELETE FROM links WHERE book_id = ?", (book_id,))

    def mode(self, user_id):
        with self.connect() as db:
            row = db.execute("SELECT mode FROM preferences WHERE user_id = ?", (user_id,)).fetchone()
            return row["mode"] if row else "fill"

    def save_mode(self, user_id, mode):
        with self.connect() as db:
            db.execute("""
                INSERT INTO preferences (user_id, mode) VALUES (?, ?)
                ON CONFLICT (user_id) DO UPDATE SET mode = excluded.mode
                """, (user_id, mode))


@dataclass
class Job:
    owner: int
    kind: str
    mode: str = "fill"
    id: str = field(default_factory=lambda: uuid4().hex)
    state: str = "running"
    done: int = 0
    total: int = 0
    warnings: list = field(default_factory=list)
    plans: dict = field(default_factory=dict)
    updated: int = 0

    def payload(self):
        proposals = []
        if self.state == "preview":
            for book_id, (book, target) in self.plans.items():
                metadata = book["metadata"]
                proposals.append({
                    "bookId": book_id,
                    "title": metadata["title"],
                    "fields": [{"name": name, "current": current_value(book, name), "proposed": value}
                               for name, value in target.items()],
                })
        return {
            "id": self.id, "kind": self.kind, "state": self.state, "mode": self.mode,
            "done": self.done, "total": self.total, "updated": self.updated,
            "warnings": self.warnings, "proposals": proposals,
        }


def current_value(book, name):
    metadata = book["metadata"]
    if name == "thumbnailUrl":
        audiobook = (book.get("primaryFile") or {}).get("bookType") == "AUDIOBOOK"
        name = "audiobookCoverUpdatedOn" if audiobook else "coverUpdatedOn"
    return metadata.get(name)


def present(value):
    return value is not None and (not isinstance(value, str) or bool(value.strip()))


def select_fields(book, fields, mode):
    if mode == "replace":
        return fields
    return {name: value for name, value in fields.items() if not present(current_value(book, name))}


def valid_book_ids(value):
    if value is None:
        return None
    if not isinstance(value, list) or not value or any(type(item) is not int or item < 1 for item in value):
        raise RequestError(400, "Sélection de livres invalide.")
    return set(value)


def read_booknode_url(value, pattern):
    if not value:
        return None
    if not isinstance(value, str) or len(value) > 2048:
        raise RequestError(400, "URL Booknode invalide.")
    url = booknode.booknode_url(value.strip(), pattern)
    if not url:
        raise RequestError(400, "URL HTTPS Booknode invalide pour ce champ.")
    return url


def new_booknode_fetch():
    last_request = None

    @lru_cache(maxsize=40)
    def fetch(url):
        nonlocal last_request
        if last_request is not None:
            sleep(max(0, 1 - (monotonic() - last_request)))
        last_request = monotonic()
        return booknode.fetch_booknode_html(url)

    return fetch


class BooknodeModule:
    def __init__(self, database, grimmory, secret):
        self.catalogue = Catalogue(database)
        self.grimmory = grimmory
        self.secret = secret.encode("utf-8")
        self.jobs = {}
        self.lock = RLock()

    def books(self, token, descriptions=False):
        query = "?stripForListView=false" + ("&withDescription=true" if descriptions else "")
        result = booknode.request_json(self.grimmory + booknode.BOOKS + query, token=token)
        if not isinstance(result, list):
            raise RequestError(502, "Réponse inattendue du catalogue Grimmory.")
        return {book["id"]: book for book in result if ((book.get("metadata") or {}).get("title") or "").strip()}

    def state(self, user, token):
        books = self.books(token)
        links = self.catalogue.links()
        rows = []
        for book_id, book in books.items():
            metadata = book["metadata"]
            link = links.get(book_id, {})
            rows.append({
                "id": book_id, "title": metadata["title"], "authors": metadata.get("authors") or [],
                "seriesName": metadata.get("seriesName"), "status": link.get("status", "pending"),
                "bookUrl": link.get("book_url"), "seriesUrl": link.get("series_url"),
                "scannedAt": link.get("scanned_at"),
            })
        with self.lock:
            last_job = next((job for job in reversed(list(self.jobs.values())) if job.owner == user), None)
            job = last_job.payload() if last_job else None
        return {"books": rows, "mode": self.catalogue.mode(user), "job": job}

    def set_links(self, token, data):
        book_id = data.get("bookId")
        if type(book_id) is not int or book_id < 1:
            raise RequestError(400, "Livre Grimmory invalide.")
        book_url = read_booknode_url(data.get("bookUrl"), booknode.BOOK_PATH)
        series_url = read_booknode_url(data.get("seriesUrl"), booknode.SERIES_PATH)
        booknode.request_json(f"{self.grimmory}{booknode.BOOKS}/{book_id}", token=token)
        with self.lock:
            self.require_idle()
            if book_url or series_url:
                self.catalogue.save_link(book_id, "found", book_url, series_url)
            else:
                self.catalogue.forget_link(book_id)
        return {"bookUrl": book_url, "seriesUrl": series_url}

    def select_books(self, token, data, descriptions=False):
        books = self.books(token, descriptions)
        selected = valid_book_ids(data.get("bookIds"))
        if selected is not None and not selected <= books.keys():
            raise RequestError(403, "Certains livres ne sont pas accessibles.")
        return [book for book_id, book in sorted(books.items()) if selected is None or book_id in selected]

    def require_idle(self):
        if any(job.state == "running" for job in self.jobs.values()):
            raise RequestError(409, "Un traitement Booknode est déjà en cours.")

    def start(self, user, token, kind, data):
        mode = data.get("mode", self.catalogue.mode(user))
        if kind != "scan" and mode not in ("fill", "replace"):
            raise RequestError(400, "Mode de mise à jour invalide.")
        books = self.select_books(token, data, descriptions=kind != "scan")
        with self.lock:
            self.require_idle()
            if len(self.jobs) >= 20:
                del self.jobs[next(iter(self.jobs))]
            job = Job(user, kind, mode)
            self.jobs[job.id] = job
            if kind == "scan":
                links = self.catalogue.links()
                if data.get("rescan") is not True:
                    books = [book for book in books if book["id"] not in links]
                worker = self.scan
                args = (job, books)
            else:
                if data.get("remember") is True:
                    self.catalogue.save_mode(user, mode)
                worker = self.preview
                args = (job, books, mode, data.get("covers") is True)
            if kind == "series":
                links = self.catalogue.links()
                job.total = len({link["series_url"] for book in books
                                 if (link := links.get(book["id"])) and link["series_url"]})
            else:
                job.total = len(books)
            Thread(target=self.run, args=(job, worker, args), daemon=True).start()
            return job.payload()

    def run(self, job, worker, args):
        try:
            worker(*args)
        except HTTPError as error:
            with self.lock:
                retry = ("Les livres restants seront repris à la prochaine recherche."
                         if job.kind == "scan" else "Les liens enregistrés restent disponibles.")
                job.warnings.append(f"Booknode a répondu HTTP {error.code}. {retry}")
                job.state = "failed"
        except (URLError, OSError, ValueError) as error:
            with self.lock:
                job.warnings.append(str(error))
                job.state = "failed"
        except Exception:
            with self.lock:
                job.warnings.append("Le traitement Booknode a échoué.")
                job.state = "failed"
            raise

    def scan(self, job, books):
        fetch = new_booknode_fetch()
        existing = self.catalogue.links()
        for book in books:
            match = None
            try:
                match = booknode.find_booknode_book(book["metadata"], fetch)
                status = "found" if match else "missing"
            except ValueError:
                status = "review"
            if match:
                previous = existing.get(book["id"], {})
                previous_series = previous.get("series_url") if previous.get("book_url") in (None, match.url) else None
                self.catalogue.save_link(book["id"], status, match.url,
                                         match.series_url or previous_series)
            elif existing.get(book["id"], {}).get("status") != "found":
                self.catalogue.save_link(book["id"], status)
            with self.lock:
                job.done += 1
        with self.lock:
            job.state = "done"

    def preview(self, job, books, mode, covers):
        links = self.catalogue.links()
        fetch = new_booknode_fetch()
        if job.kind == "series":
            groups = defaultdict(list)
            for book in books:
                link = links.get(book["id"])
                if link and link["series_url"]:
                    groups[link["series_url"]].append(book)
            for url, members in groups.items():
                try:
                    series, total, volumes = booknode.parse_series(fetch(url), None)
                except (HTTPError, ValueError) as error:
                    self.warn_about_source(job, url, error)
                else:
                    for book, fields in booknode.plan_updates(members, series, total, volumes):
                        existing = book["metadata"].get("seriesName")
                        if mode == "fill" and present(existing) and booknode.title_key(existing) != booknode.title_key(series):
                            continue
                        if filtered := select_fields(book, fields, mode):
                            job.plans[book["id"]] = (book, filtered)
                with self.lock:
                    job.done += 1
        else:
            for book in books:
                link = links.get(book["id"])
                if link and link["book_url"]:
                    self.preview_book(job, book, link["book_url"], fetch, mode, covers)
                with self.lock:
                    job.done += 1
        with self.lock:
            job.state = "preview"

    def warn_about_source(self, job, label, error):
        if isinstance(error, HTTPError) and error.code not in {404, 410}:
            raise error
        with self.lock:
            job.warnings.append(f"{label} · {error}")

    def preview_book(self, job, book, url, fetch, mode, covers):
        metadata = book["metadata"]
        try:
            entry = booknode.parse_book(fetch(url), url)
        except (HTTPError, ValueError) as error:
            self.warn_about_source(job, metadata["title"], error)
            return
        isbns = booknode.isbn_keys(metadata.get("isbn10"), metadata.get("isbn13"))
        if isbns and entry.isbns and not (isbns & entry.isbns):
            with self.lock:
                job.warnings.append(f"ISBN différent · {metadata['title']}")
        elif planned := booknode.plan_book_update(book, entry, covers):
            if filtered := select_fields(book, planned[1], mode):
                job.plans[book["id"]] = (book, filtered)

    def job(self, user, job_id):
        with self.lock:
            job = self.jobs.get(job_id)
            if job is None or job.owner != user:
                raise RequestError(404, "Traitement introuvable.")
            return job

    def apply(self, user, token, job_id, data):
        selection = data.get("selection")
        if not isinstance(selection, dict) or not selection:
            raise RequestError(400, "Sélectionne les changements à appliquer.")
        with self.lock:
            self.require_idle()
            job = self.job(user, job_id)
            if job.state != "preview":
                raise RequestError(409, "L’aperçu n’est plus disponible.")
            plans = []
            for raw_id, names in selection.items():
                if not raw_id.isascii() or not raw_id.isdecimal() or len(raw_id) > 19 or not isinstance(names, list):
                    raise RequestError(400, "Sélection invalide.")
                plan = job.plans.get(int(raw_id))
                if not plan or not names or any(not isinstance(name, str) or name not in plan[1] for name in names):
                    raise RequestError(400, "La sélection ne correspond pas à l’aperçu.")
                book, fields = plan
                plans.append((book, {name: fields[name] for name in names}))
            job.state, job.total, job.done = "running", len(plans), 0
            Thread(target=self.run, args=(job, self.write, (job, plans, token)), daemon=True).start()
            return job.payload()

    def write(self, job, plans, token):
        for book, fields in plans:
            try:
                booknode.apply_metadata_update(self.grimmory, token, book, fields, job.kind == "books")
            except (OSError, ValueError) as error:
                with self.lock:
                    job.warnings.append(f"{book['metadata']['title']} · {error}")
                if isinstance(error, booknode.GrimmoryRequestError) and error.status in {401, 403}:
                    break
            else:
                with self.lock:
                    job.updated += 1
            with self.lock:
                job.done += 1
        with self.lock:
            job.plans.clear()
            job.state = "done"


class ModuleHandler(BaseHTTPRequestHandler):
    def respond(self, status, value):
        body = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.handle_request()

    def do_POST(self):
        self.handle_request()

    def handle_request(self):
        module = self.server.module
        try:
            secret = self.headers.get("X-Booknode-Secret", "").encode("latin-1")
            if not compare_digest(secret, module.secret):
                raise RequestError(403, "Relais Grimmory requis.")
            owner = self.headers.get("X-Grimmory-User-Id", "")
            authorization = self.headers.get("Authorization", "")
            if not owner.isascii() or not owner.isdecimal() or not authorization.startswith("Bearer "):
                raise RequestError(401, "Session Grimmory requise.")
            owner, token = int(owner), authorization.removeprefix("Bearer ")
            body = {}
            if self.command == "POST":
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 262144:
                    raise RequestError(400, "Taille de la requête invalide.")
                body = json.loads(self.rfile.read(length))
                if not isinstance(body, dict):
                    raise RequestError(400, "Requête invalide.")
            if self.command == "GET" and self.path == "/state":
                result = module.state(owner, token)
            elif self.command == "POST" and self.path in {"/scan", "/books", "/series"}:
                result = module.start(owner, token, self.path[1:], body)
            elif self.command == "POST" and self.path == "/links":
                result = module.set_links(token, body)
            elif match := re.fullmatch(r"/jobs/([0-9a-f]{32})(/apply)?", self.path):
                job_id, operation = match.groups()
                if self.command == "GET" and not operation:
                    with module.lock:
                        result = module.job(owner, job_id).payload()
                elif self.command == "POST" and operation:
                    result = module.apply(owner, token, job_id, body)
                else:
                    raise RequestError(404, "Action inconnue.")
            else:
                raise RequestError(404, "Action inconnue.")
            self.respond(200, result)
        except RequestError as error:
            self.respond(error.status, {"error": str(error)})
        except booknode.GrimmoryRequestError as error:
            self.respond(error.status, {"error": str(error)})
        except (ValueError, KeyError) as error:
            self.respond(400, {"error": str(error)})
        except OSError as error:
            self.respond(502, {"error": str(error)})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--grimmory", default="http://127.0.0.1:6060")
    parser.add_argument("--port", type=int, default=6061)
    args = parser.parse_args()
    uri = urlsplit(args.grimmory)
    if uri.scheme != "http" or uri.hostname != "127.0.0.1" or uri.username or uri.query or uri.fragment:
        parser.error("--grimmory doit être une URL HTTP sur 127.0.0.1.")
    secret = os.environ.get("BOOKNODE_MODULE_SECRET", "")
    if not re.fullmatch(r"[a-zA-Z0-9_-]{32,128}", secret):
        parser.error("Configure BOOKNODE_MODULE_SECRET avec une clé aléatoire de 32 à 128 caractères URL-safe.")
    if os.name == "posix":
        os.umask(0o077)
    args.database.parent.mkdir(parents=True, exist_ok=True)
    with ThreadingHTTPServer(("127.0.0.1", args.port), ModuleHandler) as server:
        server.module = BooknodeModule(args.database, args.grimmory.rstrip("/"), secret)
        server.serve_forever()


if __name__ == "__main__":
    main()
