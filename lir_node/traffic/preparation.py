"""为流量任务协调跨节点 native 准备、映射租约和释放。

调用关系：
    收发器和 learning.traffic 调用 configure_client；HTTP 清理调用 release_task_mappings；内核操作复用 network.native。
"""
import hashlib
import json
import time
from config.node import load_node_config
from config.capabilities import tcp_uses_ipv4_return
from network.native.setup import plan, UNICAST, MULTICAST, MULTIPATH, TCP_PROTOCOLS
from network.native.routing import require_ipv4_return
from network.native.control import _lock, _local, _command, _control_gateway, _post, prepare_local, group_address

def configure_client(info, transport="UDP"):
    """校验目的节点和控制端口，准备路径节点及必要回程映射，最后返回发送目的 IPv4 地址。

    内部协作：
        `config.node.load_node_config`
        `network.native.control._local`
        `config.capabilities.tcp_uses_ipv4_return`
    """
    config = load_node_config()
    local = _local(config)
    endpoints = {e["name"]: e for e in config["endpoints"]}
    if config["node"].get("multipath_on_demand") == "true":
        import json
        participants = json.loads(config["node"].get("multipath_task_nodes", "[]"))
        if not participants:
            raise ValueError("multipath task is not deployed")
        endpoints = {name: e for name, e in endpoints.items() if name in participants}
    protocol = info.selected_network_layer
    ipv4_return = tcp_uses_ipv4_return(protocol, transport)
    if ipv4_return:
        require_ipv4_return(config)
    if protocol == 16 and config["node"].get("chainmaker_p2p") == "SEC_PATH_MAB":
        raise ValueError("ChainMaker owns this MAB controller; test senders cannot share it")
    names = info.destinations
    if not names or any(name not in endpoints or name == local["name"] for name in names):
        raise ValueError("destinations must name remote nodes in node_config.json")
    nodes = [endpoints[name]["graph_node_id"] for name in names]
    if transport == "TCP" and (protocol not in TCP_PROTOCOLS or len(nodes) != 1):
        raise ValueError("TCP path validation requires one destination; multicast remains UDP-only")
    if protocol not in UNICAST | MULTICAST | MULTIPATH:
        raise ValueError("this network protocol has no native IPv4 transport adapter")
    address = group_address(local["graph_node_id"], protocol, nodes) if protocol in MULTICAST else endpoints[names[0]]["ipv4"]
    mapping = {"destination_ipv4": address, "protocol": protocol, "nodes": nodes}
    lease_name = getattr(info, "mapping_lease_name", None)
    multipath_tcp = transport == "TCP" and protocol in MULTIPATH
    if multipath_tcp and lease_name is None:
        # TCP 多路径使用租约，使内核在建立映射时检查完整 MTU 和端口范围。
        lease_name = info.experiment_name
    if lease_name is not None:
        mapping["lease"] = {
            "token": mapping_token(lease_name, local["name"], names[0]),
            "transport": 6 if transport == "TCP" else 17,
            "port": info.opt["port"] if hasattr(info, "opt") else info.destination_port,
            "ports": info.opt["processes"] if hasattr(info, "opt") else info.processes, "reverse": False,
        }
    if config["node"].get("lir_dynamic") == "true":
        if protocol != 1 or info.native_mtu != 576:
            raise ValueError("constellation supports LiR with pv0 MTU 576 only")
    else:
        plan(config, info.native_mtu, mapping)
    # 先检查控制元数据，再开始修改任何节点。
    for endpoint in endpoints.values():
        if type(endpoint.get("control_port")) is not int or not 1 <= endpoint["control_port"] <= 65535:
            raise ValueError("regenerate node_config.json with endpoints.control_port before native traffic")
    gateway = _control_gateway()
    deadline = time.monotonic() + min(30, info.timeout_seconds / 2)
    for endpoint in endpoints.values():
        if config["node"].get("lir_dynamic") != "true" and endpoint["name"] != local["name"]:
            payload = {"mtu": info.native_mtu, "require_leases": lease_name is not None}
            if multipath_tcp:
                payload["require_multipath_tcp"] = True
            if ipv4_return and endpoint["name"] == names[0]:
                payload["ipv4_return_to"] = local["name"]
            _post(gateway, endpoint, payload, deadline)
    # MAB 回程固定使用 FAST_SELiR，避免逐跳增长的证明头；SYN-ACK 触发其会话建立。
    if transport == "TCP" and not ipv4_return:
        reverse = {
            "destination_ipv4": local["ipv4"], "protocol": 7 if protocol == 16 else protocol,
            "nodes": [local["graph_node_id"]]}
        if lease_name is not None:
            reverse["lease"] = {**mapping["lease"], "reverse": True,
                                "token": mapping_token(lease_name, names[0], local["name"])}
        _post(gateway, endpoints[names[0]], {"mtu": info.native_mtu, "mapping": reverse}, deadline)
    prepare_local(info.native_mtu, mapping, require_multipath_tcp=multipath_tcp)
    return address


