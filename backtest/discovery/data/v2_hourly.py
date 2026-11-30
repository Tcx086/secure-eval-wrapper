"""Explicit v2 coverage and predecessor-epoch evidence; legacy runs stay v1."""
from .continuous_contract import read_contract, previous_identity

from . import segment_certification as s

V1 = "v2-producer-barrier-v1"
V2 = "v2-producer-barrier-v2"


def verify_epoch(root, certificate, frozen):
    from .v2_worker import read
    from .v2_run import validate_contract
    from .continuous_contract import read_contract, previous_identity
    contract = read_contract(root,certificate["identity"]["start_ms"])
    validate_contract(contract)
    epoch = certificate["evidence"]["predecessor_epoch"]
    identity = certificate["identity"]
    expected = previous_identity(root,contract,identity)
    coverage = read(root, next(a["path"] for a in frozen["artifacts"] if a["role"] == "coverage"))
    if (contract.get("producer_barrier_schema") != V2 or identity not in contract["expected_segments"]
            or epoch.get("schema_version") != "v2-predecessor-epoch-v1" or epoch.get("start_ms") != identity["start_ms"]
            or epoch.get("previous_identity") != expected or epoch.get("producer_receipt") != coverage["producer_receipt"]
            or certificate["previous"] is not None):
        raise ValueError("invalid predecessor epoch binding")
    s.verify_artifacts(root, [epoch["producer_receipt"]])
    receipt = read(root, epoch["producer_receipt"]["path"])
    verify_barrier(contract, identity, receipt, frozen["coverage_start_ms"], frozen["coverage_end_ms"])
    if epoch.get("recovery") != product_barrier(contract, identity, receipt)["recovery"]:
        raise ValueError("epoch recovery evidence changed")
    if identity["capability"] == "MBP_L2" and not epoch.get("l2_seed", {}).get("checkpoint_hash"):
        raise ValueError("epoch canonical seed missing")


def product_barrier(contract, identity, receipt):
    if "product_barriers" in receipt:
        if (identity["venue"] != "deribit" or contract.get("producer_barrier_schema") != V2
                or receipt.get("run_id") != contract["run_id"] or receipt.get("durable_barrier") != "PASS"
                or set(receipt["product_barriers"]) != {"option_trade", "option_instrument", "option_state"}):
            raise ValueError("invalid product barrier envelope")
        selected = receipt["product_barriers"].get(identity["product"], {})
        if any(selected.get(k) != receipt.get(k) for k in ("producer", "schema_version", "hour_start_ms", "through_ms", "published_ms")):
            raise ValueError("product barrier scope disagreement")
        receipt = {**selected, "run_id": receipt["run_id"], "durable_barrier": receipt["durable_barrier"]}
    return receipt


def verify_partial_start(contract, identity, receipt):
    """Recognize only an explicit clean startup prefix; never issue a certificate."""
    receipt = product_barrier(contract, identity, receipt)
    session = contract.get("continuous_session", {}).get("start_ms")
    start, end = identity["start_ms"], identity["end_ms"]
    producer = f"{identity['venue']}:{identity['capability']}" if identity["capability"] in {"MBP_L2", "TRADE_TAPE"} else identity["venue"]
    if (contract.get("producer_barrier_schema") != V2 or type(session) is not int
            or identity not in contract["expected_segments"] or identity["run_id"] != contract["run_id"]
            or not start < session < end or end-start != s.HOUR_MS
            or receipt.get("schema_version") != V2 or receipt.get("run_id") != contract["run_id"]
            or receipt.get("producer") != producer or receipt.get("coverage_state") != "PARTIAL_START"
            or receipt.get("result") != "FAIL" or receipt.get("continuous_live") is not False
            or receipt.get("durable_barrier") != "PASS" or receipt.get("hour_start_ms") != start
            or receipt.get("through_ms") != end or type(receipt.get("published_ms")) is not int
            or receipt["published_ms"] < end or type(receipt.get("started_ms")) is not int
            or not session <= receipt["started_ms"] < end):
        raise ValueError("unproven startup boundary")
    lanes = (receipt.get("startup_recovery") or {}).get("lanes", {})
    required = {i["instrument"] for i in contract["expected_segments"]
                if i["venue"] == identity["venue"] and i["capability"] == identity["capability"]}
    if identity["capability"] not in {"MBP_L2", "TRADE_TAPE"}:
        required = {"source"}
    if set(lanes) != required:
        raise ValueError("startup lane inventory mismatch")
    for lane in lanes.values():
        if (not isinstance(lane.get("cycle_id"), str) or not lane["cycle_id"]
                or any(type(lane.get(k)) is not int for k in ("connected_ms", "ready_ms"))
                or not receipt["started_ms"] <= lane["connected_ms"] <= lane["ready_ms"] < end):
            raise ValueError("invalid startup recovery")
        if identity["capability"] == "MBP_L2" and (type(lane.get("snapshot_ms")) is not int
                or not lane["connected_ms"] <= lane["snapshot_ms"] <= lane["ready_ms"]):
            raise ValueError("startup snapshot missing")
    if receipt.get("startup_live_since_ms") != max(lane["ready_ms"] for lane in lanes.values()):
        raise ValueError("startup recovery frontier mismatch")
    return receipt


