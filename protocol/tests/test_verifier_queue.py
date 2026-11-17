"""The verifier's request order (realwork/verify.py Pending) and its receive loop.

The loop test runs verify.run with stand-ins for ZMQ, the model and the
detector, so it checks the reader thread, de-duplication, the order replays run
in and the verdict cache without a GPU.
"""
import json
import os
from pathlib import Path
import hashlib
import queue
import struct
import sys
import tempfile
import threading
import time
from types import ModuleType, SimpleNamespace
import unittest
from unittest import mock

from realwork.verify import Pending, block_link, request_fields


def entry_order(pending):
    out = []
    while (entry := pending.pop()) is not None:
        out.append((entry['height'], entry['kind']))
    return out


class PendingTests(unittest.TestCase):
    def test_highest_height_first_quick_before_full_then_arrival(self):
        p = Pending()
        for n, (height, kind) in enumerate([(3662, 2), (3670, 2), (3666, 2), (3670, 1), (3662, 2), (3671, 2), (3671, 1)]):
            self.assertEqual(p.add(f'sha{n}', b'', height, kind, 0.0), [])
        self.assertEqual(entry_order(p), [(3671, 1), (3671, 2), (3670, 1), (3670, 2), (3666, 2), (3662, 2), (3662, 2)])

    def test_heights_at_or_below_a_green_full_wait_behind_higher_ones(self):
        p = Pending()
        p.answered(3671, 2, 'GREEN')
        p.add('a', b'', 3671, 2, 0.0)    # a competing block at the answered height
        p.add('b', b'', 3670, 1, 0.0)
        p.add('c', b'', 3672, 2, 0.0)    # the candidate above the tip
        p.add('d', b'', 3673, 2, 0.0)
        self.assertEqual(entry_order(p), [(3673, 2), (3672, 2), (3671, 2), (3670, 1)])

    def test_only_a_green_full_moves_the_mark(self):
        p = Pending()
        p.answered(3700, 2, 'RED')
        p.answered(3700, 2, 'AMBER')
        p.answered(3700, 1, None)
        p.answered(None, 2, 'GREEN')
        self.assertEqual(p.green, 0)
        p.answered(3671, 2, 'GREEN')
        p.answered(3650, 2, 'GREEN')
        self.assertEqual(p.green, 3671)

    def test_a_waiting_request_is_queued_once(self):
        p = Pending()
        self.assertEqual(p.add('x', b'1', 5, 1, 0.0), [])
        self.assertEqual(p.add('x', b'1', 5, 1, 1.0), 'duplicate')
        self.assertEqual(len(p), 1)
        self.assertEqual(p.pop()['arrived'], 0.0)
        self.assertEqual(p.add('x', b'1', 5, 1, 2.0), [])  # after it ran, a re-send queues again

    def test_over_the_limit_the_worst_request_goes(self):
        p = Pending(limit=3)
        p.answered(3670, 2, 'GREEN')
        p.add('old', b'', 3662, 2, 0.0)
        p.add('tip', b'', 3671, 2, 0.0)
        p.add('mid', b'', 3666, 2, 0.0)
        dropped = p.add('new', b'', 3671, 1, 0.0)
        self.assertEqual([e['sha'] for e in dropped], ['old'])
        dropped = p.add('older', b'', 3600, 2, 0.0)
        self.assertEqual([e['sha'] for e in dropped], ['older'])  # ranks worst itself
        self.assertEqual(entry_order(p), [(3671, 1), (3671, 2), (3666, 2)])

    def test_unparsed_requests_still_run_last(self):
        p = Pending()
        p.add('bad', b'', None, None, 0.0)
        p.add('ok', b'', 2, 2, 0.0)
        self.assertEqual([p.pop()['sha'], p.pop()['sha']], ['ok', 'bad'])

    def test_request_fields_tolerates_parse_failures(self):
        def boom(raw):
            raise ValueError('bad')
        self.assertEqual(request_fields(b'r', lambda raw: {'validation_type': 2}, lambda raw: (9, 2)), (9, 2))
        self.assertEqual(request_fields(b'r', boom, boom), (None, None))


