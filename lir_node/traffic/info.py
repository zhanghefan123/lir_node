"""汇总节点对外公布的流量能力与端点信息。

调用关系：
    HTTP trafficInfo 与 IPv6 参数解析调用；具体能力判断来自 config.traffic 和 config.capabilities。
"""
from config.node import load_node_config
from config.traffic import mab_capabilities, unicast_capabilities as capabilities
from config.capabilities import ospf_enabled
from bootstrap.network_ready import completed_run_id

def traffic_info():
    """读取节点配置，返回单播、MAB、IPv6/SRv6、传输协议与任务接口能力。"""
    cfg = load_node_config()
    ordinary = ospf_enabled(cfg["node"], "ospfv3")
    return {"name": cfg["node"]["container_name"], "startup_run_id": completed_run_id(), "unicast": capabilities(cfg), "mab": mab_capabilities(cfg), "srv6_enabled": cfg["node"].get("enable_srv6") == "true",
            "srv6": cfg["srv6"], "transports": ["TCP", "UDP"], "job_api_version": 1, "ephemeral_jobs": True,
            "ipv6": {"enabled": ordinary, "service_address": cfg["node"].get("ipv6_service_address", ""),
                     "destinations": {e["name"]: {"ipv6": e["ipv6_service"]} for e in cfg["endpoints"]
                                      if e.get("ipv6_service") and e["name"] != cfg["node"]["container_name"]}}}
