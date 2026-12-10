from src import api_helpers as ah


def test_spice_about_four_in_ten():
    assert ah.spice_rules(roll=0.1) == ah.SPICE_RULES
    assert ah.spice_rules(roll=0.39) == ah.SPICE_RULES
    assert ah.spice_rules(roll=0.6) == ""
    hits = sum(bool(ah.spice_rules()) for _ in range(5000))
    assert 1700 < hits < 2300
