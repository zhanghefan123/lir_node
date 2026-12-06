"""将同步 HTTP 收发请求转换为流量参数对象。

调用关系：
    api.http.traffic_routes → 本模块 → traffic.dispatch；可选 task 使收发器接入统一取消机制。
"""
from traffic.models.client import ClientDetailedInfo
from traffic.models.server import ServerDetailedInfo
from traffic import dispatch
from common import types as tmm


def start_client_core(data, task=None):
    """构造并补齐客户端参数，校验持续发送时长后委托统一发送分派器。

    内部协作：
        `traffic.models.client.ClientDetailedInfo`
        `common.types.NetworkLayer.turn_str_into_type`
        `common.types.TransmissionType.turn_str_into_type`
    """
    client_detailed_info = ClientDetailedInfo()
    client_detailed_info.destination_port = data["destination_port"]
    client_detailed_info.processes = data["processes"]
    client_detailed_info.buffer_size = data["buffer_size"]
    client_detailed_info.message_size = data["message_size"]
    client_detailed_info.batch_size = data["batch_size"]
    client_detailed_info.interval = data["interval"]
    client_detailed_info.duration_seconds = data.get("duration_seconds", -1)
    client_detailed_info.content = data["content"]
    client_detailed_info.destinations = data["destinations"]
    client_detailed_info.selected_network_layer = tmm.NetworkLayer.turn_str_into_type(data["selected_network_layer"])
    client_detailed_info.transmission_pattern = tmm.TransmissionType.turn_str_into_type(data["transmission_pattern"])
    client_detailed_info.transport_protocol = dispatch.protocol(data.get("transport_protocol", "UDP"))
    client_detailed_info.native_transport = dispatch.native(data.get("native_transport", True))
    if type(client_detailed_info.native_transport) is not bool:
        raise ValueError("native_transport must be a boolean")
    client_detailed_info.native_mtu = data.get("native_mtu", 576)
    client_detailed_info.timeout_seconds = data.get("timeout_seconds", 60)
    client_detailed_info.experiment_name = data.get("experiment_name", "")
    client_detailed_info.srv6_link_mtu = data.get("srv6_link_mtu", 1500)
    client_detailed_info.srv6_max_segments = data.get("srv6_max_segments", 0)
    client_detailed_info.source_ipv6 = data.get("source_ipv6", "")
    client_detailed_info.traffic_task = task
    client_detailed_info.opt_feedback = data.get("opt_feedback", False)
    client_detailed_info.feedback_drain_seconds = data.get("feedback_drain_seconds", 10)

    if (client_detailed_info.transmission_pattern == tmm.TransmissionType.DURATION
            and client_detailed_info.duration_seconds <= 0):
        raise ValueError("duration_seconds must be positive for duration transmission")

    return dispatch.start_client(client_detailed_info)


def start_server_core(data, task=None):
    """构造并补齐服务端参数，将接口、实验名和任务上下文交给接收分派器。

    内部协作：
        `traffic.models.server.ServerDetailedInfo`
        `common.types.IpVersion.turn_str_into_type`
        `common.types.NetworkLayer.turn_str_into_type`
    """
    server_detailed_info = ServerDetailedInfo()
    server_detailed_info.selected_number_of_processes = data["processes"]
    server_detailed_info.selected_listen_port = data["listen_port"]
    server_detailed_info.simulation_index = data["simulation_index"]
    server_detailed_info.number_of_destinations = data["number_of_destinations"]
    server_detailed_info.selected_interface_name = data["interface"]
    server_detailed_info.selected_experiment_name = data["experiment_name"]
    server_detailed_info.selected_ip_version = tmm.IpVersion.turn_str_into_type(data["ip_version"])
    server_detailed_info.selected_network_layer = tmm.NetworkLayer.turn_str_into_type(data["selected_network_layer"])
    server_detailed_info.selected_server_type = tmm.ServerType.turn_str_into_type(data["server_type"])
    server_detailed_info.transport_protocol = dispatch.protocol(data.get("transport_protocol", "UDP"))
    server_detailed_info.native_transport = dispatch.native(data.get("native_transport", True))
    if type(server_detailed_info.native_transport) is not bool:
        raise ValueError("native_transport must be a boolean")
    server_detailed_info.native_mtu = data.get("native_mtu", 576)
    server_detailed_info.timeout_seconds = data.get("timeout_seconds", 60)
    server_detailed_info.source_node = data.get("source_node", "")
    server_detailed_info.destinations = data.get("destinations")
    server_detailed_info.srv6_link_mtu = data.get("srv6_link_mtu", 1500)
    server_detailed_info.srv6_max_segments = data.get("srv6_max_segments", 0)
    server_detailed_info.duration_seconds = data.get("duration_seconds", 10)
    server_detailed_info.buffer_size = data.get("buffer_size", 1024)
    server_detailed_info.interval = data.get("interval", 0)
    server_detailed_info.traffic_task = task
    server_detailed_info.opt_feedback = data.get("opt_feedback", False)
    server_detailed_info.feedback_drain_seconds = data.get("feedback_drain_seconds", 10)

    print(f"selected experiment name: {data['experiment_name']}", flush=True)

    return dispatch.start_server(server_detailed_info)
