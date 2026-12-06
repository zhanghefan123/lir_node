"""启动 FRR 并为后续出现的业务接口维持 OSPF 配置。

调用关系：
    bootstrap.node → start_frr；后台接口监控通过 _vty 向 FRR 应用配置。
"""
import shutil
import socket
import subprocess
import threading
import time
from config import runtime as elm
from config.node import load_node_config
from config.capabilities import ospf_enabled


def start_frr():
    """按节点开关加载 FRR 配置并启动路由守护进程及所需接口监控。"""
    enableFrr = elm.env_loader.enable_frr
    if enableFrr == "true":
        containerName = elm.env_loader.container_name
        sourceFilePath = f"/configuration/{containerName}/route/frr.conf"
        destFilePath = f"/etc/frr/frr.conf"
        shutil.copyfile(sourceFilePath, destFilePath)
        subprocess.run(["service", "frr", "start"], check=True, timeout=30)
        threading.Thread(target=_monitor_ospf_interfaces, daemon=True, name="ospf-interfaces").start()
        print("start frr", flush=True)
    else:
        print("not start frr", flush=True)


def _vty(*commands):
    """将给定命令序列交给 vtysh 执行，更新 FRR 运行配置。"""
    args = ["vtysh"]
    for command in commands:
        args.extend(["-c", command])
    result = subprocess.run(args, check=True, capture_output=True, text=True, timeout=5)
    output = result.stdout + result.stderr
    if any(line.lstrip().startswith("%") or "is not running" in line for line in output.splitlines()):
        raise RuntimeError(output.strip())


def _monitor_ospf_interfaces():
    """周期发现新出现的业务接口，补齐对应 OSPF 配置以适应星地链路切换。

    内部协作：
        `config.node.load_node_config`
        `config.capabilities.ospf_enabled`
        `network.frr._vty`
    """
    # 卫星与地面站共用本镜像；切换时可能出现初始 FRR 配置未包含的新接口。
    # 接口上下线期间保留已应用的配置，并为新接口补齐配置。
    cfg = load_node_config()
    health, remove, settings = [], [], []
    if ospf_enabled(cfg["node"], "ospfv2"):
        health.append("show ip ospf")
        remove.append("no ip ospf area 0")
        settings.extend(["ip ospf area 0", "ip ospf network point-to-point", "ip ospf hello-interval 5",
                         "ip ospf dead-interval 20", "ip ospf retransmit-interval 5"])
    if ospf_enabled(cfg["node"], "ospfv3"):
        health.append("show ipv6 ospf6")
        remove.append("no ipv6 ospf6 area 0.0.0.0")
        settings.extend(["ipv6 ospf6 advertise prefix-list OSPF6-BUSINESS",
                         "ipv6 ospf6 area 0.0.0.0", "ipv6 ospf6 network point-to-point",
                         "ipv6 ospf6 hello-interval 5", "ipv6 ospf6 dead-interval 20"])
    prefixes = {i["name"].rsplit("_idx", 1)[0] + "_idx" for i in cfg["interfaces"] if "_idx" in i["name"]}
    if cfg["node"].get("business_interface_prefix"):
        prefixes.add(cfg["node"]["business_interface_prefix"])
    known, last_error, next_health = {}, "", 0
    while True:
        try:
            if time.monotonic() >= next_health:
                _vty(*health)
                next_health = time.monotonic() + 30
            current = {name: index for index, name in socket.if_nameindex() if any(name.startswith(p) for p in prefixes)}
            commands = []
            for name in known.keys() - current.keys():
                commands.extend(["interface " + name, *remove, "exit"])
            for name, index in current.items():
                if known.get(name) != index:
                    commands.extend(["interface " + name, *settings, "exit"])
            if commands:
                _vty("configure terminal", *commands, "end")
            known, last_error = current, ""
        except Exception as exc:
            known, next_health = {}, 0
            if str(exc) != last_error:
                print(f"OSPF interface update: {exc}", flush=True)
            last_error = str(exc)
        time.sleep(1)
