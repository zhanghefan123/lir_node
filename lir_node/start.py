"""节点进程与流量命令行的统一入口。

调用关系：
    容器参数 → bootstrap.node.main；其他参数 → api.cli.commands.run。
"""
import sys


def main():
    """根据命令行参数选择节点启动流程或客户端、服务端命令。"""
    if sys.argv[1:] == ["container"]:
        from bootstrap.node import main as start_node
        start_node()
    else:
        from api.cli.commands import run
        result = run(sys.argv[1:])
        if result is not None:
            print(result, flush=True)


if __name__ == "__main__":
    main()