class RivalTests(unittest.TestCase):
    """13 Nov, block 4158: ours (P) and an outside block (R) waited together; a
    miner built 4159 (C) on P. R was verified first and took the tip, then C,
    then P, and P with C outweighed R: a GREEN tip replaced."""

    def queue(self):
        p = Pending()
        p.answered(4157, 2, 'GREEN', 'B4157')
        p.add('r', b'', 4158, 2, 0.0, 'R', 'B4157')
        p.add('p', b'', 4158, 2, 1.0, 'P', 'B4157')
        p.add('c', b'', 4159, 2, 2.0, 'C', 'P')
        return p

    def test_a_block_waits_for_its_parent(self):
        p = self.queue()
        self.assertEqual(p.pop()['sha'], 'r')     # not C, though it is higher
        p.answered(4158, 2, 'GREEN', 'R')
        self.assertIsNone(p.pop())                # P is R's rival, C is built on it
        self.assertEqual(len(p), 2)               # kept unanswered, not replayed
        self.assertEqual(set(p.rivals), {'P', 'C'})

    def test_the_parent_verified_first_keeps_the_height(self):
        p = Pending()
        p.answered(4157, 2, 'GREEN', 'B4157')
        p.add('p', b'', 4158, 2, 0.0, 'P', 'B4157')
        p.add('c', b'', 4159, 2, 1.0, 'C', 'P')
        p.add('r', b'', 4158, 2, 2.0, 'R', 'B4157')
        self.assertEqual(p.pop()['sha'], 'p')
        p.answered(4158, 2, 'GREEN', 'P')
        self.assertEqual(p.pop()['sha'], 'c')     # R is now the rival
        p.answered(4159, 2, 'GREEN', 'C')
        self.assertIsNone(p.pop())

    def test_a_rival_arriving_later_and_its_children_are_held(self):
        p = Pending()
        p.answered(10, 2, 'GREEN', 'A')
        p.add('x', b'', 10, 1, 0.0, 'X', 'parent')
        self.assertIsNone(p.pop())
        p.add('y', b'', 11, 2, 0.0, 'Y', 'X')
        p.add('z', b'', 12, 2, 0.0, 'Z', 'Y')
        self.assertIsNone(p.pop())
        p.add('next', b'', 11, 2, 0.0, 'N', 'A')
        self.assertEqual(p.pop()['sha'], 'next')

    def test_the_first_green_at_a_height_is_kept(self):
        p = Pending()
        p.answered(10, 2, 'GREEN', 'A')
        p.answered(10, 2, 'GREEN', 'B')
        p.answered(11, 2, 'RED', 'C')
        self.assertEqual(dict(p.green_at), {10: 'A'})

    def test_rivals_go_first_over_the_limit(self):
        p = Pending(limit=2)
        p.answered(10, 2, 'GREEN', 'A')
        p.add('rival', b'', 10, 2, 0.0, 'X', 'parent')
        p.add('tip', b'', 11, 2, 0.0, 'N', 'A')
        dropped = p.add('old', b'', 5, 2, 0.0, 'O', 'parent5')
        self.assertEqual([e['sha'] for e in dropped], ['rival'])

    def test_without_block_hashes_the_order_is_as_before(self):
        p = Pending()
        p.answered(10, 2, 'GREEN')
        p.add('a', b'', 10, 2, 0.0)
        p.add('b', b'', 11, 2, 0.0)
        self.assertEqual([p.pop()['sha'], p.pop()['sha']], ['b', 'a'])


class Writer:
    """Just enough of a FlatBuffers writer for one native BlockValidation request."""

    def __init__(self):
        self.buf, self.patches = bytearray(4), []

    def align(self):
        self.buf += bytes(-len(self.buf) % 4)

    def table(self, fields, count):
        """fields: {index: struct format and value, or ('ref', key)}; four bytes per field."""
        self.align()
        vtable = len(self.buf)
        self.buf += struct.pack('<HH', 4 + 2 * count, 4 + 4 * len(fields))
        slots = {i: 4 + 4 * n for n, i in enumerate(sorted(fields))}
        self.buf += b''.join(struct.pack('<H', slots.get(i, 0)) for i in range(count))
        self.align()
        table = len(self.buf)
        self.buf += struct.pack('<i', table - vtable)
        for i in sorted(fields):
            fmt, value = fields[i]
            if fmt == 'ref':
                self.patches.append((len(self.buf), value))
                self.buf += bytes(4)
            else:
                self.buf += struct.pack(fmt, value).ljust(4, b'\0')
        return table

    def vector(self, data):
        self.align()
        at = len(self.buf)
        self.buf += struct.pack('<I', len(data)) + data
        return at

    def finish(self, root, targets):
        struct.pack_into('<I', self.buf, 0, root)
        for at, key in self.patches:
            struct.pack_into('<I', self.buf, at, targets[key] - at)
        return bytes(self.buf)


