"""根据真实拓扑生成并校验候选源到目的路径。

调用关系：
    SimGraph.calculate_available_paths → calculate_direct_paths → SimPath；根据路径结构选择 CandidateFlow 或 PaddedFlow。
"""

from common.mab_limits import MAX_SAMPLE_NODES
import networkx as nx
from config.node import mab_topology_dimensions
from learning.models.sim_path import SimPath
from learning.models import types as tm


def calculate_direct_paths(graph):
    """读取显式候选路径或枚举简单路径，填充节点、真实边和接口，并建立适用的投影模型。

    内部协作：
        `config.node.mab_topology_dimensions`
        `learning.models.sim_path.SimPath`
        `learning.models.candidate_flow.CandidateFlow`
    """
    graph._flow_index = None
    graph.sampling_path_probabilities = ()
    graph.sampling_distribution = None
    explicit = graph.graph_params.path_model == "simple_paths_v1"
    if graph.graph_params.path_model not in ("", "simple_paths_v1"):
        raise ValueError("unsupported MAB candidate model; update the node image")
    if not explicit and graph.graph_params.candidate_paths:
        raise ValueError("candidate_paths requires simple_paths_v1")
    if not explicit and not nx.is_directed_acyclic_graph(graph.real_graph):
        raise ValueError("MAB requires a DAG")
    interfaces = {}
    for row in graph.node_config["learning"]["interfaces"]:
        identity = row.get("edge_id")
        if identity:
            if identity in interfaces:
                raise ValueError(f"duplicate interface edge_id {identity}")
            interfaces[identity] = row
    by_link_id = {interface.link_identifier: interface for interface in graph.all_lir_interfaces}
    outgoing = {node: [] for node in graph.sim_abstract_nodes}
    for edge in graph.edges:
        row = interfaces.get(edge.description)
        if row is None or row["source_node_id"] != edge.source.id or row["target_node_id"] != edge.target.id:
            raise ValueError(f"missing or mismatched outgoing interface for {edge.description}")
        if not 1 <= row["link_id"] <= 255:
            raise ValueError("MAB wire link_id must fit in 8 bits")
        expected = {"drop_ppm": edge.drop_ppm, "corrupt_ppm": edge.corrupt_ratio_start}
        if row.get("edge_fault") != expected:
            raise ValueError(f"learning and installed fault configuration differ for {edge.description}")
        edge.output_interface = by_link_id[row["link_id"]]
        outgoing[edge.source].append(edge)
    for edges in outgoing.values():
        edges.sort(key=lambda edge: edge.description)

    paths = []
    # 常驻 ChainMaker 的每个目标有独立图，不能拿命名空间默认图的维度校验所有目标。
    if graph.node_config["node"].get("chainmaker_mab_mode") == "all_peers":
        expected_hops, expected_paths = MAX_SAMPLE_NODES, None
    else:
        expected_hops, expected_paths = mab_topology_dimensions(graph.node_config["node"])

    def add_path(edges):
        """校验一条边序列可构成合法真实路径，分配路径编号并加入候选集合。

        内部协作：
            `learning.models.sim_path.SimPath`
        """
        if not edges or len(edges) > expected_hops:
            raise ValueError("MAB path must have 1..configured maximum real hops")
        if any(edge.target.type != tm.SimNetworkNodeType.PATH_VALIDATION_ROUTER for edge in edges[:-1]):
            raise ValueError("internal direct path nodes must support validation forwarding")
        if len(paths) >= 1124:
            raise ValueError("more than 1124 paths (candidates are never silently truncated)")
        path = SimPath()
        path.node_list = [graph.source_node] + [edge.target for edge in edges]
        path.interfaces = [edge.output_interface for edge in edges]
        path.edges = list(edges)
        path.edge_mapping = {edge.description: edge for edge in edges}
        path.pv_routers = [node.actual_node for node in path.node_list[1:-1]]
        path.edge_path_description = "->".join(edge.description for edge in edges)
        path.description = f"candidate-{len(paths) + 1}" if explicit else path.edge_path_description
        path.calculate_score()
        paths.append(path)

    if explicit:
        candidates = graph.graph_params.candidate_paths
        if not isinstance(candidates, list) or not 1 <= len(candidates) <= 1124:
            raise ValueError("simple_paths_v1 requires 1..1124 explicit candidates")
        seen_paths = set()
        for identities in candidates:
            if (not isinstance(identities, list) or not 1 <= len(identities) <= MAX_SAMPLE_NODES
                    or any(not isinstance(identity, str) for identity in identities)):
                raise ValueError("invalid candidate edge sequence")
            key = tuple(identities)
            if key in seen_paths:
                raise ValueError("duplicate candidate path")
            seen_paths.add(key)
            current, visited, edges = graph.source_node, {graph.source_node}, []
            for identity in identities:
                edge = graph.edge_mapping.get(identity)
                if (edge is None or edge.source is not current or edge.target in visited
                        or current is graph.destination_node):
                    raise ValueError(f"candidate is not a simple connected path: {identities}")
                edges.append(edge)
                current = edge.target
                visited.add(current)
            if current is not graph.destination_node:
                raise ValueError("candidate does not end at the configured destination")
            add_path(edges)
    else:
        def visit(node, edges):
            """深度优先枚举源到目的的简单路径，使用已访问节点集合避免环内重复遍历。"""
            if len(edges) > expected_hops:
                raise ValueError("direct path exceeds the configured hop count")
            if node is graph.destination_node:
                add_path(edges)
                return
            for edge in outgoing[node]:
                visit(edge.target, edges + [edge])
        visit(graph.source_node, [])
    if not paths:
        raise ValueError("source cannot reach destination")
    if expected_paths is not None and len(paths) != expected_paths:
        raise ValueError("direct path count differs from the kernel topology configuration")
    if expected_paths is not None and max(len(path.edges) for path in paths) != expected_hops:
        raise ValueError("maximum real path length differs from the topology configuration")
    used = {edge.description for path in paths for edge in path.edges}
    if used != set(graph.edge_mapping):
        raise ValueError("every directed edge must belong to a source-destination path")
    # 新模式保留后端候选顺序；旧实验保留按初始 score 排序的约定。
    graph.available_paths = paths if explicit else sorted(paths, key=lambda path: (path.score, path.description))
    for index, path in enumerate(graph.available_paths, 1):
        path.path_id = index
    # 学习投影与内核变长路由能力分别选择，真实路径不包含任何虚拟边。
    graph.variable_hops = len({len(path.edges) for path in paths}) > 1
    if explicit:
        from learning.models.candidate_flow import CandidateFlow
        graph.candidate_flow = CandidateFlow(graph)
    else:
        from learning.models.padded_flow import PaddedFlow
        graph.padded_flow = PaddedFlow(graph) if graph.variable_hops else None
