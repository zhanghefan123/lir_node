"""校验 MAB 配置与内核策略编号转换的既有测试用例。

调用关系：
    unittest 显式运行时使用模拟配置和方法 AST；本模块不应作为生产启动入口。
"""
import ast
from pathlib import Path
import runpy
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from common import types as tm
from config import node as node_config


def parameters(enabled="false"):
    """构造用于策略开关测试的最小节点参数字典。"""
    node = dict.fromkeys((
        "listen_port", "bf_effective_bits", "pvf_effective_bits", "hash_seed",
        "number_of_hash_functions", "routing_table_type", "node_id", "graph_node_id",
        "lir_single_time_encoding_count",
        "experiment_type", "corrupt_ratio_bootstrap.node", "corrupt_ratio_end",
        "corrupt_special_packet_ratio_bootstrap.node", "corrupt_special_packet_ratio_end",
    ), "0")
    node.update(
        container_name="LirNode-1", enable_frr="true", enable_srv6="false",
        enable_sec_path_mab=enabled,
        number_of_hops="4", number_of_candidate_paths="2",
        selir_type=str(tm.SelirType.FAST_VERSION),
        epic_type=str(tm.EpicType.EPIC_L3_VERSION),
    )
    return node


def load_runtime(node):
    """替换配置读取函数后加载运行参数模块，隔离文件系统配置依赖。"""
    # 用模拟配置隔离运行参数校验与实际配置文件读取。
    with patch.object(node_config, "load_node_config", return_value={"node": node}):
        return runpy.run_path(str(ROOT / "config/runtime.py"))["env_loader"]


class MabConfigurationTests(unittest.TestCase):
    """MAB 能力开关、策略参数和内核编号转换的配置测试集合。"""
    def test_disabled_strategy_is_optional(self):
        """验证关闭 MAB 时可以省略策略参数。"""
        self.assertEqual(load_runtime(parameters()).sec_path_mab_type, 0)

    def test_disabled_strategy_is_ignored(self):
        """验证关闭 MAB 时忽略无关策略值。"""
        for strategy in ("0", "1", "2", "3", "999", "unused"):
            with self.subTest(strategy=strategy):
                node = parameters()
                node["sec_path_mab_type"] = strategy
                self.assertEqual(load_runtime(node).sec_path_mab_type, 0)

    def test_enabled_requires_strategy(self):
        """验证启用 MAB 时必须提供策略编号。"""
        with self.assertRaisesRegex(ValueError, "missing node parameter: sec_path_mab_type"):
            load_runtime(parameters("true"))

    def test_enabled_rejects_invalid_strategy(self):
        """验证启用 MAB 时拒绝非法策略值。"""
        for strategy in ("0", "999", "unused"):
            with self.subTest(strategy=strategy):
                node = parameters("true")
                node["sec_path_mab_type"] = strategy
                with self.assertRaises(ValueError):
                    load_runtime(node)

    def test_enabled_accepts_all_supported_strategies(self):
        """验证所有支持的 MAB 策略编号均可通过配置校验。"""
        for strategy in (1, 2, 3):
            with self.subTest(strategy=strategy):
                node = parameters("true")
                node["sec_path_mab_type"] = str(strategy)
                self.assertEqual(load_runtime(node).sec_path_mab_type, strategy)

    def test_disabled_does_not_skip_other_protocol_validation(self):
        """验证关闭 MAB 不会跳过其他协议参数校验。"""
        node = parameters()
        node["selir_type"] = "999"
        with self.assertRaisesRegex(ValueError, "unsupported selir_type"):
            load_runtime(node)

    def test_kernel_strategy_is_only_sent_when_enabled(self):
        """提取真实内核配置方法，验证仅启用 MAB 时才下发转换后的策略编号。"""
        # 提取实际方法进行验证，避免导入仅在 Linux 可用的 Netlink 依赖。
        path = ROOT / "network/kernel/mab.py"
        tree = ast.parse(path.read_text(encoding="utf-8"))
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "MabCommands")
        method = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "set_sec_path_mab_type")
        code = compile(ast.Module(body=[method], type_ignores=[]), str(path), "exec")
        for enabled in ("false", "true"):
            with self.subTest(enabled=enabled):
                runtime = SimpleNamespace(enable_sec_path_mab=enabled)
                if enabled == "true":
                    runtime.sec_path_mab_type = 2
                namespace = {"elm": SimpleNamespace(env_loader=runtime), "tm": tm}
                exec(code, namespace)
                client = Mock()
                namespace["set_sec_path_mab_type"](SimpleNamespace(netlink_client=client))
                if enabled == "true":
                    client.send_netlink_data_and_retrieve_string.assert_called_once_with(
                        "1", tm.NetlinkMessageType.CMD_SET_SEC_PATH_MAB_TYPE)
                else:
                    client.send_netlink_data_and_retrieve_string.assert_not_called()


if __name__ == "__main__":
    unittest.main()
