"""ChainMaker 使用独立 UDP 固定批次探测；TCP 只沿当前路径传输，不参与学习。

发送线程完成本批提交及内核发送确认后即可换路；反馈线程按历史批次异步更新模型。
"""
import threading
import time
import secrets
from types import SimpleNamespace

from config.node import load_node_config
from config.probing import read_config, MAX_INFLIGHT, MAX_PENDING_PACKETS
from learning.results.probabilities import PathProbabilityHistory
from learning.batching.ledger import BatchLedger
from learning.feedback.link import update_link_model, trim_model_history
from learning.feedback.shared_quality import SharedEdgeQuality, POLICY
from learning.algorithms.link_feedback import parse_link_feedback
from integrations.chainmaker.probing import PacketBudget, ProbeSocket

_lock = threading.RLock()
_controller = None


class Peer:
    """一个对端的模型、当前发送批次以及有界的历史反馈快照。"""
    def __init__(self, controller, endpoint, config):
        """为一个对端建立学习上下文、路径概率历史和探测节奏控制器。

        内部协作：
            `learning.context.SimulatorParams`
            `learning.context.Simulator`
            `learning.controllers.initialize.initialize`
        """
        from learning import context as simulator
        from learning.controllers import initialize as init_simulator
        from learning.algorithms import osmd as osmd_step
        self.controller, self.endpoint = controller, endpoint
        self.target = endpoint["graph_node_id"]
        node = config["node"]
        params = simulator.SimulatorParams(
            number_of_pkts_per_link_or_batch_size=int(node["chainmaker_mab_batch_size"]),
            learning_rate=float(node["chainmaker_mab_learning_rate"]),
            minimum_delivery_ratio=float(node["chainmaker_mab_minimum_delivery_ratio"]))
        self.sm = simulator.Simulator(params, None)
        init_simulator.initialize(self.sm, config)
        osmd_step.init_all_edges_probabilities(self.sm)
        self.history = PathProbabilityHistory(self.sm.sim_graph, config["endpoints"])
        self.sm.path_probability_observer = self.history.record
        self.current = None
        self.batches = BatchLedger(MAX_INFLIGHT, MAX_PENDING_PACKETS)
        self.sm.batches = self.batches
        self.packets = self.submitted = self.rounds = self.completed = self.updates = 0
        self.shared_applied_version = 0
        self.phase, self.error = "prepared", ""
        self.budget = PacketBudget(controller.probe["peer_pps"])
        self.kernel_status = {}
        self.last_progress = time.monotonic()

    def command(self, verb, args=""):
        """给控制命令附加对端编号。"""
        return self.controller.command(f"mab-peer-{verb} {self.target}" + (f" {args}" if args else ""))

    def next_batch(self):
        """使用最新模型选路；保存该批实际发送概率，不等待旧批反馈。"""
        from learning.algorithms import osmd as osmd_step
        from learning.algorithms.sampling import calc_uniform_sample_counts
        size = self.sm.simulator_params.number_of_pkts_per_link_or_batch_size
        if not self.batches.has_capacity(size):
            self.phase = "probe_backpressure"
            return
        osmd_step.set_current_edges_probability(self.sm)
        distribution = osmd_step.decompose_to_get_path_probabilities(self.sm)
        path = osmd_step.determine_current_epoch_selected_path(self.sm, distribution)
        probabilities = {e.description: e.sampling_probability for e in self.sm.sim_graph.edges}
        links = [i.link_identifier for i in path.interfaces]
        nodes = [n.index for n in path.pv_routers] + [self.target]
        counts = calc_uniform_sample_counts(size, len(links))
        vectors = [",".join(map(str, row)) for row in (links, nodes, counts)]
        token = secrets.randbits(64) or 1
        self.command("route", f"{path.path_id} {size} {len(links)} {token} " + " ".join(vectors))
        status = self.status()
        batch = self.batches.begin(int(status["epoch"]), path, size, probabilities,
                                   token=token, initial=self.packets, model_version=self.updates,
                                   quality_version=self.shared_applied_version)
        self.current = batch
        self.rounds += 1
        self.last_progress = time.monotonic()
        self.phase = "probing" if self.controller.started.is_set() else "prepared"

    def status(self, check_error=True):
        """读取内核实际探测发送数；应用提交数与内核数分别记录。"""
        status = dict(p.split("=", 1) for p in self.command("status").split())
        if status.get("schema") != "2":
            raise RuntimeError("kernel peer status schema mismatch")
        self.kernel_status = status
        self.packets = int(status["packets"])
        if check_error and int(status["error"]):
            raise RuntimeError(f"{self.endpoint['name']} native probe failure: {status['error']}")
        return status

    def send_tick(self):
        """轮转发送本批 UDP；完成内核配额后直接进入下一批。"""
        batch = self.current
        if batch is None or batch.sent_done:
            self.next_batch()
            batch = self.current
            if batch is None or batch.sent_done:
                return
        now = time.monotonic()
        if batch.submitted == batch.size:
            status = self.status()
            if not int(status["remaining"]):
                if self.packets - batch.initial != batch.size:
                    raise RuntimeError("probe batch kernel accounting mismatch")
                self.batches.complete(batch.epoch, batch.submitted, self.packets - batch.initial, batch.sent_end)
                self.completed += 1
                self.next_batch()
                return
        else:
            count = min(batch.size - batch.submitted, self.budget.available(now),
                        self.controller.node_budget.available(now))
            for _ in range(count):
                if not self.controller.probes.send(self.endpoint["ipv4"], batch.epoch, batch.token):
                    break
                batch.submitted += 1
                if batch.submitted == 1:
                    batch.sent_at = time.monotonic()
                batch.sent_end = time.monotonic()
                self.submitted += 1
                self.budget.consume()
                self.controller.node_budget.consume()
                self.last_progress = time.monotonic()
        # 队列丢弃或长期不可写不能被当作网络攻击样本；失败只停止这个对端的探测。
        fair_rate = min(self.controller.probe["peer_pps"],
                        self.controller.probe["node_pps"] / max(1, len(self.controller.peers)))
        if time.monotonic() - self.last_progress > max(5.0, 3.0 / fair_rate):
            raise RuntimeError("UDP probe submission/kernel completion stalled")

    def collect_tick(self):
        """读取最早已发完批次的冻结反馈，提交共享段观测，再释放内核缓存。"""
        batch = self.batches.oldest()
        if batch is None or not batch.sent_done:
            return
        from pyroute2.netlink.exceptions import NetlinkError
        import errno
        try:
            status = dict(p.split("=", 1) for p in self.command("feedback", str(batch.epoch)).split())
        except NetlinkError as exc:
            if abs(exc.code) == errno.EAGAIN:
                return
            raise
        if status.get("ready") != "1":
            return
        if int(status["epoch"]) != batch.epoch:
            raise RuntimeError("probe feedback epoch mismatch")
        expected = [int(n) for n in status["expected"].split(",")]
        received = [int(n) for n in status["received"].split(",")]
        batch.path.validate_feedback(expected, received)
        feedback = SimpleNamespace(epoch_id=batch.epoch, number_of_sample_nodes=len(expected),
            expected_ack_counts=expected, retrieved_ack_counts=received, retrieved_epoch_selected_path=batch.path)
        self.batches.settle(feedback, apply=self.apply_feedback,
                            retire=lambda item: self.command("retire", str(item.epoch)))

    def apply_feedback(self, batch, feedback):
        """只向源节点共享表提交原始段观测，不用本目标的 loss/p 更新其他目标。"""
        observations = parse_link_feedback(batch.path, feedback.expected_ack_counts,
            feedback.retrieved_ack_counts, feedback.number_of_sample_nodes)
        self.controller.quality.ingest(self.target, batch, observations)

    def apply_shared_quality(self, version, observations):
        """同一共享版本最多应用一次；投影仍遵守本目标自己的候选路径约束。"""
        if version <= self.shared_applied_version:
            return
        local = {edge.description: observations[edge.description] for edge in self.sm.sim_graph.edges
                 if edge.description in observations}
        if local:
            update_link_model(self.sm, local)
            trim_model_history(self.sm)
            self.updates += 1
        self.shared_applied_version = version

    def fail(self, exc):
        """保留已安装的 TCP 路径，隔离此对端的探测故障。"""
        self.error, self.phase = str(exc), "failed"
        try:
            self.command("stop")
        except Exception as stop_error:
            self.error += f"; stop probe: {stop_error}"
        self.controller.phase = "degraded"

    def snapshot(self, history=False):
        """返回独立探测、业务与反馈积压指标。"""
        status_error = ""
        if self.controller.control is not None and self.target in self.controller.initialized:
            try:
                self.status(check_error=False)
            except Exception as exc:
                status_error = str(exc)
        result = dict(target=self.endpoint["name"], phase=self.phase, error=self.error,
                      status_error=status_error,
                      probe_submitted=self.submitted, probe_packets=self.packets,
                      probe_payload_bytes=self.packets * self.controller.probe["payload_bytes"],
                      batches=self.rounds, completed_batches=self.completed, model_updates=self.updates,
                      feedback_batches=self.batches.settled, shared_applied_version=self.shared_applied_version,
                      inflight=len(self.batches), cancelled_batches=self.batches.cancelled,
                      remaining=int(self.kernel_status.get("remaining", 0)),
                      business_packets=int(self.kernel_status.get("business_packets", 0)),
                      rejected_probes=int(self.kernel_status.get("rejected_probes", 0)))
        if history:
            result["path_probability_history"] = self.history.snapshot()
        return result


