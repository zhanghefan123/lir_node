"""按依赖顺序构造学习图和候选路径。

调用关系：
    lifecycle、manual 或 ChainMaker Peer → initialize → 图参数、节点、边、接口、候选路径和拓扑顺序。
"""
from learning.models import sim_graph as sgm
from learning import context as sem
INIT_GRAPH_FROM_CONFIGURATION_FILE = "InitGraphFromConfigurationFile"


def initialize(sm: sem.Simulator, config=None):
    """执行学习上下文的图初始化步骤，允许调用方提供专用配置快照。"""
    init_graph_from_configuration_file(sm, config)


def init_graph_from_configuration_file(sm: sem.Simulator, config=None):
    """按先节点后边再路径的顺序构造图模型，并登记图初始化已完成。

    内部协作：
        `learning.models.sim_graph.SimGraph`
    """
    # 判断是否已经初始化过 (simulator_init_steps 是一个 set)
    if INIT_GRAPH_FROM_CONFIGURATION_FILE in sm.simulator_init_steps:
        # 假设 simulator_logger 已经定义

        print("already initialized graph from configuration file, skip this step")
        return

    sm.sim_graph = sgm.SimGraph()  # 假设导入了 SimGraph 类

    try:
        # 步骤 1：读取图参数。
        print("step 1: load_graph_params_from_configuration_file", flush=True)
        sm.sim_graph.load_graph_params(config)
    except Exception as e:
        raise RuntimeError(f"init graph from configuration file failed, {e}")

    try:
        # 步骤 2：创建图节点。
        print("step 2: load_nodes_from_node_params start", flush=True)
        sm.sim_graph.load_nodes_from_node_params()
    except Exception as e:
        raise RuntimeError(f"init graph nodes from configuration file failed, {e}")

    try:
        # 步骤 3：确定源节点和目的节点。
        print("step 3: load_source_and_dest", flush=True)
        sm.sim_graph.load_source_and_dest()
    except Exception as e:
        raise RuntimeError(f"load source and destination from configuration file failed, {e}")

    try:
        print("step 4: load_edges", flush=True)
        sm.sim_graph.load_edges()
    except Exception as e:
        raise RuntimeError(f"load edges failed: {e}")

    try:
        # 加载真实接口对应的链路标识。
        print("step 6: load_link_identifiers", flush=True)
        sm.sim_graph.load_link_identifiers()
    except Exception as e:
        raise RuntimeError(f"load link identifiers failed, {e}")

    try:
        # 生成可用的真实候选路径。
        print("step 7: calculate_available_paths", flush=True)
        sm.sim_graph.calculate_available_paths()
    except Exception as e:
        raise RuntimeError(f"calculate all available paths failed, {e}")

    try:
        # step8: 进行拓扑排序
        print("step 8: topology_sort", flush=True)
        sm.sim_graph.topology_sort()
    except Exception as e:
        raise RuntimeError(f"topology sort failed due to: {e}")

    # 标记该步骤已完成
    sm.simulator_init_steps.add(INIT_GRAPH_FROM_CONFIGURATION_FILE)
