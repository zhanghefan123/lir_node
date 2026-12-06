"""以单份 JSON 保存实验摘要，按章节合并发送、regret 和归档信息。"""
import json
import os
from pathlib import Path
import threading
from contextlib import contextmanager


LAYOUT = "mab_flat_v2"
_lock = threading.RLock()
_memory = {}
_exporting = set()


def begin_memory(output):
    """每组独立内存摘要；测量和收尾阶段禁止统计文件写入。"""
    with _lock:
        key = str(Path(output).absolute())
        if key in _memory:
            raise RuntimeError("previous result export has not completed")
        _memory[key] = {"schema_version": 2, "result_layout": LAYOUT}


def require_export(output):
    key = str(Path(output).absolute())
    if key in _memory and key not in _exporting:
        raise RuntimeError("statistics may only be written after the stop barrier")


@contextmanager
def export_files(output):
    """全节点停止后才开启写权限，摘要各节在最后一次性落盘。"""
    key = str(Path(output).absolute())
    with _lock:
        if key in _exporting:
            raise RuntimeError("result export is already active")
        _exporting.add(key)
    try:
        yield
    finally:
        try:
            if key in _memory:
                write_json(Path(output) / "experiment_summary.json", _memory[key], durable=True)
        finally:
            with _lock:
                _exporting.discard(key)


def release_memory(output):
    with _lock:
        _memory.pop(str(Path(output).absolute()), None)


def write_json(path, value, durable=False):
    """同目录写入后原子替换，避免读者看到半份 JSON；文件名不以点开头。"""
    path = Path(path)
    require_export(path.parent)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    try:
        with temporary.open("w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write("\n")
            if durable:
                stream.flush()
                os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def read_summary(output):
    """读取合并摘要；文件不存在时返回新格式的空摘要。"""
    with _lock:
        key = str(Path(output).absolute())
        if key in _memory:
            return dict(_memory[key])
        path = Path(output) / "experiment_summary.json"
        if not path.exists():
            return {"schema_version": 2, "result_layout": LAYOUT}
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict) or value.get("result_layout") != LAYOUT or value.get("schema_version") != 2:
            raise ValueError("unsupported experiment summary layout")
        return value


def update_summary(output, section, value):
    """串行更新一个章节，不覆盖其他线程已经写入的摘要章节。"""
    with _lock:
        summary = read_summary(output)
        summary[section] = value
        key = str(Path(output).absolute())
        if key in _memory:
            _memory[key] = summary
        else:
            write_json(Path(output) / "experiment_summary.json", summary)
