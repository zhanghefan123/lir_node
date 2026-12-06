"""注册 ChainMaker 的学习控制和 P2P 就绪查询接口。

调用关系：
    路由委托 integrations.chainmaker.learning 和 p2p；学习控制通过线程池调用。
"""
from flask import request
from api.http import responses as jrm
from gevent import get_hub
from config import runtime as elm
from api.http.application import flask_instance

@flask_instance.route("/startChainmakerMAB", methods=["POST"])
@flask_instance.route("/activateChainmakerMAB", methods=["POST"])
@flask_instance.route("/stopChainmakerMAB", methods=["POST"])
@flask_instance.route("/releaseChainmakerMAB", methods=["POST"])
@flask_instance.route("/chainmakerMABStatus", methods=["POST"])
def chainmaker_mab_api():
    """按请求路径启动、激活、停止、释放或查询 ChainMaker 学习控制器。"""
    from integrations.chainmaker.learning import handle
    try:
        target = (request.get_json(silent=True) or {}).get("target") if request.path == "/chainmakerMABStatus" else None
        result = get_hub().threadpool.apply(handle, (request.path, target))
        return jrm.get_json_response_from_map({"status": "success", "result": result}, 200)
    except Exception as exc:
        return jrm.get_json_response_from_map({"status": "error", "message": str(exc)}, 400)


@flask_instance.route("/chainmakerP2PStatus", methods=["POST"])
def chainmaker_p2p_status():
    """读取 P2P 监督状态，并在 MAB 承载模式下合并学习状态与错误信息。"""
    from integrations.chainmaker.p2p import read_status
    if elm.env_loader.node_role != "chainmaker":
        return jrm.get_json_response_from_map({"status": "error", "message": "not a ChainMaker node"}, 400)
    result = read_status()
    node = elm.env_loader.node_config["node"]
    if node.get("chainmaker_p2p") == "SEC_PATH_MAB":
        from integrations.chainmaker.learning import handle
        result["learning"] = get_hub().threadpool.apply(handle, ("/chainmakerMABStatus",))
        if result["learning"].get("error"):
            result["ready"], result["error"] = False, result["learning"]["error"]
    return jrm.get_json_response_from_map({"status": "success", "result": result}, 200)
