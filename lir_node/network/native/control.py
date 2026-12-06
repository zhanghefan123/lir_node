"""执行本地 native 准备及跨节点控制请求。

调用关系：
    traffic.preparation 和 ChainMaker P2P 复用本模块；prepare_local 调用 setup、routing 或动态 LiR 实现。
"""
import errno
import hashlib
import ipaddress
import json
import subprocess
import threading
import time
import urllib.error
import urllib.request

from config.node import load_node_config
from network.native.setup import plan, prepare_transport
from network.native.routing import install_route, require_ipv4_return, check_plain_route

_lock = threading.RLock()


def _local(config):
    """从端点配置中找到当前容器对应的节点记录。"""
    return next(e for e in config["endpoints"] if e["name"] == config["node"]["container_name"])


def group_address(source_id, protocol, nodes):
    """根据源节点、协议及目的集合稳定计算 IPv4 组播地址。"""
    # 同一发送者、branch、目的集合和协议在客户端/服务器端得到同一个组 IP。
    text = json.dumps([source_id, protocol, nodes[0], sorted(nodes[1:])]).encode()
    value = int.from_bytes(hashlib.sha256(text).digest()[:4], "big") & 0x3ffff
    return str(ipaddress.IPv4Address(0xefc00000 | value))


def _command(client, text):
    """发送 native 控制命令并校验回复，将映射冲突或租约撤销错误转换为明确异常。"""
    from common.types import NetlinkMessageType
    from pyroute2.netlink.exceptions import NetlinkError
    try:
        result = client.send_netlink_data_and_retrieve_string(text, NetlinkMessageType.CMD_NATIVE_TRANSPORT)
    except NetlinkError as exc:
        if text.startswith(("map ", "map-lease ")) and abs(exc.code) == errno.EEXIST:
            raise ValueError("该目标仍有其他任务或旧式 native 映射；请先结束并清理原任务，旧式映射需显式 unmap") from exc
        if text.startswith("release "):
            raise ValueError(f"内核映射清理失败（errno={exc.code}），原任务资源尚未确认释放") from exc
        if text.startswith("map-lease ") and abs(exc.code) == errno.ECANCELED:
            raise ValueError("该传输任务已经清理，拒绝迟到的映射准备请求") from exc
        if text.startswith("map-lease ") and abs(exc.code) == errno.EMSGSIZE:
            raise ValueError("协议首部加内层 MTU 超过出口 MTU，请降低 native_mtu 或减少路径数，并重建拓扑") from exc
        raise
    # 状态、批次账本、提交时间及取消订阅统计由调用方解析并校验。
    # 其余修改命令仍必须回复 OK。
    data_reply = (text in ("status", "mab-ack-status", "mab-worker-status", "mab-data-status", "mab-dynamic-status", "mab-run-status")
                  or text.partition(" ")[0] in ("mab-auto-events", "tx-progress",
                                                "mab-feedback-unsubscribe"))
    if not data_reply and result != "OK":
        raise RuntimeError(f"native transport: {result}")
    return result


def mab_ack_diagnostics(client=None):
    """读取本节点 ACK 诊断快照；查询失败明确记录，不把缺少计数伪装成零。

    不清零计数，也不触发反馈结算。独立查询通道只在未传入 client 时创建并关闭。
    """
    from network.kernel.netlink import NetlinkClient
    owned = client is None
    try:
        if owned:
            client = NetlinkClient()
        values = dict(part.split("=", 1) for part in _command(client, "mab-ack-status").split())
        counts = {key: int(value) for key, value in values.items()}
        if counts.get("schema_version") != 1:
            raise ValueError("unsupported MAB ACK diagnostics schema")
        return dict(available=True, snapshot_unix_seconds=time.time(), **counts)
    except Exception as exc:
        return dict(available=False, snapshot_unix_seconds=time.time(),
                    error=f"{type(exc).__name__}: {exc}")
    finally:
        if owned and client is not None:
            client.close()


def worker_diagnostics(client):
    """停止发送后读取一次内存计时；缺失或旧内核明确标为不可用，不影响清理。"""
    try:
        values = {key: int(value) for key, value in
                  (part.split("=", 1) for part in _command(client, "mab-worker-status").split())}
        if values.get("schema_version") != 1:
            raise ValueError("unsupported native worker diagnostics schema")
        return dict(available=True, snapshot_unix_seconds=time.time(),
                    scope="source_netns_since_run_begin_including_preparation_and_drain",
                    clock="monotonic_wall_time_not_thread_cpu",
                    dispatch_scope="first_unconsumed_work_request_to_callback_entry_excludes_lock_wait",
                    **values)
    except Exception as exc:
        return dict(available=False, error=f"{type(exc).__name__}: {exc}")


