"""为 ChainMaker 对端连接准备承载协议、映射和路由。

调用关系：
    supervisor 依次调用 prepare、check_learning、close；prepare 屏障之后启动独立探测。
"""
import ipaddress
import json
import os
import subprocess
import time
import urllib.error
from pathlib import Path

STATUS_PATH = Path("/run/chainmaker-p2p.json")
RULE_PRIORITY = 10000
MTU = 576
from config.probing import PROBE_PORT


def write_status(ready, *, carrier, **details):
    """将 P2P 就绪状态和附加信息写入临时文件后替换状态文件。"""
    temporary = STATUS_PATH.with_suffix(".tmp")
    temporary.write_text(json.dumps({"ready": ready, "carrier": carrier, **details}), encoding="utf-8")
    temporary.replace(STATUS_PATH)


def read_status():
    """读取状态文件并核对业务进程是否存活，返回当前可用状态。"""
    try:
        result = json.loads(STATUS_PATH.read_text(encoding="utf-8"))
        if result.get("ready"):
            os.kill(result["pid"], 0)
        return result
    except (FileNotFoundError, ProcessLookupError):
        return {"ready": False}


def _ip(*args):
    """执行一条 ip 命令并检查返回码，供策略路由安装与清理使用。"""
    return subprocess.run(["ip", "-4", *args], check=True, capture_output=True, text=True, timeout=5)


