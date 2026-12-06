"""启动无需 native 内核初始化的轻量流量 HTTP 服务。

调用关系：
    委托 api.http.standalone.main；流量实现位于 traffic 包。
"""
from api.http.standalone import main

if __name__ == "__main__":
    main()
