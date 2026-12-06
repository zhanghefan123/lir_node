"""从配置推导页面和收发入口使用的流量能力描述。

调用关系：
    traffic.info 汇总能力；manual 和 unicast 入口据此校验任务准入。
"""
from config.capabilities import ospf_enabled, lir_enabled


def multipath_destinations(cfg, layer):
    """只公布源端实际配置的多路径目的，不把中间节点当作可任意发包的源。"""
    local = next(e for e in cfg["endpoints"] if e["name"] == cfg["node"]["container_name"])
    if layer == "ATLAS":
        targets = {row[1] for row in cfg["multipath"]["source_segments"]
                   if len(row) >= 7 and row[4] >= 2 and row[5] == local["graph_node_id"]}
    elif layer == "MULTIPATH_SELIR":
        targets = {row["destination"] for row in cfg["routing"]["multipath"]
                   if row["source"] == local["graph_node_id"] and row["node_ids"]}
    else:
        targets = set()
    return [e["name"] for e in cfg["endpoints"]
            if e["graph_node_id"] in targets and e["name"] != local["name"]]


def mab_capabilities(cfg):
    """返回按需 MAB 的启用状态和候选路径模型版本。"""
    on_demand = cfg["node"].get("mab_on_demand") == "true"
    return {"enabled": on_demand, "on_demand": on_demand, "candidate_model": "simple_paths_v1"}


def unicast_capabilities(cfg):
    """汇总当前节点可测量的单播协议、服务地址和远端目的地址。

    内部协作：
        `config.capabilities.ospf_enabled`
        `config.capabilities.lir_enabled`
    """
    node = cfg["node"]
    local = next(e for e in cfg["endpoints"] if e["name"] == node["container_name"])
    networks = []
    if ospf_enabled(node, "ospfv2"):
        networks.append("IP")
    if node.get("lir_dynamic") == "true":
        if lir_enabled(node):
            networks.append("LIR")
    elif node.get("routing_table_type") == "2":
        if lir_enabled(node):
            networks.append("LIR")
        if node.get("enable_path_validation") == "true":
            networks.extend(("ICING", "OPT"))
            if node.get("selir_type") in ("1", "2"):
                networks.append("SELIR")
            if node.get("epic_type") in ("1", "2"):
                networks.append("EPIC")
    elif node.get("routing_table_type") == "3" and node.get("enable_path_validation") == "true":
        if node.get("multipath_on_demand") == "true":
            networks.extend(("ATLAS", "MULTIPATH_SELIR"))
        elif node.get("multipath_routing_type") == "1":
            networks.append("ATLAS")
        elif node.get("multipath_routing_type") == "2" and node.get("selir_type") in ("1", "2"):
            networks.append("MULTIPATH_SELIR")
    return {"networks": networks, "service_address": local["ipv4"], "measured_jobs": True, "mapping_leases": True,
            "multipath_destinations": {layer: multipath_destinations(cfg, layer)
                                      for layer in networks if layer in ("ATLAS", "MULTIPATH_SELIR")},
            "tcp_ipv4_return": True,
            "selir_type": node.get("selir_type"), "epic_type": node.get("epic_type"),
            "destinations": {e["name"]: {"ipv4": e["ipv4"]} for e in cfg["endpoints"]
                             if e["name"] != node["container_name"]}}
