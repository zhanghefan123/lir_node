"""动态 LiR 准入的离线单元测试，不启动容器或加载内核模块。"""
import unittest
from unittest.mock import patch

from config.traffic import unicast_capabilities
from network import lir_dynamic
from network.native.setup import validate_lease


def config():
    return {"node": {"container_name": "GroundStation-1", "lir_dynamic": "true", "enable_lir": "true",
                     "enable_path_validation": "true", "routing_table_type": "2", "selir_type": "1", "epic_type": "1"},
            "endpoints": [{"name": "GroundStation-1", "graph_node_id": 1, "ipv4": "198.19.0.1"},
                          {"name": "GroundStation-2", "graph_node_id": 2, "ipv4": "198.19.0.2"}]}


class DynamicLiRTest(unittest.TestCase):
    def test_dynamic_mode_does_not_advertise_other_path_protocols(self):
        cfg = config()
        self.assertEqual(unicast_capabilities(cfg)["networks"], ["LIR"])
        cfg["node"]["enable_lir"] = "false"
        self.assertNotIn("LIR", unicast_capabilities(cfg)["networks"])

    def test_old_kernel_is_rejected_before_mapping_changes(self):
        with patch.object(lir_dynamic, "load_node_config", return_value=config()), \
                patch.object(lir_dynamic, "_command", return_value="enabled=1 leases=1") as command:
            with self.assertRaisesRegex(ValueError, "pvm.ko"):
                lir_dynamic.prepare(576, require_leases=True)
            command.assert_called_once_with("status")

    def test_new_kernel_supports_server_preparation_without_changing_routes(self):
        with patch.object(lir_dynamic, "load_node_config", return_value=config()), \
                patch.object(lir_dynamic, "_command", return_value="enabled=1 leases=1 dynamic_lir_leases=1") as command:
            self.assertTrue(lir_dynamic.prepare(576, require_leases=True)["mapping_leases"])
            command.assert_called_once_with("status")

    def test_leases_reject_invalid_tokens_ports_and_boolean_protocols(self):
        lease = {"token": "a" * 32, "transport": 6, "port": 25000, "ports": 1, "reverse": True}
        validate_lease(lease)
        for change in ({"token": "0" * 32}, {"token": "bad token"}, {"transport": True},
                       {"port": 65535, "ports": 2}, {"reverse": 1}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                validate_lease({**lease, **change})
