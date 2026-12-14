import contextlib
from importlib import import_module
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen


module = import_module("booknode-module")
BOOK_URL = "https://booknode.com/les_marees_012345"
SERIES_URL = "https://booknode.com/serie/les-marees"
BACK_URL = "https://cdn1.booknode.com/book_cover/1/back.jpg"


def book(book_id, title, **metadata):
    return {"id": book_id, "metadata": {"title": title, "authors": ["Marie Test"], **metadata}}


class BooknodeModuleTest(unittest.TestCase):
    def setUp(self):
        resources = contextlib.ExitStack()
        self.addCleanup(resources.close)
        directory = resources.enter_context(TemporaryDirectory())
        self.path = Path(directory) / "catalogue.sqlite"
        self.service = module.BooknodeModule(self.path, "http://127.0.0.1:6060", "test-secret")
        self.books = {1: book(1, "Le Rivage", description="Résumé existant", seriesName="Les Marées"),
                      2: book(2, "Le Large", seriesName="Les Marées")}
        resources.enter_context(patch.object(self.service, "books", return_value=self.books))

    def wait(self, job):
        deadline = monotonic() + 3
        while monotonic() < deadline:
            with self.service.lock:
                status = self.service.job(7, job["id"]).payload()
            if status["state"] != "running":
                return status
            sleep(0.01)
        self.fail("Le traitement n’a pas terminé")

    def test_scan_resumes_and_preserves_completed_searches(self):
        entry = module.booknode.BooknodeBook("Le Rivage", set(), {"marie test"}, {}, BOOK_URL, SERIES_URL)
        blocked = HTTPError(BOOK_URL, 403, "Blocked", {}, None)
        with patch.object(module.booknode, "find_booknode_book", side_effect=[entry, blocked]) as find:
            job = self.wait(self.service.start(7, "token", "scan", {}))
            self.assertEqual(find.call_count, 2)
        self.assertEqual(job["state"], "failed")
        self.assertEqual(job["done"], 1)
        saved = module.Catalogue(self.path).links()
        self.assertEqual(saved[1]["book_url"], BOOK_URL)
        self.assertNotIn(2, saved)

        with patch.object(module.booknode, "find_booknode_book", return_value=None) as find:
            job = self.wait(self.service.start(7, "token", "scan", {}))
        self.assertEqual(job["done"], 1)
        self.assertEqual(find.call_args.args[0]["title"], "Le Large")
        self.assertEqual(self.service.catalogue.links()[2]["status"], "missing")

        with patch.object(module.booknode, "find_booknode_book") as find:
            job = self.wait(self.service.start(7, "token", "scan", {}))
            self.assertEqual(job["total"], 0)
            find.assert_not_called()
        with patch.object(module.booknode, "find_booknode_book", return_value=entry) as find:
            self.wait(self.service.start(7, "token", "scan", {"bookIds": [1], "rescan": True}))
            find.assert_called_once()

    def test_preview_modes_respect_locks_and_confirm_selected_fields(self):
        self.service.catalogue.save_link(1, "found", BOOK_URL, SERIES_URL)
        self.books[1]["metadata"]["reviewCountLocked"] = True
        entry = module.booknode.BooknodeBook("Le Rivage", set(), {"marie test"}, {
            "description": "Autre résumé", "backCoverUrl": BACK_URL, "reviewCount": 8
        }, BOOK_URL, SERIES_URL)
        with patch.object(module, "new_booknode_fetch", return_value=lambda _: ""), \
                patch.object(module.booknode, "parse_book", return_value=entry), \
                contextlib.redirect_stdout(io.StringIO()):
            filled = self.wait(self.service.start(7, "token", "books", {"mode": "fill"}))
            replaced = self.wait(self.service.start(7, "token", "books", {"mode": "replace", "remember": True}))
        self.assertEqual([field["name"] for field in filled["proposals"][0]["fields"]], ["backCoverUrl"])
        self.assertEqual(set(field["name"] for field in replaced["proposals"][0]["fields"]), {"description", "backCoverUrl"})
        self.assertEqual(module.Catalogue(self.path).mode(7), "replace")
        self.assertEqual(self.service.catalogue.mode(8), "fill")
        with self.assertRaises(module.RequestError):
            self.service.job(8, replaced["id"])
        with self.assertRaises(module.RequestError):
            self.service.apply(7, "token", replaced["id"], {"selection": {"1": ["reviewCount"]}})
        with patch.object(module.booknode, "apply_metadata_update") as write:
            applied = self.wait(self.service.apply(7, "token", replaced["id"], {"selection": {"1": ["backCoverUrl"]}}))
        self.assertEqual(applied["updated"], 1)
        self.assertEqual(write.call_args.args[3], {"backCoverUrl": BACK_URL})

    def test_series_fetches_shared_link_once_and_uses_existing_volume_matching(self):
        for book_id in self.books:
            self.service.catalogue.save_link(book_id, "found", BOOK_URL, SERIES_URL)
        self.books[2]["metadata"]["seriesNumber"] = 9
        page = "Les Marées - La série\nNombre de tomes : 2\nLa liste des tomes\n#1 Le Rivage\n#2 Le Large"
        with patch.object(module, "new_booknode_fetch") as get_fetch, contextlib.redirect_stdout(io.StringIO()):
            get_fetch.return_value.return_value = page
            job = self.wait(self.service.start(7, "token", "series", {"mode": "fill"}))
            get_fetch.return_value.assert_called_once_with(SERIES_URL)
        result = {proposal["bookId"]: {field["name"]: field["proposed"] for field in proposal["fields"]}
                  for proposal in job["proposals"]}
        self.assertEqual(result, {1: {"seriesNumber": 1.0, "seriesTotal": 2}, 2: {"seriesTotal": 2}})

    def test_discovers_series_link_from_book_page(self):
        html = '<h1>Le Rivage</h1><a href="/serie/les-marees">Les Marées</a>'
        entry = module.booknode.parse_book(html, BOOK_URL)
        self.assertEqual((entry.url, entry.series_url), (BOOK_URL, SERIES_URL))

    def test_http_relay_rejects_untrusted_requests_and_other_users_jobs(self):
        job = module.Job(7, "scan", state="done")
        self.service.jobs[job.id] = job
        with module.ThreadingHTTPServer(("127.0.0.1", 0), module.ModuleHandler) as server:
            server.module = self.service
            thread = Thread(target=server.serve_forever)
            thread.start()
            try:
                root = f"http://127.0.0.1:{server.server_port}"
                with self.assertRaises(HTTPError) as forbidden:
                    urlopen(root + "/state", timeout=3)
                self.assertEqual(forbidden.exception.code, 403)
                forbidden.exception.close()
                headers = {"X-Booknode-Secret": "test-secret", "X-Grimmory-User-Id": "8",
                           "Authorization": "Bearer test-access-token"}
                with self.assertRaises(HTTPError) as denied:
                    urlopen(Request(root + "/jobs/" + job.id, headers=headers), timeout=3)
                self.assertEqual(denied.exception.code, 404)
                denied.exception.close()
                headers["X-Grimmory-User-Id"] = "7"
                with urlopen(Request(root + "/state", headers=headers), timeout=3) as response:
                    state = json.load(response)
                self.assertEqual(state["job"]["id"], job.id)
                self.assertEqual([book["status"] for book in state["books"]], ["pending", "pending"])
            finally:
                server.shutdown()
                thread.join()


if __name__ == "__main__":
    unittest.main()
