"""handle_pull_eop_dossier must run pull_eop_dossier off the event loop.

Regression guard for the measured wedge: the handler is async but used to
call the synchronous downloader (urllib + unpack + extract) directly on
the loop thread, freezing every endpoint while a CAIS download stalled.
Every sibling heavy handler already wraps its blocking work in
``asyncio.to_thread`` - this pins the same contract for the dossier pull.
"""

import asyncio
import threading

from app.modules.erp_chat import tools


def test_pull_eop_dossier_runs_off_event_loop(monkeypatch):
    seen: dict[str, int] = {}
    loop_thread = threading.get_ident()

    def fake_pull(tender_id, force=False):
        seen["worker_thread"] = threading.get_ident()
        return {
            "tender_id": tender_id,
            "meta": {"documents_count": 0},
            "documents": [],
            "text_files_extracted": 0,
        }

    import app.modules.boq.eop_dossier as eop_dossier

    monkeypatch.setattr(eop_dossier, "pull_eop_dossier", fake_pull)

    async def run():
        return await tools.handle_pull_eop_dossier(
            session=None, args={"tender_id": "12345"}, user_id="u1"
        )

    result = asyncio.run(run())

    assert "worker_thread" in seen, "pull_eop_dossier was never called"
    assert seen["worker_thread"] != loop_thread, (
        "pull_eop_dossier ran on the event-loop thread - the app-wide wedge is back"
    )
    assert result["renderer"] == "generic_table"
    assert "12345" in result["summary"]
