"""编排节点启动顺序，并选择完整或轻量 HTTP 服务。

调用关系：
    start.main → main → Starter.main_logic → FRR、接口检查、内核与 SRv6 配置 → HTTP 服务。
"""
from config.runtime import env_loader
from network import frr as fmm
from bootstrap import shutdown as exit_signal_listener
from bootstrap import network_ready
from network import srv6 as smm
from config import runtime as elm


class Starter:
    """节点启动流程的编排器，具体组件状态由各模块持有。"""
    def __init__(self):
        """创建启动流程对象；运行状态由各业务模块持有。"""
        pass

    @exit_signal_listener.signal_decorator
    def main_logic(self):
        """依次初始化路由、接口和按需启用的协议组件，最后阻塞运行 HTTP 服务。

        内部协作：
            `network.frr.start_frr`
            `bootstrap.network_ready.wait_for_network_ready`
            `network.kernel.configurator.load_kernel_configuration`
        """
        elm.env_loader.print_config()  # 进行 config 的打印
        network_ready.wait_for_network_ready(env_loader.node_config)
        fmm.start_frr()  # 启动 frr
        if env_loader.enable_native_protocols:
            from network.kernel import configurator as kcm
            kcm.load_kernel_configuration()
        if "true" == env_loader.enable_srv6:
            srv6_routes = smm.read_srv6_routes()  # 进行 srv6 routes 的读取 (放在 load_lir_configuration 之后)
            smm.insert_srv6_routes(srv6_routes)  # 进行 srv6 routes 的插入 (放在 load_lir_configuration 之后)
        network_ready.mark_initialized(env_loader.node_config)
        if env_loader.enable_native_protocols:
            from api.http import server as hsm
            hsm.start_flask_http_service()
        else:
            from api.http.standalone import main
            main()


def main():
    """创建启动器并执行带退出信号处理的节点启动流程。"""
    Starter().main_logic()
