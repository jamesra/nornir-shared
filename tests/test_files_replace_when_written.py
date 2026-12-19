"""Tests for ``nornir_shared.files.replace_when_written``, the write-to-temp-then-``os.replace`` helper.

Callers (image filter cache, stos quality cache, segmentation-training tiles) rely on three promises:
the target is only ever replaced whole, a failed or interrupted write leaves no temporary file and keeps
the old target, and concurrent writers in one process never share a temporary name.
"""
from __future__ import annotations

import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from hypothesis import given, settings
from hypothesis import strategies as st

from nornir_shared import files


class ReplaceWhenWrittenTests(unittest.TestCase):
    """``replace_when_written`` swaps a fully written temporary file onto the target."""

    _dir: tempfile.TemporaryDirectory[str]
    folder: str
    target: str

    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.folder = self._dir.name
        self.target = os.path.join(self.folder, 'target.bin')

    def tearDown(self) -> None:
        self._dir.cleanup()

    def _write_through_helper(self, target: str | os.PathLike[str], data: bytes) -> str:
        with files.replace_when_written(target) as temporary, open(temporary, 'wb') as handle:
            handle.write(data)
        return temporary

    def test_writes_new_target_and_leaves_only_target(self) -> None:
        temporary = self._write_through_helper(self.target, b'abc')
        with open(self.target, 'rb') as handle:
            self.assertEqual(handle.read(), b'abc')
        self.assertEqual(os.listdir(self.folder), ['target.bin'])
        self.assertEqual(os.path.dirname(temporary), self.folder, "the temporary file sits beside the target")
        self.assertTrue(temporary.endswith('.tmp'))

    def test_overwrites_existing_target(self) -> None:
        self._write_through_helper(self.target, b'old content')
        self._write_through_helper(self.target, b'new')
        with open(self.target, 'rb') as handle:
            self.assertEqual(handle.read(), b'new')
        self.assertEqual(os.listdir(self.folder), ['target.bin'])

    def test_accepts_pathlike_target_and_yields_str(self) -> None:
        temporary = self._write_through_helper(Path(self.target), b'xyz')
        self.assertIsInstance(temporary, str)
        self.assertEqual(Path(self.target).read_bytes(), b'xyz')

    def test_target_untouched_until_block_exits(self) -> None:
        self._write_through_helper(self.target, b'old')
        with files.replace_when_written(self.target) as temporary:
            with open(temporary, 'wb') as handle:
                handle.write(b'new')
            with open(self.target, 'rb') as handle:
                self.assertEqual(handle.read(), b'old', "readers see the old file while the new one is written")
        with open(self.target, 'rb') as handle:
            self.assertEqual(handle.read(), b'new')

    def test_temporary_name_is_unique_per_process_and_thread(self) -> None:
        with files.replace_when_written(self.target) as temporary:
            open(temporary, 'wb').close()
        prefix = f"{self.target}.{os.getpid()}.{threading.get_ident()}."
        self.assertTrue(temporary.startswith(prefix) and temporary.endswith('.tmp'), temporary)

    def _assert_failure_cleans_up(self, error: BaseException) -> None:
        self._write_through_helper(self.target, b'old')
        with self.assertRaises(type(error)), files.replace_when_written(self.target) as temporary:
            with open(temporary, 'wb') as handle:
                handle.write(b'partial')
            raise error
        self.assertEqual(os.listdir(self.folder), ['target.bin'])
        with open(self.target, 'rb') as handle:
            self.assertEqual(handle.read(), b'old')

    def test_exception_in_block_removes_temporary_and_keeps_target(self) -> None:
        self._assert_failure_cleans_up(ValueError("encoder failed"))

    def test_oserror_in_block_removes_temporary_and_keeps_target(self) -> None:
        self._assert_failure_cleans_up(OSError("disk full"))

    def test_keyboard_interrupt_in_block_removes_temporary(self) -> None:
        self._assert_failure_cleans_up(KeyboardInterrupt())

    def test_failed_replace_removes_temporary_and_raises(self) -> None:
        self._write_through_helper(self.target, b'old')
        with mock.patch('nornir_shared.files.os.replace', side_effect=OSError("network share gone")), \
                self.assertRaises(OSError):
            self._write_through_helper(self.target, b'new')
        self.assertEqual(os.listdir(self.folder), ['target.bin'])
        with open(self.target, 'rb') as handle:
            self.assertEqual(handle.read(), b'old')

    def test_refused_replace_writes_same_bytes_in_place(self) -> None:
        """Windows refuses os.replace while a reader holds the target open; the new bytes are written in place."""
        self._write_through_helper(self.target, b'old content')
        with mock.patch('nornir_shared.files.os.replace', side_effect=PermissionError(5, "Access is denied")):
            self._write_through_helper(self.target, b'new')
        self.assertEqual(os.listdir(self.folder), ['target.bin'])
        with open(self.target, 'rb') as handle:
            self.assertEqual(handle.read(), b'new')

    @unittest.skipUnless(os.name == 'nt', "only Windows refuses a rename onto an open file")
    def test_save_succeeds_while_reader_holds_target_open(self) -> None:
        self._write_through_helper(self.target, b'old content')
        with open(self.target, 'rb'):
            self._write_through_helper(self.target, b'new')
        self.assertEqual(os.listdir(self.folder), ['target.bin'])
        with open(self.target, 'rb') as handle:
            self.assertEqual(handle.read(), b'new')

    def test_failed_in_place_write_removes_temporary_and_raises(self) -> None:
        self._write_through_helper(self.target, b'old')
        with mock.patch('nornir_shared.files.os.replace', side_effect=PermissionError("in use")), \
                mock.patch('nornir_shared.files.shutil.copyfileobj', side_effect=OSError("disk full")), \
                self.assertRaises(OSError):
            self._write_through_helper(self.target, b'new')
        self.assertEqual(os.listdir(self.folder), ['target.bin'])

    def test_block_that_never_creates_temporary_still_raises_original_error(self) -> None:
        with self.assertRaises(RuntimeError), files.replace_when_written(self.target):
            raise RuntimeError("nothing written")
        self.assertEqual(os.listdir(self.folder), [])

    def test_missing_parent_directory_raises_and_creates_nothing(self) -> None:
        target = os.path.join(self.folder, 'missing', 'target.bin')
        with self.assertRaises(FileNotFoundError):
            self._write_through_helper(target, b'abc')
        self.assertEqual(os.listdir(self.folder), [])

    def test_concurrent_writers_each_leave_a_whole_file(self) -> None:
        """Threads writing distinct payloads never interleave: the target equals exactly one payload."""
        payloads = [bytes([i]) * (64 * 1024) for i in range(16)]
        barrier = threading.Barrier(len(payloads))
        errors: list[BaseException] = []
        self._write_through_helper(self.target, payloads[0])

        def writer(data: bytes) -> None:
            try:
                barrier.wait()
                for _ in range(5):
                    try:
                        self._write_through_helper(self.target, data)
                    except PermissionError:
                        # Windows refuses os.replace while another thread's replace holds the target.
                        pass
            except BaseException as e:  # noqa: BLE001 - reported on the main thread
                errors.append(e)

        threads = [threading.Thread(target=writer, args=(data,)) for data in payloads]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        with open(self.target, 'rb') as handle:
            self.assertIn(handle.read(), payloads)
        self.assertEqual(os.listdir(self.folder), ['target.bin'])

    def test_temporary_names_differ_in_same_process_and_thread(self) -> None:
        names = []
        for _ in range(2):
            with files.replace_when_written(self.target) as temporary:
                names.append(temporary)
                with open(temporary, 'wb') as handle:
                    handle.write(b'x')
        self.assertNotEqual(names[0], names[1])
        self.assertTrue(all(name.endswith('.tmp') for name in names))

    @settings(max_examples=50, deadline=None)
    @given(old=st.binary(max_size=4096), new=st.binary(max_size=4096), fail=st.booleans())
    def test_target_is_old_or_new_never_partial(self, old: bytes, new: bytes, fail: bool) -> None:
        with tempfile.TemporaryDirectory() as folder:
            target = os.path.join(folder, 'target.bin')
            self._write_through_helper(target, old)
            try:
                with files.replace_when_written(target) as temporary, open(temporary, 'wb') as handle:
                    handle.write(new[:len(new) // 2])
                    if fail:
                        raise ValueError("interrupted")
                    handle.write(new[len(new) // 2:])
            except ValueError:
                pass
            with open(target, 'rb') as handle:
                self.assertEqual(handle.read(), old if fail else new)
            self.assertEqual(os.listdir(folder), ['target.bin'])


if __name__ == '__main__':
    unittest.main()
