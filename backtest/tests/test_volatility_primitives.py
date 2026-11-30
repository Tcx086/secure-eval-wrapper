from __future__ import annotations

import math

import numpy as np
import pytest

from backtest.discovery.identity import semantic_id
from backtest.discovery.validation import DiscoveryValidationError
from backtest.discovery.volatility.forecast import (
    VolatilityForecastResult, ewma_variance, garch11_variance, garch_stationary,
)
from backtest.discovery.volatility.implied_vol import implied_volatility
from backtest.discovery.volatility.options_math import (
    OptionModel, OptionType, european_greeks, european_price, no_arbitrage_bounds,
)
from backtest.discovery.volatility.realized import (
    SECONDS_PER_YEAR_365, annualize_variance, log_returns, realized_variance,
    realized_volatility, sample_timed_prices,
)


def test_log_returns_realized_variance_and_volatility() -> None:
    prices = [100, 101, 99, 102]
    returns = log_returns(prices)
    expected = np.log(np.asarray(prices[1:]) / np.asarray(prices[:-1]))
    assert np.allclose(returns, expected)
    assert realized_variance(prices) == pytest.approx(float(np.sum(expected ** 2)))
    assert realized_volatility(prices) == pytest.approx(math.sqrt(float(np.sum(expected ** 2))))
    with pytest.raises(DiscoveryValidationError, match="positive"):
        log_returns([100, 0])


def test_explicit_365_day_annualization_and_no_252_default() -> None:
    variance = .01
    assert annualize_variance(variance, convention="NONE") == variance
    assert annualize_variance(variance, convention="365D", observation_span_seconds=86400) == pytest.approx(3.65)
    assert annualize_variance(variance, convention="SECONDS_PER_YEAR_365", observation_span_seconds=1) == pytest.approx(variance * SECONDS_PER_YEAR_365)
    assert annualize_variance(variance, convention="CUSTOM", custom_factor=10) == .1


def test_rv_sampling_frequency_and_alignment_are_explicit() -> None:
    times = ["2026-01-01T00:00:00Z", "2026-01-01T00:00:01Z", "2026-01-01T00:00:02Z"]
    selected_times, prices = sample_timed_prices(times, [100, 101, 102], interval_seconds=1,
                                                  alignment="LAST_AT_OR_BEFORE")
    assert prices == (100, 101, 102) and len(selected_times) == 3
    with pytest.raises(DiscoveryValidationError, match="sampling alignment"):
        sample_timed_prices(times, [100, 101, 102], interval_seconds=1, alignment="CONVENIENT")


def test_ewma_known_recursion_and_lambda_validation() -> None:
    result = ewma_variance([.1, -.2], decay=.9, initial_variance=.04)
    assert result == pytest.approx((.04, .9 * .04 + .1 * .01,
                                    .9 * (.9 * .04 + .1 * .01) + .1 * .04))
    with pytest.raises(DiscoveryValidationError, match="decay"):
        ewma_variance([.1], decay=1, initial_variance=.04)


def test_garch_known_recursion_validation_and_stationarity_diagnostic() -> None:
    result = garch11_variance([.1, -.2], omega=.001, alpha=.1, beta=.8, initial_variance=.04)
    first = .001 + .1 * .01 + .8 * .04
    assert result == pytest.approx((.04, first, .001 + .1 * .04 + .8 * first))
    assert garch_stationary(alpha=.1, beta=.8)
    assert not garch_stationary(alpha=.2, beta=.8)
    with pytest.raises(DiscoveryValidationError, match="non-negative"):
        garch11_variance([.1], omega=-1, alpha=.1, beta=.8, initial_variance=.04)


def test_volatility_forecast_contract_is_not_an_instruction() -> None:
    assumption_id = semantic_id("assumption-manifest", {"x": 1})
    result = VolatilityForecastResult("BTC", 3600, .04, .2, "EWMA", "1",
                                      "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z",
                                      assumption_id, "FIXED_PARAMETERS")
    assert result.to_record()["fair_variance"] == .04
    assert "instruction" not in result.to_record()


