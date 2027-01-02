"""Small local audio tests for the bench pack converter."""

import importlib.util
import io
import os
import contextlib
import shutil
import unittest
import uuid
import wave

import numpy as np

from tools import bench_pack


@contextlib.contextmanager
def bench_temp_dir():
    path = os.path.join(os.path.dirname(__file__), "bench-" + uuid.uuid4().hex)
    os.mkdir(path)
    try:
        yield path
    finally:
        shutil.rmtree(path)


def wav_bytes():
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(8000)
        wav.writeframes((np.sin(np.arange(8000) * .1) * 10000).astype("<i2").tobytes())
    return buffer.getvalue()


class SpeakerLabelTests(unittest.TestCase):
    def test_speaker_zero_is_not_blank(self):
        self.assertEqual(bench_pack.as_label(0), "0")
        self.assertEqual(bench_pack.as_label(None), "")
        self.assertEqual(bench_pack.as_label(" a\tb "), "a b")


class PackTests(unittest.TestCase):
    def test_tree_converts_and_skips(self):
        with bench_temp_dir() as root:
            tree, out = os.path.join(root, "audio"), os.path.join(root, "out")
            os.mkdir(tree)
            with open(os.path.join(tree, "one.wav"), "wb") as fh:
                fh.write(wav_bytes())
            with open(os.path.join(tree, "two.wav"), "wb") as fh:
                fh.write(wav_bytes())
            transcript = os.path.join(root, "text.tsv")
            with open(transcript, "w", encoding="utf-8") as fh:
                fh.write("one\tHello there\ntwo\tIGNORE_TIME_SEGMENT_IN_SCORING\n")
            count = bench_pack.convert([], out, tree=tree, ext="wav",
                                       transcripts=transcript,
                                       skip_regex="IGNORE_TIME_SEGMENT_IN_SCORING",
                                       group="Scottish")
            self.assertEqual(count, 1)
            with wave.open(os.path.join(out, "clip-000000.wav"), "rb") as wav:
                self.assertEqual((wav.getframerate(), wav.getnchannels(), wav.getsampwidth()),
                                 (16000, 1, 2))
            with open(os.path.join(out, "manifest.tsv"), encoding="utf-8") as fh:
                self.assertEqual(fh.read(),
                                 "#cols:path\ttext\tspeaker\tgroup\n"
                                 "clip-000000.wav\tHello there\t\tScottish\n")

    @unittest.skipUnless(importlib.util.find_spec("pyarrow"), "pyarrow is absent")
    def test_parquet_audio_bytes(self):
        import pyarrow as pa
        import pyarrow.parquet as pq

        with bench_temp_dir() as root:
            shard = os.path.join(root, "one.parquet")
            pq.write_table(pa.table({"audio": [{"bytes": wav_bytes(), "path": "one.wav"}],
                                     "text": ["Hello"], "speaker": ["s1"]}), shard)
            out = os.path.join(root, "out")
            self.assertEqual(bench_pack.convert([shard], out, speaker_col="speaker",
                                                group="Irish"), 1)
            with open(os.path.join(out, "manifest.tsv"), encoding="utf-8") as fh:
                self.assertIn("clip-000000.wav\tHello\ts1\tIrish", fh.read())

    def test_missing_pyarrow_is_clear(self):
        if importlib.util.find_spec("pyarrow"):
            self.skipTest("pyarrow is installed")
        with self.assertRaisesRegex(RuntimeError, "needs pyarrow"):
            bench_pack.convert(["missing.parquet"], "unused")


if __name__ == "__main__":
    unittest.main()
