"""全节点停止屏障后读取诊断；运行期间只在内核内存累计，不轮询、不写文件。"""
import json
import subprocess
import time
from pathlib import Path

from network.native.control import _command, mab_ack_diagnostics, worker_diagnostics


def _command_snapshot(client, command, numeric=False):
    try:
        values = dict(part.split("=", 1) for part in _command(client, command).split())
        if numeric:
            values = {key: int(value) for key, value in values.items()}
            if values.get("schema_version") != 1 or values.get("complete") != 1:
                raise ValueError("unsupported or truncated MAB data diagnostics; update pvm")
        return dict(available=True, **values)
    except Exception as exc:
        return dict(available=False, error=f"{type(exc).__name__}: {exc}")


def _network_snapshot(argv):
    try:
        result = subprocess.run(argv, capture_output=True, text=True, timeout=3, check=True)
        return dict(available=True, entries=json.loads(result.stdout))
    except Exception as exc:
        return dict(available=False, error=f"{type(exc).__name__}: {exc}")


def _snmp_snapshot():
    try:
        lines = Path("/proc/net/snmp").read_text().splitlines()
        counters = {}
        for index in range(0, len(lines), 2):
            names, values = lines[index].split(), lines[index + 1].split()
            if names[0] != values[0] or len(names) != len(values):
                raise ValueError("invalid /proc/net/snmp pairs")
            counters[names[0].rstrip(":")] = dict(zip(names[1:], map(int, values[1:])))
        return dict(available=True, counters=counters)
    except Exception as exc:
        return dict(available=False, error=f"{type(exc).__name__}: {exc}")


def collect(client, run_id, node):
    """调用方保证 state=stopped；不清零任何计数，失败明确标记而不伪造零值。"""
    return {
        "schema_version": 1,
        "run_id": run_id,
        "node": node,
        "snapshot_unix_seconds": time.time(),
        "scope": "netns_since_run_begin_including_preparation_and_drain",
        "snapshot_phase": "after_all_nodes_stopped_before_reset",
        "data": _command_snapshot(client, "mab-data-status", numeric=True),
        "ack": mab_ack_diagnostics(client),
        "worker": worker_diagnostics(client),
        "native": _command_snapshot(client, "status"),
        "kernel_run": _command_snapshot(client, "mab-run-status"),
        # 网络栈计数可能跨本拓扑的多个 run 累计；邻居和队列是收尾时状态，不是故障现场。
        "network_snapshot_scope": "current_netns_state_and_lifetime_counters_not_run_deltas",
        "interfaces": _network_snapshot(["ip", "-j", "-s", "link", "show"]),
        "addresses": _network_snapshot(["ip", "-j", "address", "show"]),
        "neighbors": _network_snapshot(["ip", "-j", "neigh", "show"]),
        "qdiscs": _network_snapshot(["tc", "-j", "-s", "qdisc", "show"]),
        "ip_udp_statistics": _snmp_snapshot(),
    }
