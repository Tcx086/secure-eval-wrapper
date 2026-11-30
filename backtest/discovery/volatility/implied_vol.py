from __future__ import annotations

import math

from backtest.discovery.validation import DiscoveryValidationError

from .options_math import OptionModel, OptionType, european_price, no_arbitrage_bounds


def implied_volatility(
    *, market_price: float, model: OptionModel | str, option_type: OptionType | str,
    underlying: float, strike: float, maturity: float, rate: float = 0.0, carry: float = 0.0,
    lower_volatility: float = 0.0, upper_volatility: float = 5.0,
    tolerance: float = 1e-10, maximum_iterations: int = 200,
) -> float:
    if not math.isfinite(market_price) or market_price < 0:
        raise DiscoveryValidationError("market option price must be finite and non-negative")
    if not (0 <= lower_volatility < upper_volatility) or tolerance <= 0 or maximum_iterations <= 0:
        raise DiscoveryValidationError("IV solver bounds/tolerance/iterations are invalid")
    lower_price, upper_price = no_arbitrage_bounds(model=model, option_type=option_type,
                                                    underlying=underlying, strike=strike,
                                                    maturity=maturity, rate=rate, carry=carry)
    if market_price < lower_price - tolerance or market_price > upper_price + tolerance:
        raise DiscoveryValidationError("market option price violates strict no-arbitrage bounds")
    price_at_lower = european_price(model=model, option_type=option_type, underlying=underlying,
                                    strike=strike, maturity=maturity, volatility=lower_volatility,
                                    rate=rate, carry=carry)
    price_at_upper = european_price(model=model, option_type=option_type, underlying=underlying,
                                    strike=strike, maturity=maturity, volatility=upper_volatility,
                                    rate=rate, carry=carry)
    if abs(market_price - price_at_lower) <= tolerance: return lower_volatility
    if market_price < price_at_lower - tolerance or market_price > price_at_upper + tolerance:
        raise DiscoveryValidationError("market option price is outside the configured volatility bracket")
    low, high = lower_volatility, upper_volatility
    for _ in range(maximum_iterations):
        mid = (low + high) / 2
        price = european_price(model=model, option_type=option_type, underlying=underlying,
                               strike=strike, maturity=maturity, volatility=mid, rate=rate, carry=carry)
        if abs(price - market_price) <= tolerance or high - low <= tolerance:
            return mid
        if price < market_price: low = mid
        else: high = mid
    raise DiscoveryValidationError("implied volatility solver did not converge")
