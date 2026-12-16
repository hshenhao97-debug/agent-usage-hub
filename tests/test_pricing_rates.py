"""Price boundaries and source precedence for the December 2026 rate review."""
import pytest

from backend.pricing import PricingEngine


@pytest.fixture(scope="module")
def pricing(tmp_path_factory):
    return PricingEngine(tmp_path_factory.mktemp("pricing_rates"))


NOW = "2026-12-15T07:00:00Z"


@pytest.mark.parametrize(("model", "rates"), [
    ("gpt-6.3-astra", (8, .4, 10, 40)),
    ("gpt-6.2-astra", (8, .4, 10, 40)),
    ("gpt-6.2-sol", (2, .1, 2.5, 10)),
    ("gpt-6.1-sol", (2, .1, 2.5, 10)),
    ("gpt-6.1-terra", (1, .05, 1.25, 5)),
    ("gpt-6-astra", (10, 1, 12.5, 50)),
    ("gpt-5.6-sol", (5, .5, 6.25, 30)),
])
def test_whole_prompt_and_subscription(pricing, model, rates):
    normal, read, write, out = rates
    for extra in (0, 1):
        amount, saved, tier = pricing.compute_cost(
            model, 1000, 270000, 1000 + extra, 4000, NOW, is_subscription=True)
        inputs = 1000 * normal + 270000 * read + (1000 + extra) * write
        expected = inputs * (1 + extra) + 4000 * out * (1 + extra / 2)
        assert amount == round(expected / 1e6, 6)
        assert saved == round(270000 * (normal - read) * (1 + extra) / 1e6, 6)
        assert tier == "subscription_equiv"


@pytest.mark.parametrize(("model", "threshold", "low", "high"), [
    ("grok-4.7", 200000, 2, 4),
    ("grok-4.6", 200000, 2, 4),
    ("grok-4.5", 200000, 2, 4),
    ("qwen3.7-plus", 262145, 2 / 7.25, 6 / 7.25),
    ("minimax-m3", 524289, 2.1 / 7.25, 4.2 / 7.25),
])
def test_per_request_band(pricing, model, threshold, low, high):
    for n, rate in [(threshold, high), (threshold - 1, low)]:
        assert pricing.compute_cost(model, n, 0, 0, 0, NOW)[0] == round(rate * n / 1e6, 6)


def test_google_periods_do_not_mutate_defaults(pricing):
    for name in ("gemini-4-argon", "gemini-4-carbon"):
        for date, cost in (("2026-12-01T00:00:00Z", 4), ("2026-11-30T23:59:59Z", 2),
                           ("2027-01-12T00:00:00Z", 5), (NOW, 4)):
            assert pricing.compute_cost(name, 0, 0, 1000000, 0, date)[0] == cost
    assert pricing.compute_cost("gemini-3.8-flash", 0, 1000000, 0, 0, NOW)[0] == .075
    assert pricing.compute_cost("gemini-3.8-flash", 0, 1000000, 0, 0, "2027-01-01T00:00:00Z")[0] == .15


def test_china_holiday_and_reported_cost(pricing):
    for name in ("deepseek-v4-pro", "deepseek-v4-flash", "deepseek-v4.1-flash"):
        holiday = pricing.compute_cost(name, 1000000, 0, 0, 0, "2026-10-01T02:00:00Z")
        weekday = pricing.compute_cost(name, 1000000, 0, 0, 0, "2026-10-08T02:00:00Z")
        assert holiday[2] == "off_peak" and weekday[2] == "standard"
        assert abs(2 * holiday[0] - weekday[0]) <= 1.01e-6
    for reported in (0, 12.34):
        detail = pricing.compute_cost_detailed("gpt-6.3-astra", 300000, 0, 0, 10000, NOW,
                                               reported_cost_usd=reported)
        assert detail["cost_source"] == "source_reported"
        assert detail["cost_usd"] == reported