class ChainMakerP2P:
    """管理 ChainMaker 对端承载映射、路由及学习准备的资源对象。"""

    def __init__(self, config):
        """解析承载协议、当前端点及对端列表，校验配置并建立待准备的映射状态。

        内部协作：
            `config.capabilities.require_native_protocol`
            `network.native.setup.plan`
            `network.native.routing.uses_marked_routes`
        """
        from network.native.setup import plan
        from network.native.routing import uses_marked_routes
        from config.capabilities import MEASURED_NATIVE_PROTOCOLS, require_native_protocol

        self.config = config
        self.rules, self.mappings, self.routes = [], [], []
        self.client = None
        self.learning_started = False
        self.learning_checked = 0
        self.gateway = None
        node = config["node"]
        self.carrier = node.get("chainmaker_p2p")
        self.mab = self.carrier == "SEC_PATH_MAB"
        if self.mab and node.get("sec_path_mab_type") != "1":
            raise ValueError("ChainMaker only supports fixed_batch; dynamic_batch is not allowed")
        self.protocol = 16 if self.mab else MEASURED_NATIVE_PROTOCOLS.get(self.carrier)
        self.learning_source = self.mab
        if (node.get("node_role") != "chainmaker" or self.protocol is None
                or (node.get("enable_sec_path_mab") == "true") != self.mab or node.get("lir_dynamic") == "true"
                or not uses_marked_routes(config)):
            raise ValueError("ChainMaker P2P requires a supported static carrier and matching MAB configuration")
        require_native_protocol(node, self.protocol)
        variant = {"SELIR": "selir_type", "EPIC": "epic_type"}.get(self.carrier)
        if variant and node.get(variant) not in ("1", "2"):
            raise ValueError(f"ChainMaker {self.carrier} requires {variant}=1 or 2")
        self.local = next(e for e in config["endpoints"] if e["name"] == node["container_name"])
        peers = [e for e in config["endpoints"] if e.get("chainmaker_p2p_port")]
        if len(peers) < 2 or self.local not in peers:
            raise ValueError("ChainMaker P2P endpoints are missing")
        for peer in peers:
            port = peer["chainmaker_p2p_port"]
            if type(port) is not int or not 1 <= port <= 65535:
                raise ValueError("invalid ChainMaker P2P port")
            ipaddress.IPv4Address(peer["ipv4"])
        self.peers = sorted((e for e in peers if e != self.local), key=lambda e: e["graph_node_id"])
        # 在创建任何映射之前检查所有方向的本地路径，拒绝不连通的配置。
        for peer in self.peers:
            plan(config, MTU, self.mapping(peer))

    def mapping(self, peer):
        """根据对端生成当前节点到该对端的 native 协议映射描述。"""
        return {"destination_ipv4": peer["ipv4"], "protocol": self.protocol, "nodes": [peer["graph_node_id"]]}

    def prepare(self, stopped):
        """准备路径节点与本地映射、路由及策略规则，并等待各对端承载就绪。

        内部协作：
            `network.native.control._control_gateway`
            `network.kernel.configurator.KernelConfigurator`
            `network.native.control._post`
        """
        from network.native.control import _command, _control_gateway, _post
        from network.native.routing import TABLE, install_route
        from network.kernel import configurator as kernel

        # 转发节点也必须准备 pv0 和路由表。统一走各节点 HTTP 锁，避免不同
        # ChainMaker 同时启动时在两个进程中重复初始化同一内核路由表。
        gateway = _control_gateway()
        self.gateway = gateway
        deadline = time.monotonic() + 120
        for endpoint in self.config["endpoints"]:
            while True:
                if stopped.is_set() or time.monotonic() >= deadline:
                    raise RuntimeError(f"waiting for {endpoint['name']} network initialization cancelled or timed out")
                try:
                    # leases=1 同时标识支持显式 unmap 的内核版本，避免只接管却无法清理。
                    _post(gateway, endpoint, {"mtu": MTU, "require_leases": True},
                          min(deadline, time.monotonic() + 2))
                    break
                except (OSError, urllib.error.URLError):
                    stopped.wait(0.2)
        existing = json.loads(_ip("-j", "rule", "show").stdout)
        stride = 3 if self.mab else 2
        priorities = set(range(RULE_PRIORITY, RULE_PRIORITY + stride * len(self.peers)))
        if any(row.get("priority") in priorities for row in existing):
            raise ValueError("ChainMaker P2P policy-rule priorities are already in use")
        self.client = kernel.KernelConfigurator().netlink_client
        if self.learning_source:
            # 先下发初始学习路径，再安装 16 号映射；只有真实源进程能启动控制器。
            self.learning_started = True
            _post(gateway, self.local, {}, time.monotonic() + 125, "/startChainmakerMAB")
        for index, peer in enumerate(self.peers):
            source, target = self.local["ipv4"], peer["ipv4"]
            protocol = self.mapping(peer)["protocol"]
            _command(self.client, f"map {source} {target} {protocol} {peer['graph_node_id']}")
            self.mappings.append((target, protocol))
            install_route(self.config, source, target)
            self.routes.append(target)
            # 明确 MSS，覆盖主动 connect 和被动 accept 的 TCP 握手。
            _ip("route", "replace", f"{target}/32", "dev", "pv0", "src", source,
                "mtu", str(MTU), "advmss", str(MTU - 40), "table", str(TABLE))
            selectors = [("tcp", "dport", peer["chainmaker_p2p_port"]),
                         ("tcp", "sport", self.local["chainmaker_p2p_port"])]
            if self.mab:
                selectors.append(("udp", "dport", PROBE_PORT))
            for offset, (transport, selector, port) in enumerate(selectors):
                # 不限定 from：主动连接首次查路由时还没有选定源地址。
                rule = ["priority", str(RULE_PRIORITY + stride * index + offset), "to", f"{target}/32",
                        "ipproto", transport, selector, str(port), "lookup", str(TABLE)]
                _ip("rule", "add", *rule)
                self.rules.append(rule)
        if self.learning_source:
            self.wait_peer_transports(stopped)
            # 各节点的接收端、初始路径和映射均已就绪；不依赖业务启动或业务量。
            _post(self.gateway, self.local, {}, time.monotonic() + 5, "/activateChainmakerMAB")

    def wait_peer_transports(self, stopped):
        """轮询对端 P2P 与学习准备状态，响应取消并限制等待时间。

        内部协作：
            `integrations.chainmaker.p2p.write_status`
            `network.native.control._post`
        """
        from network.native.control import _post

        write_status(False, carrier=self.carrier, transport_prepared=True)
        deadline = time.monotonic() + 120
        pending = {peer["name"]: peer for peer in self.peers}
        last_error = "waiting for peer P2P mappings"
        while not stopped.is_set() and time.monotonic() < deadline:
            for name, peer in list(pending.items()):
                if stopped.is_set():
                    break
                try:
                    result = _post(self.gateway, peer, {}, min(deadline, time.monotonic() + 2), "/chainmakerP2PStatus")
                except (OSError, urllib.error.URLError) as exc:
                    last_error = str(exc)
                    continue
                if result.get("error"):
                    raise RuntimeError(f"{peer['name']} P2P initialization failed: {result['error']}")
                if result.get("ready") or result.get("transport_prepared"):
                    learning = result.get("learning", {})
                    if (result.get("carrier") != self.carrier or learning.get("source") != peer["name"]
                            or learning.get("mode") != "all_peers" or self.local["name"] not in learning.get("peers", {})
                            or learning.get("phase") not in ("prepared", "learning", "degraded")):
                        raise RuntimeError(f"{peer['name']} all-peer MAB controller is not prepared")
                    pending.pop(name)
            if not pending:
                return
            stopped.wait(.2)
        raise RuntimeError(f"waiting for P2P peers {list(pending)} cancelled or timed out: {last_error}")

    def check_learning(self):
        """查询活动学习控制器的错误状态，发现异常时交由监督进程终止业务。"""
        if not self.learning_started or time.monotonic() - self.learning_checked < 1:
            return
        from network.native.control import _post
        result = _post(self.gateway, self.local, {}, time.monotonic() + 2, "/chainmakerMABStatus")
        self.learning_checked = time.monotonic()
        if result.get("error") or result.get("phase") in ("failed", "stopped", "not_started"):
            raise RuntimeError(f"ChainMaker learning stopped unexpectedly: {result}")

    def close(self):
        """按资源依赖顺序停止学习并释放策略规则、映射和路由，汇总清理错误。

        内部协作：
            `network.native.control._post`
            `integrations.chainmaker.p2p._ip`
            `network.native.control._command`
        """
        from network.native.control import _command
        from network.native.routing import TABLE

        errors = []
        if self.learning_started:
            from network.native.control import _post
            try:
                _post(self.gateway, self.local, {}, time.monotonic() + 12, "/stopChainmakerMAB")
            except Exception as exc:
                errors.append(str(exc))
        for rule in reversed(self.rules):
            try:
                _ip("rule", "del", *rule)
            except Exception as exc:
                errors.append(str(exc))
        for target, protocol in reversed(self.mappings):
            try:
                _command(self.client, f"unmap {self.local['ipv4']} {target} {protocol}")
            except Exception as exc:
                errors.append(str(exc))
        if self.learning_started:
            try:
                _post(self.gateway, self.local, {}, time.monotonic() + 12, "/releaseChainmakerMAB")
            except Exception as exc:
                errors.append(str(exc))
        for target in reversed(self.routes):
            try:
                _ip("route", "del", f"{target}/32", "table", str(TABLE))
            except Exception as exc:
                errors.append(str(exc))
        self.rules.clear()
        self.mappings.clear()
        self.routes.clear()
        if errors:
            raise RuntimeError("ChainMaker P2P cleanup failed: " + "; ".join(errors))