class Controller:
    """协调独立发送、反馈处理与 UDP 接收，准备完成后才开放探测。"""
    def __init__(self, config):
        """建立节点预算与生命周期事件；构造时不操作内核。"""
        self.config = config
        self.probe = read_config(config["node"])
        self.node_budget = PacketBudget(self.probe["node_pps"])
        self.quality = SharedEdgeQuality()
        self.ready, self.stopped, self.started = threading.Event(), threading.Event(), threading.Event()
        self.lock = threading.RLock()
        self.error, self.phase, self.prepared = "", "initializing", False
        self.peers, self.initialized, self.models = {}, [], {}
        self.control = self.probes = self.feedback_thread = None
        self.thread = threading.Thread(target=self.run, name="chainmaker-probe-tx", daemon=True)

    def command(self, command):
        """发送有版本检查的内核命令；状态和反馈命令返回结构化文本。"""
        from common.types import NetlinkMessageType
        result = self.control.send_netlink_data_and_retrieve_string(command, NetlinkMessageType.CMD_NATIVE_TRANSPORT)
        if command != "status" and not command.startswith(("mab-peer-status ", "mab-peer-feedback ")) and result != "OK":
            raise RuntimeError(f"native peer learning: {result}")
        return result

    def snapshot(self, target=None):
        """读取一致的模型快照，单对端故障以 degraded 汇报而不终止 TCP。"""
        with self.lock:
            result = {"phase": self.phase, "error": self.error, "mode": "all_peers",
                      "candidate_model": "simple_paths_v1", "probe": self.probe,
                      "learning_policy": POLICY,
                      "shared_quality": self.quality.snapshot(self.peers[target].target if target in self.peers else None),
                      "source": self.config["node"]["container_name"],
                      "peers": {name: peer.snapshot() for name, peer in self.peers.items()}}
            if target is not None:
                if target not in self.peers:
                    raise ValueError("unknown ChainMaker peer")
                result["peer"] = self.peers[target].snapshot(history=True)
            return result

    def collect(self):
        """轮询就绪反馈并定期发布共享观测；发送流程不等待旧批 ACK。"""
        try:
            while not self.stopped.is_set():
                for peer in list(self.peers.values()):
                    with self.lock:
                        if self.stopped.is_set():
                            return
                        if not peer.error:
                            try:
                                peer.collect_tick()
                            except Exception as exc:
                                peer.fail(exc)
                with self.lock:
                    if self.stopped.is_set():
                        return
                    published = self.quality.publish()
                    if published is not None:
                        for peer in self.peers.values():
                            if not peer.error:
                                try:
                                    peer.apply_shared_quality(*published)
                                except Exception as exc:
                                    peer.fail(exc)
                self.stopped.wait(.005)
        except Exception as exc:
            self.error, self.phase = str(exc), "failed"
            self.stopped.set()

    def run(self):
        """创建探测接收端及所有初始路径，过就绪屏障后持续发批并异步收反馈。"""
        from network.edge_fault import claim_learning, release_learning
        from network.kernel.netlink import NetlinkClient
        from learning.controllers import manual as mab
        claimed = False
        try:
            claim_learning("chainmaker-p2p")
            claimed = True
            self.control = NetlinkClient()
            status = dict(p.split("=", 1) for p in self.command("status").split())
            if status.get("mab_peer_async_probe") != "1":
                raise ValueError("update every node kernel: ChainMaker requires asynchronous UDP probe batches")
            cfg = mab._live_config(self.config)
            if cfg["node"]["sec_path_mab_type"] != "1":
                raise ValueError("ChainMaker UDP probing requires fixed_batch")
            endpoints = {e["name"]: e for e in cfg["endpoints"]}
            local = endpoints[cfg["node"]["container_name"]]
            self.probes = ProbeSocket(local["ipv4"], self.probe["payload_bytes"])
            for name, graph in cfg["learning"]["peers"].items():
                if self.stopped.is_set():
                    return
                peer_cfg = dict(cfg, learning=dict(cfg["learning"], topology=graph))
                peer = Peer(self, endpoints[name], peer_cfg)
                self.quality.register(peer.target, peer.sm.sim_graph)
                hops = max(len(path.edges) for path in peer.sm.sim_graph.available_paths)
                peer.command("init", f"{hops} {len(peer.sm.sim_graph.available_paths)}")
                self.initialized.append(peer.target)
                with self.lock:
                    self.peers[name] = peer
                    self.models[name] = peer.sm
                    peer.next_batch()
            mab.activate_peer_models(self.models)
            self.prepared, self.phase = True, "prepared"
            self.ready.set()
            while not self.started.wait(.05):
                if self.stopped.is_set():
                    return
            self.phase = "learning"
            with self.lock:
                for peer in self.peers.values():
                    peer.last_progress = time.monotonic()
                    peer.phase = "probing"
            self.feedback_thread = threading.Thread(target=self.collect, name="chainmaker-probe-feedback", daemon=True)
            self.feedback_thread.start()
            rotation = 0
            while not self.stopped.is_set():
                if self.probes.error:
                    raise RuntimeError(f"UDP probe receiver failed: {self.probes.error}")
                peers = list(self.peers.values())
                ordered = peers[rotation:] + peers[:rotation]
                rotation = (rotation + 1) % max(1, len(peers))
                for peer in ordered:
                    with self.lock:
                        if self.stopped.is_set():
                            break
                        if not peer.error:
                            try:
                                peer.send_tick()
                            except Exception as exc:
                                peer.fail(exc)
                self.stopped.wait(.001)
        except Exception as exc:
            self.error, self.phase = str(exc), "failed"
        finally:
            self.stopped.set()
            if self.feedback_thread:
                self.feedback_thread.join()
            for target in self.initialized:
                try:
                    self.command(f"mab-peer-stop {target}")
                except Exception as exc:
                    self.error, self.phase = str(exc), "failed"
            if self.probes:
                try:
                    self.probes.close()
                except Exception as exc:
                    self.error, self.phase = str(exc), "failed"
            with self.lock:
                for peer in self.peers.values():
                    if not peer.error:
                        peer.phase = "stopped"
            mab.deactivate_peer_models(self.models)
            if claimed:
                release_learning("chainmaker-p2p")
            if not self.error:
                self.phase = "stopped"
            self.ready.set()

    def release(self):
        """业务已停且映射已移除后，释放所有未结算批次与 Netlink 通道。"""
        if self.thread.is_alive():
            raise ValueError("stop the learning controller before releasing peer states")
        for target in list(self.initialized):
            self.command(f"mab-peer-release {target}")
            self.initialized.remove(target)
            for peer in self.peers.values():
                if peer.target == target:
                    peer.batches.cancel_remaining()
        if self.control is not None:
            self.control.close()
            self.control = None


