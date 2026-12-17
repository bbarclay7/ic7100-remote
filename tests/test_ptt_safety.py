"""PTT must never be left keyed by a lost or slow CI-V reply.

The mock radio below keeps its own "really keyed" state from the frames it
receives, separate from what the replies say, so a test can drop a reply and
still see whether the transmitter is actually on.
"""
import threading
import time
import types
import unittest
from unittest import mock

from ic7100ctl import server as srv
from ic7100ctl.radio import IC7100
from ic7100ctl.server import RadioServer
from tests.mock_transport import MockCIVTransport

KEY = (0x1c, 0x00, 0x01)
UNKEY = (0x1c, 0x00, 0x00)


def _sig(frame):
    return tuple(frame[4:7]) if len(frame) > 7 else None


class LossyRadio(MockCIVTransport):
    """Drops the reply to chosen frames (the radio still acts on them) and can
    be slow to answer."""

    def __init__(self):
        super().__init__(civ_addr=0x88)
        self.keyed = False
        self.drop = {}             # frame signature -> replies still to drop
        self.delay = {}            # frame signature -> seconds before the reply
        self.step = 0.0            # seconds every transact takes
        self._mx = threading.Lock()

    def transact(self, frame, timeout=None):
        sig = _sig(frame)
        if self.step:
            time.sleep(self.step)
        if sig in self.delay:
            time.sleep(self.delay[sig])
        with self._mx:
            if sig == KEY:
                self.keyed = True
            elif sig == UNKEY:
                self.keyed = False
            if self.drop.get(sig, 0) > 0:
                self.drop[sig] -= 1
                self.sent.append(frame)
                return None            # the radio acted, the reply was lost
        return super().transact(frame, timeout)

    def count(self, sig):
        return sum(1 for f in self.sent if _sig(f) == sig)


def _wait(cond, secs):
    end = time.monotonic() + secs
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return cond()


class WatchdogTests(unittest.TestCase):
    """The watchdog alone, no poll loop (its PTT reads would muddy the counts)."""

    def setUp(self):
        self.t = LossyRadio()
        self.r = IC7100(self.t)
        self.r.data_mode = True            # keep the frames to just the key/unkey
        self.s = RadioServer(self.r, host='127.0.0.1', port=0)
        self.wd = threading.Thread(target=self.s._ptt_watchdog, daemon=True)
        self.wd.start()
        p = mock.patch.object(srv, 'PTT_HOLD_TIMEOUT', 0.3)
        p.start()
        self.addCleanup(p.stop)

    def tearDown(self):
        self.s._poll_stop.set()
        self.wd.join(3)

    def hold(self, **extra):
        return srv._cmd_ptt(self.r, dict(cmd='ptt', state=True, hold=True, **extra))

    def test_an_unconfirmed_unkey_is_retried_until_the_radio_confirms(self):
        self.assertTrue(self.hold()['ok'])
        self.assertTrue(self.t.keyed)
        # The first unkey is lost to RF on the CI-V line: neither acted on nor
        # answered, so the radio keeps transmitting.
        orig = self.t.transact
        calls = []

        def first_unkey_ignored(frame, timeout=None):
            if _sig(frame) == UNKEY and not calls:
                calls.append(1)
                self.t.sent.append(frame)
                return None                # neither acted on nor answered
            return orig(frame, timeout)

        self.t.transact = first_unkey_ignored
        self.assertTrue(_wait(lambda: not self.t.keyed, 3.0), 'radio left keyed')
        self.assertGreaterEqual(self.t.count(UNKEY), 2)
        self.assertIsNone(self.r._ptt_deadline)

    def test_a_key_whose_reply_was_lost_is_still_unkeyed(self):
        self.t.drop[KEY] = 1
        self.assertFalse(self.hold()['ok'])    # no reply: the server can't know
        self.assertTrue(self.t.keyed)          # ...but the radio is transmitting
        self.assertFalse(self.r.transmitting)
        self.assertTrue(_wait(lambda: not self.t.keyed, 2.0), 'radio left keyed')

    def test_a_slow_key_up_still_ends_with_a_deadline(self):
        self.t.delay[KEY] = 0.8                # longer than the 0.3 s hold timeout
        self.assertTrue(self.hold()['ok'])
        self.assertIsNotNone(self.r._ptt_deadline, 'keyed with no deadline')
        self.assertTrue(_wait(lambda: not self.t.keyed, 2.0), 'radio left keyed')

    def test_an_unconfirmed_release_is_retried(self):
        self.assertTrue(self.hold()['ok'])
        calls = []
        orig = self.t.transact

        def first_unkey_ignored(frame, timeout=None):
            if _sig(frame) == UNKEY and not calls:
                calls.append(1)
                self.t.sent.append(frame)
                return None
            return orig(frame, timeout)

        self.t.transact = first_unkey_ignored
        r = srv._cmd_ptt(self.r, dict(cmd='ptt', state=False))
        self.assertFalse(r['ok'])
        self.assertTrue(self.t.keyed)
        self.assertTrue(_wait(lambda: not self.t.keyed, 3.0), 'radio left keyed')

    def test_keepalives_hold_the_key_and_a_late_one_never_rekeys(self):
        self.assertTrue(self.hold()['ok'])
        for _ in range(4):                     # 0.6 s, twice the timeout
            time.sleep(0.15)
            self.assertTrue(self.hold(keepalive=True)['ptt'])
        self.assertTrue(self.t.keyed)
        self.assertTrue(_wait(lambda: not self.t.keyed, 2.0))
        n = self.t.count(KEY)
        self.hold(keepalive=True)
        self.assertEqual(self.t.count(KEY), n)
        self.assertFalse(self.t.keyed)


