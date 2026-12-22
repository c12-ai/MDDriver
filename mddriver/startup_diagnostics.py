"""Summarize the existing managed startup transaction after the last Modbus operation."""

import json
import logging
from contextlib import suppress
from dataclasses import asdict
from secrets import token_hex

from .config import CONTROL_ADDRESS, RobotConfig
from .robot import RobotStatus

LOG = logging.getLogger("mddriver.robot.startup")
LOG.setLevel(logging.INFO)
LOG.propagate = False
if not LOG.handlers:
    LOG.addHandler(logging.StreamHandler())

SIGNALS = ("plan_id", "request", "running", "paused", "remote", "motor", "safety_ok", "fault")


def _feedback(status: dict | None) -> dict | None:
    return {key: status[key] for key in SIGNALS} if status else None


def _control_writes(config: RobotConfig, writes: list[dict]) -> list[dict]:
    # Project only named input bits, never route values or unrelated bits in the same word.
    bits = [bit for bit in asdict(config.inputs).values() if bit is not None]
    addresses = config.control_addresses
    timeline = []
    for write in writes:
        address = write["address"]
        if write["function"] != "FC10" or address not in addresses:
            continue
        word = write["words"][0]
        high = [bit for bit in bits if CONTROL_ADDRESS + bit // 16 == address and word & (1 << (bit % 16))]
        timeline.append({"ms": write["elapsed_ms"], "hr": address, "high": sorted(high), "ack": write["acknowledged"]})
    return timeline


def record_startup(
    config: RobotConfig, program_id: int, before: RobotStatus, result: dict, elapsed_ms: int
) -> dict | None:
    """A write acknowledgement is not a program-running confirmation. Never retry or read the device here."""
    try:
        transactions = result.get("register_writes", [])
        writes = _control_writes(config, transactions)
        plan_write = next((w for w in transactions if w["address"] == config.input_int_base), None)
        start_ack = next((w["ack"] for w in writes if config.inputs.start in w["high"]), None)
        failed = next((step["label"] for step in result["steps"] if step["state"] == "error"), None)
        summary = {
            "trace": token_hex(6),
            "program_id": program_id,
            "stage": failed or ("已确认运行" if result["outcome"] == "started" else "启动前检查"),
            "elapsed_ms": elapsed_ms,
            "before_id": before.plan_id,
            "start_acknowledged": start_ack,
            "last": _feedback(result.get("status")),
        }
        event = {
            **summary,
            "outcome": result["outcome"],
            "step_timeout_s": config.step_timeout,
            "plan_write": {"ms": plan_write["elapsed_ms"], "ack": plan_write["acknowledged"]} if plan_write else None,
            "calibration_requested": result["bool12"],
            "before": _feedback(asdict(before)),
            "inputs": asdict(config.inputs),
            "outputs": asdict(config.outputs),
            "control_writes": writes,
        }
    except Exception:
        # Incomplete diagnostics cannot turn a completed write into a failed or retryable task.
        return None
    with suppress(Exception):
        LOG.info("ROBOT_START %s", json.dumps(event, ensure_ascii=False, separators=(",", ":")))
    return summary
