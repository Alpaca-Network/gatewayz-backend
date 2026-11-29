"""xAI Grok prices must be xAI's official list prices, not the old $5/$15
placeholder every Grok model used to carry.

Source (read 2026-11-28): https://docs.x.ai/developers/pricing and
https://docs.x.ai/developers/migration/may-15-retirement (grok-3 retired
2026-05-15, served and billed as grok-4.3 at $1.25 / $2.50 per 1M).
"""

import json
from decimal import Decimal
from pathlib import Path

_PRICING_PATH = Path(__file__).resolve().parents[2] / "src" / "data" / "manual_pricing.json"

PLACEHOLDER = (Decimal("5"), Decimal("15"))

# Per-1M (input, output) read from an official xAI page.
OFFICIAL = {
    "grok-3": (Decimal("1.25"), Decimal("2.50")),
}

# Listed ids with no price on any official xAI page as of 2026-11-28. They keep
# the placeholder until confirmed; this set may only shrink. Adding an id here
# requires the same justification in the PR.
UNCONFIRMED = {"grok-4", "grok-4-fast", "grok-3-mini", "grok-3-mini-beta", "grok-code-fast-1"}


def _xai():
    return json.loads(_PRICING_PATH.read_text())["xai"]


def _price(entry):
    return Decimal(entry["prompt"]), Decimal(entry["completion"])


def test_confirmed_grok_models_carry_official_prices():
    xai = _xai()
    for model_id, expected in OFFICIAL.items():
        assert _price(xai[model_id]) == expected, model_id


def test_no_grok_model_carries_the_placeholder_unless_unconfirmed():
    offenders = [
        model_id
        for model_id, entry in _xai().items()
        if _price(entry) == PLACEHOLDER and model_id not in UNCONFIRMED
    ]
    assert not offenders, f"Grok models still on the $5/$15 placeholder: {offenders}"


def test_unconfirmed_set_only_lists_real_entries():
    """A stale UNCONFIRMED entry would silently allow the placeholder back."""
    assert UNCONFIRMED <= set(_xai())


def test_static_fallback_grok_3_matches_manual_price():
    from src.services.providers import xai_client

    source = Path(xai_client.__file__).read_text()
    grok3 = source.split('"id": "grok-3",', 1)[1].split('"provider_slug"', 1)[0]
    assert '"prompt": "1.25"' in grok3
    assert '"completion": "2.50"' in grok3