def verify_barrier(contract, identity, receipt, start, end):
    producer = f"{identity['venue']}:{identity['capability']}" if identity["capability"] in {"MBP_L2", "TRADE_TAPE"} else identity["venue"]
    receipt = product_barrier(contract, identity, receipt)
    if (receipt.get("schema_version") != contract.get("producer_barrier_schema", V1)
            or receipt.get("producer") != producer or receipt.get("run_id") != contract["run_id"]
            or receipt.get("result") != "PASS" or receipt.get("durable_barrier") != "PASS"
            or receipt.get("through_ms", 0) < end or receipt.get("published_ms", 0) < receipt["through_ms"]):
        raise ValueError("unproven producer/landing barrier")
    if receipt["schema_version"] == V1:
        return None
    lanes = receipt.get("recovery", {}).get("lanes", {})
    required = {i["instrument"] for i in contract["expected_segments"]
                if i["venue"] == identity["venue"] and i["capability"] == identity["capability"]}
    if identity["capability"] not in {"MBP_L2", "TRADE_TAPE"}:
        required = {"source"}
    if (start != identity["start_ms"] or end != identity["end_ms"] or end-start != s.HOUR_MS
            or receipt.get("hour_start_ms") != start or receipt["through_ms"] != end
            or receipt.get("continuous_live") is not True or set(lanes) != required):
        raise ValueError("v2 requires continuously live full UTC hour")
    for lane in lanes.values():
        if (not isinstance(lane.get("cycle_id"), str) or not lane["cycle_id"]
                or any(type(lane.get(k)) is not int for k in ("connected_ms", "ready_ms"))
                or not contract.get("continuous_session",{}).get("start_ms",contract["start_ms"]) <= lane["connected_ms"] <= lane["ready_ms"] < start):
            raise ValueError("v2 recovery must complete before the hour")
        if identity["capability"] == "MBP_L2" and (type(lane.get("snapshot_ms")) is not int
                or not lane["connected_ms"] <= lane["snapshot_ms"] <= lane["ready_ms"]):
            raise ValueError("v2 canonical snapshot time missing")
    if receipt.get("live_since_ms") != max(lane["ready_ms"] for lane in lanes.values()):
        raise ValueError("v2 recovery frontier mismatch")
    return lanes.get(identity["instrument"], lanes.get("source"))


def l2_epoch_seed(product, source_rows, lane, start):
    """Reset only at a canonical fresh bootstrap, then replay every ordinal."""
    from .l2_persistence import _millis
    from .l2_reconstruction import ReplayBook
    from .v2_validation import l2_checkpoint, validate_l2_rows
    boundary = None
    snapshot = None
    connected = False
    for count, row in enumerate(source_rows(), 1):
        if count > 10_000_000:
            raise ValueError("epoch seed row capacity exceeded")
        frame = row["schema_version"] == "exact-l2-frame-v1"
        when = _millis(row["available_time"] if frame else row["observed_time"])
        if row["cycle_id"] != lane["cycle_id"]:
            continue
        if row["event_type"] == "CONNECT" and when == lane["connected_ms"]:
            connected = True
        if (product["venue"] == "binance" and row["event_type"] in {"BOOTSTRAP_START", "RESYNC_START"}
                and not row.get("reason_code") and when <= lane["snapshot_ms"]):
            boundary = (int(row["stream_ordinal"]), when)
        if frame and row["event_type"] == "snapshot" and when == lane["snapshot_ms"]:
            snapshot = row["source_frame_id"]
            if product["venue"] != "binance":
                boundary = (int(row["stream_ordinal"]), when)
    if not connected or not boundary or not snapshot:
        raise ValueError("epoch lacks canonical connection/fresh snapshot")
    def selected():
        for count, row in enumerate(source_rows(), 1):
            if count > 10_000_000:
                raise ValueError("epoch seed row capacity exceeded")
            if int(row["stream_ordinal"]) >= boundary[0]:
                if row["cycle_id"] != lane["cycle_id"]:
                    raise ValueError("epoch connection changed")
                yield row
    seed = l2_checkpoint(ReplayBook(product["venue"]), boundary[0]-1, -1)
    result = validate_l2_rows(product, selected(), start_ms=lane["connected_ms"], end_ms=start, previous=seed)
    checkpoint = result["checkpoint"]
    if checkpoint["trust"] != "LIVE" or checkpoint.get("deferred_rows") or checkpoint.get("future_witnesses"):
        raise ValueError("epoch resync is incomplete")
    return checkpoint, dict(seed_start_ordinal=str(boundary[0]), seed_start_ms=boundary[1],
                            snapshot_id=snapshot, checkpoint_hash=checkpoint["artifact_hash"])
