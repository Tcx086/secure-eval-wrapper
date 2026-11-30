from __future__ import annotations

import math
from dataclasses import dataclass
from enum import Enum

from backtest.discovery.validation import DiscoveryValidationError


class OptionModel(str, Enum):
    BLACK_SCHOLES_SPOT = "BLACK_SCHOLES_SPOT"
    BLACK_76_FORWARD = "BLACK_76_FORWARD"


class OptionType(str, Enum):
    CALL = "CALL"
    PUT = "PUT"


def _normal_cdf(value: float) -> float:
    return 0.5 * (1.0 + math.erf(value / math.sqrt(2.0)))


def _normal_pdf(value: float) -> float:
    return math.exp(-0.5 * value * value) / math.sqrt(2.0 * math.pi)


def _validate(*, underlying: float, strike: float, maturity: float, volatility: float, rate: float, carry: float) -> None:
    if any(not math.isfinite(value) for value in (underlying, strike, maturity, volatility, rate, carry)):
        raise DiscoveryValidationError("option inputs must be finite")
    if underlying <= 0 or strike <= 0:
        raise DiscoveryValidationError("underlying and strike must be positive")
    if maturity <= 0:
        raise DiscoveryValidationError("maturity must be positive")
    if volatility < 0:
        raise DiscoveryValidationError("volatility must be non-negative")


def _d1d2(underlying: float, strike: float, maturity: float, volatility: float, drift: float) -> tuple[float, float]:
    scale = volatility * math.sqrt(maturity)
    d1 = (math.log(underlying / strike) + (drift + 0.5 * volatility ** 2) * maturity) / scale
    return d1, d1 - scale


def european_price(
    *, model: OptionModel | str, option_type: OptionType | str,
    underlying: float, strike: float, maturity: float, volatility: float,
    rate: float = 0.0, carry: float = 0.0,
) -> float:
    selected, kind = OptionModel(model), OptionType(option_type)
    _validate(underlying=underlying, strike=strike, maturity=maturity, volatility=volatility, rate=rate, carry=carry)
    discount = math.exp(-rate * maturity)
    if volatility == 0:
        if selected is OptionModel.BLACK_SCHOLES_SPOT:
            discounted_underlying = underlying * math.exp(-carry * maturity)
            return max(discounted_underlying - strike * discount, 0.0) if kind is OptionType.CALL else max(strike * discount - discounted_underlying, 0.0)
        return discount * (max(underlying - strike, 0.0) if kind is OptionType.CALL else max(strike - underlying, 0.0))
    if selected is OptionModel.BLACK_SCHOLES_SPOT:
        d1, d2 = _d1d2(underlying, strike, maturity, volatility, rate - carry)
        discounted_underlying = underlying * math.exp(-carry * maturity)
        price = discounted_underlying * _normal_cdf(d1) - strike * discount * _normal_cdf(d2) if kind is OptionType.CALL else strike * discount * _normal_cdf(-d2) - discounted_underlying * _normal_cdf(-d1)
    else:
        d1, d2 = _d1d2(underlying, strike, maturity, volatility, 0.0)
        price = discount * (underlying * _normal_cdf(d1) - strike * _normal_cdf(d2)) if kind is OptionType.CALL else discount * (strike * _normal_cdf(-d2) - underlying * _normal_cdf(-d1))
    if not math.isfinite(price) or price < 0:
        raise DiscoveryValidationError("option price calculation is invalid")
    return price


@dataclass(frozen=True)
class OptionGreeks:
    delta: float
    gamma: float
    vega: float
    theta: float


def european_greeks(
    *, model: OptionModel | str, option_type: OptionType | str,
    underlying: float, strike: float, maturity: float, volatility: float,
    rate: float = 0.0, carry: float = 0.0,
) -> OptionGreeks:
    selected, kind = OptionModel(model), OptionType(option_type)
    _validate(underlying=underlying, strike=strike, maturity=maturity, volatility=volatility, rate=rate, carry=carry)
    if volatility == 0:
        return OptionGreeks(0.0, 0.0, 0.0, 0.0)
    discount, root = math.exp(-rate * maturity), math.sqrt(maturity)
    if selected is OptionModel.BLACK_SCHOLES_SPOT:
        dividend_discount = math.exp(-carry * maturity)
        d1, d2 = _d1d2(underlying, strike, maturity, volatility, rate - carry)
        delta = dividend_discount * _normal_cdf(d1) if kind is OptionType.CALL else -dividend_discount * _normal_cdf(-d1)
        gamma = dividend_discount * _normal_pdf(d1) / (underlying * volatility * root)
        vega = underlying * dividend_discount * _normal_pdf(d1) * root
        common = -underlying * dividend_discount * _normal_pdf(d1) * volatility / (2 * root)
        theta = common - rate * strike * discount * _normal_cdf(d2) + carry * underlying * dividend_discount * _normal_cdf(d1) if kind is OptionType.CALL else common + rate * strike * discount * _normal_cdf(-d2) - carry * underlying * dividend_discount * _normal_cdf(-d1)
    else:
        d1, _ = _d1d2(underlying, strike, maturity, volatility, 0.0)
        delta = discount * _normal_cdf(d1) if kind is OptionType.CALL else -discount * _normal_cdf(-d1)
        gamma = discount * _normal_pdf(d1) / (underlying * volatility * root)
        vega = discount * underlying * _normal_pdf(d1) * root
        price = european_price(model=selected, option_type=kind, underlying=underlying, strike=strike,
                               maturity=maturity, volatility=volatility, rate=rate, carry=carry)
        theta = rate * price - discount * underlying * _normal_pdf(d1) * volatility / (2 * root)
    values = OptionGreeks(delta, gamma, vega, theta)
    if any(not math.isfinite(value) for value in values.__dict__.values()):
        raise DiscoveryValidationError("option Greeks are non-finite")
    return values


def no_arbitrage_bounds(
    *, model: OptionModel | str, option_type: OptionType | str,
    underlying: float, strike: float, maturity: float, rate: float = 0.0, carry: float = 0.0,
) -> tuple[float, float]:
    selected, kind = OptionModel(model), OptionType(option_type)
    _validate(underlying=underlying, strike=strike, maturity=maturity, volatility=0.0, rate=rate, carry=carry)
    discount = math.exp(-rate * maturity)
    if selected is OptionModel.BLACK_SCHOLES_SPOT:
        asset = underlying * math.exp(-carry * maturity)
        cash = strike * discount
    else:
        asset, cash = underlying * discount, strike * discount
    if kind is OptionType.CALL:
        return max(asset - cash, 0.0), asset
    return max(cash - asset, 0.0), cash
