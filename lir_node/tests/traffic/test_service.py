"""使用真实 HTTP 与 IPv6 回环套接字验证独立流量服务。

调用关系：
    显式运行测试会启动子进程并实际收发；不是静态检查，也不模拟真实 SRv6 路由。
"""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request


def free_port():
    """临时绑定本地随机端口并返回端口号，供测试子进程使用。"""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def config(name, port):
    """构造两个地面站回环收发测试所需的节点配置。"""
    names = ["GroundStation-1", "GroundStation-2"]
    index = names.index(name) + 1
    return {
        "schema_version": 2,
        "node": {"container_name": name, "node_id": str(index), "graph_node_id": str(index),
                 "enable_srv6": "true", "traffic_service_enabled": "true", "listen_port": str(port)},
        "interfaces": [],
        "endpoints": [{"name": n, "graph_node_id": i + 1, "ipv4": f"10.0.0.{i+1}", "ipv6": "::1"}
                      for i, n in enumerate(names)],
        "routing": {"unicast": [], "multicast": [], "multipath": []},
        "multipath": {k: [] for k in ("path_count", "relationships", "output_links", "source_segments", "intermediate_segments")},
        "learning": {"interfaces": [], "topology": None},
        "srv6": {"mode": "controller", "service_address": "::1", "routes": [], "path_lengths": {},
                 "destinations": {n: {"ipv6": "::1", "interface": "lo"} for n in names if n != name}},
    }


