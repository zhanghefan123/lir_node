"""纯 OPT 的连续 UDP 实验；逐包目的端反馈，不使用 MAB 或批次控制。"""
import json
import math
import time

from common import types as tm
from network.kernel.netlink import NetlinkClient
from network.native.control import prepare_local
from traffic.results import write_result
from traffic.transports.udp import native_udp


def command(client, operation):
    result = json.loads(client.send_netlink_data_and_retrieve_string(
        operation, tm.NetlinkMessageType.CMD_OPT_FEEDBACK))
    if result.get("schema_version") != 1 or type(result.get("enabled")) is not bool:
        raise ValueError("kernel does not support OPT feedback schema 1")
    for field in ("sent", "send_errors", "verified", "invalid", "forwarded", "inactive"):
        if type(result.get(field)) is not int or result[field] < 0:
            raise ValueError(f"invalid OPT feedback counter: {field}")
    return result


def validate(info, sender):
    if info.selected_network_layer != tm.NetworkLayer.OPT or info.transport_protocol != "UDP":
        raise ValueError("OPT feedback requires native OPT/UDP")
    duration, drain = info.duration_seconds, info.feedback_drain_seconds
    if not all(type(v) in (int, float) and math.isfinite(v) for v in (duration, drain)):
        raise ValueError("OPT duration and drain must be finite numbers")
    if not 0 < duration <= 120 or not 0 < drain <= 60:
        raise ValueError("OPT duration must be (0,120] and drain (0,60] seconds")
    if (info.processes if sender else info.selected_number_of_processes) != 1:
        raise ValueError("OPT feedback throughput uses one continuous stream")
    if sender and (info.transmission_pattern != tm.TransmissionType.DURATION or info.interval != 0):
        raise ValueError("OPT feedback throughput requires continuous duration traffic, interval=0")
    if type(info.buffer_size) is not int or not 1 <= info.buffer_size <= info.native_mtu - 28:
        raise ValueError("OPT payload must fit native_mtu - 28")


def run(info, sender):
    validate(info, sender)
    prepare_local(info.native_mtu)
    client = NetlinkClient()
    enabled = False
    result = {"transport": "UDP", "protocol": "OPT", "feedback_enabled": True, "status": "error",
              "payload_size": info.buffer_size, "native_mtu": info.native_mtu, "native_wire": 2, "outer_udp_bytes": 0,
              "duration_seconds": info.duration_seconds, "drain_seconds": info.feedback_drain_seconds,
              "experiment_schema": "opt-feedback-native-submit-window-v6"}
    name = info.experiment_name if sender else info.selected_experiment_name
    from config.runtime import env_loader
    role = "client" if sender else f"{env_loader.container_name}.server"
    error = None
    try:
        command(client, "status")  # 修改状态前确认新诊断能力，拒绝旧内核。
        if not command(client, "enable")["enabled"]:
            raise RuntimeError("OPT feedback was not enabled")
        enabled = True
        info.persist_result = False
        if sender:
            result.update(native_udp.start_client(info))
            # 本地排空与反馈收尾共用总预算；额度不由 ACK 释放。
            remaining = max(0, info.feedback_drain_seconds - result.get("queue_drain_seconds", 0))
            deadline = time.monotonic() + remaining
            while time.monotonic() < deadline:
                if native_udp.cancelled(info):
                    raise RuntimeError("OPT traffic cancelled")
                time.sleep(min(0.05, max(0, deadline-time.monotonic())))
        else:
            info.expected_payload_size = info.buffer_size
            info.opt_measurement_seconds = info.duration_seconds
            result.update(native_udp.start_server(info))
        result["feedback"] = command(client, "status")
        stats = result["feedback"]
        if stats["send_errors"] or stats["invalid"] or not stats["verified" if sender else "sent"]:
            raise RuntimeError(f"OPT feedback incomplete or invalid: {stats}")
        result["status"] = "success"
    except Exception as exc:
        error = exc
        if sender:
            result.update(getattr(info, "native_sender_diagnostics", {}))
        result.update(status="error", error=str(exc))
    finally:
        try:
            if enabled:
                result["feedback_final"] = command(client, "disable")
                if result["feedback_final"]["enabled"] or result["feedback_final"]["invalid"] or result["feedback_final"]["send_errors"]:
                    raise RuntimeError(f"OPT feedback final state invalid: {result['feedback_final']}")
        except Exception as exc:
            result.update(status="error", cleanup_error=str(exc))
            if error is None:
                error = exc
        finally:
            client.close()
            write_result(name, role, result)
    if error is not None:
        raise error
    return result


def start_client(info):
    return run(info, True)


def start_server(info):
    return run(info, False)
