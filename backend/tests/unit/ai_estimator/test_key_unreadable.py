# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
"""A stored-but-undecryptable AI key must surface as its own state.

After the backend encryption secret rotates, a saved ``*_api_key`` column
still holds ciphertext - ``resolve_provider_and_key`` can no longer read it,
so the estimators degrade. But "a key exists and is dead" is a different
operator story than "no key was ever configured": the first needs
"re-enter it in Settings", the second needs "connect a provider". These
tests pin the probe and the degraded-reason mapping that keep the two
apart.
"""

from __future__ import annotations

from types import SimpleNamespace

from app.core.crypto import encrypt_secret
from app.modules.ai.ai_client import _STORED_API_KEY_ATTRS, stored_key_undecryptable
from app.modules.ai_estimator.service import AiEstimatorService


def _settings_with(**keys: str | None) -> SimpleNamespace:
    return SimpleNamespace(**{a: keys.get(a) for a in _STORED_API_KEY_ATTRS})


class TestStoredKeyUndecryptable:
    def test_no_settings_is_not_dead(self):
        assert stored_key_undecryptable(None) is False

    def test_no_keys_is_not_dead(self):
        assert stored_key_undecryptable(_settings_with()) is False

    def test_a_readable_key_is_not_dead(self):
        settings = _settings_with(kimi_api_key=encrypt_secret("sk-live-key"))
        assert stored_key_undecryptable(settings) is False

    def test_ciphertext_under_another_key_is_dead(self):
        settings = _settings_with(kimi_api_key="gAAAAABlAAAA_blob_from_a_rotated_secret==")
        assert stored_key_undecryptable(settings) is True

    def test_any_dead_column_flags_it(self):
        settings = _settings_with(
            anthropic_api_key=encrypt_secret("sk-good"),
            openai_api_key="gAAAAABlAAAA_stale_blob==",
        )
        assert stored_key_undecryptable(settings) is True


class TestDegradedReasonKeyUnreadable:
    """`_degraded_reason` must not report a dead key as merely "no key"."""

    _run = SimpleNamespace(catalogue_id=None)

    def test_dead_key_maps_to_key_unreadable(self):
        assert (
            AiEstimatorService._degraded_reason(False, True, self._run, key_dead=True)
            == "key_unreadable"
        )

    def test_absent_key_still_maps_to_no_ai_key(self):
        assert (
            AiEstimatorService._degraded_reason(False, True, self._run, key_dead=False)
            == "no_ai_key"
        )

    def test_connected_never_reports_key_problems(self):
        assert AiEstimatorService._degraded_reason(True, True, self._run, key_dead=True) in (
            "no_catalogue",
            None,
        )
