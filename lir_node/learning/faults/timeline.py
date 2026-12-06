"""完整故障计划的校验、内核预加载和统一时钟启动；不创建逐边定时线程。"""

from common.mab_limits import MAX_SAMPLE_NODES
import hashlib
import re
import time

from common import types as tm
from config import runtime as env
from network.kernel import configurator


def _command(text, query=False):
    """串行传输有界计划片段，内核仅在 commit 时发布完整内容。"""
    if len(text.encode("ascii")) >= 4096:
        raise ValueError("fault plan command exceeds kernel limit")
    reply = configurator.kernel_config_loader.netlink_client.send_netlink_data_and_retrieve_string(
        text, tm.NetlinkMessageType.CMD_NATIVE_TRANSPORT)
    if not query and reply != "OK":
        raise RuntimeError(f"fault plan command failed: {reply}")
    return reply


def validate(plan):
    """校验完整边集合、时间顺序、攻击数量和逐跳健康候选，再独立核对内容哈希。"""
    def integer(value, low, high):
        if type(value) is not int or not low <= value <= high:
            raise ValueError("invalid integer in fault plan")
        return value

    if not isinstance(plan, dict) or plan.get("schema_version") != 1:
        raise ValueError("fault plan requires schema_version=1")
    hops = integer(plan.get("hops"), 1, MAX_SAMPLE_NODES)
    candidates = integer(plan.get("candidate_edges_per_hop"), 1, 255)
    duration = integer(plan.get("duration_ms"), 1, 120000)
    attacks = integer(plan.get("attack_count"), 0, hops * (candidates - 1))
    if (candidates ** hops > 1124 or hops != env.env_loader.number_of_hops or
            candidates ** hops != env.env_loader.number_of_candidate_paths):
        raise ValueError("fault plan topology differs or has too many paths")
    rows = plan.get("snapshots")
    if not isinstance(rows, list) or not 1 <= len(rows) <= 4096:
        raise ValueError("fault plan requires 1..4096 complete snapshots")
    canonical = [f"mab-fault-plan-v1 {hops} {candidates} {duration} {attacks}\n"]
    previous = -1
    for index, row in enumerate(rows):
        offset = integer(row.get("offset_ms"), 0, duration - 1)
        if offset <= previous or (index == 0 and offset != 0):
            raise ValueError("fault snapshots must start at zero and strictly increase")
        previous = offset
        canonical.append(f"at {offset}\n")
        edges = row.get("edges")
        if not isinstance(edges, list) or len(edges) != hops * candidates:
            raise ValueError("fault snapshot does not contain every edge")
        counts = [0] * hops
        for i, edge in enumerate(edges):
            hop, option = divmod(i, candidates)
            edge_id = f"mab-{hop + 1}-{option + 1}"
            if edge.get("edge_id") != edge_id or type(edge.get("node_id")) is not int or edge["node_id"] != hop + 1:
                raise ValueError("fault edges must have canonical IDs, owners and order")
            drop = integer(edge.get("drop_ppm"), 0, 1000000)
            corrupt = integer(edge.get("corrupt_ppm"), 0, 1000000)
            attacked = edge.get("attacked")
            if type(attacked) is not bool:
                raise ValueError("fault attacked flag must be boolean")
            counts[hop] += attacked
            canonical.append(f"{edge_id} {hop + 1} {drop} {corrupt} {int(attacked)}\n")
        if any(count >= candidates for count in counts) or sum(counts) not in ({0, attacks} if index == 0 else {attacks}):
            raise ValueError("fault snapshot violates attack count or healthy-edge constraint")
    digest = hashlib.sha256("".join(canonical).encode("ascii")).hexdigest()
    if plan.get("hash") != digest:
        raise ValueError("fault plan hash mismatch")
    return plan


def _oracle_snapshots(simulator, plan):
    """按同一完整故障快照预计算排名，不逐条修改正在使用的学习图。"""
    paths = simulator.sim_graph.available_paths
    if len(paths) != plan["candidate_edges_per_hop"] ** plan["hops"]:
        raise ValueError("source learning graph does not contain every candidate path")
    if len(paths) * len(plan["snapshots"]) > 1000000:
        raise ValueError("fault oracle exceeds one million path-version entries; increase fault interval")
    edge_ids = set(simulator.sim_graph.edge_mapping)
    output = []
    for version, row in enumerate(plan["snapshots"], 1):
        policies = {edge["edge_id"]: edge for edge in row["edges"]}
        if set(policies) != edge_ids:
            raise ValueError("fault plan edges differ from source learning graph")
        scores = {}
        for path in paths:
            # 用整数比较完全相等的理论损失，避免浮点求和误差制造虚假的排名差别。
            scores[path.path_id] = sum(policies[e.description]["drop_ppm"] * 1000000 +
                (1000000 - policies[e.description]["drop_ppm"]) * policies[e.description]["corrupt_ppm"]
                for e in path.edges)
        levels = {value: rank for rank, value in enumerate(sorted(set(scores.values())))}
        ranks = {path: levels[score] for path, score in scores.items()}
        if set(ranks) != set(range(1, len(paths) + 1)) or not ranks:
            raise ValueError("fault oracle has invalid path IDs")
        item = dict(state="prepared", version=version, effective_offset_us=row["offset_ms"] * 1000,
                    plan_hash=plan["hash"], best_path_id=min(path for path, rank in ranks.items() if rank == 0),
                    ranks=ranks, scores={path: score / 1000000 for path, score in scores.items()},
                    faults=[dict(edge_id=e["edge_id"], drop_ppm=e["drop_ppm"],
                                 corrupt_ratio_start=e["corrupt_ppm"], corrupt_ratio_end=e["corrupt_ppm"],
                                 attacked=e["attacked"]) for e in row["edges"]])
        if version == 1:
            item["paths"] = {path.path_id: [e.description for e in path.edges] for path in paths}
        output.append(item)
    return output


