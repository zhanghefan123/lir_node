"""任务多路径配置：stage -> pause -> apply -> commit；发送只能在全网 commit 后启动。"""
import copy
import hashlib
import json
import re
from pathlib import Path

from config.node import load_node_config, validate, set_multipath_override
from network.native.control import _lock, _command
from network.native.setup import prepare_transport

_transaction = None
_retired = set()


def _client():
    from network.kernel import configurator as kcm
    if kcm.kernel_config_loader is None:
        kcm.kernel_config_loader = kcm.KernelConfigurator()
    return kcm.kernel_config_loader


def _validate_tables(cfg, data):
    """只接受当前节点的表，固定接口/节点/BF 参数不由 HTTP 请求覆盖。"""
    protocol = data.get("protocol")
    if protocol not in ("ATLAS", "MULTIPATH_SELIR"):
        raise ValueError("unknown multipath protocol")
    tables = data.get("tables")
    if not isinstance(tables, dict) or set(tables) != {"multipath", "routes"}:
        raise ValueError("invalid multipath tables")
    participants = data.get("participants")
    names = {e["name"] for e in cfg["endpoints"]}
    if not isinstance(participants, list) or not participants or any(not isinstance(n, str) or n not in names for n in participants) or len(set(participants)) != len(participants) or cfg["node"]["container_name"] not in participants:
        raise ValueError("invalid task participant set")
    source, target = data.get("source"), data.get("target")
    if source == target or source not in participants or target not in participants:
        raise ValueError("invalid source/target")
    endpoints = {e["name"]: e["graph_node_id"] for e in cfg["endpoints"]}
    source_id, target_id = endpoints[source], endpoints[target]
    new = copy.deepcopy(cfg)
    new["node"]["multipath_task_nodes"] = json.dumps(participants)
    new["multipath"] = tables["multipath"]
    new["routing"]["multipath"] = tables["routes"]
    new["node"]["multipath_routing_type"] = "1" if protocol == "ATLAS" else "2"
    validate(new)
    mp = new["multipath"]
    if set(mp) != {"path_count", "relationships", "output_links", "source_segments", "intermediate_segments"}:
        raise ValueError("unknown multipath record type")
    if len(mp["path_count"]) != 1 or len(mp["path_count"][0]) != 1:
        raise ValueError("missing path count")
    count = mp["path_count"][0][0]
    if not 1 <= count <= 16:
        raise ValueError("path count must be 1..16")
    local = int(cfg["node"]["graph_node_id"])
    ids = {e["graph_node_id"] for e in cfg["endpoints"]}
    interfaces = {r["target_node_id"]: r for r in cfg["interfaces"]}
    if protocol == "MULTIPATH_SELIR" and cfg["node"].get("selir_type") not in ("1", "2"):
        raise ValueError("unsupported SELiR variant")
    if len(mp["relationships"]) > 16 or len(mp["source_segments"]) + len(mp["intermediate_segments"]) > 255:
        raise ValueError("too many multipath records")
    if (local == source_id) != bool(mp["source_segments"] if protocol == "ATLAS" else new["routing"]["multipath"]):
        raise ValueError("source tables do not match the selected source")
    for row in mp["relationships"]:
        if len(row) < 4 or row[0] != local or row[1] not in interfaces or row[2] != len(row)-3 or any(not 1 <= p <= count for p in row[3:]):
            raise ValueError("invalid local interface/path mapping")
    for row in mp["source_segments"] + mp["intermediate_segments"]:
        if len(row) < 7 or not 1 <= row[0] <= 255 or not 1 <= row[3] <= 255 or row[1] != target_id or not 2 <= row[4] <= 33 or row[4] != len(row)-5 or len(set(row[5:])) != row[4] or any(n not in ids for n in row[5:]):
            raise ValueError("invalid Atlas segment")
    for row in new["routing"]["multipath"]:
        if row["source"] != local or local != source_id or row["destination"] != target_id or not row["node_ids"] or row["node_ids"][0] not in interfaces or row["link_ids"][0] != interfaces[row["node_ids"][0]]["link_id"]:
            raise ValueError("invalid multipath source route")
        if not 1 <= len(row["node_ids"]) <= 32 or row["node_ids"][-1] != target_id or len(set([local] + row["node_ids"])) != len(row["node_ids"])+1 or any(n not in ids for n in row["node_ids"]) or any(not 1 <= n <= 255 for n in row["link_ids"]):
            raise ValueError("invalid route IDs")
    if protocol == "ATLAS" and (new["routing"]["multipath"] or mp["relationships"] or mp["output_links"]):
        raise ValueError("Atlas cannot contain SELiR forwarding records")
    if protocol == "MULTIPATH_SELIR" and (mp["source_segments"] or mp["intermediate_segments"] or mp["output_links"]):
        raise ValueError("task SELiR uses interface/path mappings exclusively")
    if new["routing"]["multipath"] and len(new["routing"]["multipath"]) != count:
        raise ValueError("route count differs from bitmap/DVF count")
    header = data.get("header_bytes")
    if type(header) is not int or header < 62:
        raise ValueError("invalid header size")
    if protocol == "ATLAS" and mp["source_segments"]:
        if header != 62 + sum(6 + 17*r[4] for r in mp["source_segments"]):
            raise ValueError("Atlas header size mismatch")
    if protocol == "MULTIPATH_SELIR":
        if header != 68 + (count+7)//8 + 16*count:
            raise ValueError("SELiR header size mismatch")
        header += (int(cfg["node"]["bf_effective_bits"])+7)//8
    # 内层 MTU 576 + 外层 UDP 8 + native 封装 8；保守检查所有业务出接口。
    for it in cfg["interfaces"]:
        mtu = int(Path("/sys/class/net", it["name"], "mtu").read_text())
        if header + 592 > mtu:
            raise ValueError(f"multipath header {header} + inner/encapsulation 592 exceeds {it['name']} MTU {mtu}; reduce K")
    return new


