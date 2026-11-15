"""pull_eop_offers: public submitted offers -> dossier store.

Regression guard for "the AI must download the bids from EOP itself": the
chat previously could only search already-harvested history. This pins the
new path - GetPublicTenderParticipation -> signed URL -> bounded ZIP
download -> extract -> offer_*.txt into the dossier text store.
"""

import io
import json
import types
import urllib.request
import zipfile

import app.modules.boq.eop_dossier as eop_dossier


def _offer_zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("price_list.txt", "ценово предложение - обща цена 123456.78 EUR")
        z.writestr("kss.csv", "position,qty,price\n1,10,100\n")
    return buf.getvalue()


class _FakeResp:
    def __init__(self, blob: bytes):
        self._blob = blob
        self.closed = False

    def read(self, amt=-1):
        if not self._blob:
            return b""
        chunk, self._blob = self._blob, b""
        return chunk

    def close(self):
        self.closed = True


def _wire(monkeypatch, tmp_path):
    monkeypatch.setattr(eop_dossier, "DOSSIER_ROOT", tmp_path)
    # tenderops/app on sys.path so `import eop_prices` resolves (the real
    # _eop_module does this; the fake bypasses it, so the test does it).
    tenderops_app = eop_dossier.Path(eop_dossier.__file__).resolve().parents[5] / "tenderops" / "app"
    monkeypatch.syspath_prepend(str(tenderops_app))

    participation = {
        "Lots": [],
        "Rounds": [
            {
                "Offers": [
                    {
                        "OfferId": 11,
                        "PriceExportDocumentId": 555001,
                        "OfferName": "БИДЪР АД",
                        "Price": 123456.78,
                    },
                    {
                        "OfferId": 12,
                        "PriceExportDocumentId": 555002,
                        "OrganizationName": "ВТОРА ФИРМА",
                        "Price": 130000.0,
                    },
                ]
            }
        ],
    }
    fake_eop = types.SimpleNamespace(
        fetch_tender=lambda tid: {"name": "T", "buyer": "B"},
        _post=lambda method, payload, **kw: participation,
        signed_url=lambda d: {"Url": f"http://x/{d}"},
    )
    monkeypatch.setattr(eop_dossier, "_eop_module", lambda: fake_eop)
    blob = _offer_zip()
    monkeypatch.setattr(urllib.request, "urlopen", lambda url, timeout=30: _FakeResp(blob))


def test_offers_download_extract_and_index_text(monkeypatch, tmp_path):
    _wire(monkeypatch, tmp_path)

    manifest = eop_dossier.pull_eop_offers(610421)

    assert manifest["meta"]["offers_count"] == 2
    assert len(manifest["offers"]) == 2
    for rec in manifest["offers"]:
        assert rec["status"] == "downloaded", rec
        assert rec["zip_bytes"] > 0
        assert rec["files"], "no extracted members"
        assert rec["texts"], "no offer_*.txt produced"

    # Both bidders' price text is searchable through the dossier text store.
    files = eop_dossier._dossier_text_files("610421")
    names = [f.name for f in files]
    assert any(n.startswith("offer_555001_") for n in names)
    assert any(n.startswith("offer_555002_") for n in names)
    all_text = "\n".join(f.read_text(encoding="utf-8") for f in files)
    assert "ценово предложение" in all_text

    # Manifest persisted for cache path.
    assert (tmp_path / "T610421" / "offers.json").exists()


def test_offers_cached_second_call(monkeypatch, tmp_path):
    _wire(monkeypatch, tmp_path)
    eop_dossier.pull_eop_offers(610421)
    # second call must not hit the network at all
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("network on cached call")),
    )
    manifest = eop_dossier.pull_eop_offers(610421)
    assert manifest["cached"] is True
    assert len(manifest["offers"]) == 2
