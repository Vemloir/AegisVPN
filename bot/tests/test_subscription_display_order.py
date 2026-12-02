from types import SimpleNamespace

from src.services.subscription_service import _display_pairs


def test_us_follows_public_locations_but_does_not_reorder_autoselect_input():
    def pair(country, label, preview=False):
        return SimpleNamespace(country_code=country, preview_only=preview), label

    se, us, es, trial = pair('SE','Stockholm'), pair('US','New York'), pair('ES','Madrid'), pair('RU','Trial',True)
    original = [se, us, es, trial]
    assert _display_pairs(iter(original)) == [se, es, us, trial]
    assert original == [se, us, es, trial]
    assert _display_pairs([us, es]) == [es, us]
    assert _display_pairs([se, trial]) == [se, trial]
