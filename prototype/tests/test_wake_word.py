import asyncio
import json
import tempfile
import threading
import unittest
import struct
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from audio.controller import AudioController
from core.wake_word import LocalWakeDetector, accepted_result, downsample_48k


def result(text="ripley", confidence=0.95, word="ripley"):
    return json.dumps({"text": text, "result": [{"word": word, "conf": confidence}]})


class WakeDetectorTests(unittest.TestCase):
    def test_exact_final_word_only(self):
        self.assertTrue(accepted_result(result()))
        for payload in (result("hey ripley"), result("ripley", 0.5),
                        result("[unk]"), result(word="really"),
                        result(confidence=float("nan")), '{"partial":"ripley"}',
                        '{"text":"ripley"}', "invalid"):
            self.assertFalse(accepted_result(payload), payload)

    def test_resample(self):
        raw = struct.pack("<hhhhhh", 3, 6, 9, -3, -6, -9)
        self.assertEqual(downsample_48k(raw), struct.pack("<hh", 6, -6))
        with self.assertRaises(ValueError):
            downsample_48k(b"bad")

    def test_local_model_and_final_results_only(self):
        model = Mock()
        model.vosk_model_find_word.return_value = 42
        rec = Mock()
        rec.AcceptWaveform.side_effect = [False, True, True]
        rec.Result.side_effect = [result("[unk]"), result()]
        vosk = SimpleNamespace(SetLogLevel=Mock(), Model=Mock(return_value=model),
                               KaldiRecognizer=Mock(return_value=rec))
        with tempfile.TemporaryDirectory() as path, patch.dict(sys.modules, {"vosk": vosk}):
            detector = LocalWakeDetector(path)
            reads = Mock(return_value=bytes(8640))
            self.assertTrue(detector.wait(reads, threading.Event()))
            self.assertEqual(reads.call_count, 3)
            self.assertEqual(vosk.Model.call_args.kwargs["model_path"], path)
            self.assertEqual(json.loads(vosk.KaldiRecognizer.call_args.args[2]), ["ripley", "[unk]"])
            rec.PartialResult.assert_not_called()
            rec.SetWords.assert_called_once_with(True)

    def test_missing_vocabulary_fails_closed(self):
        model = Mock()
        model.vosk_model_find_word.return_value = -1
        vosk = SimpleNamespace(SetLogLevel=Mock(), Model=Mock(return_value=model),
                               KaldiRecognizer=Mock())
        with tempfile.TemporaryDirectory() as path, patch.dict(sys.modules, {"vosk": vosk}):
            with self.assertRaisesRegex(ValueError, "cannot verify"):
                LocalWakeDetector(path)
            vosk.KaldiRecognizer.assert_not_called()

    def test_stop_during_capture_discards_block_without_recognition(self):
        detector = LocalWakeDetector.__new__(LocalWakeDetector)
        rec = Mock()
        detector.new_session = Mock(return_value=rec)
        stop = threading.Event()
        def read(_):
            stop.set()
            return bytes(8640)
        self.assertFalse(detector.wait(read, stop))
        rec.AcceptWaveform.assert_not_called()


class WakeLoopTests(unittest.IsolatedAsyncioTestCase):
    async def test_rearms_after_conversation_and_stops_if_disarmed(self):
        controller = AudioController(Mock())
        ws = AsyncMock()
        controller.wait_for_wake = AsyncMock(side_effect=[True, True, False])
        controller.continuous = AsyncMock(return_value=None)
        await controller.wake_loop(ws)
        self.assertEqual(controller.continuous.await_count, 2)
        ws.send.assert_not_awaited()

    async def test_pending_confirmation_pauses_rearming(self):
        controller = AudioController(Mock())
        controller.wait_for_wake = AsyncMock(return_value=True)
        controller.continuous = AsyncMock(return_value="research cats")
        self.assertEqual(await controller.wake_loop(AsyncMock()), "research cats")
        controller.wait_for_wake.assert_awaited_once()
