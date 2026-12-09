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
        # One attempt: these tests check what a read error that persists does, without the transient-error retry.
        patcher = mock.patch.object(images, 'VALIDITY_READ_ATTEMPTS', 1)
        patcher.start()
        self.addCleanup(patcher.stop)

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

    def test_only_the_open_touches_the_file_system(self) -> None:
        """No exists, isdir or stat before the open: each is one more call that can fail on a transient error."""
        good = self._write('good.png', _png())
        empty = self._write('empty.png', b'')
        missing = os.path.join(self.dir, 'missing.png')
        with mock.patch('os.path.exists', _enomem), mock.patch('os.path.isdir', _enomem), \
                mock.patch('os.path.getsize', _enomem), mock.patch('os.stat', _enomem):
            self.assertIs(images.IsValidImageOrRaise(good), True)
            self.assertIs(images.IsValidImageOrRaise(empty), False)
            self.assertIs(images.IsValidImageOrRaise(missing), False)

    def test_open_error_classified_by_errno(self) -> None:
        """ENOENT from the open is a missing file; any other errno is a read error and raises."""
        path = self._write('good.png', _png())
        real_open = open

        for err in (errno.ENOMEM, errno.ETIMEDOUT, errno.EIO, errno.EAGAIN, errno.EACCES, errno.EISDIR):
            def failing_open(file, *args, _err=err, **kwargs):
                if file == path:
                    raise OSError(_err, os.strerror(_err))
                return real_open(file, *args, **kwargs)

            with self.subTest(errno=errno.errorcode[err]), mock.patch('builtins.open', failing_open):
                with self.assertRaises(OSError) as ctx:
                    images.IsValidImageOrRaise(path)
                self.assertEqual(ctx.exception.errno, err)
                self.assertIn(path, str(ctx.exception))

        def enoent_open(file, *args, **kwargs):
            raise FileNotFoundError(errno.ENOENT, 'No such file or directory')

        with mock.patch('builtins.open', enoent_open):
            self.assertIs(images.IsValidImageOrRaise(path), False)

    def test_transient_open_error_is_retried(self) -> None:
        """RC2-v2 1434 on storage2: a just-written tile answered EAGAIN, then read normally. The check waits it out."""
        path = self._write('good.png', _png())
        real_open = open
        failures = [errno.EAGAIN, errno.EAGAIN]

        def flaky_open(file, *args, **kwargs):
            if file == path and failures:
                err = failures.pop(0)
                raise OSError(err, os.strerror(err))
            return real_open(file, *args, **kwargs)

        with mock.patch.object(images, 'VALIDITY_READ_ATTEMPTS', 3), mock.patch('builtins.open', flaky_open):
            self.assertIs(images.IsValidImageOrRaise(path), True)
        self.assertEqual(failures, [])

    def test_read_error_after_open_raises(self) -> None:
        """The open succeeded but the first read failed (an SMB timeout): not proof of corruption."""
        path = self._write('good.png', _png())

        class _TimesOut(io.BufferedReader):
            def peek(self, *args, **kwargs):
                raise OSError(errno.ETIMEDOUT, 'Connection timed out')

        def timing_out_open(file, *args, **kwargs):
            return _TimesOut(io.FileIO(file, 'rb'))

        with mock.patch('builtins.open', timing_out_open), self.assertRaises(OSError) as ctx:
            images.IsValidImageOrRaise(path)
        self.assertEqual(ctx.exception.errno, errno.ETIMEDOUT)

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
