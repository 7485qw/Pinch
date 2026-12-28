"""Steam Link OSC, calibration, and optional end-to-end Windows host tests."""
import json
import math
import os
from pathlib import Path
import socket
import struct
import tempfile
import time
import unittest
from unittest.mock import patch

from headset import names
from output_vrcft import samples
from pinch_osc import _blob_start, _bundle, _message, FT, BLOB_KEYS
from steamlink import SteamLink, parse_osc, port_conflict


def wire_name(key):
    if key.startswith(('LipSuck', 'LipFunneler')):
        key = key[:-1] + key[-1].upper()
    return '/sl/xrfb/facew/' + key


def gaze(x, y, z):
    path = b'/sl/eyeTrackedGazePoint\0'
    return path + bytes(-len(path) % 4) + b',fff\0\0\0\0' + struct.pack('>fff', x, y, z)


def tracking_packets(**fields):
    messages = [_message(wire_name(name), fields.get(name, 0.)) for name in names]
    return [_bundle(messages[i:i+20]) for i in range(0, len(messages), 20)]


class SteamLinkTest(unittest.TestCase):
    @unittest.skipUnless(os.name == 'nt', 'Pinch UI uses the Windows tracking host')
    def test_input_preferences(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, LOCALAPPDATA=tmp):
            from pinch_pico import input_preferences
            folder = Path(tmp)
            self.assertEqual(input_preferences(folder), ('1.0.0', 9015))
            (folder/'module-version.json').write_text('{"version":"1.0.1"}', 'utf8')
            self.assertEqual(input_preferences(folder), ('1.0.1', 9015))
            settings = folder/'tracking-input.json'
            settings.write_text('{"source":"steamlink","port":15015}', 'utf8')
            self.assertEqual(input_preferences(folder), ('steamlink', 15015))
            settings.write_text('{"source":"steamlink","port":65536}', 'utf8')
            self.assertEqual(input_preferences(folder), ('steamlink', 9015))
            settings.write_text('{"source":"unknown","port":false}', 'utf8')
            self.assertEqual(input_preferences(folder), ('1.0.1', 9015))

    def test_bundles_and_pico_fields(self):
        link = SteamLink(9015)
        link.ingest(_bundle([_bundle([gaze(.2, -.3, -1)])]), 1.)
        self.assertIsNone(link.take_frame(1.))
        for packet in tracking_packets(JawDrop=.4, LipCornerPullerL=.3, EyesClosedR=.75,
                                       LipSuckLt=.8, LipFunnelerRb=.6, EyesLookRightL=.8,
                                       CheekPuffR=.9, TongueOut=.65):
            link.ingest(packet, 1.)
        row, meta, raw = link.take_frame(1.)
        self.assertTrue(meta['complete'] and meta['tongue'])
        self.assertEqual(row.keys(), samples['自然放松'].keys())
        self.assertEqual(len(raw), 74)
        for key, expected in dict(JawOpen=.4, MouthSmile_L=.3, MouthSmile_R=0.,
                                  Openness_R=.25, MouthRollUpper=.4, MouthFunnel=.15,
                                  EyeLookIn_L=.8, CheekPuff=.9, TongueOut=.65,
                                  GazeX_R=math.atan(.2), GazeY_L=math.atan(-.3)).items():
            self.assertAlmostEqual(row[key], expected, msg=key)
        link.ingest(gaze(.3, .1, -1), 1.1)
        self.assertIsNone(link.take_frame(1.1))
        link.ingest(_message(wire_name('JawDrop'), .8), 1.35)
        row, meta, _ = link.take_frame(1.35)
        self.assertFalse(meta['complete'] or meta['tongue'])
        self.assertEqual((row['TongueOut'], row['GazeX_L'], row['MouthSmile_L']), (0., 0., 0.))

    def test_invalid_and_unrelated_packets(self):
        link = SteamLink(9015)
        jaw = _message(wire_name('JawDrop'), .7)
        for packet in (_bundle([jaw]) + b'\0\0', jaw[:-1], _message(wire_name('JawDrop'), math.nan),
                       _message('/avatar/parameters/FT/v2/JawOpen', 1), b'#bundle\0', gaze(1, 0, 0)):
            link.ingest(packet, 1.)
            self.assertIsNone(link.take_frame(1.))
        self.assertEqual(link.values, {})
        self.assertEqual(dict(parse_osc(_message(wire_name('ToungeOut'), 2))), {'TongueOut': 1.})
        self.assertEqual(dict(parse_osc(_message(wire_name('TongueOut'), -2))), {'TongueOut': 0.})

    def test_older_63_weights_and_per_eye_fallback(self):
        link = SteamLink(9015)
        fields = [_message(wire_name(key), 0.) for key in names[:63]]
        for side, x in (('Left', -.5), ('Right', .25)):
            fields.append(_message('/avatar/parameters/'+side+'EyeX', x))
            fields.append(_message('/avatar/parameters/'+side+'EyeY', 0.))
        for start in range(0, len(fields), 19):
            link.ingest(_bundle(fields[start:start+19]), 1.)
        row, meta, _ = link.take_frame(1.)
        self.assertTrue(meta['complete'])
        self.assertFalse(meta['tongue'])
        self.assertAlmostEqual(row['GazeX_L'], -math.pi/8)
        self.assertAlmostEqual(row['GazeX_R'], math.pi/16)

    def test_port_conflicts(self):
        osc = dict(input_ip='0.0.0.0', input_port=9001, output_ip='127.0.0.1', output_port=9000)
        self.assertTrue(port_conflict(osc, 9001))
        self.assertTrue(port_conflict(osc, 9000))
        self.assertFalse(port_conflict(osc, 9015))

    @unittest.skipUnless(Path('host/PicoHost.dll').is_file(), 'Build PicoHost to test the real VRCFT output')
    def test_windows_host(self):
        import pico_solo
        with tempfile.TemporaryDirectory() as tmp, patch.object(pico_solo, 'LOCAL', Path(tmp)):
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sink, \
                    socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
                sink.bind(('127.0.0.1', 0))
                sink.settimeout(.025)
                config = dict(input_ip='127.0.0.1', input_port=0,
                              output_ip='127.0.0.1', output_port=sink.getsockname()[1])
                (Path(tmp)/'osc.json').write_text(json.dumps(config))
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as occupied:
                    occupied.bind(('127.0.0.1', 0))
                    address = occupied.getsockname()
                    session = pico_solo.Session(steamlink_port=address[1])
                    self.addCleanup(session.close)
                    session.settings = (False, 0., True, 0.)
                    deadline = time.monotonic() + 2
                    while not session.steamlink.error and time.monotonic() < deadline:
                        time.sleep(.01)
                    self.assertTrue(session.steamlink.error)
                try:
                    self.assertFalse((session.dir/'VRCFTPicoModule.dll').exists())
                    packets = [gaze(.25, -.2, -1)] + tracking_packets(
                        JawDrop=.8, EyesClosedL=.75, LipCornerPullerR=.35, TongueOut=.42)

                    def feed_until(ready, prefix=b'/tracking/face/v1'):
                        end = time.monotonic() + 5
                        while time.monotonic() < end:
                            for packet in packets:
                                sender.sendto(packet, address)
                            try:
                                response = sink.recv(4096)
                            except socket.timeout:
                                continue
                            if response.startswith(prefix) and ready():
                                return response
                            time.sleep(.01)
                        self.fail((session.status, session.report, session.steamlink.error))

                    response = feed_until(lambda: session.count > 0)
                    start = _blob_start(response)
                    self.assertIsNotNone(start)
                    self.assertAlmostEqual(response[start + BLOB_KEYS[FT+'JawOpen']]/255, .8, delta=.005)
                    self.assertAlmostEqual(session.row['EyeOpenLeft'], .25)
                    self.assertAlmostEqual(session.row['MouthCornerPullRight'], .35)
                    self.assertAlmostEqual(session.row['TongueOut'], .42)
                    self.assertTrue(session.frames[-1][2]['complete'])
                    session.settings = (True, 1., True, 0.)
                    feed_until(lambda: struct.unpack_from('<q', session.mem, 304)[0] > 0)
                    time.sleep(.3)
                    stopped = session.count
                    sender.sendto(gaze(.2, .3, -1), address)
                    time.sleep(.1)
                    self.assertEqual(stopped, session.count)
                    feed_until(lambda: session.count > stopped)
                    # Route the same live input through a discovered legacy/v2 avatar layout.
                    session.endpoint = (sink.getsockname()[1], 'test', {
                        'FT/v2/JawOpen': 'f', 'LeftEyeLid': 'f'
                    }, False, '')
                    response = feed_until(lambda: not session.native_face, b'#bundle')
                    self.assertIn(b'/avatar/parameters/FT/v2/JawOpen', response)
                    self.assertIn(b'/avatar/parameters/LeftEyeLid', response)
                finally:
                    session.close()
                self.assertFalse(any(t.is_alive() for t in session.threads))


if __name__ == '__main__':
    unittest.main()
