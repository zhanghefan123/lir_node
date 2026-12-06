"""协调节点网络服务与 ChainMaker 业务进程的生命周期。

调用关系：
    chainmaker_start → main → 网络子进程就绪 → P2P 准备 → 业务进程；退出时先停止业务再清理网络资源。
"""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request


def stop_process(process):
    """先向独立进程组发送终止信号，超时后强制结束并等待进程退出。"""
    if process is None:
        return
    # 独立进程组同时覆盖业务派生进程；不影响另一个受监督服务。
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.wait()


def wait_network(process, port, stopped, timeout=120):
    """轮询本机 trafficInfo，直到网络服务就绪、进程退出、被取消或超过等待期限。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + timeout
    last_error = "waiting for interfaces and network initialization"
    while not stopped.is_set() and time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"network worker exited with status {process.returncode}")
        request = urllib.request.Request(f"http://127.0.0.1:{port}/trafficInfo", data=b"{}",
                                         headers={"Content-Type": "application/json"})
        try:
            with opener.open(request, timeout=1) as response:
                data = json.load(response)
            if data.get("status") == "success":
                return
            last_error = data.get("message", "network service is not ready")
        except (OSError, ValueError, urllib.error.URLError) as exc:
            last_error = str(exc)
        stopped.wait(0.2)
    raise RuntimeError(f"network initialization cancelled or timed out: {last_error}")


def main():
    """启动并监督网络与 ChainMaker；无节点配置时直接执行原业务命令，否则按顺序准备和清理 P2P 资源。

    内部协作：
        `config.node.load_node_config`
        `integrations.chainmaker.p2p.ChainMakerP2P`
        `integrations.chainmaker.p2p.write_status`
    """
    command = sys.argv[1:]
    if not command:
        raise ValueError("ChainMaker command is required")
    if not os.environ.get("NODE_CONFIG_PATH"):
        # 普通 IP 模式保留原有 ChainMaker/Zeusnet 启动行为。
        os.execvp(command[0], command)

    from config.node import load_node_config
    from integrations.chainmaker.p2p import ChainMakerP2P, write_status

    config = load_node_config()
    transport = ChainMakerP2P(config)
    stopped = threading.Event()
    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, lambda *_: stopped.set())
    network = application = None
    failure = None
    write_status(False, carrier=transport.carrier)
    try:
        network = subprocess.Popen([sys.executable, str(Path(__file__).resolve().parents[2] / "start.py"), "container"],
                                   start_new_session=True)
        startup_timeout = (config.get("network_startup") or {}).get("wait_timeout_seconds", 0)
        wait_network(network, int(config["node"]["listen_port"]), stopped, max(120, startup_timeout + 60))
        transport.prepare(stopped)
        if not stopped.is_set():
            application = subprocess.Popen(command, start_new_session=True)
            write_status(True, carrier=transport.carrier, pid=application.pid, peers=[e["name"] for e in transport.peers])
        while not stopped.wait(0.2):
            transport.check_learning()
            if network.poll() is not None:
                raise RuntimeError(f"network worker exited with status {network.returncode}")
            if application.poll() is not None:
                raise RuntimeError(f"ChainMaker exited with status {application.returncode}")
    except Exception as exc:
        failure = str(exc)
    finally:
        try:
            write_status(False, carrier=transport.carrier, error=failure or "stopping")
        except OSError as exc:
            failure = f"{failure or 'shutdown'}; cannot write status: {exc}"
        try:
            stop_process(application)
        except Exception as exc:
            failure = f"{failure or 'shutdown'}; cannot stop ChainMaker: {exc}"
            # 未确认业务退出时不卸载映射，交由容器网络命名空间销毁兜底。
        else:
            try:
                transport.close()
            except Exception as exc:
                failure = f"{failure or 'shutdown'}; {exc}"
        finally:
            stop_process(network)
        write_status(False, carrier=transport.carrier, error=failure or "stopped")
    if failure:
        raise RuntimeError(failure)
    return 0


if __name__ == "__main__":
    sys.exit(main())
