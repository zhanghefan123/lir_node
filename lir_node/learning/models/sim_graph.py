"""表示学习拓扑、真实有向边、候选路径及实验历史。

调用关系：
    controllers.initialize 按顺序调用加载方法；strategies 和 algorithms 在此图上读写学习状态。
"""
import networkx as nx
from typing import List, Dict, Optional, Any
from learning.models import sim_params as spm
from learning.models import resolver as rm, types as tm, sim_abstract_node as sanm, sim_path_validation_router as spvrm
from learning.models import sim_directed_link as sdlm
from common import nodes as sehm
from learning.models import sim_path as sspm, sim_params as sppm
from config import interfaces as ilm
from config.node import load_node_config


class SimGraph:
    """保存学习图、候选路径、边模型和实验历史的上下文对象。"""
    def __init__(self):
        """创建空有向图及节点、边、路径索引和实验历史容器。"""

        # 使用 networkx 的有向图代替 gonum 的 simple.DirectedGraph
        self.real_graph: nx.DiGraph = nx.DiGraph()

        # ------------------------ 图相关参数 ------------------------
        self.topology_order = []
        self.graph_params: Optional[sppm.GraphParams] = None
        self.source_node: Optional[Any] = None
        self.destination_node: Optional[Any] = None
        self.sim_abstract_nodes: List[sanm.SimAbstractNode] = []
        self.edges: List[sdlm.SimEdge] = []
        self.sim_abstract_nodes_mapping: Dict[str, sanm.SimAbstractNode] = {}
        self.edge_mapping: Dict[str, sdlm.SimEdge] = {}
        self.available_paths: List[sspm.SimPath] = []
        self.padded_flow = None  # 私有学习图；虚拟边不进入真实路由、反馈或接口配置。
        self.candidate_flow = None  # 显式候选路径凸包仅使用真实边坐标。
        self.sampling_path_probabilities = ()  # 普通 DAG 投影后的完整受保护路径分布。
        self.sampling_distribution = None  # 同版整数质量、路径概率和边际，供发布快照复用。
        self._flow_index = None  # 拓扑重建时失效；概率更新复用同一份结构索引。
        self.variable_hops = False
        self.all_lir_interfaces = []
        self.all_lir_interfaces_mapping = {}
        self.node_config = None
        # ------------------------ 图相关参数 ------------------------

        # ------------------------ fixed/dynamic batch 共享参数 ------------------------
        self.selected_paths: List[sspm.SimPath] = []
        self.reach_timeout_time_elapsed_list: List[int] = []  # 发送的时间的消耗
        self.retrieved_timestamp_list: List[float] = []  # 时间戳序列
        self.packet_sending_rate: List[float] = []
        # ------------------------ fixed/dynamic batch 共享参数 ------------------------

        # ------------------------ fixed batch 独享运行相关参数 ------------------------
        self.sending_elapsed_list: List[float] = []
        self.sending_epochs: List[int] = []  # 发送包的 epoch
        self.sending_timestamp_list: List[float] = []  # 发送包的 epoch 对应的时间戳
        self.relied_acks_epochs: List[int] = []  # 即当前的 epoch 依赖的是第几个更新
        self.determine_path_time_elapsed_list: List[float] = []  # 决策路径的时间开销
        self.update_model_time_elapsed_list: List[float] = []  # 更新模型的时间开销
        # self.sending_epoch_timestamp_list: List[float] = []  # 发送 batch 的时间开销 (已经有 sending_timestamp_list 了)
        # ------------------------ fixed batch 独享运行相关参数 ------------------------

        # ------------------------ dynamic batch 独享运行相关参数 ------------------------
        self.collect_enough_ack_time_elapsed_list: List[int] = []
        self.epoch_sampling_packets_list: List[int] = []  # 每个 epoch 发送的数据包的数量
        self.epoch_unsampling_packets_list: List[int] = []
        # ------------------------ dynamic batch 独享运行相关参数 ------------------------

    def load_graph_params(self, config=None):
        """读取并解析学习拓扑配置，保存后续加载使用的配置快照。"""
        self.node_config = config if config is not None else load_node_config()
        topology = self.node_config["learning"]["topology"]
        if topology is None:
            raise ValueError("this node has no learning topology")
        self.graph_params = spm.GraphParams.from_dict(topology)

    def load_nodes_from_node_params(self):
        """根据节点类型创建终端或路径验证路由器，构建节点列表和名称索引。

        内部协作：
            `learning.models.resolver.resolve_sim_node_type`
            `learning.models.resolver.resolve_sim_node_name`
            `learning.models.sim_path_validation_router.SimPathValidationRouter`
        """
        for node_param in self.graph_params.nodes:
            if type(node_param.index) is not int or node_param.index < 1 or any(node.id == node_param.index for node in self.sim_abstract_nodes):
                raise ValueError("invalid or duplicate node ID")
            # 假设这些 resolve 方法已被移植
            node_type = rm.resolve_sim_node_type(node_param.type)
            node_name = rm.resolve_sim_node_name(node_param)

            if node_type == tm.SimNetworkNodeType.PATH_VALIDATION_ROUTER:
                actual_node = spvrm.SimPathValidationRouter(node_name, node_param.index)
                sim_abstract_node = sanm.SimAbstractNode(node_type, actual_node, id_generator=node_param.index)
            elif node_type == tm.SimNetworkNodeType.END_HOST:
                actual_node = sehm.SimEndHost(node_name, node_param.index)
                sim_abstract_node = sanm.SimAbstractNode(node_type, actual_node, id_generator=node_param.index)
            else:
                print(f"unsupported node type: {node_type}", flush=True)
                raise ValueError(f"unsupported node type: {node_type}")

            # 统一添加到列表、映射和网络图中
            self.sim_abstract_nodes.append(sim_abstract_node)
            self.sim_abstract_nodes_mapping[actual_node.node_name] = sim_abstract_node
            # networkx 可以直接将对象作为节点存入图中
            self.real_graph.add_node(sim_abstract_node)

    def load_source_and_dest(self):
        """解析配置中的源、目的节点，并校验它们可作为学习路径端点。"""
        if self.graph_params.source_dest_params is None:
            raise ValueError("missing source_dest_params")
        source_name = self.graph_params.source_dest_params.source
        dest_name = self.graph_params.source_dest_params.destination

        self.source_node = self.sim_abstract_nodes_mapping.get(source_name)
        if not self.source_node:
            raise ValueError(f"load source failed: {source_name} not found")

        self.destination_node = self.sim_abstract_nodes_mapping.get(dest_name)
        if not self.destination_node:
            raise ValueError(f"load destination failed: {dest_name} not found")
        if self.source_node is self.destination_node or any(node.type != tm.SimNetworkNodeType.END_HOST for node in (self.source_node, self.destination_node)):
            raise ValueError("source and destination must be distinct EndHost nodes")

    def load_edges(self):
        """构造真实有向边与故障参数，登记边索引并加入底层有向图。"""
        self._flow_index = None
        self.sampling_path_probabilities = ()
        self.sampling_distribution = None
        for param in self.graph_params.edges:
            if not param.edge_id or param.edge_id in self.edge_mapping:
                raise ValueError("missing or duplicate edge_id")
            source = self.sim_abstract_nodes_mapping.get(rm.resolve_sim_node_name(param.source_node))
            target = self.sim_abstract_nodes_mapping.get(rm.resolve_sim_node_name(param.target_node))
            if source is None or target is None or source is target:
                raise ValueError("invalid edge endpoints")
            fault = param.fault
            if not isinstance(fault, dict) or any(type(fault.get(k)) is not int or not 0 <= fault[k] <= 1000000 for k in ("drop_ppm", "corrupt_ppm")):
                raise ValueError("invalid directed edge fault probabilities")
            edge = sdlm.SimEdge(param.edge_id, source, target, fault)
            self.edges.append(edge)
            self.edge_mapping[param.edge_id] = edge
            # 该图仅表示节点连通性；平行边保存在 edges 中，始终按 edge_id 枚举。
            self.real_graph.add_edge(source, target)

    def load_link_identifiers(self):
        """加载学习接口及链路标识映射，供候选路径生成内核路由信息。"""
        self.all_lir_interfaces, self.all_lir_interfaces_mapping = ilm.load_all_interfaces(self.node_config)

    def calculate_available_paths(self):
        """委托 direct_paths 构造候选真实路径及适用的流约束模型。"""
        from learning.models.direct_paths import calculate_direct_paths
        calculate_direct_paths(self)

    def topology_sort(self):
        """为需要 DAG 投影的模型构造节点拓扑顺序；显式候选路径模型采用其支持的处理方式。"""
        if self.graph_params.path_model == "simple_paths_v1":
            return  # 显式候选路径投影不使用节点拓扑排序。
        topo_generator = nx.topological_sort(self.real_graph)
        topo_order = list(topo_generator)
        final_order = []
        for node in topo_order:
            if isinstance(node, sanm.SimAbstractNode):
                if (node.type == tm.SimNetworkNodeType.PATH_VALIDATION_ROUTER) or (
                        node.type == tm.SimNetworkNodeType.END_HOST):
                    final_order.append(node)
            else:
                raise ValueError("unsupported node type")
        self.topology_order = final_order
