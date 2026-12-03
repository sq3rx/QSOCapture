"""TCI transmit handling: transmissions must appear as silence in recordings."""

import os
import sys
import time
import unittest

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import audio_manager
import config as config_module


def _cfg(channels=1, continuous=False, sample_rate=8000):
    cfg = config_module.AppConfig()
    cfg.audio_mode = "tci"
    cfg.channels = channels
    cfg.sample_rate = sample_rate
    cfg.continuous_recording = continuous
    cfg.pre_roll = 1.0
    cfg.post_roll = 1.0
    return cfg


def _pcm(seconds, sample_rate, value=1000):
    frames = int(round(seconds * sample_rate))
    return np.full((frames, 1), value, dtype=np.int16)


class TCITransmitSilenceTest(unittest.TestCase):
    def _source(self, channels=1, continuous=False):
        source = audio_manager.TCIAudioSource(_cfg(channels, continuous), "RX1")
        source._running = True
        return source

    @staticmethod
    def _frame(samples, rx=0, sample_rate=8000, stream_type=1, channels=1):
        """Build a TCI binary audio frame (64-byte header + int16 samples)."""
        header = np.zeros(16, dtype=np.uint32)
        header[0] = rx
        header[1] = sample_rate
        header[2] = 0  # int16
        header[5] = len(samples)
        header[6] = stream_type  # RX_AUDIO_STREAM
        header[7] = channels
        payload = np.asarray(samples, dtype=np.int16).reshape(-1)
        return header.tobytes() + payload.tobytes()

    def test_frames_during_transmission_are_recorded_as_silence(self):
        src = self._source()
        sr = src.sample_rate
        src._handle_tci_text("TRX:0,true;")
        self.assertTrue(src._trx_transmitting(0))

        src._push_pcm(_pcm(0.25, sr), 0)
        data = src.buffer.snapshot_all()
        self.assertEqual(data.shape[0], int(0.25 * sr))
        self.assertFalse(np.any(data))

        src._handle_tci_text("TRX:0,false;")
        src._push_pcm(_pcm(0.1, sr), 0)
        data = src.buffer.snapshot_all()
        self.assertTrue(np.all(data[-int(0.1 * sr):] == 1000))

    def test_audio_gap_is_filled_with_silence(self):
        src = self._source()
        sr = src.sample_rate
        src._push_pcm(_pcm(0.5, sr), 0)
        # Simulate two seconds without audio (the radio was transmitting).
        # The arriving block covers the last 0.5 s of that pause.
        src._last_write_ts[0] = time.monotonic() - 2.0
        src._push_pcm(_pcm(0.5, sr), 0)

        data = src.buffer.snapshot_all()
        self.assertAlmostEqual(data.shape[0] / sr, 2.5, delta=0.05)
        self.assertTrue(np.all(data[:int(0.4 * sr)] == 1000))
        self.assertFalse(np.any(data[int(0.6 * sr):int(1.9 * sr)]))
        self.assertTrue(np.all(data[-int(0.4 * sr):] == 1000))

    def test_paused_stream_during_transmission_is_filled_with_silence(self):
        src = self._source()
        sr = src.sample_rate
        src._push_pcm(_pcm(0.5, sr), 0)
        src._handle_tci_text("TRX:0,true;")
        # No audio arrives while the radio transmits.
        src._handle_tci_text("TRX:0,false;")
        src._last_write_ts[0] = time.monotonic() - 3.0
        src._push_pcm(_pcm(0.5, sr), 0)

        data = src.buffer.snapshot_all()
        self.assertAlmostEqual(data.shape[0] / sr, 3.5, delta=0.05)
        self.assertTrue(np.all(data[:int(0.4 * sr)] == 1000))
        self.assertFalse(np.any(data[int(0.6 * sr):int(2.9 * sr)]))
        self.assertTrue(np.all(data[-int(0.4 * sr):] == 1000))

    def test_bursty_delivery_does_not_add_silence(self):
        src = self._source()
        sr = src.sample_rate
        # A server may deliver a longer block after an equally long pause.
        src._push_pcm(_pcm(0.5, sr), 0)
        src._last_write_ts[0] = time.monotonic() - 0.5
        src._push_pcm(_pcm(0.5, sr), 0)

        data = src.buffer.snapshot_all()
        self.assertEqual(data.shape[0], int(1.0 * sr))
        self.assertTrue(np.all(data == 1000))

    def test_transmission_silences_only_its_receiver(self):
        src = self._source(channels=2)
        sr = src.sample_rate
        src._handle_tci_text("TRX:1,true;")
        src._push_pcm(_pcm(0.1, sr), 0)
        src._push_pcm(_pcm(0.1, sr), 1)

        self.assertTrue(np.all(src.rx1_buf.snapshot_all() == 1000))
        self.assertFalse(np.any(src.rx2_buf.snapshot_all()))

    def test_silence_reaches_continuous_recording(self):
        src = self._source(continuous=True)
        sr = src.sample_rate
        src._handle_tci_text("TRX:0,true;")
        src._push_pcm(_pcm(0.2, sr), 0)

        rx_label, frames = src._cont_queue.get_nowait()
        self.assertEqual(rx_label, "RX1")
        self.assertEqual(frames.shape[0], int(0.2 * sr))
        self.assertFalse(np.any(frames))

    def test_status_reports_transmission_and_silence(self):
        src = self._source()
        sr = src.sample_rate
        src._handle_tci_text("TRX:0,true;")
        src._push_pcm(_pcm(0.5, sr), 0)

        status = src.get_status()
        self.assertTrue(status["tx_active"])
        self.assertAlmostEqual(status["silence_filled_sec"], 0.5, places=1)

        src._handle_tci_text("TRX:0,false;")
        self.assertFalse(src.get_status()["tx_active"])

    def test_tune_is_treated_as_transmission(self):
        src = self._source()
        src._handle_tci_text("TUNE:0,true;")
        self.assertTrue(src._trx_transmitting(0))
        src._push_pcm(_pcm(0.1, src.sample_rate), 0)
        self.assertFalse(np.any(src.buffer.snapshot_all()))

    def test_trx_parsing_variants(self):
        src = self._source()
        for message in ("trx:0,1;", "TRX:0,TRUE;", "TRX:0, true ,tci;"):
            src._handle_tci_text(message)
            self.assertTrue(src._trx_transmitting(0), message)
            src._handle_tci_text("TRX:0,false;")
            self.assertFalse(src._trx_transmitting(0), message)

    def test_read_requests_and_other_commands_are_ignored(self):
        src = self._source()
        src._handle_tci_text("TRX:0;VFO:0,0,14074000;MODULATION:0,usb;")
        self.assertFalse(src._trx_transmitting(0))

    def test_text_messages_are_routed_from_the_decoder(self):
        src = self._source()
        src._handle_tci_message("TRX:0,true;")
        self.assertTrue(src._trx_transmitting(0))

    def test_binary_frames_are_muted_through_the_message_handler(self):
        src = self._source()
        sr = src.sample_rate
        src._handle_tci_message("TRX:0,true;")
        src._handle_tci_message(self._frame(_pcm(0.2, sr), sample_rate=sr))

        data = src.buffer.snapshot_all()
        self.assertEqual(data.shape[0], int(0.2 * sr))
        self.assertFalse(np.any(data))


if __name__ == "__main__":
    unittest.main(verbosity=2)