@pytest.mark.parametrize("model, reference", [
    (OptionModel.BLACK_SCHOLES_SPOT, 10.450583572185565),
    (OptionModel.BLACK_76_FORWARD, 7.57708214642728),
])
def test_european_option_synthetic_references(model: OptionModel, reference: float) -> None:
    if model is OptionModel.BLACK_SCHOLES_SPOT:
        price = european_price(model=model, option_type="CALL", underlying=100, strike=100,
                               maturity=1, volatility=.2, rate=.05, carry=0)
    else:
        price = european_price(model=model, option_type="CALL", underlying=100, strike=100,
                               maturity=1, volatility=.2, rate=.05)
    assert price == pytest.approx(reference, rel=1e-12)


@pytest.mark.parametrize("model", list(OptionModel))
def test_call_put_parity_and_finite_greeks(model: OptionModel) -> None:
    call = european_price(model=model, option_type="CALL", underlying=105, strike=100,
                          maturity=.5, volatility=.3, rate=.02, carry=.01)
    put = european_price(model=model, option_type="PUT", underlying=105, strike=100,
                         maturity=.5, volatility=.3, rate=.02, carry=.01)
    if model is OptionModel.BLACK_SCHOLES_SPOT:
        parity = 105 * math.exp(-.01 * .5) - 100 * math.exp(-.02 * .5)
    else:
        parity = math.exp(-.02 * .5) * (105 - 100)
    assert call - put == pytest.approx(parity)
    greeks = european_greeks(model=model, option_type="CALL", underlying=105, strike=100,
                             maturity=.5, volatility=.3, rate=.02, carry=.01)
    assert all(math.isfinite(value) for value in greeks.__dict__.values())
    assert greeks.gamma > 0 and greeks.vega > 0


@pytest.mark.parametrize("model", list(OptionModel))
@pytest.mark.parametrize("kind", list(OptionType))
@pytest.mark.parametrize("underlying,strike,maturity,volatility", [
    (200, 50, 1, .4), (50, 200, 1, .4), (100, 100, 1e-5, .2), (100, 100, 1, 1e-8),
])
def test_implied_vol_roundtrip_extremes(
    model: OptionModel, kind: OptionType, underlying: float, strike: float,
    maturity: float, volatility: float,
) -> None:
    price = european_price(model=model, option_type=kind, underlying=underlying, strike=strike,
                           maturity=maturity, volatility=volatility, rate=.01)
    solved = implied_volatility(market_price=price, model=model, option_type=kind,
                                underlying=underlying, strike=strike, maturity=maturity, rate=.01,
                                tolerance=1e-11, upper_volatility=3)
    repriced = european_price(model=model, option_type=kind, underlying=underlying, strike=strike,
                              maturity=maturity, volatility=solved, rate=.01)
    assert repriced == pytest.approx(price, abs=2e-10)


def test_impossible_option_price_and_invalid_inputs_fail_closed() -> None:
    with pytest.raises(DiscoveryValidationError, match="no-arbitrage"):
        implied_volatility(market_price=101, model="BLACK_SCHOLES_SPOT", option_type="CALL",
                           underlying=100, strike=100, maturity=1)
    for changes in ({"maturity": 0}, {"strike": 0}, {"underlying": 0}, {"volatility": -1}):
        values = dict(model="BLACK_SCHOLES_SPOT", option_type="CALL", underlying=100,
                      strike=100, maturity=1, volatility=.2)
        values.update(changes)
        with pytest.raises(DiscoveryValidationError):
            european_price(**values)


def test_no_arbitrage_bounds_contain_prices() -> None:
    for model in OptionModel:
        for kind in OptionType:
            lower, upper = no_arbitrage_bounds(model=model, option_type=kind, underlying=100,
                                                strike=90, maturity=1, rate=.02)
            price = european_price(model=model, option_type=kind, underlying=100, strike=90,
                                   maturity=1, volatility=.5, rate=.02)
            assert lower <= price <= upper