def status(run_id):
    """回读内核计划和时钟，同时拒绝 Python 与宿主机单调时间轴存在偏移的部署。"""
    before = time.monotonic_ns() // 1000
    raw = _command(f"fault-plan-status {run_id}", query=True)
    after = time.monotonic_ns() // 1000
    result = dict(part.split("=", 1) for part in raw.split())
    for name in ("rows", "loaded", "sealed", "start_us", "now_us", "real_us"):
        result[name] = int(result[name])
    if not before <= result["now_us"] <= after:
        raise RuntimeError("Python and kernel monotonic clocks differ; time namespaces are not supported")
    result["sealed"] = bool(result["sealed"])
    result["run_id"] = run_id
    return result


def install(simulator, run_id, plan, source):
    """加载本节点全部局部快照；失败保留任务身份，由停止/重置屏障回收。"""
    if re.fullmatch(r"[0-9a-f]{32}", run_id) is None:
        raise ValueError("invalid fault run_id")
    plan = validate(plan)
    existing = getattr(simulator, "fault_plan", None)
    if existing is not None:
        if existing["hash"] != plan["hash"]:
            raise ValueError("cannot replace an installed fault plan")
        return status(run_id)
    oracle = _oracle_snapshots(simulator, plan) if source else None
    local = [i for i, edge in enumerate(plan["snapshots"][0]["edges"]) if edge["node_id"] == env.env_loader.node_id]
    loader = configurator.kernel_config_loader
    ids = [loader.edge_link_id(plan["snapshots"][0]["edges"][i]["edge_id"]) for i in local]
    if len(set(ids)) != len(ids) or any(type(link) is not int or not 1 <= link <= 255 for link in ids):
        raise ValueError("invalid local fault link IDs")
    suffix = "".join(f" {link}" for link in ids)
    simulator.fault_plan_owner = run_id
    _command(f"fault-plan-begin {run_id} {plan['hash']} {len(plan['snapshots'])} {plan['duration_ms']} {len(ids)}{suffix}")
    for index, row in enumerate(plan["snapshots"]):
        policies = "".join(f" {row['edges'][i]['drop_ppm'] | (row['edges'][i]['corrupt_ppm'] << 20)}" for i in local)
        _command(f"fault-plan-row {run_id} {index} {row['offset_ms'] * 1000}{policies}")
    _command(f"fault-plan-commit {run_id}")
    simulator.fault_plan = plan
    simulator.fault_oracle_snapshots = oracle
    result = status(run_id)
    if not result["sealed"] or result["loaded"] != len(plan["snapshots"]) or result["hash"] != plan["hash"]:
        raise RuntimeError("kernel fault plan readback mismatch")
    return result


def arm(simulator, data):
    """绑定共同单调起点；故障注入和 regret 都直接使用该绝对微秒值。"""
    plan = simulator.fault_plan
    start = data.get("kernel_start_us")
    if type(start) is not int or start <= 0 or data.get("fault_plan_hash") != plan["hash"]:
        raise ValueError("fault synchronization requires matching plan and kernel_start_us")
    run_id = simulator.fault_plan_owner
    before = status(run_id)
    if start <= before["now_us"]:
        raise RuntimeError("fault start deadline has already passed")
    _command(f"fault-plan-arm {run_id} {start}")
    result = status(run_id)
    if result["start_us"] != start or result["now_us"] >= start:
        raise RuntimeError("fault start was not acknowledged before its deadline")
    simulator.fault_start_us = start
    simulator.fault_clock_id = result["clock_id"]
    simulator.sync_timestamp = data["current_timestamp"]
    simulator.sync_monotonic = start / 1e6


def clear(simulator):
    """所有节点停止且本地映射释放后调用；内核用 RCU 等待旧读者完成。"""
    owner = getattr(simulator, "fault_plan_owner", None)
    if owner is not None:
        _command(f"fault-plan-clear {owner}")
        simulator.fault_plan_owner = None
        simulator.fault_plan = None
