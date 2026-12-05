"""Tests for ``nornir_shared.files.RemoveInvalidImageFile`` and the ``IsValidImage`` check it uses.

``nornir_buildmanager.operations.tile`` calls ``RemoveInvalidImageFile`` on existing tile outputs
before deciding whether to rebuild them, and the MRC and DM4 importers call ``IsValidImage`` on
outputs to skip finished tiles on a restart. Both must handle the files an interrupted run leaves
behind: a truncated PNG has to be reported invalid (and removed), never raise.
"""
from __future__ import annotations

import io
import os
import struct
import tempfile
import unittest
from unittest import mock

import numpy as np
from hypothesis import given, settings
from hypothesis import strategies as st
from PIL import Image

from nornir_shared import files, images


def _encode(image_format: str, shape: tuple[int, int], seed: int = 0) -> bytes:
    """Return a uint8 noise image of *shape* encoded as *image_format*."""
    pixels = np.random.default_rng(seed).integers(0, 256, shape, dtype=np.uint8)
    buf = io.BytesIO()
    Image.fromarray(pixels).save(buf, format=image_format)
    return buf.getvalue()


def _png_chunks(data: bytes) -> list[tuple[int, bytes, int]]:
    """Return ``(offset, type, data length)`` for every chunk of the PNG *data*."""
    chunks = []
    pos = 8  # after the PNG signature
    while pos < len(data):
        (length,) = struct.unpack('>I', data[pos:pos + 4])
        chunks.append((pos, data[pos + 4:pos + 8], length))
        pos += 12 + length  # length, type, data, CRC
    return chunks


# Noise does not compress, so this PNG holds two IDAT chunks (PIL starts a new one every 64 KiB).
_PNG = _encode('PNG', (300, 300))
_PNG_CHUNKS = _png_chunks(_PNG)
# PIL's verify() accepts a PNG whose only loss is the IEND chunk's 4-byte CRC, so the tests
# require removal only for prefixes that lose more than that.
_LONGEST_INVALID_PNG_PREFIX = len(_PNG) - 5


def _chunk_boundary_cuts() -> list[int]:
    """Every prefix length that ends inside a chunk's 8-byte header or 4-byte CRC, or right after it."""
    cuts = set()
    for offset, _, length in _PNG_CHUNKS:
        cuts.update(range(offset, offset + 9))  # header: length, then type
        crc = offset + 8 + length
        cuts.update(range(crc, crc + 5))  # CRC
    return sorted(n for n in cuts if 0 < n <= _LONGEST_INVALID_PNG_PREFIX)


class RemoveInvalidImageFileTests(unittest.TestCase):
    """Invalid images are deleted and reported True; valid or missing files are left and reported False."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = self._tmp.name

    def _write(self, name: str, data: bytes) -> str:
        path = os.path.join(self.dir, name)
        with open(path, 'wb') as f:
            f.write(data)
        return path

    def test_fixture_png_has_several_idat_chunks(self) -> None:
        self.assertGreaterEqual([t for _, t, _ in _PNG_CHUNKS].count(b'IDAT'), 2)
        self.assertEqual(_PNG_CHUNKS[-1][1], b'IEND')

    def test_valid_images_are_kept(self) -> None:
        for name, data in (('tile.png', _PNG), ('tile.tif', _encode('TIFF', (64, 64)))):
            with self.subTest(name=name):
                path = self._write(name, data)
                self.assertTrue(images.IsValidImage(path))
                with mock.patch.object(files.os, 'remove') as remove:
                    self.assertIs(files.RemoveInvalidImageFile(path), False)
                remove.assert_not_called()
                with open(path, 'rb') as f:
                    self.assertEqual(f.read(), data)

    def test_invalid_images_are_removed(self) -> None:
        bad_crc = bytearray(_PNG)
        bad_crc[_PNG_CHUNKS[1][0] + 20] ^= 0xFF  # one byte inside the first IDAT's data
        cases = {
            'empty.png': b'',
            'text.png': b'not an image' * 10,
            'bad_crc.png': bytes(bad_crc),
            'half.png': _PNG[:len(_PNG) // 2],
        }
        for name, data in cases.items():
            with self.subTest(name=name):
                path = self._write(name, data)
                self.assertIs(files.RemoveInvalidImageFile(path), True)
                self.assertFalse(os.path.exists(path))

    def test_missing_file_returns_false_without_raising(self) -> None:
        path = os.path.join(self.dir, 'missing.png')
        self.assertIs(images.IsValidImage(path), False)
        self.assertIs(files.RemoveInvalidImageFile(path), False)
        self.assertFalse(os.path.exists(path))
        self.assertEqual(os.listdir(self.dir), [])

    def test_remove_failure_returns_false_and_keeps_the_file(self) -> None:
        path = self._write('locked.png', b'not an image')
        with mock.patch.object(files.os, 'remove', side_effect=PermissionError(13, 'denied', path)) as remove:
            self.assertIs(files.RemoveInvalidImageFile(path), False)
        remove.assert_called_once_with(path)
        self.assertTrue(os.path.exists(path))

    def test_png_truncated_at_every_chunk_boundary_is_invalid_and_removed(self) -> None:
        """An interrupted write can stop inside a chunk header or CRC; PIL raises SyntaxError there."""
        cuts = _chunk_boundary_cuts()
        self.assertGreater(len(cuts), 30)
        for n in cuts:
            with self.subTest(prefix_length=n):
                path = self._write(f'cut_{n}.png', _PNG[:n])
                self.assertIs(images.IsValidImage(path), False)
                self.assertIs(files.RemoveInvalidImageFile(path), True)
                self.assertFalse(os.path.exists(path))


# Module level rather than a TestCase method: Hypothesis rejects a method run from more than one
# TestCase instance in a process (HealthCheck.differing_executors), which mutmut's runs do.
@settings(deadline=None)
@given(n=st.integers(min_value=0, max_value=_LONGEST_INVALID_PNG_PREFIX))
def test_property_truncated_png_is_removed(n: int) -> None:
    """A PNG cut short anywhere before its last 4 bytes is deleted and reported True."""
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, 'tile.png')
        with open(path, 'wb') as f:
            f.write(_PNG[:n])
        assert files.RemoveInvalidImageFile(path) is True
        assert not os.path.exists(path)


if __name__ == '__main__':
    unittest.main()
