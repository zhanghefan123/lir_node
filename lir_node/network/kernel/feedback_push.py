"""所有实验策略共用推送接收器；反馈和确认各用原始 socket。"""
from collections import deque
import errno
import select
import socket
import struct
import time
import uuid
from types import SimpleNamespace
from common.mab_limits import MAX_SAMPLE_NODES

from network.kernel.feedback_codec import decode_reply, MabFeedbackError
from network.kernel.mab import MabCommands
from network.native.control import _command

HEADER = struct.Struct('<II16s16sIIiIII')
MAX_PAYLOAD = 60000
MAX_RECORDS = 1024
MAX_BYTES = 4 * 1024 * 1024


def netlink_attributes(data, family, *, sequence=0, with_sequence=False):
    """一个 datagram 可包含多个消息；逐个校验边界，不使用 pyroute2 后台接收线程。"""
    offset = 0
    while offset < len(data):
        if len(data) - offset < 16:
            raise MabFeedbackError('truncated push Netlink header')
        length, kind, flags, seq, pid = struct.unpack_from('=IHHII', data, offset)
        if length < 16 or offset + length > len(data):
            raise MabFeedbackError('invalid push Netlink length')
        end = offset + length
        if kind == 2:
            if length < 20:
                raise MabFeedbackError('truncated Netlink error')
            error, = struct.unpack_from('=i', data, offset + 16)
            if error:
                raise MabFeedbackError(f'feedback stream Netlink error: {error}')
        else:
            if kind != family or (sequence is not None and seq != sequence) or length < 20 or data[offset + 16] != 36:
                raise MabFeedbackError('unexpected message on feedback socket')
            attrs, cursor = {}, offset + 20
            while cursor < end:
                if end - cursor < 4:
                    raise MabFeedbackError('truncated feedback attribute')
                size, tag = struct.unpack_from('=HH', data, cursor)
                if size < 4 or cursor + size > end or tag in attrs:
                    raise MabFeedbackError('invalid feedback attribute')
                attrs[tag] = data[cursor + 4:cursor + size]
                cursor += (size + 3) & ~3
            if cursor != end:
                raise MabFeedbackError('invalid feedback attribute alignment')
            yield (seq, attrs) if with_sequence else attrs
        offset += (length + 3) & ~3
    if offset != len(data):
        raise MabFeedbackError('invalid Netlink message alignment')


class _Reply:
    def __init__(self, attrs):
        self.attrs = attrs

    def get_attr(self, name):
        return self.attrs.get(name)


def command_frame(text, family, sequence, port):
    text = text.encode('ascii') + b'\0'
    attr = struct.pack('=HH', len(text) + 4, 1) + text
    attr += b'\0' * (-len(attr) % 4)
    return (struct.pack('=IHHII', 20 + len(attr), family, 1, sequence, port) +
            struct.pack('=BBH', 36, 1, 0) + attr)