class GroundStationTrafficTest(unittest.TestCase):
    """独立 HTTP 服务与真实 IPv6 回环收发的集成测试集合。"""
    @classmethod
    def setUpClass(cls):
        """创建临时配置和两个独立服务子进程，等待各自 HTTP 接口就绪。

        内部协作：
            `tests.traffic.test_service.free_port`
            `tests.traffic.test_service.config`
            `tests.traffic.test_service.GroundStationTrafficTest.call`
        """
        cls.temp = tempfile.TemporaryDirectory()
        cls.processes = []
        cls.ports = [free_port(), free_port()]
        cls.addClassCleanup(cls.cleanup)
        for index, port in enumerate(cls.ports):
            path = Path(cls.temp.name) / f"station{index}.json"
            path.write_text(json.dumps(config(f"GroundStation-{index+1}", port)), encoding="utf-8")
            env = dict(os.environ, NODE_CONFIG_PATH=str(path), TRAFFIC_RESULT_DIR=cls.temp.name,
                       PYTHONPATH=str(Path(__file__).resolve().parents[2]), PYTHONDONTWRITEBYTECODE="1")
            # Windows 缺少相应 Linux 套接字选项；仅在测试子进程中跳过这些选项。
            # HTTP 控制和数据套接字仍是真实通信，并未使用模拟收发。
            script = '''import socket, sys
if sys.platform == "win32":
    original = socket.socket
    class TestSocket(original):
        def setsockopt(self, level, option, value, *args):
            if (level, option) in ((socket.IPPROTO_TCP, socket.TCP_MAXSEG), (socket.IPPROTO_IPV6, socket.IPV6_DONTFRAG)):
                return
            return super().setsockopt(level, option, value, *args)
    socket.socket = TestSocket
from api.http.standalone import main
main()
'''
            process = subprocess.Popen([sys.executable, "-c", script], env=env,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                       creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
            cls.processes.append(process)
            deadline = time.monotonic() + 10
            while True:
                try:
                    cls.call(index, "/trafficInfo", {})
                    break
                except OSError:
                    if process.poll() is not None or time.monotonic() >= deadline:
                        raise RuntimeError("traffic service failed to bootstrap.node")
                    time.sleep(0.05)

    @classmethod
    def cleanup(cls):
        """停止所有测试子进程并回收临时目录。"""
        for process in cls.processes:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        cls.temp.cleanup()

    @classmethod
    def call(cls, index, path, data):
        """向指定测试服务发送 JSON 请求，并返回成功响应中的结果字段。"""
        req = urllib.request.Request(f"http://127.0.0.1:{cls.ports[index]}{path}",
                                     data=json.dumps(data).encode(), headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=5) as response:
            return json.load(response)["result"]

    def wait(self, index, name, role, ready=False):
        """轮询测试任务，等待指定就绪状态或任务结束，超过期限则判定测试失败。"""
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            result = self.call(index, "/trafficJobStatus", {"experiment_name": name, "role": role})
            if result["state"] != "running" or (ready and result["ready"]):
                return result
            time.sleep(0.025)
        self.fail(f"job timeout: {name}/{role}")

    def payload(self, protocol, name):
        """构造指定传输协议和实验名的基础测量请求。"""
        return {"experiment_name": name, "selected_network_layer": "SRV6", "transport_protocol": protocol,
                "processes": 1, "duration_seconds": 0.15, "timeout_seconds": 2,
                "buffer_size": 512, "interval": 0.003, "srv6_link_mtu": 1500, "srv6_max_segments": 2}

    def test_tcp_ground_to_ground(self):
        """验证两个测试节点间的 TCP 测量收发。"""
        self.exchange("TCP")

    def test_udp_ground_to_ground(self):
        """验证两个测试节点间带完成通知的 UDP 测量收发。"""
        self.exchange("UDP")

    def exchange(self, protocol):
        """启动接收和发送任务，等待完成并检查双方字节数及落盘报告一致。

        内部协作：
            `tests.traffic.test_service.GroundStationTrafficTest.payload`
            `tests.traffic.test_service.GroundStationTrafficTest.call`
            `tests.traffic.test_service.GroundStationTrafficTest.wait`
        """
        name, port = f"ground_{protocol.lower()}", free_port()
        payload = self.payload(protocol, name)
        self.call(1, "/bootstrap.nodeTraffic", dict(payload, role="server", listen_port=port))
        self.assertTrue(self.wait(1, name, "server", ready=True)["ready"])
        self.call(0, "/bootstrap.nodeTraffic", dict(payload, role="client", destination_port=port,
                                            destinations=["GroundStation-2"], source_ipv6="::1"))
        client = self.wait(0, name, "client")
        self.assertEqual(client["state"], "completed", client)
        self.assertEqual(client["result"]["status"], "success", client)
        if protocol == "UDP":
            self.call(1, "/finishTraffic", {"experiment_name": name, "role": "server",
                                            "sent_packets": [s["sent_packets"] for s in client["result"]["streams"]]})
        server = self.wait(1, name, "server")
        self.assertEqual(server["state"], "completed", server)
        self.assertEqual(server["result"]["status"], "success", server)
        self.assertGreater(server["result"]["received_payload_bytes"], 0)
        self.assertEqual(server["result"]["received_payload_bytes"], client["result"]["sent_bytes"])
        for role in ("client", "server"):
            report = Path(self.temp.name) / "srv6" / f"{name}.{role}.json"
            self.assertEqual(json.loads(report.read_text())["status"], "success")

    def test_cancel_and_invalid_request(self):
        """验证任务取消能够结束接收，并确认非法请求返回错误状态。"""
        info = self.call(0, "/trafficInfo", {})
        self.assertEqual(info["name"], "GroundStation-1")
        self.assertEqual(info["transports"], ["TCP", "UDP"])
        payload = dict(self.payload("TCP", "cancel"), role="server", listen_port=free_port())
        self.call(0, "/bootstrap.nodeTraffic", payload)
        self.assertTrue(self.wait(0, "cancel", "server", ready=True)["ready"])
        self.call(0, "/stopTraffic", {"experiment_name": "cancel", "role": "server"})
        self.assertEqual(self.wait(0, "cancel", "server")["state"], "cancelled")
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.call(0, "/bootstrap.nodeTraffic", dict(payload, experiment_name="invalid", selected_network_layer="LIR"))
        self.assertEqual(error.exception.code, 400)

    def test_adapter_and_import_isolation(self):
        """验证参数适配不改写原对象，且轻量接口导入不加载 native 内核等组件。"""
        # 共享服务导入时不得初始化 native 内核、运行参数或 LiR 交互组件。
        script = "import sys; import api.http.traffic; assert 'network.kernel' not in sys.modules; assert 'common.types' not in sys.modules"
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[2]), PYTHONDONTWRITEBYTECODE="1")
        subprocess.run([sys.executable, "-c", script], env=env, check=True)
        from traffic.transports.ipv6_adapter import _adapt
        from common import types as tm
        from types import SimpleNamespace
        original = SimpleNamespace(selected_network_layer=tm.NetworkLayer.SRV6, transmission_pattern=tm.TransmissionType.DURATION)
        converted = _adapt(original)
        self.assertEqual(converted.selected_network_layer, "SRV6")
        self.assertEqual(converted.transmission_pattern, "duration")
        self.assertEqual(original.selected_network_layer, tm.NetworkLayer.SRV6)


if __name__ == "__main__":
    unittest.main()
