"""创建各组 Flask 路由共用的唯一应用对象。

调用关系：
    server 在启动时导入路由模块；各模块将处理函数注册到 flask_instance。
"""
from flask import Flask

flask_instance = Flask(__name__)
