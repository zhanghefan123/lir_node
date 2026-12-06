"""校验 native 接入计划并执行静态拓扑初始化。

调用关系：
    control.prepare_local → plan/prepare_transport；路径表加载复用 network.routing 和 multipath。
"""
import ipaddress
import re
import subprocess
from config.capabilities import native_enabled, require_native_protocol

UNICAST = {1, 2, 3, 7, 12, 16}
MULTICAST = {8, 15}
MULTIPATH = {13, 14}
# 单目的 TCP 包括单路径和多路径；不改变两者各自的路由表类型。
TCP_PROTOCOLS = UNICAST | MULTIPATH


def validate_lease(lease):
    """校验固定与动态单播共用的任务标识、端口范围及回程标记。"""
    if (not isinstance(lease, dict) or not isinstance(lease.get("token"), str)
            or re.fullmatch(r"[0-9a-f]{32}", lease["token"]) is None or lease["token"] == "0" * 32
            or type(lease.get("transport")) is not int or lease["transport"] not in (6, 17)
            or type(lease.get("port")) is not int or not 1 <= lease["port"] <= 65535
            or type(lease.get("ports")) is not int or not 1 <= lease["ports"] <= 32
            or lease["port"] + lease["ports"] - 1 > 65535 or type(lease.get("reverse")) is not bool):
        raise ValueError("invalid unicast mapping lease")


def plan(config, mtu, mapping=None):
    """校验节点协议能力、MTU 和可选目的映射，生成 native 初始化所需计划。

    内部协作：
        `config.capabilities.native_enabled`
        `config.capabilities.require_native_protocol`
    """
    if not native_enabled(config["node"]):
        raise ValueError("LiR and path validation are both disabled")
    if type(mtu) is not int or not 576 <= mtu <= 1200:
        raise ValueError("native_mtu must be 576..1200")
    local = next(e for e in config["endpoints"] if e["name"] == config["node"]["container_name"])
    endpoints = {e["graph_node_id"]: e for e in config["endpoints"]}
    if any(not 1 <= node <= 255 for node in endpoints):
        raise ValueError("native transport requires graph node IDs in 1..255")
    routing = {}
    # 多路径允许同一源、目的对应多条路径，不能放进单路径去重表。
    for kind in ("unicast", "multicast"):
        for row in config["routing"][kind]:
            key = row["source"], row["destination"]
            if key in routing and routing[key] != row:
                raise ValueError(f"conflicting static routes for {key}")
            routing[key] = row
    mappings = {}
    if mapping is not None:
        if not isinstance(mapping, dict):
            raise ValueError("mapping must be an object")
        if "lease" in mapping:
            if mapping.get("protocol") not in TCP_PROTOCOLS or config["node"].get("lir_dynamic") == "true":
                raise ValueError("invalid single-destination mapping lease")
            validate_lease(mapping["lease"])
        mappings[mapping["destination_ipv4"]] = (mapping["protocol"], mapping["nodes"])
    for address, (proto, nodes) in mappings.items():
        require_native_protocol(config["node"], proto)
        target = ipaddress.IPv4Address(address)
        if type(proto) is not int or proto not in UNICAST | MULTICAST | MULTIPATH:
            raise ValueError("unsupported native transport protocol")
        if not isinstance(nodes, list) or not 1 <= len(nodes) <= 32 or len(set(nodes)) != len(nodes):
            raise ValueError("native route nodes must be distinct, length 1..32")
        if any(type(n) is not int or n not in endpoints or n == local["graph_node_id"] for n in nodes):
            raise ValueError("invalid native route node ID")
        if proto in MULTICAST:
            if not target.is_multicast or len(nodes) < 2:
                raise ValueError("multicast requires a group IP and [branch, destination, ...]")
            pairs = [(local["graph_node_id"], nodes[0])] + [(nodes[0], n) for n in nodes[1:]]
        else:
            if len(nodes) != 1 or address != endpoints[nodes[0]]["ipv4"]:
                raise ValueError("unicast/multipath IP must equal the destination node's real endpoint IP")
            pairs = [(local["graph_node_id"], nodes[0])]
        if proto == 16:
            # require_native_protocol 已检查自动实验或按需学习能力。
            # 学习控制器会先安装已选路径，再建立业务流映射。
            continue
        if proto not in MULTIPATH and any(pair not in routing for pair in pairs):
            raise ValueError(f"missing validation route for {address}")
        if proto not in MULTIPATH and any(len(routing[pair]["node_ids"]) > 64 for pair in pairs):
            raise ValueError("native transport supports at most 64 hops per route")
        if proto in MULTICAST and (sum(len(routing[p]["node_ids"]) for p in pairs) > 256 or
                                  any(len(routing[pairs[0]]["node_ids"]) + len(routing[p]["node_ids"]) > 64 for p in pairs[1:])):
            raise ValueError("multicast supports 256 total links and 64 hops per branch")
    table_type = int(config["node"]["routing_table_type"])
    protocols = {value[0] for value in mappings.values()}
    if protocols & MULTICAST and table_type != 2:
        raise ValueError("multicast native transport requires hash routing_table_type=2")
    if protocols & MULTIPATH and (table_type != 3 or protocols & (UNICAST | MULTICAST)):
        raise ValueError("multipath native transport requires a separate routing_table_type=3 topology")
    if table_type == 3 and protocols & (UNICAST | MULTICAST):
        raise ValueError("session protocols require routing_table_type=2")
    return local, routing


