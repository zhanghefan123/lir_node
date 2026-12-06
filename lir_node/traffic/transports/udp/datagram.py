"""UDP 单包非阻塞提交基础能力；节奏、配额及重试策略由调用方决定。"""
import errno

# 普通实验沿用不可写重试；常驻探测额外允许短暂资源与异步 ICMP 错误。
WOULD_BLOCK = frozenset((errno.EAGAIN, errno.EWOULDBLOCK))
PROBE_RETRY = WOULD_BLOCK | {errno.EINTR, errno.ENOBUFS, errno.ECONNREFUSED,
                            errno.EHOSTUNREACH, errno.ENETUNREACH}


def submit_datagram(connection, payload, address, retry_errors=WOULD_BLOCK):
    """成功完整提交返回 True；约定的临时错误返回 False，其他错误明确上报。"""
    try:
        sent = connection.sendto(payload, address)
    except OSError as exc:
        if exc.errno in retry_errors:
            return False
        raise
    if sent != len(payload):
        raise OSError("partial UDP datagram submission")
    return True


def submit_until(connection, payload, address, deadline, cancelled=lambda: False, *, window=None):
    """非阻塞 UDP 同一个数据报重试；停止/截止时不再提交，不等待协议 ACK。"""
    import time
    if window is not None:
        return window.submit(connection, payload, address, deadline, cancelled)
    while time.monotonic() < deadline and not cancelled():
        if submit_datagram(connection, payload, address):
            return True
        wait_writable(connection, deadline)
    return False


def wait_writable(connection, deadline):
    """最多等待 10ms 后交回调用者检查取消和截止；不分配用户态发送额度。"""
    import select
    import time
    select.select([], [connection], [], min(0.01, max(0, deadline - time.monotonic())))
