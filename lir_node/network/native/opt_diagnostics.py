"""OPT 实验前后只读快照；不在发包窗口轮询，不开启反馈或清零计数。"""
import json
import os
import time
from pathlib import Path

from common.types import NetlinkMessageType
from network.kernel.netlink import NetlinkClient
from network.native.diagnostics import _network_snapshot, _snmp_snapshot

KERNEL_COUNTERS = (
    "data_rx", "data_invalid", "data_local_verified", "data_forwarded", "data_forward_errors",
    "decap_invalid", "decap_nonlocal", "ipv4_queued", "ipv4_drop", "ack_rx", "ack_invalid",
    "ack_inactive", "ack_verified", "ack_forwarded", "ack_forward_errors", "ack_sent", "ack_send_errors",
)


def collect():
    from config.runtime import env_loader
    result = {"schema_version": 1, "available": False, "node": env_loader.container_name,
              "snapshot_started_unix_seconds": time.time(), "counters": {}, "errors": [],
              "scope": "netns_lifetime_counters; softnet is host-wide per-CPU and may include other workloads",
              "consistency": "sequential_snapshot_not_atomic"}
    totals = result["counters"]

    def counter(key, value):
        if type(value) is int and value >= 0:
            # HTTP 中使用十进制字符串，避免 Go 通用 JSON map 经 float64 丢失计数精度。
            totals[key] = str(value)

    client = None
    try:
        result["netns_inode"] = str(os.stat("/proc/self/ns/net").st_ino)
        result["boot_id"] = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        client = NetlinkClient()
        kernel = json.loads(client.send_netlink_data_and_retrieve_string(
            "diagnostics", NetlinkMessageType.CMD_OPT_FEEDBACK))
        if kernel.get("schema_version") != 1 or kernel.get("complete") is not True:
            raise ValueError("update pvm: OPT delivery diagnostics schema 1 required")
        counts = kernel["counters"]
        if any(type(counts.get(k)) is not int or counts[k] < 0 for k in KERNEL_COUNTERS):
            raise ValueError("missing OPT delivery/ACK diagnostics counters")
        for key in KERNEL_COUNTERS:
            counter("kernel." + key, counts[key])
        result["kernel_available"] = True
    except Exception as exc:
        result["errors"].append("kernel: " + str(exc))
    finally:
        if client is not None:
            client.close()

    snmp = result["ip_udp_statistics"] = _snmp_snapshot()
    if snmp["available"]:
        for family in ("Ip", "Udp"):
            for key, value in snmp["counters"].get(family, {}).items():
                if key not in ("Forwarding", "DefaultTTL"):
                    counter("snmp." + family + "." + key, value)
    else:
        result["errors"].append("snmp: " + snmp["error"])

    for label, argv in (("interfaces", ["ip", "-j", "-s", "link", "show"]),
                        ("qdiscs", ["tc", "-j", "-s", "qdisc", "show"])):
        snapshot = result[label] = _network_snapshot(argv)
        if not snapshot["available"]:
            result["errors"].append(label + ": " + snapshot["error"])
            continue
        for row in snapshot["entries"]:
            if label == "interfaces":
                stats = row.get("stats64", row.get("stats", {}))
                for direction in ("rx", "tx"):
                    for key in ("packets", "bytes", "errors", "dropped"):
                        counter(f"link.{row['ifindex']}.{row['ifname']}.{direction}.{key}",
                                stats.get(direction, {}).get(key))
            else:
                # 配置不一样时不拿新 qdisc 计数与旧计数作差；队列长度只保留原始快照。
                identity = json.dumps([row.get(k) for k in ("dev", "kind", "handle", "parent", "options")],
                                      sort_keys=True, separators=(",", ":"))
                for key in ("packets", "bytes", "drops", "overlimits", "requeues"):
                    counter(f"qdisc.{identity}.{key}", row.get(key))
    try:
        for cpu, line in enumerate(Path("/proc/net/softnet_stat").read_text().splitlines()):
            fields = line.split()
            if len(fields) < 3:
                raise ValueError("short softnet_stat row")
            for key, value in zip(("processed", "dropped", "time_squeeze"), fields[:3]):
                counter(f"host_softnet.cpu{cpu}.{key}", int(value, 16))
        result["softnet_available"] = True
    except Exception as exc:
        result["errors"].append("host softnet: " + str(exc))
    result["available"] = bool(result.get("kernel_available") and snmp["available"] and
                               "snmp.Udp.InErrors" in totals and "snmp.Udp.RcvbufErrors" in totals)
    result["snapshot_finished_unix_seconds"] = time.time()
    return result