def native_request(prev, merkle, powh, version=0x20000000, time_=1794573886, bits=0x1d00ffff, nonce=7, adjusted=0x1e00ffff,
                   union=1):
    w = Writer()
    # Offsets point forward only: the request first, then the block, then the vectors.
    root = w.table({0: ('ref', 'id'), 1: ('<B', 2), 2: ('<B', union), 3: ('ref', 'block')}, 4)
    block = w.table({0: ('<i', version), 2: ('ref', 'prev'), 3: ('ref', 'merkle'), 4: ('<I', time_), 5: ('<I', bits),
                     6: ('<I', nonce), 7: ('ref', 'pow'), 8: ('<I', adjusted), 11: ('<I', 4158)}, 13)
    targets = {'block': block, 'prev': w.vector(prev), 'merkle': w.vector(merkle), 'pow': w.vector(powh),
               'id': w.vector(bytes(32))}
    raw = w.finish(root, targets)
    header = struct.pack('<i', version) + prev + merkle + struct.pack('<IIII', time_, adjusted, nonce, bits) + powh
    return raw, hashlib.sha256(hashlib.sha256(header).digest()).digest()[::-1].hex()


class BlockLinkTests(unittest.TestCase):
    def test_hash_and_parent_as_the_explorer_shows_them(self):
        prev, merkle, powh = bytes(range(32)), bytes(range(32, 64)), bytes(range(64, 96))
        raw, expected = native_request(prev, merkle, powh)
        self.assertEqual(block_link(raw), (expected, prev[::-1].hex()))

    def test_anything_else_has_no_link(self):
        raw, _ = native_request(bytes(32), bytes(32), bytes(32), union=2)
        self.assertEqual(block_link(raw), (None, None))
        self.assertEqual(block_link(raw[:40]), (None, None))
        self.assertEqual(block_link(b'{"height": 5, "kind": 2}'.ljust(64)), (None, None))
        self.assertEqual(block_link(b''), (None, None))


# ---- run() with stand-ins -------------------------------------------------

class FakePull:
    def __init__(self):
        self.q, self.held = queue.Queue(), None

    def poll(self, ms):
        try:
            self.held = self.q.get(timeout=ms / 1000)
            return True
        except queue.Empty:
            return False

    def recv_multipart(self):
        frames, self.held = self.held, None
        return frames

    setsockopt = bind = connect = close = lambda self, *a: None


class FakePush:
    def __init__(self):
        self.sent = []

    def send_multipart(self, frames):
        self.sent.append(frames)

    setsockopt = bind = connect = close = lambda self, *a: None


def request(height, kind, tag):
    return json.dumps({'height': height, 'kind': kind, 'tag': tag}).encode().ljust(64)