def decode_push(payload, run_id, token, strategy=0, segment_level=False, full_correlated=False):
    """校验 schema 6 变长推送；复用策略计数及 Oracle 解码。"""
    if not HEADER.size <= len(payload) <= MAX_PAYLOAD:
        raise MabFeedbackError('invalid push payload length')
    schema, kind, run, subscription, sequence, count, error, dl, tl, ol = HEADER.unpack_from(payload)
    if run != run_id or subscription != token:
        return None  # 旧运行的在途消息不能污染本次状态。
    if schema != 6 or not 1 <= sequence <= 0xffffffff or error or HEADER.size + dl + tl + ol != len(payload):
        raise MabFeedbackError('invalid feedback push envelope')
    if full_correlated and (strategy not in (0, 1) or segment_level):
        raise MabFeedbackError('correlated sampling requires fixed/dynamic batch-level feedback')
    if kind == 2:
        if count or dl or tl or ol:
            raise MabFeedbackError('invalid feedback stream end')
        return sequence, [], True
    if kind == 5:
        if not segment_level or strategy != 0 or count != 1 or dl < 16 or tl or ol:
            raise MabFeedbackError('invalid segment push dimensions')
        epoch, nodes, reserved, reserved2 = struct.unpack_from('<4I', payload, HEADER.size)
        if not 1 <= epoch <= 65534 or not 1 <= nodes <= MAX_SAMPLE_NODES or reserved or reserved2 or dl != 16 + 40 * nodes:
            raise MabFeedbackError('invalid segment identity or mask')
        rows = [struct.unpack_from('<4I2Q2I', payload, HEADER.size + 16 + i * 40) for i in range(nodes)]
        if any(r[6] not in (0, 1) or r[7] for r in rows):
            raise MabFeedbackError('invalid segment flags')
        targets = [r[:6] for r in rows]
        mask = sum(r[6] << i for i, r in enumerate(rows))
        if not mask:
            raise MabFeedbackError('empty segment event')
        for i, (expected, received, reason, late, ready, deadline) in enumerate(targets):
            if received > expected or expected > 60000 or reason not in (0, 1, 2, 3):
                raise MabFeedbackError('invalid frozen target counts')
            if (reason == 0 and any(targets[i])) or (reason != 0 and not ready):
                raise MabFeedbackError('invalid target maturity')
            if reason == 1 and (not expected or received != expected):
                raise MabFeedbackError('invalid ACK-complete target')
            if reason == 2 and (received == expected or ready <= deadline):
                raise MabFeedbackError('invalid timeout target')
            if reason == 3 and (expected or received or deadline):
                raise MabFeedbackError('invalid empty target')
        if any(mask & (1 << i) and (not targets[i][2] or (i and not targets[i-1][2])) for i in range(nodes)):
            raise MabFeedbackError('segment lacks mature dependencies')
        event = SimpleNamespace(epoch_id=epoch, segment_mask=mask, number_of_sample_nodes=nodes,
                                expected_ack_counts=[t[0] for t in targets[:nodes]],
                                retrieved_ack_counts=[t[1] for t in targets[:nodes]], targets=targets[:nodes],
                                received_monotonic=time.monotonic())
        return sequence, [event], False
    expected_kind = ({0: 7, 1: 8}.get(strategy) if full_correlated else {0: 1, 1: 3, 2: 4}.get(strategy))
    if kind != expected_kind or not 1 <= count <= 16 or dl < 4 or tl < count * 68:
        raise MabFeedbackError('invalid pushed feedback dimensions')
    start = HEADER.size
    data = payload[start:start + dl]
    dynamic = strategy == 1
    if dynamic:
        if count != 1 or dl < 48 or ol:
            raise MabFeedbackError('invalid dynamic push dimensions')
        sampling, data = data[-16:], data[:-16]
    elif struct.unpack_from('<I', data)[0] != count or dl < 16:
        raise MabFeedbackError('push record count mismatch')
    attrs = dict(RLINK_ATTR_MAB_VERSION=1 if dynamic else 2, RLINK_ATTR_MAB_STATUS=0,
                 RLINK_ATTR_MAB_STRATEGY=strategy, RLINK_ATTR_MAB_EPOCH=struct.unpack_from('<I', data, 0 if dynamic else 4)[0],
                 RLINK_ATTR_MAB_REASON=0, RLINK_ATTR_MAB_WAIT_US=0, RLINK_ATTR_LEN=len(data),
                 RLINK_ATTR_DATA=data, RLINK_ATTR_MAB_TIMING=payload[start + dl:start + dl + tl])
    if dynamic:
        attrs['RLINK_ATTR_MAB_SAMPLING'] = sampling
    if ol:
        attrs['RLINK_ATTR_MAB_ORACLE'] = payload[start + dl + tl:]
    reply = decode_reply(_Reply(attrs), strategy, ready_order=not dynamic, segment_level=segment_level, full_correlated=full_correlated)
    if dynamic:
        records = [MabCommands.decode_dynamic_feedback(reply)]
    else:
        decoder = MabCommands.decode_path_feedback if strategy == 2 else MabCommands.decode_fixed_feedback
        records, _, _ = decoder(reply, ready_order=True)
    return sequence, records, False