def handle(path, target=None):
    """按接口路径管理唯一 Controller 的准备、激活、停止、释放或状态查询。

    内部协作：
        `config.node.load_node_config`
        `integrations.chainmaker.learning.Controller`
    """
    global _controller
    cfg = load_node_config()
    node = cfg["node"]
    if node.get("chainmaker_p2p") != "SEC_PATH_MAB" or node.get("node_role") != "chainmaker":
        raise ValueError("this node is not a ChainMaker all-peer learning node")
    with _lock:
        if path == "/startChainmakerMAB" and _controller is None:
            _controller = Controller(cfg)
            _controller.thread.start()
        controller = _controller
    if controller is None:
        if path == "/activateChainmakerMAB":
            raise ValueError("ChainMaker learning controller has not been started")
        return {"phase": "not_started", "mode": "all_peers", "error": "", "peers": {}}
    if path == "/startChainmakerMAB":
        if not controller.ready.wait(120):
            controller.stopped.set()
            raise TimeoutError("ChainMaker all-peer learning initialization timed out")
        if controller.error or not controller.prepared or controller.stopped.is_set():
            raise RuntimeError(controller.error or "ChainMaker learning stopped before preparing routes")
    elif path == "/activateChainmakerMAB":
        with _lock:
            if not controller.prepared or controller.error or controller.stopped.is_set():
                raise ValueError("ChainMaker learning controller is not prepared")
            controller.started.set()
    elif path == "/stopChainmakerMAB":
        controller.stopped.set()
        controller.thread.join(timeout=10)
        if controller.thread.is_alive():
            raise TimeoutError("ChainMaker learning controller did not stop")
    elif path == "/releaseChainmakerMAB":
        with _lock, controller.lock:
            controller.release()
            if _controller is controller:
                _controller = None
    return controller.snapshot(target)
