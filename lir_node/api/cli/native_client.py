"""为 native UDP 客户端补齐目的节点和交互参数。

调用关系：
    traffic.transports.udp.udp_client → UdpOtherClient.start → native_udp.start_client；TCP 也可复用目的节点选择。
"""
from PyInquirer import prompt
from api.cli import questions as qm
from common import types as tm
from traffic.models import client as cdim

class UdpOtherClient:
    """保存参数并协调 native UDP 交互补齐的客户端适配器。"""
    def __init__(self, client_detailed_info):
        """保存客户端参数对象，供后续交互补齐和 native UDP 发送使用。"""
        self.client_detailed_info = client_detailed_info

    @classmethod
    def get_number_of_processes(cls, number_of_processes: int = -1):
        """返回已指定的进程数；值为 -1 时询问用户。"""
        if -1 == number_of_processes:
            question_for_processes = qm.QUESTION_FOR_NUMBER_OF_PROCESSES
            number_of_processes = int(prompt(question_for_processes)["processes"])
            return number_of_processes
        else:
            return number_of_processes

    @classmethod
    def get_destinations(cls, client_detailed_info: cdim.ClientDetailedInfo):
        """将目的节点名称解析为节点编号列表；单目的场景同时返回其 IPv4 地址。"""
        if client_detailed_info.destinations is None:
            question_for_destination_node = qm.QUESTION_FOR_DESTINATION
            question_for_destination_node[0]["choices"] = client_detailed_info.sorted_name_list
            destination_count = int(prompt(qm.QUESTION_FOR_DESTINATION_COUNT)["count"])
            destinations = []
            destination_name = None
            for index in range(destination_count):
                destination_name = prompt(question_for_destination_node)["destination"]
                destination_id = client_detailed_info.name_to_id_mapping[destination_name]
                destinations.append(destination_id)
            # 当只有一个目的节点的时候 -> 将这个目的节点的 ip 作为目的 ip
            if destination_count == 1:
                destination_address = client_detailed_info.name_to_first_ipv4_mapping[destination_name]
            else:
                destination_address = None

            return destinations, destination_address
        else:
            destinations = []
            destination_name = None
            for index in range(len(client_detailed_info.destinations)):
                destination_name = client_detailed_info.destinations[index]
                destination_id = client_detailed_info.name_to_id_mapping[destination_name]
                destinations.append(destination_id)
            if len(client_detailed_info.destinations) == 1:
                destination_address = client_detailed_info.name_to_first_ipv4_mapping[destination_name]
            else:
                destination_address = None
            return destinations, destination_address

    def start(self):
        """补齐发送参数，将目的节点统一为名称列表后调用 native UDP 发送器。

        内部协作：
            `api.cli.native_client.UdpOtherClient.get_number_of_processes`
            `api.cli.native_client.UdpOtherClient.get_destinations`
            `traffic.transports.udp.native_udp.start_client`
        """
        from traffic.transports.udp.native_udp import start_client
        info = self.client_detailed_info
        info.processes = self.get_number_of_processes(info.processes)
        nodes, _ = self.get_destinations(info)
        reverse = {value: name for name, value in info.name_to_id_mapping.items()}
        info.destinations = [reverse[node] for node in nodes]
        if info.destination_port == -1:
            info.destination_port = int(prompt(qm.QUESTION_FOR_DESTINATION_PORT)["port"])
        if info.transmission_pattern == -1:
            info.transmission_pattern = tm.TransmissionType.turn_str_into_type(prompt(qm.QUESTION_FOR_PACKET_TRANSMISSION_PATTERN)["pattern"])
        if info.transmission_pattern == tm.TransmissionType.DURATION:
            from api.cli import interactive as sender
            if info.buffer_size == -1:
                questions = [dict(row, default="512") for row in qm.QUESTION_FOR_BUFFER_SIZE]
                info.buffer_size = int(prompt(questions)["count"])
            if info.duration_seconds <= 0:
                info.duration_seconds = sender.get_info_for_duration()
        elif info.transmission_pattern == tm.TransmissionType.BATCH and min(info.batch_size, info.message_size, info.interval) < 0:
            from api.cli import interactive as sender
            info.message_size, info.batch_size, info.interval = sender.get_info_for_batch()
        elif info.transmission_pattern == tm.TransmissionType.SINGLE and not info.content:
            info.content = input("请输入内容: ")
        return start_client(info)
