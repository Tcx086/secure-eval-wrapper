"""SYNTHETIC_ONLY / EXAMPLE_ONLY / NON_EVIDENTIARY reference evaluators."""
from __future__ import annotations

from backtest.discovery.identity import canonical_json_bytes
from backtest.discovery.models import FeatureInput, FeatureSpec
from backtest.discovery.research.features import evaluate_trade_feature
from backtest.discovery.validation import DiscoveryValidationError
from backtest.factors.contracts import FactorValue


def feature_spec(name, version, recipe):
    op = recipe["operation"]
    ports = set(recipe["max_age_us"])
    unary = {"IDENTITY", "NEGATE", "SIGNED_TRADE_FLOW", "TRADE_INTENSITY"}
    if op not in unary | {"DIFFERENCE", "RATIO", "PRODUCT"}:
        raise DiscoveryValidationError("unsupported reference operation")
    if ports != ({"input"} if op in unary else {"left", "right"}):
        raise DiscoveryValidationError("reference operation port mismatch")
    windowed = op in {"SIGNED_TRADE_FLOW", "TRADE_INTENSITY"}
    if windowed != (recipe["window_kind"] != "NONE"):
        raise DiscoveryValidationError("reference operation window mismatch")
    if op == "TRADE_INTENSITY" and recipe["window_kind"] != "TIME":
        raise DiscoveryValidationError("intensity requires a fixed time denominator")
    text = lambda value: canonical_json_bytes(value).decode("utf-8")
    # The entire executable recipe is committed by existing FeatureSpec fields.
    # No prose parser and no independent semantic FactorSpec.
    return FeatureSpec(1, name, "SYNTHETIC_REFERENCE", "SYNTHETIC_ONLY / EXAMPLE_ONLY / NON_EVIDENTIARY",
        tuple(FeatureInput(p, ("trades" if windowed else "value",)) for p in sorted(ports)),
        text({"operation": op, "output_instrument": recipe["output_instrument"]}),
        text({k: recipe[k] for k in ("window_kind", "window_size", "max_window_events", "min_events")}),
        text({k: recipe[k] for k in ("trigger", "timer_ids", "delay_us", "max_age_us")}),
        "EXPLICIT_NULL_NO_CARRY:" + recipe["quality_policy"], "AS_REGISTERED", version)


def evaluate(context):
    values, op = context.inputs, context.operation
    if op in {"SIGNED_TRADE_FLOW", "TRADE_INTENSITY"}:
        trades = values["input"].trades
        # Existing helper requires factual side even for intensity. Keep that
        # restriction explicit; unknown side is undefined, never fabricated.
        if any(t.payload.aggressor_side is None for t in trades):
            return FactorValue(None, "UNDEFINED")
        point = evaluate_trade_feature(trades, feature_id=context.feature_id, primitive=op,
            evaluation_time=context.evaluation_time, lookback_seconds=context.window_seconds)
        return FactorValue(point.value)
    if op == "IDENTITY":
        return FactorValue(values["input"].value)
    if op == "NEGATE":
        return FactorValue(-values["input"].value)
    left, right = values["left"].value, values["right"].value
    if op == "DIFFERENCE":
        return FactorValue(left - right)
    if op == "PRODUCT":
        return FactorValue(left * right)
    if op == "RATIO":
        return FactorValue(None, "UNDEFINED") if right == 0 else FactorValue(left / right)
    raise DiscoveryValidationError("unregistered operation")