def prepare_transport(configurator, config, mtu):
    """根据已校验配置初始化所需路由表和协议参数，并启用 native 传输。

    内部协作：
        `network.native.setup.plan`
        `network.multipath.init_array_based_multipath_table`
        `network.routing.init_routing_table`
    """
    from common.types import NetlinkMessageType as Command
    from network import routing as route_loader, multipath as multipath_loader
    local, routing = plan(config, mtu)
    if int(config["node"]["routing_table_type"]) == 3:
        multipath_loader.init_array_based_multipath_table(config)
        if config["multipath"]["relationships"]:
            multipath_loader.insert_relationship_between_target_node_id_and_paths(config)
        if config["multipath"]["output_links"] and config["multipath"]["output_links"][0][1]:
            multipath_loader.insert_source_multipath_output_link_identifiers(config)
        if config["multipath"]["source_segments"]:
            multipath_loader.insert_source_multipath_segments(config)
        if config["multipath"]["intermediate_segments"]:
            multipath_loader.insert_intermediate_multipath_segments(config)
        # MULTIPATH_SELIR 的源端路径独立于 Atlas 段表，保留全部候选路径。
        configurator.lir_routes = [route_loader.Route(row["source"], row["destination"], len(row["link_ids"]),
                                                    row["link_ids"], row["node_ids"])
                                   for row in config["routing"]["multipath"]]
        route_loader.insert_routing_table_entries()
    else:
        rows = list(routing.values())
        configurator.lir_routes = [route_loader.Route(row["source"], row["destination"], len(row["link_ids"]),
                                                    row["link_ids"], row["node_ids"]) for row in rows]
        route_loader.init_routing_table()
        route_loader.insert_routing_table_entries()
    client = configurator.netlink_client
    def command(text):
        """经当前配置器发送一条 native 初始化命令并检查内核响应。"""
        reply = client.send_netlink_data_and_retrieve_string(text, Command.CMD_NATIVE_TRANSPORT)
        if reply != "OK":
            raise RuntimeError(f"native transport configuration failed: {reply}")
    command(f"enable {mtu}")
    subprocess.run(["ip", "link", "set", "dev", "pv0", "up"], check=True)
    # 校验路径与普通 IPv4 的反向路由可以不同；设置仅作用于本容器的网络命名空间。
    subprocess.run(["sysctl", "-w", "net.ipv4.conf.all.rp_filter=0", "net.ipv4.conf.pv0.rp_filter=0"], check=True)
