"""A file that could not be read is not a corrupt file: callers that delete invalid images must keep it.

IsValidImage reports both as False, and RemoveInvalidImageFile, AreValidImages' deleting callers and
BuildTilePyramids deleted the file either way, so a transient read error (ENOMEM on a Docker bind mount,
an SMB timeout) destroyed a good tile (Docs RC, prod-1.7.36, 2026-12).
"""
from __future__ import annotations

import errno
import io
import os
import tempfile
import unittest
from unittest import mock

import numpy as np
from PIL import Image

from nornir_shared import files, images


def _png() -> bytes:
    buf = io.BytesIO()
    Image.fromarray(np.random.default_rng(1).integers(0, 256, (64, 64), dtype=np.uint8)).save(buf, format='PNG')
    return buf.getvalue()


def _enomem(*args, **kwargs):
    raise OSError(errno.ENOMEM, 'Cannot allocate memory')


class ReadErrorIsNotCorruptionTests(unittest.TestCase):

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = self._tmp.name

    def _write(self, name: str, data: bytes) -> str:
        path = os.path.join(self.dir, name)
        with open(path, 'wb') as f:
            f.write(data)
        return path

    def test_verdicts(self) -> None:
        png = _png()
        cases = {
            'good.png': (png, True),
            'empty.png': (b'', False),
            'text.png': (b'not an image' * 10, False),
            'half.png': (png[:len(png) // 2], False),
        }
        for name, (data, expected) in cases.items():
            with self.subTest(name=name):
                self.assertIs(images.IsValidImageOrRaise(self._write(name, data)), expected)
        self.assertIs(images.IsValidImageOrRaise(os.path.join(self.dir, 'missing.png')), False)

    def test_read_error_raises_and_is_still_invalid_for_is_valid_image(self) -> None:
        path = self._write('good.png', _png())
        with mock.patch.object(images.Image, 'open', _enomem):
            with self.assertRaises(OSError) as ctx:
                images.IsValidImageOrRaise(path)
            self.assertEqual(ctx.exception.errno, errno.ENOMEM)
            self.assertIn(path, str(ctx.exception))
            self.assertIs(images.IsValidImage(path), False)  # unchanged for callers that only skip work

    def test_remove_invalid_image_file_keeps_a_file_it_could_not_read(self) -> None:
        path = self._write('good.png', _png())
        with mock.patch.object(images.Image, 'open', _enomem), self.assertRaises(OSError):
            files.RemoveInvalidImageFile(path)
        self.assertTrue(os.path.exists(path))

    def test_are_valid_images_raises_on_a_read_error(self) -> None:
        """Both the one-file path and the process-pool path; a directory named like a tile cannot be read."""
        good = self._write('000.png', _png())
        unreadable = os.path.join(self.dir, '001.png')
        os.mkdir(unreadable)
        with self.assertRaises(OSError) as ctx:
            images.AreValidImages(['001.png'], self.dir)
        self.assertIn(unreadable, str(ctx.exception))
        with self.assertRaises(OSError) as ctx:
            images.AreValidImages(['000.png', '001.png'], self.dir)
        self.assertIn(unreadable, str(ctx.exception))
        self.assertTrue(os.path.exists(good))

    def test_are_valid_images_still_lists_corrupt_and_missing(self) -> None:
        self._write('000.png', _png())
        self._write('001.png', b'not an image')
        self.assertEqual(images.AreValidImages(['000.png', '001.png', '002.png'], self.dir), ['001.png', '002.png'])


if __name__ == '__main__':
    unittest.main()