def prepare_local(mtu=576, mapping=None, require_leases=False, ipv4_return_to=None, require_multipath_tcp=False):
    """在锁保护下幂等准备本地 pv0、可选映射与回程检查；动态 LiR 转交专用实现。

    内部协作：
        `network.lir_dynamic.enabled`
        `config.node.load_node_config`
        `network.native.routing.require_ipv4_return`
    """
    from network.kernel import configurator as kcm
    from network import lir_dynamic
    if type(require_leases) is not bool:
        raise ValueError("require_leases must be boolean")
    if type(require_multipath_tcp) is not bool:
        raise ValueError("require_multipath_tcp must be boolean")
    if ipv4_return_to is not None:
        config = load_node_config()
        require_ipv4_return(config)
        local = _local(config)
        peer = next((e for e in config["endpoints"] if e["name"] == ipv4_return_to), None)
        if peer is None or peer["name"] == local["name"]:
            raise ValueError("IPv4 return requires a remote source node in this topology")
        check_plain_route(config, local["ipv4"], peer["ipv4"])
    if lir_dynamic.enabled():
        if require_multipath_tcp:
            raise ValueError("multipath TCP requires a fixed multipath topology")
        # 与按任务释放映射共用锁，避免本节点准备与撤销互相穿插。
        with _lock:
            return lir_dynamic.prepare(mtu, mapping, require_leases=require_leases)
    with _lock:
        config = load_node_config()
        if config["node"].get("multipath_on_demand") == "true":
            from network.multipath_task import require_ready
            require_ready()
        local = _local(config)
        plan(config, mtu, mapping)
        if kcm.kernel_config_loader is None:
            # CLI 与容器 HTTP 服务共享内核配置，但不重复初始化接口/节点参数。
            kcm.kernel_config_loader = kcm.KernelConfigurator()
        configurator = kcm.kernel_config_loader
        status = _command(configurator.netlink_client, "status")
        if not {"native_queue_backpressure=1", "native_tx_progress=2"} <= set(status.split()):
            raise ValueError("请更新 pvm.ko：需要统一 native 队列背压")
        if "native_wire=2" not in status.split():
            raise ValueError("内核不支持无外层 UDP 的 native wire v2，请更新 pvm.ko 并重建拓扑")
        if require_multipath_tcp and "multipath_tcp=1" not in status.split():
            raise ValueError("内核不支持 Atlas/Multipath SELiR TCP，请更新并重新加载 pvm.ko")
        if (require_leases or mapping is not None and "lease" in mapping) and "leases=1" not in status.split():
            raise ValueError("内核模块不支持按任务释放映射，请更新内核模块后重新创建拓扑")
        if "enabled=1" not in status.split():
            prepare_transport(configurator, config, mtu)
        else:
            _command(configurator.netlink_client, f"enable {mtu}")
        if mapping is not None:
            address, protocol, nodes = mapping["destination_ipv4"], mapping["protocol"], mapping["nodes"]
            command = "map"
            if "lease" in mapping:
                lease = mapping["lease"]
                command = (f"map-lease {lease['token']} {lease['transport']} {lease['port']} "
                           f"{lease['ports']} {int(lease['reverse'])}")
            _command(configurator.netlink_client,
                     f"{command} {local['ipv4']} {address} {protocol} {','.join(map(str, nodes))}")
            install_route(config, local["ipv4"], address)
        return {"node": local["name"], "ready": True, "mapping_leases": "leases=1" in status.split(),
                "native_wire": 2, "tcp_ipv4_return": True, "multipath_tcp": "multipath_tcp=1" in status.split()}


def _control_gateway():
    """读取 Docker eth0 的唯一 IPv4 默认网关，作为跨节点控制请求入口。"""
    # 控制请求走 Docker eth0 网关上的已发布 HTTP 端口，不依赖待建立的数据路径。
    result = subprocess.run(["ip", "-j", "-4", "route", "show", "default", "dev", "eth0"],
                            check=True, capture_output=True, text=True)
    gateways = [row["gateway"] for row in json.loads(result.stdout) if row.get("gateway")]
    if len(set(gateways)) != 1:
        raise ValueError("automatic preparation requires one Docker eth0 IPv4 default gateway")
    return str(ipaddress.IPv4Address(gateways[0]))


def _post(gateway, endpoint, payload, deadline, path="/prepareNativeTransport"):
    """在剩余时间预算内向目标控制端口发送 JSON 请求，校验成功状态与所需能力。"""
    port = endpoint.get("control_port")
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("node_config endpoints lack control_port; regenerate the topology configuration")
    request = urllib.request.Request(f"http://{gateway}:{port}{path}",
                                     data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("native transport preparation exceeded its time budget")
    try:
        with opener.open(request, timeout=remaining) as response:
            result = json.load(response)
    except urllib.error.HTTPError as exc:
        # 保留远端 TCP 回程映射冲突等具体原因，避免只显示 HTTP 400/500。
        try:
            detail = json.loads(exc.read()).get("message", str(exc))
        except (ValueError, AttributeError):
            detail = str(exc)
        finally:
            exc.close()
        raise RuntimeError(f"preparing {endpoint['name']} failed: {detail}") from exc
    if result.get("status") != "success":
        raise RuntimeError(f"preparing {endpoint['name']} failed: {result}")
    if (payload.get("require_leases") or "lease" in payload.get("mapping", {})) and not result.get("result", {}).get("mapping_leases"):
        raise ValueError(f"节点 {endpoint['name']} 不支持按任务释放映射，请更新节点镜像及内核模块")
    if payload.get("ipv4_return_to") is not None and not result.get("result", {}).get("tcp_ipv4_return"):
        raise ValueError(f"节点 {endpoint['name']} 不支持 IPv4 业务回程检查，请更新节点镜像")
    if payload.get("require_multipath_tcp") and not result.get("result", {}).get("multipath_tcp"):
        raise ValueError(f"节点 {endpoint['name']} 不支持多路径 TCP，请更新节点镜像及内核模块")
    if path == "/prepareNativeTransport" and result.get("result", {}).get("native_wire") != 2:
        raise ValueError(f"节点 {endpoint['name']} 不支持 native wire v2，请更新节点镜像及内核模块")
    return result.get("result")
