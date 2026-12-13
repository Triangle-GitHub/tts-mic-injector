# -*- coding: utf-8 -*-
"""测试 AudioPlayer 的纯逻辑部分（下混 / 音量），以及 AudioDevice 的语义。

纯 PCM 逻辑已经搬到 audio/pcm.py，两个平台共用，所以这组用例不依赖 pyaudio，
在任何平台都能跑。
"""

import os
import struct
import sys
import tempfile
import threading
import types
import unittest
import wave
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from audio.device import AudioDevice
from audio.pcm import PULSE_FORMATS, downmix_mono, scale_volume


class TestDownmix(unittest.TestCase):
    """downmix_mono() — PCM 多声道→单声道。"""

    def test_stereo_16bit_positive(self):
        stereo = struct.pack("<hh", 1000, 2000)  # L=1000, R=2000
        mono = downmix_mono(stereo, 2, 2)
        self.assertEqual(struct.unpack("<h", mono)[0], (1000 + 2000) // 2)

    def test_stereo_16bit_negative(self):
        stereo = struct.pack("<hh", -100, -200)
        mono = downmix_mono(stereo, 2, 2)
        self.assertEqual(struct.unpack("<h", mono)[0], (-100 + -200) // 2)

    def test_stereo_16bit_mixed_sign(self):
        stereo = struct.pack("<hh", -1000, 500)
        mono = downmix_mono(stereo, 2, 2)
        self.assertEqual(struct.unpack("<h", mono)[0], (-1000 + 500) // 2)

    def test_stereo_multi_frame(self):
        frames = [(100, 200), (-300, -400), (32767, -32768)]
        data = b"".join(struct.pack("<hh", l, r) for l, r in frames)
        mono = downmix_mono(data, 2, 2)
        values = struct.unpack("<%dh" % len(frames), mono)
        self.assertEqual(values,
                         tuple((l + r) // 2 for l, r in frames))

    def test_4channel_general(self):
        data = struct.pack("<hhhh", 100, 200, 300, 400)
        mono = downmix_mono(data, 2, 4)
        self.assertEqual(struct.unpack("<h", mono)[0], (100 + 200 + 300 + 400) // 4)

    def test_mono_input_untouched(self):
        data = struct.pack("<hh", 1000, -1000)
        self.assertEqual(downmix_mono(data, 2, 1), data)


class TestScaleVolume(unittest.TestCase):
    """scale_volume() — 逐 chunk 调音量。"""

    def test_full_volume_is_noop(self):
        data = struct.pack("<hh", 1000, -1000)
        self.assertEqual(scale_volume(data, 2, 1.0), data)

    def test_half_volume(self):
        data = struct.pack("<h", 1000)
        self.assertEqual(struct.unpack("<h", scale_volume(data, 2, 0.5))[0], 500)

    def test_clipping(self):
        data = struct.pack("<h", 20000)
        self.assertEqual(struct.unpack("<h", scale_volume(data, 2, 3.0))[0], 32767)

    def test_clipping_negative(self):
        data = struct.pack("<h", -20000)
        self.assertEqual(struct.unpack("<h", scale_volume(data, 2, 3.0))[0], -32768)

    def test_non_16bit_untouched(self):
        data = b"\x01\x02\x03"
        self.assertEqual(scale_volume(data, 3, 0.5), data)


class TestAudioDevice(unittest.TestCase):
    """AudioDevice 是不可变值对象，两端共用。"""

    def test_immutable(self):
        d = AudioDevice(id=3, label="Speaker")
        with self.assertRaises(Exception):
            d.label = "other"  # frozen dataclass

    def test_str_is_label(self):
        self.assertEqual(str(AudioDevice(id="x", label="TTS Mic")), "TTS Mic")

    def test_virtual_flag(self):
        self.assertFalse(AudioDevice(id=1, label="a").is_virtual)
        self.assertTrue(AudioDevice(id="s", label="a", is_virtual=True).is_virtual)

    def test_pulse_format_table(self):
        self.assertEqual(PULSE_FORMATS[2], "s16le")
        self.assertEqual(PULSE_FORMATS[1], "u8")
        self.assertNotIn(5, PULSE_FORMATS)


class TestWindowsAudioPlayerMonitorAndHandles(unittest.TestCase):
    """Windows AudioPlayer 的 Host API 过滤、系统默认监听及 WAV 句柄关闭测试。"""

    @staticmethod
    def _make_fake_pyaudio(devices, default_api=0, default_out_idx=1, open_side_effect=None):
        pa_mod = types.ModuleType("pyaudio")
        pa_mod.paInt16 = 8

        fake_instance = MagicMock()
        fake_instance.get_default_host_api_info.return_value = {"index": default_api}
        fake_instance.get_device_count.return_value = len(devices)
        fake_instance.get_device_info_by_index.side_effect = lambda i: devices[i]
        fake_instance.get_default_output_device_info.return_value = devices[default_out_idx]
        fake_instance.get_format_from_width.return_value = 8
        if open_side_effect is not None:
            fake_instance.open.side_effect = open_side_effect
        else:
            fake_instance.open.return_value = MagicMock()

        pa_mod.PyAudio = MagicMock(return_value=fake_instance)
        return pa_mod, fake_instance

    def test_list_output_devices_filters_default_host_api_and_virtual_mic(self):
        from audio import player as player_mod

        devices = [
            {"index": 0, "name": "Speakers (Realtek)", "maxOutputChannels": 2, "hostApi": 0},
            {"index": 1, "name": "Headphones (USB)", "maxOutputChannels": 2, "hostApi": 0},
            {"index": 2, "name": "CABLE Input (VB-Audio Virtual C", "maxOutputChannels": 2, "hostApi": 0},
            {"index": 3, "name": "Speakers (Realtek)", "maxOutputChannels": 2, "hostApi": 1},
            {"index": 4, "name": "Headphones (USB)", "maxOutputChannels": 2, "hostApi": 2},
            {"index": 5, "name": "Mic In", "maxOutputChannels": 0, "hostApi": 0},
        ]
        pa_mod, _ = self._make_fake_pyaudio(devices, default_api=0)
        with patch.object(player_mod, "pyaudio", pa_mod):
            out = player_mod.AudioPlayer.list_output_devices()
            self.assertEqual(
                [(d.id, d.label) for d in out],
                [(0, "Speakers (Realtek)"), (1, "Headphones (USB)")],
            )
            vm = player_mod.AudioPlayer.find_virtual_mic()
            self.assertEqual(vm.id, 2)
            self.assertTrue(vm.is_virtual)

    def test_play_closes_wav_handle_on_open_error(self):
        from audio import player as player_mod

        fd, wav_path = tempfile.mkstemp(suffix=".wav")
        os.close(fd)
        with wave.open(wav_path, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(24000)
            wf.writeframes(struct.pack("<hh", 100, -100))

        devices = [
            {"index": 0, "name": "CABLE Input (VB-Audio Virtual Cable)", "maxOutputChannels": 2, "hostApi": 0},
            {"index": 1, "name": "Headphones", "maxOutputChannels": 2, "hostApi": 0},
        ]
        pa_mod, _ = self._make_fake_pyaudio(devices, open_side_effect=OSError("device error"))
        ap = player_mod.AudioPlayer(device=AudioDevice(id=0, label="CABLE Input", is_virtual=True))
        with patch.object(player_mod, "pyaudio", pa_mod):
            with self.assertRaises(OSError):
                ap.play(wav_path, threading.Event(), monitor=True, monitor_device=None)
        os.unlink(wav_path)
        self.assertFalse(os.path.exists(wav_path))

    def test_play_system_default_omits_index_and_skips_vbcable_echo(self):
        from audio import player as player_mod

        fd, wav_path = tempfile.mkstemp(suffix=".wav")
        os.close(fd)
        try:
            with wave.open(wav_path, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(24000)
                wf.writeframes(struct.pack("<hh", 100, -100))

            devices = [
                {"index": 0, "name": "CABLE Input (VB-Audio Virtual Cable)", "maxOutputChannels": 2, "hostApi": 0},
                {"index": 1, "name": "Headphones (USB)", "maxOutputChannels": 2, "hostApi": 0},
            ]

            pa_mod, pa_inst = self._make_fake_pyaudio(devices, default_out_idx=1)
            ap = player_mod.AudioPlayer(device=AudioDevice(id=0, label="CABLE Input", is_virtual=True))
            with patch.object(player_mod, "pyaudio", pa_mod):
                self.assertTrue(ap.play(wav_path, threading.Event(), monitor=True, monitor_device=None))
            self.assertEqual(pa_inst.open.call_count, 2)
            self.assertEqual(pa_inst.open.call_args_list[0].kwargs["output_device_index"], 0)
            self.assertNotIn("output_device_index", pa_inst.open.call_args_list[1].kwargs)

            pa_mod2, pa_inst2 = self._make_fake_pyaudio(devices, default_out_idx=0)
            ap2 = player_mod.AudioPlayer(device=AudioDevice(id=0, label="CABLE Input", is_virtual=True))
            with patch.object(player_mod, "pyaudio", pa_mod2):
                self.assertTrue(ap2.play(wav_path, threading.Event(), monitor=True, monitor_device=None))
            self.assertEqual(pa_inst2.open.call_count, 1)
            self.assertEqual(pa_inst2.open.call_args_list[0].kwargs["output_device_index"], 0)
        finally:
            if os.path.exists(wav_path):
                os.unlink(wav_path)


if __name__ == "__main__":
    unittest.main()
