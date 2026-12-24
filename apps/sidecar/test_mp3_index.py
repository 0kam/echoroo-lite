"""Clips from an MP3 are decoded from a kept frame offset, not by reading the file from its start."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
import soundfile as sf

import audio


class Mp3IndexCheck(unittest.TestCase):
    def test_clips_match_the_whole_decode_and_read_little(self):
        with tempfile.TemporaryDirectory() as temp, mock.patch.object(audio, "index_dir", Path(temp) / "index"):
            rng = np.random.default_rng(0)
            for name, rate, channels in (("mono.mp3", 32000, 1), ("stereo.mp3", 44100, 2), ("low.mp3", 16000, 1)):
                path = Path(temp) / name
                sf.write(path, rng.normal(0, .1, (rate * 40, channels)).astype("float32"), rate)
                whole, _ = sf.read(path, dtype="float32", always_2d=True)
                stat = path.stat()
                self.assertIsNotNone(audio._mp3_index(str(path), stat.st_size, stat.st_mtime_ns), name)
                read = []
                real = open

                def counted(*args):
                    file = real(*args)
                    inner = file.read
                    file_read = lambda size=-1: (read.append(len(data := inner(size))), data)[1]
                    return mock.MagicMock(__enter__=lambda _: mock.MagicMock(seek=file.seek, read=file_read),
                                          __exit__=lambda *_: file.close())

                with mock.patch.object(audio, "open", counted, create=True):
                    for start, stop in ((1, 500), (rate, rate * 4), (rate * 36, rate * 39), (len(whole) - rate, len(whole))):
                        got, _, _ = audio.read_samples(path, start, stop, reference=True)
                        want = whole[start:stop].mean(axis=1) if channels > 1 else whole[start:stop, 0]
                        self.assertEqual(len(got), stop - start, name)
                        self.assertLess(np.abs(got - want).max(), 1e-6, (name, start))
                        first, _, _ = audio.read_samples(path, start, stop)
                        self.assertLess(np.abs(first - whole[start:stop, 0]).max(), 1e-6, (name, start))
                self.assertLess(max(read), stat.st_size / 3, name)
                # A saved index is used by the next process.
                audio._mp3_index.cache_clear()
                with mock.patch.object(audio, "_mp3_scan", side_effect=AssertionError):
                    self.assertIsNotNone(audio._mp3_index(str(path), stat.st_size, stat.st_mtime_ns))

    def test_a_stereo_file_without_a_length_is_read_to_its_end(self):
        # Recorders write MP3 without a tag frame; its length is then estimated when the file is opened.
        for indexed in (True, False):
            with tempfile.TemporaryDirectory() as temp, mock.patch.object(audio, "index_dir", None):
                path, rate = Path(temp) / "recorder.mp3", 44100
                sf.write(path, np.random.default_rng(2).normal(0, .1, (rate * 25, 2)).astype("float32"), rate,
                         bitrate_mode="CONSTANT", compression_level=.5)
                tagged = path.read_bytes()
                path.write_bytes(tagged[audio._mp3_frame(tagged, 0)[0]:])  # the first frame is the tag
                whole, _ = sf.read(path, dtype="float32", always_2d=True)
                self.assertNotEqual(sf.info(path).frames, len(whole))
                audio._mp3_index.cache_clear()
                with mock.patch.object(audio, "_mp3_scan", (lambda data: None) if not indexed else audio._mp3_scan):
                    samples, _, channels = audio.read_samples(path)
                    self.assertEqual((len(samples), channels), (len(whole), 2))
                    self.assertLess(np.abs(samples - whole[:, 0]).max(), 1e-6)
                    # The seekable WAV made for playback has the promised length, silent past the end of the sound.
                    size, chunks = audio.playback_wav(path)
                    self.assertEqual(sum(len(piece) for piece in chunks(size - 400000, size)), 400000)
                audio._mp3_index.cache_clear()

    def test_a_file_that_is_not_plain_frames_keeps_the_slow_read(self):
        with tempfile.TemporaryDirectory() as temp, mock.patch.object(audio, "index_dir", None):
            path, rate = Path(temp) / "odd.mp3", 32000
            sf.write(path, np.random.default_rng(1).normal(0, .1, rate * 20).astype("float32"), rate)
            sound = path.read_bytes()
            path.write_bytes(sound + os.urandom(20000) + sound)
            stat = path.stat()
            self.assertIsNone(audio._mp3_index(str(path), stat.st_size, stat.st_mtime_ns))
            whole, _ = sf.read(path, dtype="float32")
            got, _, _ = audio.read_samples(path, rate * 5, rate * 8)
            self.assertLess(np.abs(got - whole[rate * 5:rate * 8]).max(), 1e-3)


if __name__ == "__main__":
    unittest.main()
