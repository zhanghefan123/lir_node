"""集中维护命令行缺省参数的交互式询问。

调用关系：
    commands、native_client 和 traffic.patterns 在缺少参数时调用；函数直接补齐参数对象或返回用户选择。
"""
from PyInquirer import prompt
from api.cli import questions as qm
from common import types as tm
from network.interfaces import get_interface_names


def configure_client(info):
    """询问未指定的网络层协议，并写回客户端参数对象。"""
    info.selected_network_layer = info.selected_network_layer if info.selected_network_layer != -1 else tm.NetworkLayer.turn_str_into_type(
        prompt(qm.QUESTION_FOR_PROTOCOL)["protocol"])


def configure_server(info):
    """补齐接收进程数、端口、协议、接口及组播源节点等服务端参数。"""
    info.selected_network_layer = info.selected_network_layer if info.selected_network_layer != -1 else tm.NetworkLayer.turn_str_into_type(prompt(qm.QUESTION_FOR_PROTOCOL)["protocol"])
    info.selected_number_of_processes = info.selected_number_of_processes if info.selected_number_of_processes != -1 else int(prompt(qm.QUESTION_FOR_NUMBER_OF_RECEIVING_PROCESSES)["processes"])
    info.selected_listen_port = info.selected_listen_port if info.selected_listen_port != -1 else int(prompt(qm.QUESTION_FOR_LISTEN_PORT)["port"])
    info.selected_server_type = info.selected_server_type if info.selected_server_type != -1 else tm.ServerType.turn_str_into_type(prompt(qm.QUESTION_FOR_SERVER_TYPE)["type"])
    if info.selected_network_layer not in (tm.NetworkLayer.IP, tm.NetworkLayer.IPV6, tm.NetworkLayer.SRV6):
        info.selected_interface_name = "pv0"
        info.selected_ip_version = tm.IpVersion.Ipv4
        if info.selected_network_layer in (tm.NetworkLayer.MULTICAST_SELIR, tm.NetworkLayer.MULTICAST_OPT):
            if not info.source_node:
                info.source_node = input("请输入源节点名称（例如 LirNode-1）: ").strip()
            if not info.destinations:
                info.destinations = input("请输入与客户端相同的 branch 和目的节点名称，以空格分隔: ").split()
        return
    question = qm.QUESTION_FOR_INTERFACE_NAME
    question[0]["choices"] = get_interface_names()
    info.selected_interface_name = info.selected_interface_name if info.selected_interface_name != "" else prompt(question)["interface"]
    info.selected_ip_version = info.selected_ip_version if info.selected_ip_version != -1 else tm.IpVersion.turn_str_into_type(prompt(qm.QUESTION_FOR_IP_VERSION)["version"])


def get_info_for_batch():
    """询问单包字节数、批次包数及发包间隔，按此顺序返回三元组。"""
    message_size = int(prompt(qm.QUESTION_FOR_MESSAGE_SIZE)["count"])
    batch_size = int(prompt(qm.QUESTION_FOR_BATCH_SIZE)["count"])
    interval = float(prompt(qm.QUESTION_FOR_SEND_INTERVAL)["interval"])
    return message_size, batch_size, interval


def get_info_for_duration():
    """询问持续发送时长，返回以秒为单位的浮点数。"""
    return float(prompt(qm.QUESTION_FOR_DURATION_SECONDS)["seconds"])


def get_info_for_buffer():
    """询问单次发送缓冲区大小，返回字节数。"""
    buffer_size = int(prompt(qm.QUESTION_FOR_BUFFER_SIZE)["count"])
    return buffer_size
