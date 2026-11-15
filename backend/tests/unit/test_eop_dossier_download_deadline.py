"""pull_eop_dossier document download: streamed, deadline-bounded, atomic.

Regression guard for the measured CAIS stall: the old code did
``urlopen(...).read()`` - the whole file into RAM, no total deadline, so a
trickling server held the pull (and the chat tool) forever. The download
now streams to ``.part`` with a per-file monotonic deadline, renames on
success, and removes the partial on failure.
"""

import time
import types
import urllib.request

import app.modules.boq.eop_dossier as eop_dossier


class _FakeResp:
    def __init__(self, chunks):
        self._chunks = list(chunks)
        self.closed = False

    def read(self, amt=-1):
        if not self._chunks:
            return b""
        return self._chunks.pop(0)

    def close(self):
        self.closed = True


def _wire(monkeypatch, tmp_path, resp):
    monkeypatch.setattr(eop_dossier, "DOSSIER_ROOT", tmp_path)
    fake_eop = types.SimpleNamespace(
        fetch_tender=lambda tid: {
            "name": "T",
            "documents": [{"name": "spec.pdf", "docId": "D1"}],
        },
        signed_url=lambda d: {"Url": "http://x/dl"},
    )
    monkeypatch.setattr(eop_dossier, "_eop_module", lambda: fake_eop)
    monkeypatch.setattr(urllib.request, "urlopen", lambda url, timeout=30: resp)


def test_download_streams_to_disk(monkeypatch, tmp_path):
    resp = _FakeResp([b"hello ", b"world"])
    _wire(monkeypatch, tmp_path, resp)

    manifest = eop_dossier.pull_eop_dossier(601701)

    files = manifest["documents"][0]["files"]
    assert files[0]["status"] == "downloaded"
    assert files[0]["bytes"] == 11
    raw = tmp_path / "T601701" / "raw"
    saved = list(raw.glob("*"))
    assert len(saved) == 1 and saved[0].suffix != ".part"
    assert saved[0].read_bytes() == b"hello world"
    assert resp.closed


def test_deadline_kills_trickling_download(monkeypatch, tmp_path):
    class _Trickle(_FakeResp):
        def read(self, amt=-1):
            time.sleep(0.02)
            return b"x" * 1024

    _wire(monkeypatch, tmp_path, _Trickle([]))

    start = time.monotonic()
    manifest = eop_dossier.pull_eop_dossier(601701, deadline=1)
    elapsed = time.monotonic() - start

    files = manifest["documents"][0]["files"]
    assert files[0]["status"] == "failed"
    assert "deadline" in files[0]["error"]
    raw = tmp_path / "T601701" / "raw"
    assert list(raw.glob("*")) == []  # no .part, no partial raw
    assert elapsed < 30  # bounded, not the old unbounded wait
