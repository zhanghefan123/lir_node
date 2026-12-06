"""读取并校验统一 node_config.json 配置。

调用关系：
    load_node_config → validate；其他配置解析器、流量入口和学习初始化器共享本模块。
"""

from common.mab_limits import MAX_SAMPLE_NODES
import copy
import threading

_multipath_override = None
_multipath_lock = threading.RLock()

def set_multipath_override(config):
    global _multipath_override
    with _multipath_lock:
        _multipath_override = copy.deepcopy(config)

import ipaddress
import json
import os


def _require(condition, message):
    """条件不满足时抛出包含指定说明的配置错误。"""
    if not condition:
        raise ValueError(message)


def _integer(value, minimum=0):
    """检查数值是否为不小于下限的整数，排除布尔值。"""
    return type(value) is int and value >= minimum


def mab_topology_dimensions(node):
    """解析并校验学习拓扑的跳数和候选路径数量，返回内核配置所需维度。

    内部协作：
        `config.node._require`
    """
    if node.get("enable_sec_path_mab") != "true":
        return 0, 0
    hops = int(node["number_of_hops"])
    _require(1 <= hops <= MAX_SAMPLE_NODES, "MAB hop count exceeds the 8-bit node-ID range")
    if "number_of_candidate_paths" in node:
        paths = int(node["number_of_candidate_paths"])
    else:
        _require("number_of_segments_per_hop" in node,
                 "missing number_of_candidate_paths; regenerate node_config.json")
        candidates = int(node["number_of_segments_per_hop"])
        _require(1 <= candidates <= 127, "invalid legacy MAB candidate count")
        paths = 1
        for _ in range(hops):
            _require(paths <= 1124 // candidates, "MAB path count exceeds 1124")
            paths *= candidates
    _require(1 <= paths <= 1124, "MAB path count must be 1..1124")
    return hops, paths


def _interfaces(rows, label):
    """校验接口记录的名称、节点编号、链路标识、地址和故障参数。

    内部协作：
        `config.node._require`
        `config.node._integer`
    """
    _require(isinstance(rows, list), f"{label} must be an array")
    names = set()
    edge_ids = set()
    for row in rows:
        _require(isinstance(row, dict), f"invalid {label} entry")
        name = row.get("name")
        identity = (row.get("source_node_id"), name) if label == "learning.interfaces" else name
        _require(isinstance(name, str) and name,
                 f"invalid interface name in {label}")
        for key in ("link_id", "source_node_id", "target_node_id"):
            _require(_integer(row.get(key), 1), f"invalid {label}.{key}")
        _require(identity not in names,
                 f"duplicate or invalid interface name in {label}")
        names.add(identity)
        ipaddress.IPv4Address(row["peer_ipv4"])
        if "edge_id" in row:
            _require(isinstance(row["edge_id"], str) and row["edge_id"], "invalid edge_id")
            _require(row["edge_id"] not in edge_ids, "duplicate edge_id")
            edge_ids.add(row["edge_id"])
        fault = row.get("edge_fault")
        if fault is not None:
            _require(bool(row.get("edge_id")), "edge_fault requires edge_id")
            _require(isinstance(fault, dict), "edge_fault must be an object")
            for key in ("drop_ppm", "corrupt_ppm"):
                _require(_integer(fault.get(key)) and fault[key] <= 1000000, f"invalid edge_fault.{key}")


def _network_startup(config):
    """共用配置也供其他镜像读取；lir_node 启动器强制要求屏障配置。"""
    startup = config.get("network_startup")
    if startup is None:
        return
    _require(isinstance(startup, dict), "network_startup must be an object")
    mode = startup.get("mode", "static")
    _require(mode in {"static", "constellation"}, "invalid network startup mode")
    if mode == "constellation":
        _require(config["node"].get("node_role") in {"satellite", "ground_station"},
                 "constellation startup requires a satellite or ground station")
    else:
        _require(config["node"].get("lir_dynamic") != "true", "dynamic LiR requires constellation startup")
    run_id = startup.get("run_id")
    _require(isinstance(run_id, str) and len(run_id) == 32
             and all(c in "0123456789abcdef" for c in run_id), "invalid network_startup.run_id")
    timeout = startup.get("wait_timeout_seconds")
    _require(_integer(timeout, 1) and timeout <= 3600, "invalid network startup timeout")
    rows = startup.get("interfaces")
    _require(isinstance(rows, list), "network_startup.interfaces must be an array")
    names = set()
    for row in rows:
        _require(isinstance(row, dict), "invalid startup interface")
        name = row.get("name")
        _require(isinstance(name, str) and name and name not in names, "invalid or duplicate startup interface name")
        names.add(name)
        _require(isinstance(row.get("ipv4"), str) and "/" in row["ipv4"], "startup IPv4 requires a prefix")
        ipaddress.IPv4Interface(row["ipv4"])
    if mode == "static":
        _require({row["name"] for row in config["interfaces"]} <= names, "startup interfaces omit protocol interfaces")
    elif config["node"].get("node_role") == "ground_station":
        _require(not rows, "ground station startup must not wait for dynamic GSL interfaces")


def validate(config):
    """校验节点、端点、路由、学习拓扑和 SRv6 等配置块，并返回通过校验的配置。

    内部协作：
        `config.node._require`
        `config.node._interfaces`
        `config.probing.read_config`
    """
    _require(isinstance(config, dict), "node config must be an object")
    _require(type(config.get("schema_version")) is int and config["schema_version"] == 2,
             "unsupported node config schema_version")
    node = config.get("node")
    _require(isinstance(node, dict) and all(isinstance(k, str) and isinstance(v, str)
                                          for k, v in node.items()),
             "node parameters must be strings")
    # 旧配置只在边界迁移，运行时不再携带数组路由表类型。
    if node.get("routing_table_type", "0") in {"0", "1"}:
        node["routing_table_type"] = "2"
    _require(node["routing_table_type"] in {"2", "3"}, "routing_table_type must be 2 or 3")
    _require(bool(node.get("container_name")), "missing node.container_name")
    for key in ("node_id", "graph_node_id"):
        _require(int(node[key]) > 0, f"invalid node.{key}")
    _interfaces(config.get("interfaces"), "interfaces")
    _network_startup(config)
    endpoints = config.get("endpoints")
    _require(isinstance(endpoints, list), "endpoints must be an array")
    names, ids = set(), set()
    for endpoint in endpoints:
        _require(isinstance(endpoint, dict), "invalid endpoint")
        name, node_id = endpoint.get("name"), endpoint.get("graph_node_id")
        _require(isinstance(name, str) and name and name not in names, "duplicate endpoint name")
        _require(_integer(node_id, 1) and node_id not in ids, "duplicate or invalid endpoint graph_node_id")
        names.add(name)
        ids.add(node_id)
        ipaddress.IPv4Address(endpoint["ipv4"])
        ipaddress.IPv6Address(endpoint["ipv6"])
        if endpoint.get("ipv6_service"):
            ipaddress.IPv6Address(endpoint["ipv6_service"])
        if "control_port" in endpoint:
            _require(_integer(endpoint["control_port"], 1) and endpoint["control_port"] <= 65535,
                     "invalid endpoint control_port")
    _require(node["container_name"] in names, "local endpoint missing")
    local = next(e for e in endpoints if e["name"] == node["container_name"])
    _require(local["graph_node_id"] == int(node["graph_node_id"]), "local endpoint graph ID mismatch")
    routing = config.get("routing")
    _require(isinstance(routing, dict), "routing must be an object")
    for kind in ("unicast", "multicast", "multipath"):
        routes = routing.get(kind)
        _require(isinstance(routes, list), f"routing.{kind} must be an array")
        for route in routes:
            _require(isinstance(route, dict), "invalid route")
            for key in ("source", "destination"):
                _require(_integer(route.get(key), 1), f"invalid route {key}")
            links, nodes = route.get("link_ids"), route.get("node_ids")
            _require(isinstance(links, list) and isinstance(nodes, list) and
                     len(links) == len(nodes) and len(links) > 0, "route lengths mismatch")
            _require(all(_integer(i, 1) for i in links + nodes), "invalid route identifiers")
    multipath = config.get("multipath")
    _require(isinstance(multipath, dict), "multipath must be an object")
    for key in ("path_count", "relationships", "output_links", "source_segments", "intermediate_segments"):
        rows = multipath.get(key)
        _require(isinstance(rows, list), f"multipath.{key} must be an array")
        for row in rows:
            _require(isinstance(row, list) and row and all(_integer(i) for i in row),
                     f"invalid multipath.{key} record")
            if key == "path_count":
                _require(len(rows) == 1 and len(row) == 1 and row[0] >= 0, "invalid path count")
            elif key == "relationships":
                _require(len(row) >= 3 and row[2] >= 0 and len(row) == 3 + row[2], "invalid relationship length")
            elif key == "output_links":
                _require(len(rows) == 1 and len(row) >= 2 and row[1] >= 0 and len(row) == 2 + row[1], "invalid output links length")
            else:
                _require(len(row) >= 5 and row[4] > 0 and len(row) == 5 + row[4], "invalid segment length")
    learning = config.get("learning")
    _require(isinstance(learning, dict), "learning must be an object")
    _interfaces(learning.get("interfaces"), "learning.interfaces")
    topology = learning.get("topology")
    _require(topology is None or isinstance(topology, dict), "learning.topology must be an object or null")
    chainmaker_learning = node.get("chainmaker_p2p") == "SEC_PATH_MAB"
    if chainmaker_learning:
        from config.probing import read_config
        read_config(node)
        _require(node.get("enable_sec_path_mab") == "true" and node.get("sec_path_mab_type") == "1",
                 "ChainMaker only supports fixed_batch (sec_path_mab_type=1); dynamic_batch is not allowed")
        _require(node.get("chainmaker_mab_mode") == "all_peers", "regenerate ChainMaker all-peer learning configuration")
        if node.get("node_role") == "chainmaker":
            peers = learning.get("peers")
            targets = {e["name"]: e for e in endpoints if e.get("chainmaker_p2p_port") and e["name"] != local["name"]}
            _require(isinstance(peers, dict) and set(peers) == set(targets) and 1 <= len(peers) <= 64,
                     "ChainMaker requires one learning graph per remote peer")
            _require(bool(learning["interfaces"]), "ChainMaker learning interfaces missing")
            for name, graph in peers.items():
                _require(isinstance(graph, dict) and isinstance(graph.get("nodes"), list)
                         and isinstance(graph.get("edges"), list) and bool(graph["edges"]), "invalid peer learning graph")
                direction = graph.get("source_dest_params", {})
                _require(direction.get("source") == f"EndHost-{local['graph_node_id']}"
                         and direction.get("destination") == f"EndHost-{targets[name]['graph_node_id']}",
                         "peer graph must match its local source and remote target")
    learning_source = not chainmaker_learning and node["node_id"] == "1"
    if node.get("enable_sec_path_mab") == "true" and learning_source:
        _require(isinstance(topology, dict) and learning["interfaces"], "MAB source requires topology and interfaces")
        for legacy in ("pv_links", "links", "access_links", "direct_links"):
            _require(legacy not in topology, f"legacy learning.topology.{legacy}: regenerate the topology with a single edges list")
        for key in ("nodes", "edges"):
            _require(isinstance(topology.get(key), list), f"missing learning.topology.{key}")
        _require(isinstance(topology.get("source_dest_params"), dict), "missing learning source/destination")
    srv6 = config.get("srv6")
    _require(isinstance(srv6, dict), "srv6 must be an object")
    _require(isinstance(srv6.get("routes"), list), "srv6.routes must be an array")
    for route in srv6["routes"]:
        _require(isinstance(route, dict), "invalid SRv6 route")
        ipaddress.IPv6Address(route["destination"])
        _require(isinstance(route.get("segments"), list) and route["segments"], "invalid SRv6 segments")
        for address in route["segments"]:
            ipaddress.IPv6Address(address)
        _require(isinstance(route.get("interface"), str) and route["interface"], "missing SRv6 interface")
    _require(isinstance(srv6.get("destinations"), dict), "srv6.destinations must be an object")
    for name, target in srv6["destinations"].items():
        _require(name in names, "unknown SRv6 destination node")
        _require(isinstance(target, dict), "invalid SRv6 destination")
        ipaddress.IPv6Address(target["ipv6"])
        _require(isinstance(target.get("interface"), str) and target["interface"], "invalid SRv6 destination interface")
    _require(isinstance(srv6.get("path_lengths"), dict), "srv6.path_lengths must be an object")
    for name, length in srv6["path_lengths"].items():
        _require(name in names and _integer(length), "invalid SRv6 path length")
    return config


def load_node_config():
    """按 NODE_CONFIG_PATH 读取 JSON 文件并完整校验；缺少路径或配置无效时抛出异常。"""
    with _multipath_lock:
        if _multipath_override is not None:
            return copy.deepcopy(_multipath_override)
    path = os.getenv("NODE_CONFIG_PATH")
    if not path:
        raise ValueError("NODE_CONFIG_PATH must point to node_config.json")
    try:
        with open(path, encoding="utf-8") as source:
            config = json.load(source)
        return validate(config)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ValueError(f"invalid node configuration {path}: {exc}") from exc


def multipath_records(key, config=None):
    """将指定多路径配置项转换为内核表项使用的逗号分隔记录。"""
    if config is None:
        config = load_node_config()
    return [",".join(str(value) for value in row) for row in config["multipath"][key]]