def fakes(pull, push, calls, release):
    zmq = ModuleType('zmq')
    zmq.PULL, zmq.PUSH, zmq.LINGER, zmq.MAXMSGSIZE, zmq.RCVHWM, zmq.SNDHWM = 1, 2, 3, 4, 5, 6
    zmq.Context = lambda: SimpleNamespace(socket=lambda kind: pull if kind == 1 else push, term=lambda: None)

    def unpack(raw):
        r = json.loads(raw)
        return {'request_type': 1, 'validation_type': r['kind'], 'hash_id': r['tag'].encode(),
                'request': {'difficulty': 0, 'pow_blob': {'model_identifier': 'm'}}}

    class Verifier:
        model = None

        def __init__(self, logger):
            pass

        def full_verify(self, raw):
            r = json.loads(raw)
            if r['tag'] == 'blocker':
                release.wait(10)
            calls.append((r['height'], 2, r['tag']))
            return 'GREEN'

        def quick_verify_smell_test(self, raw):
            r = json.loads(raw)
            calls.append((r['height'], 1, r['tag']))
            return 2

    class Builder:
        def __init__(self, size):
            pass
        CreateByteVector = lambda self, b: b
        Finish = lambda self, x: None
        Output = lambda self: b'response'

    noop = lambda *a, **k: None
    utils, proof, context = ModuleType('utils'), ModuleType('utils.proof'), ModuleType('utils.request_context')
    proof.ValidationResponse = SimpleNamespace(Start=noop, AddHashIdentifier=noop, AddEnumResponse=noop, End=noop)
    context.read_block_validation_fields = lambda raw: (json.loads(raw)['height'], 2)
    runtime = SimpleNamespace(score=None, close=noop)
    modules = {
        'zmq': zmq,
        'flatbuffers': SimpleNamespace(Builder=Builder),
        'numpy': SimpleNamespace(random=SimpleNamespace(seed=noop)),
        'pfunpack': SimpleNamespace(unpack_validation_request=unpack),
        'torch': SimpleNamespace(set_num_threads=noop, set_num_interop_threads=noop, manual_seed=noop,
                                 cuda=SimpleNamespace(is_available=lambda: False)),
        'detector_gate': SimpleNamespace(warm_on_start=noop, detector_ready=lambda: True, runtime=lambda: runtime),
        'enhanced_logger': SimpleNamespace(create_logger=noop),
        'proof_verifier': SimpleNamespace(ProofVerifier=Verifier),
        'utils': utils, 'utils.proof': proof, 'utils.request_context': context,
        'zmq_send_broker': SimpleNamespace(build_envelope=lambda *a: b'envelope'),
    }
    return modules


class RunLoopTests(unittest.TestCase):
    def test_reader_drains_while_a_replay_runs_and_the_tip_goes_first(self):
        from realwork import verify
        pull, push, calls, release = FakePull(), FakePush(), [], threading.Event()
        env = {'VALIDATOR_SHARED_SECRET': '11' * 32, 'VALIDATOR_PUSH_PORT': '18555', 'VALIDATOR_PULL_PORT': '18556'}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(sys.modules, fakes(pull, push, calls, release)), \
                mock.patch.dict(os.environ, env):
            out = Path(tmp) / 'session'
            worker = threading.Thread(target=verify.run, args=(out, 4))
            worker.start()
            pull.q.put([request(3600, 2, 'blocker')])
            for _ in range(100):
                if (out / '0').exists():
                    break
                time.sleep(0.02)
            # While the blocker replays, the backlog arrives in node order:
            # stale competitors first, the candidate above the tip last.
            backlog = [(3662, 2, 'a'), (3662, 2, 'b'), (3670, 1, 'q'), (3670, 1, 'q'), (3670, 2, 'c'),
                       (3666, 2, 'd'), (3670, 1, 'q'), (3671, 1, 'tq'), (3671, 2, 'tf'), (3671, 2, 'tf')]
            for height, kind, tag in backlog:
                pull.q.put([request(height, kind, tag)])
            while not pull.q.empty():
                time.sleep(0.02)
            time.sleep(0.3)
            release.set()
            for _ in range(150):
                if len(calls) >= 8:
                    break
                time.sleep(0.02)
            # A re-send of an answered request is answered from the cache.
            pull.q.put([request(3671, 2, 'tf')])
            pull.q.put([request(3670, 1, 'q')])
            worker.join(10)
            self.assertFalse(worker.is_alive())
            self.assertEqual([c[2] for c in calls], ['blocker', 'tq', 'tf', 'q', 'c', 'd', 'a', 'b'])
            results = [json.loads((d / 'result.json').read_text())
                       for d in sorted(out.iterdir(), key=lambda d: int(d.name) if d.name.isdigit() else -1)
                       if d.name.isdigit()]
            self.assertEqual(len(results), 10)
            self.assertEqual(sum(1 for r in results if r.get('reusedExactEnvelope')), 2)
            self.assertTrue(all(r['responseSent'] for r in results))
            self.assertEqual(len(push.sent), 10)
            self.assertEqual(results[2]['queueGreenHeight'], 3600)
            self.assertEqual(results[3]['queueGreenHeight'], 3671)
            self.assertFalse((out / 'queue.jsonl').exists())


if __name__ == '__main__':
    unittest.main()
