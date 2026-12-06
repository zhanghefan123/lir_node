"""将节点字符串配置转换为运行时可用的参数视图。

调用关系：
    导入模块时创建 env_loader；依赖 config.node 校验，供启动、路由和学习流程读取。
"""
import os
from common import types as tm
from config.node import load_node_config, mab_topology_dimensions
from config.capabilities import lir_enabled, native_enabled


class NodeRuntime:
    """完成类型转换和能力校验的节点运行参数视图。"""
    CONFIG_FIELDS = {
        "LISTEN_PORT": "listen_port",
        "ENABLE_FRR": "enable_frr",
        "CONTAINER_NAME": "container_name",

        "BF_EFFECTIVE_BITS": "bf_effective_bits",
        "PVF_EFFECTIVE_BITS": "pvf_effective_bits",
        "HASH_SEED": "hash_seed",
        "NUMBER_OF_HASH_FUNCTIONS": "number_of_hash_functions",

        "ROUTING_TABLE_TYPE": "routing_table_type",

        "NODE_ID": "node_id",
        "GRAPH_NODE_ID": "graph_node_id",

        "LIR_SINGLE_TIME_ENCODING_COUNT": "lir_single_time_encoding_count",

        "ENABLE_SRV6": "enable_srv6",
        "ENABLE_SEC_PATH_MAB": "enable_sec_path_mab",

        "SELIR_TYPE": "selir_type",
        "EPIC_TYPE": "epic_type",
        "SEC_PATH_MAB_TYPE": "sec_path_mab_type",

        "EXPERIMENT_TYPE": "experiment_type",
    }

    # 需要转换成 int 的字段
    INTEGER_FIELDS = {
        "BF_EFFECTIVE_BITS",
        "PVF_EFFECTIVE_BITS",
        "HASH_SEED",
        "NUMBER_OF_HASH_FUNCTIONS",

        "ROUTING_TABLE_TYPE",

        "NODE_ID",
        "GRAPH_NODE_ID",

        "LIR_SINGLE_TIME_ENCODING_COUNT",

        "SELIR_TYPE",
        "EPIC_TYPE",
        "SEC_PATH_MAB_TYPE",

        "EXPERIMENT_TYPE",
    }

    def __init__(self):
        """读取节点配置，转换数值与能力开关，并校验已启用协议和 MAB 策略的组合。

        内部协作：
            `config.node.load_node_config`
            `config.capabilities.lir_enabled`
            `config.capabilities.native_enabled`
        """
        self.node_config = load_node_config()
        parameters = self.node_config["node"]
        if parameters.get("router_type", "2") != "2":
            raise ValueError("router roles were removed; regenerate node_config.json")
        if any(int(parameters.get(key, "0")) != 0 for key in ("corrupt_ratio_start", "corrupt_ratio_end", "corrupt_special_packet_ratio_start", "corrupt_special_packet_ratio_end")):
            raise ValueError("node fault injection was removed; configure edge_fault on interfaces")
        self.node_role = os.getenv("NODE_ROLE", parameters.get("node_role", "router"))
        if self.node_role not in {"router", "satellite", "ground_station", "chainmaker"}:
            raise ValueError(f"unsupported NODE_ROLE: {self.node_role}")
        if parameters.get("node_role") and parameters["node_role"] != self.node_role:
            raise ValueError("NODE_ROLE does not match node configuration")
        # 已有 LiR 配置可能早于独立能力开关，需要兼容未提供开关的情况。
        self.enable_path_validation = parameters.get("enable_path_validation", "true")
        if self.enable_path_validation not in {"true", "false"}:
            raise ValueError("enable_path_validation must be true or false")
        if parameters.get("enable_lir", "true") not in {"true", "false"}:
            raise ValueError("enable_lir must be true or false")
        self.enable_lir = lir_enabled(parameters)
        self.enable_native_protocols = native_enabled(parameters)
        self.lir_dynamic = parameters.get("lir_dynamic", "false") == "true"
        if self.node_role in {"satellite", "ground_station"} and self.enable_native_protocols and not self.lir_dynamic:
            raise ValueError("satellites and ground stations require explicit dynamic LiR capability")
        if self.lir_dynamic and (not self.enable_lir or parameters.get("enable_sec_path_mab") == "true"):
            raise ValueError("dynamic LiR requires LiR enabled and SEC_PATH_MAB disabled")
        if parameters.get("enable_sec_path_mab") == "true" and self.enable_path_validation != "true":
            raise ValueError("SEC_PATH_MAB requires path validation")
        self.number_of_hops, self.number_of_candidate_paths = mab_topology_dimensions(parameters)
        for field, attr in self.CONFIG_FIELDS.items():
            # 未启用 MAB 时不配置策略，也允许完全省略策略参数。
            if attr == "sec_path_mab_type" and parameters.get("enable_sec_path_mab") == "false":
                self.sec_path_mab_type = tm.SecPathMabType.SEC_PATH_MAB_UNSPECIFIED
                continue
            if attr not in parameters:
                raise ValueError(f"missing node parameter: {attr}")
            value = parameters[attr]
            setattr(self, attr, int(value) if field in self.INTEGER_FIELDS else value)
        allowed = {
            "selir_type": {tm.SelirType.SLOW_VERSION, tm.SelirType.FAST_VERSION},
            "epic_type": {tm.EpicType.EPIC_L3_VERSION, tm.EpicType.EPIC_L4_VERSION},
            "sec_path_mab_type": {tm.SecPathMabType.SEC_PATH_MAB_STRATEGY_FIXED_BATCH,
                                  tm.SecPathMabType.SEC_PATH_MAB_STRATEGY_DYNAMIC_BATCH,
                                  tm.SecPathMabType.SEC_PATH_MAB_STRATEGY_PATH_BANDIT},
        }
        for key, values in allowed.items():
            if key in ("selir_type", "epic_type") and self.enable_path_validation != "true":
                continue
            if key == "sec_path_mab_type" and self.enable_sec_path_mab == "false":
                continue
            if getattr(self, key) not in values:
                raise ValueError(f"unsupported {key}: {getattr(self, key)}")

    def print_config(self):
        """按键排序输出当前节点配置，供启动日志定位实际使用的参数。"""
        for key, value in sorted(self.node_config["node"].items()):
            print(f"{key}: {value}", flush=True)


# 保留既有调用名称；它不再从环境变量读取协议参数。
env_loader = NodeRuntime()
