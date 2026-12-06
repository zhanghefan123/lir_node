"""管理星座场景的动态 LiR 快照、链路阻断和 native 准备。

调用关系：
    内核启动调用 bootstrap；HTTP lirControl 调用 control；native.prepare_local 在动态模式调用 prepare。
"""
import ipaddress
import json
import subprocess
import threading

from config.node import load_node_config

_lock = threading.RLock()
_active = {"version": 0, "routes": []}
_pending = None
_blocked = set(range(1, 256))


def enabled(config=None):
    """读取给定或当前节点配置，判断是否为动态 LiR 模式。"""
    return (config or load_node_config())["node"].get("lir_dynamic") == "true"


def _command(text):
    """确保本进程存在内核配置器并发送 native 控制命令。"""
    from network.kernel import configurator as kcm
    from common.types import NetlinkMessageType
    if kcm.kernel_config_loader is None:
        # 独立流量命令行复用当前网络命名空间中已存在的内核配置。
        kcm.kernel_config_loader = kcm.KernelConfigurator()
    result = kcm.kernel_config_loader.netlink_client.send_netlink_data_and_retrieve_string(text, NetlinkMessageType.CMD_NATIVE_TRANSPORT)
    if text not in ("lir-status", "status") and result != "OK":
        raise RuntimeError(f"LiR control failed: {result}")
    return result


def bootstrap(configurator):
    """初始化动态 LiR 所需基础参数和接入设备，不加载固定拓扑的静态路径表。"""
    config = load_node_config()
    node = config["node"]
    if not enabled(config) or not 1 <= int(node["graph_node_id"]) <= 255:
        raise ValueError("dynamic LiR needs node IDs 1..255")
    if node.get("enable_sec_path_mab") == "true":
        raise ValueError("dynamic LiR does not enable SEC_PATH_MAB")
    if not {"native_wire=2", "native_queue_backpressure=1", "native_tx_progress=2"}.issubset(_command("status").split()):
        raise ValueError("动态 LiR 需要 native wire v2，请更新 pvm.ko")
    address = str(ipaddress.IPv4Address(node["ipv4_service_address"]))
    configurator.set_node_id()
    configurator.init_bloom_filter()
    configurator.set_lir_single_time_encoding_count()
    subprocess.run(["ip", "addr", "replace", address + "/32", "dev", "lo"], check=True)
    subprocess.run(["ip", "link", "set", "lo", "up"], check=True)
    _command("lir-init")
    _command("enable 576")
    subprocess.run(["ip", "link", "set", "pv0", "up"], check=True)
    subprocess.run(["sysctl", "-w", "net.ipv4.conf.all.rp_filter=0", "net.ipv4.conf.pv0.rp_filter=0"], check=True)


def prepare(mtu, mapping=None, require_leases=False):
    """校验动态 LiR 的 MTU 与目的映射，准备本地 native 接入。"""
    if mtu != 576:
        raise ValueError("constellation LiR currently uses fixed pv0 MTU 576")
    config = load_node_config()
    if not enabled(config):
        raise ValueError("dynamic LiR is not enabled on this node")
    local = next(e for e in config["endpoints"] if e["name"] == config["node"]["container_name"])
    with _lock:
        if mapping is not None and not isinstance(mapping, dict):
            raise ValueError("mapping must be an object")
        status = _command("status").split()
        if not {"native_wire=2", "native_queue_backpressure=1", "native_tx_progress=2"}.issubset(status):
            raise ValueError("动态 LiR 需要 native wire v2，请更新所有节点的 pvm.ko 并重建拓扑")
        leases = "leases=1" in status and "dynamic_lir_leases=1" in status
        if (require_leases or mapping is not None and "lease" in mapping) and not leases:
            raise ValueError("内核模块不支持星座 LiR 任务映射，请更新并重新加载 pvm.ko 后重建星座")
        if mapping is not None:
            nodes = mapping.get("nodes")
            if (type(mapping.get("protocol")) is not int or mapping["protocol"] != 1
                    or not isinstance(nodes, list) or len(nodes) != 1 or type(nodes[0]) is not int):
                raise ValueError("constellation supports LiR unicast only")
            target = next((e for e in config["endpoints"] if e["graph_node_id"] == mapping["nodes"][0]), None)
            if not target or target == local or mapping["destination_ipv4"] != target["ipv4"]:
                raise ValueError("LiR mapping must use the stable destination endpoint")
            command = "map"
            if "lease" in mapping:
                from network.native.setup import validate_lease
                lease = mapping["lease"]
                validate_lease(lease)
                command = (f"map-lease {lease['token']} {lease['transport']} {lease['port']} "
                           f"{lease['ports']} {int(lease['reverse'])}")
            # 共用错误解释和 token 撤销检查，保留旧 CLI 映射的冲突保护。
            from network.native.control import _command as native_command
            from network.kernel import configurator as kcm
            native_command(kcm.kernel_config_loader.netlink_client,
                           f"{command} {local['ipv4']} {target['ipv4']} 1 {target['graph_node_id']}")
            subprocess.run(["ip", "route", "replace", target["ipv4"] + "/32", "dev", "pv0", "src", local["ipv4"]], check=True, timeout=5)
    return {"node": local["name"], "ready": True, "mapping_leases": leases, "native_wire": 2}


