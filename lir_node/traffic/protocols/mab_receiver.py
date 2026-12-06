"""为 SEC_PATH_MAB 实验提供可取消的普通业务接收端。

调用关系：
    traffic.service 或 manual.run → info/run → native UDP 服务端；接收端本身不更新学习模型。
"""
from config.validation import validate_name as runtime_validate_name, validate_limits as runtime_validate_limits
from config.validation import validate_mtu as runtime_validate_mtu
from traffic.results import write_result as runtime_write_result
import math
from types import SimpleNamespace

from traffic import readiness as runtime
from common import types as tm


def info(data, task):
    """确认 MAB 接收能力并校验接收参数，返回绑定任务的服务端参数对象。

    内部协作：
        `config.capabilities.require_native_protocol`
        `config.validation.validate_limits`
        `config.validation.validate_mtu`
    """
    from config.node import load_node_config
    from config.capabilities import require_native_protocol
    require_native_protocol(load_node_config()["node"], tm.NetworkLayer.SEC_PATH_MAB)
    if data.get("role") != "server":
        raise ValueError("MAB traffic jobs only support the receiver; use startOsmd for sending")
    protocol = data.get("transport_protocol", "UDP")
    if not isinstance(protocol, str) or protocol.upper() != "UDP":
        raise ValueError("MAB regret and throughput experiments support UDP only")
    if data.get("native_transport", True) is not True or data.get("ip_version", "Ipv4") != "Ipv4":
        raise ValueError("MAB receiver requires native IPv4 transport")
    port, timeout = data.get("listen_port"), data.get("timeout_seconds", 60)
    mtu = data.get("native_mtu", 576)
    duration = data.get("duration_seconds")
    if type(data.get("measurement_window_required", False)) is not bool:
        raise ValueError("measurement_window_required must be boolean")
    runtime_validate_limits(1, port, timeout)
    runtime_validate_mtu(mtu)
    expected_payload_size = data.get("expected_payload_size")
    if expected_payload_size is not None and (type(expected_payload_size) is not int or
                                             not 1 <= expected_payload_size <= mtu - 28):
        raise ValueError("expected_payload_size must fit native_mtu - 28")
    runtime_validate_name(data["experiment_name"])
    if not isinstance(duration, (int, float)) or not math.isfinite(duration) or not 0 < duration <= 120:
        raise ValueError("MAB measurement duration must be in (0, 120] seconds")
    return SimpleNamespace(
        selected_network_layer=tm.NetworkLayer.SEC_PATH_MAB,
        selected_ip_version=tm.IpVersion.Ipv4, selected_number_of_processes=1,
        selected_listen_port=port, selected_experiment_name=data["experiment_name"],
        transport_protocol=protocol.upper(), native_mtu=mtu, timeout_seconds=timeout,
        expected_payload_size=expected_payload_size,
        duration_seconds=duration, traffic_task=task,
        allow_empty_result=True,
        persist_result=data.get("persist_result", True),
        measurement_window_required=data.get("measurement_window_required", False),
    )


def run(data, task):
    """运行 MAB 接收器，为结果补充协议标识并按配置持久化报告。

    内部协作：
        `traffic.protocols.mab_receiver.info`
        `traffic.results.write_result`
    """
    from traffic.transports.udp import native_udp
    value = info(data, task)
    result = native_udp.start_server(value)
    # 分母采用整个配置的实验时长，避免低成功率时只测首末包间隔而高估吞吐量。
    result["active_receive_seconds"] = result["elapsed_seconds"]
    result["active_receive_goodput_mbit_s"] = result["goodput_mbit_s"]
    result["elapsed_seconds"] = value.duration_seconds
    result["total_receive_goodput_mbit_s"] = result["received_payload_bytes"] * 8 / value.duration_seconds / 1e6
    if value.measurement_window_required:
        if task.measurement_window is None:
            raise RuntimeError("throughput receiver measurement window was not armed")
        result["measurement_window"] = "synchronized [start,end); userspace recv completion; excludes pre-window and drain arrivals"
        result["measurement_start_unix_ms"] = task.measurement_start_unix_ms
        result["goodput_mbit_s"] = result["measurement_received_payload_bytes"] * 8 / value.duration_seconds / 1e6
        result["measurement_received_pps"] = result["measurement_received_datagrams"] / value.duration_seconds
    else:
        result["measurement_window"] = "configured experiment duration; numerator includes configured drain arrivals"
        result["goodput_mbit_s"] = result["total_receive_goodput_mbit_s"]
    result["received_messages"] = result.get("received_datagrams")
    result["message_count_unit"] = "UDP datagram"
    result["message_count_note"] = "application-delivered datagrams; excludes MAB feedback and headers"
    result["network_layer"] = "SEC_PATH_MAB"
    result["experiment_name"] = data["experiment_name"]
    from network.native.control import mab_ack_diagnostics
    result["ack_diagnostics"] = mab_ack_diagnostics()
    if value.persist_result:
        runtime_write_result(data["experiment_name"], "receiver_summary", result)
    return result
