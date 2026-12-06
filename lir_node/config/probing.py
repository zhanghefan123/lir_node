"""解析 ChainMaker 独立 UDP 探测配置，供节点校验与学习控制器共用。"""
import json

DEFAULTS = dict(peer_pps=1000, node_pps=3000, payload_bytes=512)
PROBE_PORT = 39090
PROBE_MAGIC = 0x4D505231
MAX_INFLIGHT = 64
MAX_PENDING_PACKETS = 60000


def read_config(node):
    """返回探测速率及 UDP 载荷大小；拒绝旧补偿配置，避免悄悄改变含义。"""
    if any(key in node for key in ("osmd_mode", "osmd_window_size", "osmd_window_sizes")):
        raise ValueError("OSMD window options are not supported by ChainMaker probing")
    if "chainmaker_mab_compensation" in node:
        raise ValueError("replace chainmaker_mab_compensation with chainmaker_mab_probe")
    raw = node.get("chainmaker_mab_probe", {})
    value = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(value, dict) or set(value) - set(DEFAULTS):
        raise ValueError("invalid ChainMaker MAB probe configuration")
    result = dict(DEFAULTS, **value)
    for key, low, high in (("peer_pps", 1, 10000), ("node_pps", 1, 10000), ("payload_bytes", 16, 548)):
        if type(result[key]) is not int or not low <= result[key] <= high:
            raise ValueError(f"probe.{key} must be in {low}..{high}")
    return result