def _integer(value, low, high):
    """检查输入为指定上下界内的整数。"""
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"integer required in {low}..{high}")
    return value


def _validate(data, config):
    """校验动态快照中的节点、路径和版本字段与当前拓扑匹配。

    内部协作：
        `network.lir_dynamic._integer`
    """
    _integer(data["version"], 1, 4294967295)
    local = int(config["node"]["graph_node_id"])
    nodes = {e["graph_node_id"] for e in config["endpoints"]}
    interfaces, routes = data["interfaces"], data["routes"]
    if not isinstance(interfaces, list) or len(interfaces) > 255 or not isinstance(routes, list) or len(routes) > 254:
        raise ValueError("LiR snapshot is too large")
    links, indexes, names, destinations = set(), set(), set(), set()
    for row in interfaces:
        link = _integer(row["link_id"], 1, 2147483647)
        index = _integer(row["ifindex"], 1, 2147483647)
        peer = _integer(row["target_node_id"], 1, 255)
        name = row["name"]
        if peer not in nodes or peer == local or not isinstance(name, str) or not name or len(name.encode()) >= 16 or any(c.isspace() for c in name):
            raise ValueError("invalid LiR interface")
        if link in links or index in indexes or name in names:
            raise ValueError("duplicate LiR interface")
        ipaddress.IPv4Address(row["peer_ipv4"])
        links.add(link); indexes.add(index); names.add(name)
    for row in routes:
        dest = _integer(row["destination"], 1, 255)
        ids, hops = row["link_ids"], row["node_ids"]
        if dest not in nodes or dest == local or dest in destinations or not isinstance(ids, list) or not isinstance(hops, list):
            raise ValueError("invalid LiR route destination")
        if not 1 <= len(ids) <= 64 or len(ids) != len(hops) or hops[-1] != dest or len(set(hops)) != len(hops) or local in hops:
            raise ValueError("LiR route must be a simple path of 1..64 hops")
        for link in ids:
            _integer(link, 1, 2147483647)
        if any(type(n) is not int or n not in nodes for n in hops):
            raise ValueError("unknown route node")
        if not any(i["link_id"] == ids[0] and i["target_node_id"] == hops[0] for i in interfaces):
            raise ValueError("route has no matching local egress")
        destinations.add(dest)


def control(data):
    """在锁保护下处理动态状态查询、快照替换或链路控制，并维护当前快照状态。

    内部协作：
        `config.node.load_node_config`
        `network.lir_dynamic.enabled`
        `network.lir_dynamic._integer`
    """
    global _active, _pending
    config = load_node_config()
    if not enabled(config):
        raise ValueError("dynamic LiR is not enabled on this node")
    action = data["action"]
    with _lock:
        if action == "inspect":
            rows = json.loads(subprocess.run(["ip", "-j", "link", "show"], check=True, capture_output=True, text=True).stdout)
            kernel = _command("lir-status")
            values = dict(item.split("=", 1) for item in kernel.split())
            epoch = int(values["epoch"])
            return {"epoch": epoch, "stale": int(values["stale"]), "required_mtu": 576 + 16 + 22 + 1 + (int(config["node"]["bf_effective_bits"]) + 7) // 8, "version": _active["version"], "routes": _active["routes"], "blocked": sorted(_blocked),
                    "kernel": kernel, "traffic": _command("status"),
                    "interfaces": {r["ifname"]: {"ifindex": r["ifindex"], "mtu": r["mtu"],
                        "up": "UP" in r.get("flags", []) and "LOWER_UP" in r.get("flags", [])} for r in rows}}
        version = _integer(data["version"], 1, 4294967295)
        if action == "gate":
            if type(data["blocked"]) is not bool:
                raise ValueError("blocked must be boolean")
            for dest in data["destinations"]:
                _integer(dest, 1, 255)
                _command(f"lir-gate {version} {dest} {int(data['blocked'])}")
                if data["blocked"]: _blocked.add(dest)
                else: _blocked.discard(dest)
        elif action == "stage":
            _validate(data, config)
            _command(f"lir-begin {version}")
            _pending = None
            try:
                for index, row in enumerate(data["interfaces"]):
                    _command(f"lir-if {version} {index} {row['link_id']} {row['ifindex']} {row['target_node_id']} {row['peer_ipv4']} {row['name']}")
                for row in data["routes"]:
                    links = ','.join(map(str, row["link_ids"]))
                    nodes = ','.join(map(str, row["node_ids"]))
                    _command(f"lir-route {version} {row['destination']} {links} {nodes}")
                _pending = {"version": version, "routes": data["routes"]}
            except Exception:
                _command(f"lir-abort {version}")
                raise
        elif action == "commit":
            if _pending is None or _pending["version"] != version:
                raise ValueError("no matching staged LiR snapshot")
            _command(f"lir-commit {version}")
            _active, _pending = _pending, None
        elif action == "abort":
            _command(f"lir-abort {version}")
            _pending = None
        else:
            raise ValueError("unknown LiR control action")
        return {"version": _active["version"], "accepted": True}