def _handle(data):
    """控制锁与 native 映射准备共用；失败保持暂停，直到成功回退或重新创建拓扑。"""
    global _transaction
    token, action = data.get("id"), data.get("action")
    if not isinstance(token, str) or not re.fullmatch(r"web-[0-9a-f]{32}", token):
        raise ValueError("invalid multipath task ID")
    with _lock:
        cfg = load_node_config()
        if cfg["node"].get("multipath_on_demand") != "true" or cfg["node"]["routing_table_type"] != "3":
            raise ValueError("node does not support on-demand multipath")
        configurator = _client()
        if "multipath_tasks=1" not in _command(configurator.netlink_client, "status").split():
            raise ValueError("update pvm.ko: task multipath reconfiguration is unavailable")
        if action == "abort":
            _retired.add(token)  # 撤销先于迟到的 stage/apply 请求生效。
            if _transaction is not None and _transaction["id"] == token:
                tx = _transaction
                if tx["phase"] != "staged":
                    _command(configurator.netlink_client, "multipath-pause")
                    prepare_transport(configurator, tx["old"], 576)
                    set_multipath_override(tx["old"])
                    _command(configurator.netlink_client, "multipath-resume")
                _transaction = None
            return {"id": token, "phase": "aborted"}
        if token in _retired:
            raise ValueError("multipath task was retired")
        if action == "stage":
            fingerprint = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
            if _transaction is not None and _transaction["id"] == token:
                if fingerprint != _transaction["fingerprint"]:
                    raise ValueError("task ID reused with different tables")
                return {"id": token, "phase": _transaction["phase"]}
            if _transaction is not None and _transaction["phase"] != "committed":
                raise ValueError("previous multipath transaction needs recovery")
            # 先完整校验，成功后才替换事务记录。
            new = _validate_tables(cfg, data)
            if _transaction is not None:
                _retired.add(_transaction["id"])
            _transaction = {"id": token, "phase": "staged", "old": cfg, "new": new, "fingerprint": fingerprint}
        else:
            if _transaction is None or _transaction["id"] != token:
                raise ValueError("multipath stage is missing")
            tx = _transaction
            if action == "pause" and tx["phase"] == "staged":
                # 先标记尝试，超时/异常回退仍会恢复旧配置。
                tx["phase"] = "pausing"
                _command(configurator.netlink_client, "multipath-pause")
                tx["phase"] = "paused"
            elif action == "apply" and tx["phase"] == "paused":
                tx["phase"] = "applying"
                prepare_transport(configurator, tx["new"], 576)
                tx["phase"] = "applied"
            elif action == "commit" and tx["phase"] == "applied":
                set_multipath_override(tx["new"])
                _command(configurator.netlink_client, "multipath-resume")
                tx["phase"] = "committed"
            else:
                raise ValueError(f"invalid multipath transition: {tx['phase']} -> {action}")
        return {"id": token, "phase": _transaction["phase"],
                "dimensions": ":".join(cfg["node"][key] for key in ("bf_effective_bits", "number_of_hash_functions", "hash_seed", "pvf_effective_bits", "selir_type"))}


def require_ready():
    if _transaction is None or _transaction["phase"] != "committed":
        raise ValueError("multipath task tables are not committed")


def handle(data):
    try:
        return _handle(data)
    except Exception as exc:
        raise ValueError(f"multipath task {data.get('action')}: {exc}") from exc