class DataModeTests(unittest.TestCase):
    def test_data_mode_stays_on_until_the_unkey_is_confirmed(self):
        t = LossyRadio()
        r = IC7100(t)
        self.assertTrue(r.set_ptt(True))       # engages DATA itself
        data_off = lambda: sum(1 for f in t.sent if f[4:6] == b'\x1a\x06' and f[6] == 0x00)
        t.drop[UNKEY] = 1
        self.assertFalse(r.set_ptt(False))
        self.assertEqual(data_off(), 0, 'DATA switched off while maybe still keyed')
        self.assertTrue(r._we_set_data_mode)
        self.assertTrue(r.set_ptt(False))      # the retry
        self.assertEqual(data_off(), 1)
        self.assertFalse(r._we_set_data_mode)


class PttLockTests(unittest.TestCase):
    def test_a_key_and_an_unkey_never_interleave(self):
        t = LossyRadio()
        t.step = 0.03
        r = IC7100(t)
        r.split = True                         # key-up = DATA, swap, DATA, swap, key
        a = threading.Thread(target=r.set_ptt, args=(True,))
        a.start()
        time.sleep(0.04)                       # B arrives in the middle of A
        r.set_ptt(False)
        a.join()
        sigs = [_sig(f) for f in t.sent]
        self.assertLess(sigs.index(KEY), sigs.index(UNKEY))
        swaps = [i for i, f in enumerate(t.sent) if f[4:6] == b'\x07\xb0']
        self.assertTrue(all(i < sigs.index(KEY) or i > sigs.index(UNKEY) for i in swaps[:2]),
                        'the unkey ran in the middle of the key-up')


class TxGateTests(unittest.TestCase):
    def test_no_mic_audio_once_the_deadline_has_passed(self):
        from ic7100ctl import webrtc
        radio = types.SimpleNamespace(transmitting=False, _ptt_deadline=time.monotonic() - 0.1)
        self.assertFalse(webrtc.WebRTCBridge._tx_gate(types.SimpleNamespace(radio=radio)))


class RadioRespondingTests(unittest.TestCase):
    def test_one_threshold_for_slow_polling_and_the_status(self):
        t = MockCIVTransport()
        r = IC7100(t)
        s = RadioServer(r, host='127.0.0.1', port=0)
        from ic7100ctl.civ import CIVTransport
        n = CIVTransport.QUIET_AFTER_TIMEOUTS
        t.QUIET_AFTER_TIMEOUTS = n
        t.consecutive_timeouts = n - 1
        s._refresh_state()
        self.assertTrue(s.state['radio_responding'])
        self.assertFalse(srv._radio_silent(t))
        t.consecutive_timeouts = n
        s._refresh_state()
        self.assertFalse(s.state['radio_responding'])
        self.assertTrue(srv._radio_silent(t))


class CaptureStopRaceTests(unittest.TestCase):
    def test_stop_during_a_retry_never_leaves_a_new_arecord(self):
        from ic7100ctl.audio import AlsaCapture

        class Eof:
            class stdout:
                @staticmethod
                def read(n): return b''
            def poll(self): return 1
            def terminate(self): pass
            def wait(self, timeout=None): pass
            def kill(self): pass

        class StopsDuringWait(threading.Event):
            # stop() lands just after the retry wait ends, before the respawn
            def wait(self, timeout=None):
                self.set()
                return False

        with mock.patch('ic7100ctl.audio.subprocess.Popen', side_effect=lambda *a, **k: Eof()) as popen:
            cap = AlsaCapture('null')
            cap._stop = StopsDuringWait()
            cap._proc = Eof()
            cap._read_loop()
        self.assertEqual(popen.call_count, 0, 'arecord respawned after stop()')


if __name__ == '__main__':
    unittest.main()
