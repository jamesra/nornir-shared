"""Histogram.Save replaces the file whole, so readers never see a partial histogram.

Histogram XML files are caches the build manager trusts by modification time and later parses with
``Histogram.Load``. Writing in place left a truncated file when the write failed part way, which ``Load``
could not parse while the cache check still treated it as fresh.
"""
from __future__ import annotations

import builtins
import os
import tempfile
import unittest
from unittest import mock

from hypothesis import given, settings
from hypothesis import strategies as st

from nornir_shared.histogram import Histogram


def _histogram(bins: list[int]) -> Histogram:
    return Histogram.Init(minVal=0, maxVal=255, numBins=len(bins), binVals=list(bins))


def _load(path: str) -> Histogram:
    loaded = Histogram.Load(path)
    assert loaded is not None, path
    return loaded


class TestHistogramSave(unittest.TestCase):
    """Save writes the same bytes as before and never leaves a partial file."""

    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self._dir.name, "Histogram.xml")

    def tearDown(self):
        self._dir.cleanup()

    def test_failed_write_keeps_previous_file(self):
        _histogram([1, 2, 3, 4]).Save(self.path)
        with open(self.path, "rb") as f:
            before = f.read()

        real_open = builtins.open

        class _FailingWriter:
            """Writes half of the text, then fails like a full disk or a killed process."""

            def __init__(self, file):
                self._file = file

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self._file.close()
                return False

            def write(self, text):
                self._file.write(text[: len(text) // 2])
                self._file.flush()
                raise OSError("simulated failure part way through the write")

            def close(self):
                self._file.close()

        def failing_open(file, mode="r", *args, **kwargs):
            return _FailingWriter(real_open(file, mode, *args, **kwargs))

        with mock.patch("nornir_shared.histogram.open", failing_open, create=True), self.assertRaises(OSError):
            _histogram([9, 8, 7, 6, 5, 4, 3, 2]).Save(self.path)

        with open(self.path, "rb") as f:
            self.assertEqual(f.read(), before)
        self.assertEqual(os.listdir(self._dir.name), ["Histogram.xml"])
        self.assertEqual(_load(self.path).Bins, [1, 2, 3, 4])

    def test_save_overwrites_existing_file(self):
        _histogram([1, 2, 3, 4]).Save(self.path)
        _histogram([5, 6, 7, 8]).Save(self.path)
        self.assertEqual(_load(self.path).Bins, [5, 6, 7, 8])
        self.assertEqual(os.listdir(self._dir.name), ["Histogram.xml"])

    @settings(max_examples=25, deadline=None)
    @given(st.lists(st.integers(min_value=0, max_value=2**40), min_size=1, max_size=300))
    def test_save_bytes_match_text_write_and_round_trip(self, bins):
        h = _histogram(bins)
        h.Save(self.path)

        reference = os.path.join(self._dir.name, "reference.xml")
        with open(reference, "w") as f:
            f.write(h.ToXML())
        with open(self.path, "rb") as saved, open(reference, "rb") as expected:
            self.assertEqual(saved.read(), expected.read())
        os.remove(reference)

        loaded = _load(self.path)
        self.assertEqual(loaded.Bins, h.Bins)
        self.assertEqual(loaded.NumSamples, h.NumSamples)
        self.assertEqual((loaded.MinValue, loaded.MaxValue, loaded.NumBins), (h.MinValue, h.MaxValue, h.NumBins))


if __name__ == "__main__":
    unittest.main()