def mapping_token(experiment, source, target):
    """根据实验名和有向端点对生成稳定的映射租约标识，保证重试使用同一标识。"""
    # 页面 experiment 含随机任务 ID；两方向使用不同 token，重试保持幂等。
    from config.validation import validate_name
    validate_name(experiment)
    return hashlib.sha256(json.dumps([experiment, source, target]).encode()).hexdigest()[:32]


def release_task_mappings(data):
    """确认任务已停止后释放双向映射租约，并按条件清理本节点的按需学习所有权。

    顺序：检查任务停止 → 持有 native 准备锁 → 释放双向租约 → 清理匹配的学习任务。
    调用方不得仅因发送结束就释放映射；接收任务也必须退出。

    内部协作：
        `config.node.load_node_config`
        `traffic.jobs.require_stopped`
        `traffic.preparation.mapping_token`
    """
    from network.kernel import configurator as kcm
    from traffic import jobs
    experiment, source, target = data["experiment_name"], data["source"], data["target"]
    config = load_node_config()
    names = {e["name"] for e in config["endpoints"]}
    if not isinstance(source, str) or not isinstance(target, str) or source == target or source not in names or target not in names:
        raise ValueError("release requires two endpoints in the current topology")
    # 撤销仅限本任务的两个方向 token。未创建反向映射时 release 仍幂等，
    # 并保留迟到请求的撤销保护；EPIC 自动凭据 flow 由正向 parent token 一并清理。
    tokens = [mapping_token(experiment, source, target), mapping_token(experiment, target, source)]
    jobs.require_stopped(experiment)
    with _lock:
        if kcm.kernel_config_loader is None:
            kcm.kernel_config_loader = kcm.KernelConfigurator()
        client = kcm.kernel_config_loader.netlink_client
        if "leases=1" not in _command(client, "status").split():
            raise ValueError("内核模块不支持按任务释放映射，请更新内核模块")
        for token in tokens:
            _command(client, f"release {token}")
        if config["node"].get("mab_on_demand") == "true" and config["node"]["container_name"] == source:
            from learning.controllers.manual import release_task
            release_task(experiment)
    return {"released": True}


def server_group(info):
    """按源节点、协议和目的集合计算组播地址，并确认当前节点是接收叶节点。"""
    config = load_node_config()
    endpoints = {e["name"]: e for e in config["endpoints"]}
    if info.source_node not in endpoints or not info.destinations:
        raise ValueError("native multicast server needs source_node and the client's destinations list")
    nodes = [endpoints[name]["graph_node_id"] for name in info.destinations]
    if len(nodes) < 2 or _local(config)["graph_node_id"] not in nodes[1:]:
        raise ValueError("this multicast receiver must be a leaf in destinations")
    return group_address(endpoints[info.source_node]["graph_node_id"], info.selected_network_layer, nodes)
