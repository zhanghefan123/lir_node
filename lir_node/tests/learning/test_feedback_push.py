"""主动反馈的纯协议/队列回归；不创建 socket，不启动内核或发送器。"""
import ast
from collections import deque
import errno
from pathlib import Path
import select
import socket
import struct
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


def helpers():
    path = Path(__file__).resolve().parents[2] / 'network/kernel/feedback_push.py'
    tree = ast.parse(path.read_text(encoding='utf-8'))
    # 只载入纯定义；节点配置和实际内核客户端不属于这些回归的依赖。
    body = [node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.ClassDef, ast.Assign))]
    namespace = dict(deque=deque, errno=errno, select=select, socket=socket, struct=struct,
                     time=time, MabFeedbackError=RuntimeError, MAX_SAMPLE_NODES=254, SimpleNamespace=SimpleNamespace)
    exec(compile(ast.Module(body=body, type_ignores=[]), str(path), 'exec'), namespace)
    return namespace


def datagram(payload, family=42, sequence=0):
    attr = struct.pack('=HH', len(payload) + 4, 2) + payload
    attr += b'\0' * (-len(attr) % 4)
    return struct.pack('=IHHII', 20 + len(attr), family, 0, sequence, 0) + bytes((36, 1, 0, 0)) + attr


class PushProtocolTests(unittest.TestCase):
    def test_segment_targets_beyond_fixed_buffer_and_word_mask(self):
        h = helpers()
        run, token = b'r' * 16, b't' * 16
        for nodes in (1, 4, 11, 12, 32, 33, 254):
            data = struct.pack('<4I', 7, nodes, 0, 0)
            data += struct.pack('<4I2Q2I', 10, 10, 1, 0, 900, 1000, 1, 0) * nodes
            payload = h['HEADER'].pack(6, 5, run, token, 1, 1, 0, len(data), 0, 0) + data
            _, records, ended = h['decode_push'](payload, run, token, 0, True)
            self.assertFalse(ended)
            self.assertEqual(records[0].segment_mask, (1 << nodes) - 1)
            self.assertEqual(len(records[0].targets), nodes)
            with self.assertRaises(RuntimeError):
                h['decode_push'](payload[:-1], run, token, 0, True)

    def test_end_identity_and_lengths(self):
        h = helpers()
        run, token = b'r' * 16, b't' * 16
        payload = h['HEADER'].pack(6, 2, run, token, 7, 0, 0, 0, 0, 0)
        self.assertEqual(len(payload), 64)
        self.assertEqual(h['decode_push'](payload, run, token), (7, [], True))
        self.assertIsNone(h['decode_push'](payload, b'x' * 16, token))
        for bad in (payload[:-1], payload + b'x', h['HEADER'].pack(6, 2, run, token, 7, 1, 0, 0, 0, 0)):
            with self.assertRaises(RuntimeError):
                h['decode_push'](bad, run, token)

    def test_netlink_frame_boundaries_and_response_isolation(self):
        h = helpers()
        frame = datagram(b'abc')
        self.assertEqual(list(h['netlink_attributes'](frame, 42)), [{2: b'abc'}])
        for malformed in (frame[:-1], frame[:10], datagram(b'abc', sequence=1)):
            with self.assertRaises(RuntimeError):
                list(h['netlink_attributes'](malformed, 42))

    def test_data_envelope_reuses_existing_feedback_decoder(self):
        h = helpers()
        run, token = b'r' * 16, b't' * 16
        data = struct.pack('<6I', 1, 156, 500, 1, 8, 10)
        marker = object()
        decode = Mock(return_value=marker)
        records = [SimpleNamespace(epoch_id=156)]
        fixed = Mock(return_value=(records, 0, 0))
        h['decode_reply'] = decode
        h['MabCommands'] = SimpleNamespace(decode_fixed_feedback=fixed)
        payload = h['HEADER'].pack(6, 1, run, token, 1, 1, 0, len(data), 68, 0) + data + bytes(68)
        self.assertEqual(h['decode_push'](payload, run, token), (1, records, False))
        fixed.assert_called_once_with(marker, ready_order=True)
        self.assertEqual(decode.call_args[0][0].get_attr('RLINK_ATTR_DATA'), data)
        with self.assertRaises(RuntimeError):
            h['decode_push'](payload[:-1], run, token)

    def stream(self, h):
        stream = h['FeedbackPushStream'].__new__(h['FeedbackPushStream'])
        stream.family = 42
        stream.strategy = 0
        stream.segment_level = False
        stream.full_correlated = False
        stream.run_id, stream.token = b'r' * 16, b't' * 16
        stream.sequence = stream.confirmed = 0
        stream.sent_confirmation = 0
        stream.records = stream.bytes = 0
        stream.groups = deque()
        stream.ended = stream.finishing = False
        stream.confirm_at = time.monotonic()
        stream.socket = object()
        stream.ack_socket = Mock()
        stream.ack_socket.getsockname.return_value = (73, 0)
        stream.receive_confirmations = Mock()
        stream.counters = dict(messages=0, records=0, duplicates=0, gaps=0,
                               confirmations=0, enobufs=0, max_queue_records=0, max_queue_bytes=0)
        stream.command = Mock(return_value='OK')
        return stream

    def test_dynamic_payload_preserves_sampling_metadata(self):
        h = helpers()
        run, token = b'r' * 16, b't' * 16
        data = struct.pack('<8I', 7, 200, 300, 10, 15, 1, 8, 10)
        sampling = struct.pack('<4I', 1, 7, 2, 1000000)
        decode = Mock(return_value=object())
        record = SimpleNamespace(epoch_id=7)
        dynamic = Mock(return_value=record)
        h['decode_reply'] = decode
        h['MabCommands'] = SimpleNamespace(decode_dynamic_feedback=dynamic)
        payload = (h['HEADER'].pack(6, 3, run, token, 1, 1, 0, len(data) + 16, 68, 0) +
                   data + sampling + bytes(68))
        self.assertEqual(h['decode_push'](payload, run, token, 1), (1, [record], False))
        attrs = decode.call_args[0][0]
        self.assertEqual(attrs.get_attr('RLINK_ATTR_DATA'), data)
        self.assertEqual(attrs.get_attr('RLINK_ATTR_MAB_SAMPLING'), sampling)
        with self.assertRaises(RuntimeError):
            h['decode_push'](payload, run, token, 0)

    def test_path_payload_uses_endpoint_decoder(self):
        h = helpers()
        run, token = b'r' * 16, b't' * 16
        data = struct.pack('<6I', 1, 7, 500, 4, 8, 10)
        records = [SimpleNamespace(epoch_id=7)]
        path = Mock(return_value=(records, 0, 0))
        marker = object()
        h['decode_reply'] = Mock(return_value=marker)
        h['MabCommands'] = SimpleNamespace(decode_path_feedback=path)
        payload = h['HEADER'].pack(6, 4, run, token, 1, 1, 0, len(data), 68, 0) + data + bytes(68)
        self.assertEqual(h['decode_push'](payload, run, token, 2), (1, records, False))
        path.assert_called_once_with(marker, ready_order=True)

    def test_dynamic_full_kind_is_isolated_from_independent_and_fixed(self):
        h = helpers()
        run, token = b'r' * 16, b't' * 16
        data = struct.pack('<10I', 7, 200, 300, 40, 15, 2, 40, 40, 30, 40)
        sampling = struct.pack('<4I', 1, 7, 1, 1000000)
        record = SimpleNamespace(epoch_id=7)
        h['decode_reply'] = Mock(return_value=object())
        h['MabCommands'] = SimpleNamespace(decode_dynamic_feedback=Mock(return_value=record))
        payload = (h['HEADER'].pack(6, 8, run, token, 1, 1, 0, len(data) + 16, 88, 0) +
                   data + sampling + bytes(88))
        self.assertEqual(h['decode_push'](payload, run, token, 1, full_correlated=True), (1, [record], False))
        self.assertTrue(h['decode_reply'].call_args.kwargs['full_correlated'])
        for strategy, correlated in ((1, False), (0, True), (2, True)):
            with self.assertRaises(RuntimeError):
                h['decode_push'](payload, run, token, strategy, full_correlated=correlated)

    def deliver(self, h, stream, sequence, epoch):
        # 校验传输确认顺序，不将 epoch 顺序冒充流序号。
        h['decode_push'] = lambda *args: (sequence, [SimpleNamespace(epoch_id=epoch)], False)
        stream._receive = Mock(return_value=datagram(b'payload'))
        with patch.object(select, 'select', side_effect=[([stream.socket], [], []), ([], [], [])]):
            stream.receive()

    def test_gap_retransmission_and_epoch_reordering(self):
        h = helpers(); stream = self.stream(h)
        self.deliver(h, stream, 2, 150)
        self.assertEqual(stream.sequence, 0)
        self.assertEqual(stream.records, 0)
        self.deliver(h, stream, 1, 156)
        self.deliver(h, stream, 1, 156)
        self.deliver(h, stream, 2, 150)
        self.assertEqual(stream.records, 2)
        self.assertEqual([stream.pop().epoch_id, stream.pop().epoch_id], [156, 150])
        self.assertEqual((stream.records, stream.bytes), (0, 0))
        self.assertEqual(stream.counters['duplicates'], 1)
        self.assertEqual(stream.counters['gaps'], 1)
        stream.confirm(force=True)
        frame = stream.ack_socket.sendto.call_args[0][0]
        attrs = list(h['netlink_attributes'](frame, 42, sequence=2))
        self.assertTrue(attrs[0][1].endswith(b' 2\0'))
        self.assertEqual(stream.confirmed, 0)  # 发出确认不等于内核已经处理确认。

    def test_full_queue_does_not_consume_or_confirm_unaccepted_message(self):
        h = helpers(); stream = self.stream(h)
        stream.records = h['MAX_RECORDS']
        stream._receive = Mock()
        stream.receive()
        stream._receive.assert_not_called()
        stream.command.assert_not_called()
        stream.ack_socket.sendto.assert_not_called()

    def test_final_sequence_requires_finish_and_is_confirmed(self):
        h = helpers(); stream = self.stream(h)
        stream._receive = Mock(return_value=datagram(b'payload'))
        h['decode_push'] = lambda *args: (1, [], True)
        with patch.object(select, 'select', return_value=([stream.socket], [], [])):
            with self.assertRaises(RuntimeError):
                stream.receive()
        stream.finishing = True
        with patch.object(select, 'select', side_effect=[([stream.socket], [], []), ([], [], [])]):
            stream.receive()
        self.assertTrue(stream.ended)
        self.assertEqual(stream.confirmed, 0)
        self.assertEqual(stream.sent_confirmation, 1)
        del stream.receive_confirmations
        stream._receive.return_value = h['command_frame']('OK', 42, 1, 0)
        with patch.object(select, 'select', side_effect=[([stream.ack_socket], [], []), ([], [], [])]):
            stream.receive_confirmations()
        self.assertEqual(stream.confirmed, 1)

    def test_lost_confirmation_reply_is_retried_without_marking_confirmed(self):
        h = helpers(); stream = self.stream(h)
        stream.sequence = 1
        stream.confirm(force=True)
        stream.confirm_at -= 0.005
        stream.confirm()
        self.assertEqual(stream.ack_socket.sendto.call_count, 2)
        self.assertEqual(stream.confirmed, 0)


if __name__ == '__main__':
    unittest.main()
