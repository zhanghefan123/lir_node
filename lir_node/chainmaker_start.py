"""ChainMaker 监督进程的命令入口。

调用关系：
    将退出码交给 integrations.chainmaker.supervisor.main 管理。
"""
import sys
from integrations.chainmaker.supervisor import main

if __name__ == "__main__":
    sys.exit(main())