class FeedbackPushStream:
    """有界内存接收队列。确认只表示已接纳；不承诺父进程崩溃后的恢复。"""
    def __init__(self, control, run_id=None, *, segment_level=False, full_correlated=False):
        self.control = control
        self.segment_level = segment_level
        self.full_correlated = full_correlated
        self.family = control.prid
        self.token = uuid.uuid4().bytes
        self.run_id = None
        self.expected_run_id = bytes.fromhex(run_id) if run_id is not None else None
        if self.expected_run_id is not None and len(self.expected_run_id) != 16:
            raise MabFeedbackError('invalid feedback subscription run_id')
        self.sequence = self.confirmed = 0
        self.sent_confirmation = 0
        self.groups = deque()
        self.records = self.bytes = 0
        self.ended = self.finishing = self.closed = False
        self.confirm_at = time.monotonic()
        self.counters = dict(messages=0, records=0, duplicates=0, gaps=0,
                             confirmations=0, enobufs=0, max_queue_records=0, max_queue_bytes=0)
        self.ack_socket = None
        self.socket = socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, 16)  # NETLINK_GENERIC
        try:
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, MAX_BYTES)
            self.socket.bind((0, 0))
            self.socket.setblocking(False)
            self._subscribe()
            # 确认回复独占 socket；既不混入推送，也不占用模型发布的同步请求锁。
            self.ack_socket = socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, 16)
            self.ack_socket.bind((0, 0))
            self.ack_socket.setblocking(False)
        except BaseException:
            if self.ack_socket is not None:
                self.ack_socket.close()
            self.socket.close()
            raise

    def _subscribe(self):
        suffix = ' segment_level' if self.segment_level else ''
        message = command_frame(f'mab-feedback-subscribe {self.token.hex()}{suffix}',
                                self.family, 1, self.socket.getsockname()[0])
        self.socket.sendto(message, (0, 0))
        if not select.select([self.socket], [], [], 5)[0]:
            raise MabFeedbackError('feedback subscribe timed out; reset run before retrying')
        data = self._receive()
        replies = list(netlink_attributes(data, self.family, sequence=1))
        if len(replies) != 1 or 1 not in replies[0]:
            raise MabFeedbackError('invalid feedback subscription reply')
        fields = dict(item.split('=', 1) for item in replies[0][1].rstrip(b'\0').decode('ascii').split())
        if fields.get('schema') != '6' or len(fields.get('run_id', '')) != 32 or fields.get('strategy') not in ('0', '1', '2'):
            raise MabFeedbackError('unsupported feedback subscription')
        if self.segment_level and fields['strategy'] != '0':
            raise MabFeedbackError('segment subscription requires fixed-batch')
        self.run_id = bytes.fromhex(fields['run_id'])
        self.strategy = int(fields['strategy'])
        if self.expected_run_id is not None and self.run_id != self.expected_run_id:
            raise MabFeedbackError('feedback subscription belongs to another run')

    def _receive(self, source=None):
        data, ancillary, flags, address = (self.socket if source is None else source).recvmsg(65536)
        if flags & socket.MSG_TRUNC or address[0] != 0:
            raise MabFeedbackError('truncated or non-kernel feedback message')
        return data

    def receive_confirmations(self):
        for _ in range(16):
            if not select.select([self.ack_socket], [], [], 0)[0]:
                break
            try:
                data = self._receive(self.ack_socket)
            except BlockingIOError:
                break
            except OSError as exc:
                if exc.errno != errno.ENOBUFS:
                    raise
                self.counters['enobufs'] += 1
                continue
            for sequence, attrs in netlink_attributes(data, self.family, sequence=None, with_sequence=True):
                if not 1 <= sequence <= self.sent_confirmation or attrs.get(1) != b'OK\0':
                    raise MabFeedbackError('invalid feedback confirmation reply')
                self.confirmed = max(self.confirmed, sequence)

    def receive(self):
        """每轮最多读 16 个 datagram；空间不足时留在 socket/内核重发缓存。"""
        self.receive_confirmations()
        duplicate = False
        for _ in range(16):
            if self.records + 16 > MAX_RECORDS or self.bytes + MAX_PAYLOAD > MAX_BYTES:
                break
            if not select.select([self.socket], [], [], 0)[0]:
                break
            try:
                data = self._receive()
            except BlockingIOError:
                break
            except OSError as exc:
                if exc.errno != errno.ENOBUFS:
                    raise
                self.counters['enobufs'] += 1
                continue  # 未接纳的消息不会确认，由内核定时重发。
            attrs = list(netlink_attributes(data, self.family))
            if len(attrs) != 1 or set(attrs[0]) != {2}:
                raise MabFeedbackError('invalid feedback push attributes')
            decoded = decode_push(attrs[0][2], self.run_id, self.token, self.strategy, self.segment_level, self.full_correlated)
            if decoded is None:
                continue
            sequence, records, ended = decoded
            if sequence <= self.sequence:
                self.counters['duplicates'] += 1
                duplicate = True
                continue
            if sequence != self.sequence + 1:
                self.counters['gaps'] += 1
                continue  # 有缺口时不越级确认；最多等待一次重发周期。
            if self.ended:
                raise MabFeedbackError('feedback after final sequence')
            if ended and not self.finishing:
                raise MabFeedbackError('feedback stream ended before finish request')
            if records:
                self.groups.append((deque(records), len(attrs[0][2])))
                self.records += len(records)
                self.bytes += len(attrs[0][2])
            self.sequence = sequence
            self.ended = ended
            self.counters['messages'] += 1
            self.counters['records'] += len(records)
            self.counters['max_queue_records'] = max(self.counters['max_queue_records'], self.records)
            self.counters['max_queue_bytes'] = max(self.counters['max_queue_bytes'], self.bytes)
        self.confirm(force=duplicate or (self.ended and self.sequence > self.confirmed))

    def command(self, operation, suffix=''):
        return _command(self.control, f'mab-feedback-{operation} {self.token.hex()} {self.run_id.hex()}{suffix}')

    def confirm(self, *, force=False):
        now = time.monotonic()
        if self.sequence and (force or self.sequence - self.sent_confirmation >= 8 or
                              (self.sequence > self.confirmed and now - self.confirm_at >= 0.004)):
            self.confirm_at = now
            message = command_frame(f'mab-feedback-confirm {self.token.hex()} {self.run_id.hex()} {self.sequence}',
                                    self.family, self.sequence, self.ack_socket.getsockname()[0])
            try:
                self.ack_socket.sendto(message, (0, 0))
            except OSError as exc:
                if exc.errno not in (errno.EAGAIN, errno.EWOULDBLOCK, errno.ENOBUFS):
                    raise
                return  # 不确认本次尝试，下一次定时或重复推送会再次发送。
            self.sent_confirmation = self.sequence
            self.counters['confirmations'] += 1

    def peek(self):
        return self.groups[0][0][0] if self.groups else None

    def pop(self):
        records, size = self.groups[0]
        record = records.popleft()
        self.records -= 1
        if not records:
            self.groups.popleft()
            self.bytes -= size
        return record

    def finish(self):
        if not self.finishing:
            self.command('finish')
            self.finishing = True

    def wait(self, timeout, sender_pipe=None):
        handles = [self.socket, self.ack_socket]
        if sender_pipe is not None:
            handles.append(sender_pipe.fileno())
        select.select(handles, [], [], max(0, timeout))

    def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            if self.confirmed < self.sequence:
                self.confirm(force=True)
            reply = self.command('unsubscribe')
            self.kernel_summary = {key: int(value) for key, value in
                                   (item.split('=', 1) for item in reply.split())}
            if self.ended and not self.records and self.kernel_summary.get('unconfirmed') != 0:
                raise MabFeedbackError('completed feedback stream has unconfirmed messages')
        finally:
            self.socket.close()
            self.ack_socket.close()
