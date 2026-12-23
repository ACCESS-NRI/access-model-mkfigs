"""Shared fixtures for the mkfigs test suite.

The centrepiece is FakeFigshareServer: a small in-memory stand-in for the
Figshare v3 API surface that mkfigs.configdoc.FigshareUploader actually
calls (article search/list/create, file init/parts/complete/delete). It is
registered with the `responses` library so every `requests.request(...)`
and `requests.put(...)` call made by the code under test is intercepted --
no real network traffic, no real Figshare account needed, and nothing ever
gets published (the fake server has no publish endpoint at all, so a bug
that tried to publish would fail loudly with a ConnectionError from
`responses`, not silently succeed against a real account).

This fixture is deliberately stateful (not a flat list of `responses.add()`
stubs) because several of the behaviours worth testing -- resuming an
interrupted upload, cleaning up a duplicate stub, refreshing a stale
notebooks_urls.json entry -- only make sense as a *sequence* of calls that
all see a consistent, evolving view of "what's on Figshare right now".
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest
import responses


FIGSHARE_BASE = "https://api.figshare.com/v3"


class FakeFigshareServer:
    """In-memory double for the handful of Figshare v3 endpoints mkfigs uses.

    Deliberately does NOT implement a publish endpoint -- there is no
    legitimate reason for anything in this test suite to publish an
    article, mocked or otherwise (see tests/live/ for the one real,
    private-article-only exception, run opt-in against the real API).
    """

    def __init__(self):
        self._articles: dict[int, dict] = {}   # id -> {"title": str}
        self._files: dict[int, dict] = {}       # id -> file dict (see _file_json)
        self._article_files: dict[int, list[int]] = {}  # article_id -> [file_id]
        self._next_article_id = 1000
        self._next_file_id = 5000
        self.deleted_file_ids: list[int] = []   # audit trail for assertions
        self.created_article_ids: list[int] = []

        # 'responses' holds the callback registered below. Monkeypatching the method afterwards
        # would not replace that saved callback.
        # Instead, tests control its result and count the actual calls.
        self.article_search_calls = 0
        self.article_list_calls = 0
        self.article_search_override: list[dict] | None = None


    # -- helpers ---------------------------------------------------------
    def _file_json(self, fid: int) -> dict:
        f = self._files[fid]
        d = {
            "id": fid,
            "name": f["name"],
            "size": f["size"],
            "status": f["status"],
            "supplied_md5": f.get("supplied_md5", ""),
            "computed_md5": f.get("computed_md5", ""),
        }
        if f["status"] == "available":
            d["download_url"] = f"https://ndownloader.figshare.com/files/{fid}"
        else:
            d["upload_url"] = f"{FIGSHARE_BASE}/account/items/{f['article_id']}/files/{fid}/upload"
        return d

    # -- test-setup helpers (used directly by tests, not via HTTP) -------
    def seed_article(self, title: str, article_id: int | None = None) -> int:
        aid = article_id if article_id is not None else self._next_article_id
        self._next_article_id = max(self._next_article_id, aid + 1)
        self._articles[aid] = {"title": title}
        self._article_files.setdefault(aid, [])
        return aid

    def seed_file(
        self,
        article_id: int,
        name: str,
        content: bytes,
        status: str = "available",
        file_id: int | None = None
    ) -> int:
        """
        Seed remote file state without going through an HTTP upload.

        An available file already has content; a created file represents an
        unfinished upload session, with no completed content yet.
        """
        fid = file_id if file_id is not None else self._next_file_id
        self._next_file_id = max(self._next_file_id, fid + 1)
        md5 = hashlib.md5(content).hexdigest()
        self._files[fid] = {
            "article_id": article_id,
            "name": name,
            "size": len(content),
            "status": status,
            "supplied_md5": md5,
            "computed_md5": md5 if status == "available" else "",
            "_uploaded_parts": {},  # Only HTTP PUT requests populate this.
            "_uploaded_content": content if status == "available" else None,
        }
        self._article_files.setdefault(
            article_id, []
        ).append(fid)
        return fid

    def files_for(self, article_id: int) -> list[dict]:
        return [self._file_json(fid) for fid in self._article_files.get(article_id, [])]

    def expire_file(self, file_id: int) -> None:
        """Test helper: simulate a file having been removed from Figshare
        by something other than the code under test (e.g. manual cleanup,
        an out-of-band duplicate-removal pass) so a "stale URL" scenario
        can be set up without going through the real delete endpoint.
        """
        self._files.pop(file_id, None)
        for ids in self._article_files.values():
            if file_id in ids:
                ids.remove(file_id)

    # -- HTTP callbacks ----------------------------------------------------
    def _articles_search(self, request):
        self.article_search_calls += 1

        if self.article_search_override is not None:
            return (200, {}, json.dumps(self.article_search_override))

        body = json.loads(request.body or "{}")
        # Real Figshare's search_for syntax is ":title: <text>"; we do a
        # plain substring match here, which is enough to exercise the
        # "found via search" and "search finds nothing, fall back to
        # pagination" code paths without reimplementing Figshare's query
        # parser (including its real '+'/'-' quirk -- see
        # test_figshare_uploader.py for a dedicated test of that case).
        search_for = body.get("search_for", "")
        text = search_for.replace(":title:", "").strip()
        matches = [
            {"id": aid, "title": a["title"]}
            for aid, a in self._articles.items()
            if text and text in a["title"]
        ]
        return (200, {}, json.dumps(matches))

    def _articles_collection(self, request):
        if request.method == "POST":
            data = json.loads(request.body or "{}")
            # v3 wants the type id at top level and all metadata in "fields".
            if set(data) != {"item_type_id", "fields"} or "title" not in data["fields"]:
                return (400, {}, json.dumps({"error": "not a v3 item body"}))
            aid = self._next_article_id
            self._next_article_id += 1
            self._articles[aid] = {"title": data["fields"]["title"]}
            self._article_files[aid] = []
            self.created_article_ids.append(aid)
            loc = f"{FIGSHARE_BASE}/account/items/{aid}"
            return (201, {}, json.dumps({"location": loc}))

        # GET, paginated article listing
        self.article_list_calls += 1
        if "?" in request.url:
            qs = dict(
                pair.split("=")
                for pair in request.url.split("?", 1)[1].split("&") if "=" in pair
            )
        else:
            qs = {}

        page = int(qs.get("page", 1))
        page_size = int(qs.get("page_size", 10))
        all_articles = [
            {
                "id": aid,
                "title": a["title"]
            } for aid, a in self._articles.items()
        ]

        start = (page - 1) * page_size
        batch = all_articles[start:start + page_size]
        return (200, {}, json.dumps(batch))

    def _article_files_collection(self, request, article_id):
        article_id = int(article_id)
        if request.method == "POST":
            # POST records metadata (including the claimed MD5), but the
            # actual file bytes arrive in later PUT requests.
            data = json.loads(request.body or "{}")
            fid = self._next_file_id
            self._next_file_id += 1
            self._files[fid] = {
                "article_id": article_id,
                "name": data["name"],
                "size": data["size"],
                "status": "created",
                "_uploaded_parts": {},
                "_uploaded_content": None,
                "supplied_md5": data.get("md5", ""),
                "computed_md5": "",
            }
            self._article_files.setdefault(article_id, []).append(fid)
            loc = f"{FIGSHARE_BASE}/account/items/{article_id}/files/{fid}"
            return (201, {}, json.dumps({"location": loc}))

        # GET, paginated file listing
        qs = dict(pair.split("=") for pair in (request.url.split("?", 1)[1] or "").split("&") if "=" in pair) \
            if "?" in request.url else {}
        page = int(qs.get("page", 1))
        page_size = int(qs.get("page_size", 10))
        all_files = self.files_for(article_id)
        start = (page - 1) * page_size
        batch = all_files[start:start + page_size]
        return (200, {}, json.dumps(batch))

    def _file_item(
        self,
        request,
        article_id,
        file_id
    ):
        file_id = int(file_id)
        if request.method == "GET":
            return (200, {}, json.dumps(self._file_json(file_id)))
        if request.method == "POST":
            f = self._files[file_id]

            parts = sorted(
                f.get("_parts", []),
                key=lambda p: p["partNo"],
            )
            if not parts or any(part["status"] != "COMPLETE" for part in parts):
                return (400, {}, json.dumps({"error": "file upload incomplete"}))

            # Reconstruct what PUT actually delivered. Copying supplied_md5
            # here would hide a bug that uploaded the wrong file bytes.
            uploaded_parts = f.get("_uploaded_parts", {})

            try:
                content = b"".join(
                    uploaded_parts[part["partNo"]]
                    for part in parts
                )
            except KeyError as e:
                return (400, {}, json.dumps({"error": f"missing part {e.args[0]}"}))

            if len(content) != f["size"]:
                return (400, {}, json.dumps({"error": f"uploaded content size mismatch: expected {f['size']}, got {len(content)}"}))

            f["_uploaded_content"] = content
            # now compute the md5 of the uploaded content
            f["computed_md5"] = hashlib.md5(content).hexdigest()
            f["status"] = "available"
            return (200, {}, json.dumps(self._file_json(file_id)))

        if request.method == "DELETE":
            self._files.pop(file_id, None)
            for aid, ids in self._article_files.items():
                if file_id in ids:
                    ids.remove(file_id)
            self.deleted_file_ids.append(file_id)
            return (204, {}, "")
        raise AssertionError(f"unexpected method {request.method}")

    def _file_upload_parts(self, request, article_id, file_id):
        file_id = int(file_id)
        f = self._files[file_id]
        size = f["size"]
        # One part is enough for the small fixtures in this slim suite;
        # full multipart chunking is intentionally outside its scope.
        parts = f.setdefault("_parts", [{
            "partNo": 1, "startOffset": 0, "endOffset": max(size - 1, 0),
            "status": "PENDING",
        }])
        return (200, {}, json.dumps({"parts": parts}))

    def _file_upload_part(
        self,
        request,
        article_id,
        file_id,
        part_no,
    ):
        # PUT carries the file bytes; the earlier POST only created the upload session.
        # Keep the body for server-side checksum checking.
        file_id = int(file_id)
        part_no = int(part_no)

        f = self._files[file_id]

        # Look for the part in the file's parts list
        part = next(
            (candidate for candidate in f.get("_parts", []) if candidate["partNo"] == part_no),
            None,
        )

        if part is None:
            return (404, {}, json.dumps({"error": f"part {part_no} not found for file {file_id}"}))

        body = request.body
        if body is None:
            body = b""
        elif isinstance(body, str):
            body = body.encode()
        elif not isinstance(body, bytes):
            body = bytes(body)

        expected_size = part["endOffset"] - part["startOffset"] + 1
        if len(body) != expected_size:
            return (400, {}, json.dumps({"error": f"part {part_no} size mismatch: expected {expected_size}, got {len(body)}"}))

        # store exactly what the client sent
        f["_uploaded_parts"][part_no] = body
        part["status"] = "COMPLETE"
        return (200, {}, json.dumps({"message": f"part {part_no} uploaded successfully"}))

    def register(self, mock: responses.RequestsMock) -> None:
        base = re.escape(FIGSHARE_BASE)
        # Registration captures this bound callback. Tests must change
        # article_search_override, not monkeypatch _articles_search later.
        mock.add_callback(
            responses.POST, re.compile(f"{base}/account/items/search"),
            callback=self._articles_search, content_type="application/json",
        )
        mock.add_callback(
            responses.GET, re.compile(f"{base}/account/items(\\?.*)?$"),
            callback=self._articles_collection, content_type="application/json",
        )
        mock.add_callback(
            responses.POST, re.compile(f"{base}/account/items$"),
            callback=self._articles_collection, content_type="application/json",
        )
        mock.add_callback(
            responses.GET,
            re.compile(f"{base}/account/items/(\\d+)/files(\\?.*)?$"),
            callback=lambda r: self._article_files_collection(r, re.search(r"items/(\d+)/files", r.url).group(1)),
            content_type="application/json",
        )
        mock.add_callback(
            responses.POST,
            re.compile(f"{base}/account/items/(\\d+)/files$"),
            callback=lambda r: self._article_files_collection(r, re.search(r"items/(\d+)/files", r.url).group(1)),
            content_type="application/json",
        )
        mock.add_callback(
            responses.GET,
            re.compile(f"{base}/account/items/(\\d+)/files/(\\d+)/upload$"),
            callback=lambda r: self._file_upload_parts(
                r, *re.search(r"items/(\d+)/files/(\d+)/upload", r.url).groups()
            ),
            content_type="application/json",
        )
        mock.add_callback(
            responses.PUT,
            re.compile(f"{base}/account/items/(\\d+)/files/(\\d+)/upload/(\\d+)$"),
            callback=lambda r: self._file_upload_part(
                r, *re.search(r"items/(\d+)/files/(\d+)/upload/(\d+)", r.url).groups()
            ),
        )
        for method in (responses.GET, responses.POST, responses.DELETE):
            mock.add_callback(
                method,
                re.compile(f"{base}/account/items/(\\d+)/files/(\\d+)$"),
                callback=lambda r: self._file_item(
                    r, *re.search(r"items/(\d+)/files/(\d+)$", r.url).groups()
                ),
                content_type="application/json",
            )


@pytest.fixture
def fake_figshare():
    """Yield a fresh FakeFigshareServer wired into a `responses` mock.

    Any request to api.figshare.com not matched by one of the registered
    patterns raises ConnectionError (responses' default for unmatched
    requests) rather than silently falling through to the real network --
    that's the safety property that makes it safe to never worry about a
    stray call accidentally hitting production Figshare from this suite.
    """
    server = FakeFigshareServer()
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mock:
        server.register(mock)
        yield server


@pytest.fixture
def fake_paper_repo(tmp_path: Path) -> Path:
    """Build a minimal, real-shaped ACCESS-OM3-style paper repo under tmp_path.

    Mirrors just enough of access-om3-paper-1's layout (mkfigs.sh,
    notebooks/, documentation/mkdocs.yml, documentation/docs/pages/index.md,
    CITATION.cff) for pushit.py/restore.py to operate on. Returns the repo
    root; the notebooks/ dir is repo_root / "notebooks".
    """
    repo = tmp_path / "paper-repo"
    notebooks = repo / "notebooks"
    notebooks.mkdir(parents=True)

    (repo / "CITATION.cff").write_text(
        "cff-version: 1.2.0\n"
        "authors:\n"
        "  - family-names: \"Bull\"\n"
        "    given-names: \"Chris\"\n"
    )

    (notebooks / "mkfigs.sh").write_text(
        "#!/bin/bash\n"
        "ENAME=test_experiment_01\n"
        "ESMDIR=/g/data/tm70/fake/${ENAME}/datastore.json\n"
        "array=(\n"
        "  SST\n"
        "  MLD\n"
        ")\n"
    )

    docs = repo / "documentation"
    (docs / "docs" / "pages").mkdir(parents=True)
    (docs / "docs" / "pages" / "index.md").write_text("# Placeholder\n\n<!-- experiments -->\n")
    (docs / "mkdocs.yml").write_text(
        "site_name: fake-paper-1\n"
        "nav:\n"
        "  - Home: pages/index.md\n"
        "plugins:\n"
        "  - search\n"
    )
    return repo


@pytest.fixture
def patch_repo_paths(monkeypatch, fake_paper_repo: Path):
    """Point mkfigs.pushit's module-level path globals at fake_paper_repo.

    pushit.py resolves HERE/REPO/DOCS_PAGES/MKDOCS_YML once, at import
    time, from cwd -- not per-call. That makes them impossible to steer
    correctly via a plain monkeypatch.chdir() in a test (the module is
    typically already imported by the time a test runs, and even a fresh
    import only ever sees pytest's own invocation cwd, never a per-test
    tmp_path). This fixture patches those four names directly instead,
    which is the only reliable way to redirect pushit.py at a fake repo
    today. Recommend hoisting this resolution into a function called from
    main() instead of a module-level side effect.
    """
    from mkfigs import pushit

    notebooks_dir = fake_paper_repo / "notebooks"
    monkeypatch.setattr(pushit, "HERE", notebooks_dir)
    monkeypatch.setattr(pushit, "REPO", fake_paper_repo)
    monkeypatch.setattr(pushit, "DOCS_PAGES", fake_paper_repo / "documentation" / "docs" / "pages")
    monkeypatch.setattr(pushit, "MKDOCS_YML", fake_paper_repo / "documentation" / "mkdocs.yml")
    return fake_paper_repo


@pytest.fixture(autouse=True)
def _no_nci_gate(monkeypatch):
    """Neutralise the `_check_nci_environment()` guard that run.py,
    pushit.py, and restore.py each call as the first line of main().

    That guard hard `sys.exit`s unless the NCI-internal `nci_ipynb`
    package is importable -- which it never is outside an NCI login-node
    conda environment, including in ordinary GitHub Actions CI. Without
    neutralising it, every test that calls one of these main() functions
    would fail immediately with SystemExit(1), regardless of anything
    this suite is actually trying to test. Applied autouse so no test
    has to remember to opt in.
    """
    from mkfigs import pushit as _pushit_mod
    from mkfigs import restore as _restore_mod
    from mkfigs import run as _run_mod
    monkeypatch.setattr(_run_mod, "_check_nci_environment", lambda: None)
    monkeypatch.setattr(_pushit_mod, "_check_nci_environment", lambda: None)
    monkeypatch.setattr(_restore_mod, "_check_nci_environment", lambda: None)


@pytest.fixture
def figshare_token(monkeypatch):
    """Ensure resolve_figshare_token() finds a (fake) token in every test."""
    monkeypatch.setenv("FIGSHARE_TOKEN", "fake-token-for-tests")
    return "fake-token-for-tests"


def make_png(path: Path, payload: bytes = b"not-a-real-png-but-thats-fine") -> None:
    path.write_bytes(payload)


def make_rendered_notebook(path: Path, cell_text: str = "print('ok')") -> None:
    nb = {
        "cells": [{"cell_type": "code", "source": [cell_text], "outputs": [],
                   "execution_count": 1, "metadata": {}}],
        "metadata": {"kernelspec": {"display_name": "Python 3 (ipykernel)", "name": "python3"}},
        "nbformat": 4, "nbformat_minor": 5,
    }
    path.write_text(json.dumps(nb))


def make_papermill_notebook(
    path: Path,
    n_cells: int = 3,
    error: tuple[int, str, str] | None = None,
    n_ran: int | None = None,
    finished: bool = True,
) -> None:
    """Write a notebook shaped like papermill's output, i.e. what mkfigs-run leaves behind.

    *error* = (cell index, ename, evalue) gives that cell an error output and
    papermill's exception flag, and leaves the cells after it unexecuted,
    as papermill does when a cell raises. *n_ran* leaves cells from that
    index on unexecuted with no error (kernel died / cell timed out), and
    *finished=False* leaves end_time unset (job killed mid-notebook).
    """
    if n_ran is None:
        n_ran = error[0] + 1 if error else n_cells
    cells = []
    for i in range(n_cells):
        cell = {
            "cell_type": "code", "source": [f"step_{i}()"], "outputs": [],
            "execution_count": i + 1 if i < n_ran else None,
            "metadata": {"papermill": {"exception": None, "status": "completed"}},
        }
        if error and i == error[0]:
            ename, evalue = error[1], error[2]
            cell["outputs"] = [{"output_type": "error", "ename": ename, "evalue": evalue,
                                "traceback": [f"{ename}: {evalue}"]}]
            cell["metadata"]["papermill"].update(exception=True, status="failed")
        cells.append(cell)
    nb = {
        "cells": cells,
        "metadata": {
            "kernelspec": {"display_name": "Python 3 (ipykernel)", "name": "python3"},
            "papermill": {
                "start_time": "2026-11-03T00:00:00",
                "end_time": "2026-11-03T00:05:00" if finished else None,
                "exception": True if error else None,
            },
        },
        "nbformat": 4, "nbformat_minor": 5,
    }
    path.write_text(json.dumps(nb))


def make_interrupted_papermill_notebook(path: Path) -> None:
    """Write the record left when a kernel dies after its final cell starts.

    Matches the relevant metadata observed with papermill 2.7 / nbclient 0.11:
    both cells have execution counts and papermill's finalizers mark them
    completed, with end times and no exception flags. Only the first cell
    received an execution reply and an idle notification from the kernel.
    A timeout without an error output can leave the same incomplete record.
    """
    make_papermill_notebook(path, n_cells=2)
    nb = json.loads(path.read_text())
    for i, cell in enumerate(nb["cells"]):
        start = f"2026-11-03T00:0{i}:00"
        end = f"2026-11-03T00:0{i + 1}:00"
        cell["metadata"]["papermill"].update(
            start_time=start, end_time=end, exception=False,
        )
        cell["metadata"]["execution"] = {
            "iopub.status.busy": f"{start}Z",
            "iopub.execute_input": f"{start}Z",
        }
        if i == 0:
            cell["metadata"]["execution"].update({
                "shell.execute_reply": f"{end}Z",
                "iopub.status.idle": f"{end}Z",
            })
    path.write_text(json.dumps(nb))
