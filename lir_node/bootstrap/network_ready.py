"""等待本次启动的网络配置屏障，并校验接口管理状态与本地 IPv4。"""
import ipaddress
import json
import os
from pathlib import Path
import socket
import time


_completed_run_id = ""


def completed_run_id():
    """返回本进程实际完成初始化的标识，不从可能被覆盖的配置文件回读。"""
    return _completed_run_id


def mark_initialized(config):
    """仅在网络与协议初始化完成后调用；HTTP 成功响应证明服务也已开始处理请求。"""
    global _completed_run_id
    _completed_run_id = config["network_startup"]["run_id"]


def interface_problems(ipr, expected):
    """只检查 IFF_UP，不要求 operstate、OSPF 收敛或 IPv6 DAD 完成。"""
    links = {link.get_attr("IFLA_IFNAME"): link for link in ipr.get_links()}
    addresses = {}
    for addr in ipr.get_addr(family=socket.AF_INET):
        local = addr.get_attr("IFA_LOCAL") or addr.get_attr("IFA_ADDRESS")
        addresses.setdefault(addr["index"], set()).add((local, addr["prefixlen"]))
    problems = []
    for row in expected:
        name = row["name"]
        link = links.get(name)
        if link is None:
            problems.append(f"missing interface {name}")
            continue
        if not link["flags"] & 1:  # Linux IFF_UP，区别于链路 carrier 状态。
            problems.append(f"interface {name} is not administratively UP")
        want = ipaddress.IPv4Interface(row["ipv4"])
        if (str(want.ip), want.network.prefixlen) not in addresses.get(link["index"], set()):
            problems.append(f"interface {name} missing IPv4 {want}")
    return problems


def wait_for_network_ready(config):
    """忽略旧启动通知；通知身份匹配后检查接口，超时包含具体未满足的条件。"""
    from pyroute2 import IPRoute

    startup = config.get("network_startup")
    if not startup:
        raise RuntimeError("network_startup is required: update the backend and recreate the topology/constellation")
    run_id, name = startup["run_id"], config["node"]["container_name"]
    path = Path(os.environ["NODE_CONFIG_PATH"]).parent / "network-ready.json"
    deadline = time.monotonic() + startup["wait_timeout_seconds"]
    last = f"notification {path} has not been published"
    print(f"waiting for backend network configuration: {name} run_id={run_id}", flush=True)
    while True:
        try:
            with path.open(encoding="utf-8") as source:
                notice = json.load(source)
            if isinstance(notice, dict) and notice.get("run_id") == run_id and notice.get("name") == name:
                break
            last = "notification belongs to a different startup or node"
        except FileNotFoundError:
            last = f"notification {path} has not been published"
        except (OSError, ValueError) as exc:
            last = f"cannot read network notification: {exc}"
        if time.monotonic() >= deadline:
            raise TimeoutError(f"{name} run_id={run_id}: waiting for backend network ready: {last}")
        time.sleep(0.2)

    # 通知意味着后端已完成配置；给状态查询留短暂余量，不掩盖持续的配置错误。
    deadline = time.monotonic() + 10
    with IPRoute() as ipr:
        while True:
            problems = interface_problems(ipr, startup["interfaces"])
            if not problems:
                print(f"backend network ready verified: {name} run_id={run_id}", flush=True)
                return
            if time.monotonic() >= deadline:
                raise TimeoutError(f"{name} run_id={run_id}: network validation failed: {'; '.join(problems)}")
            time.sleep(0.2)
