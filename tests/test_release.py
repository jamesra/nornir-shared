"""nornir_shared.release: the release number and revision, from a checkout, an image info file or a package version."""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from nornir_shared import release


def _git_available() -> bool:
    return shutil.which('git') is not None


class TestReadImageInfo(unittest.TestCase):

    def setUp(self) -> None:
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.path = os.path.join(self.root, 'nornir-image-info')

    def write(self, text: str) -> None:
        with open(self.path, 'w', encoding='utf-8') as f:
            f.write(text)

    def test_reads_release_and_full_revision(self) -> None:
        self.write('release=1.7.47\nrevision=05e90df03161e9cd29b12abd8b87761c947076d2\nbuilt=2026-12-08T12:00:00Z\n')
        self.assertEqual(release.NornirRelease('1.7.47', '05e90df03161e9cd29b12abd8b87761c947076d2'),
                         release.ReadImageInfo(self.path))

    def test_missing_revision_is_unknown(self) -> None:
        self.write('release=1.7.47\n')
        self.assertEqual(release.NornirRelease('1.7.47', release.UNKNOWN), release.ReadImageInfo(self.path))

    def test_no_release_line_or_no_file_is_none(self) -> None:
        self.write('revision=abc\n')
        self.assertIsNone(release.ReadImageInfo(self.path))
        self.assertIsNone(release.ReadImageInfo(os.path.join(self.root, 'missing')))


class TestCheckout(unittest.TestCase):

    def setUp(self) -> None:
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        with open(os.path.join(self.root, 'VERSION'), 'w', encoding='utf-8') as f:
            f.write('1.7.47\n')
        with open(os.path.join(self.root, '.gitmodules'), 'w', encoding='utf-8') as f:
            f.write('')
        self.package_dir = os.path.join(self.root, 'nornir-shared', 'nornir_shared')
        os.makedirs(self.package_dir)

    def git(self, *args: str) -> str:
        return subprocess.run(['git', '-C', self.root, '-c', 'user.name=t', '-c', 'user.email=t@t', *args],
                              capture_output=True, text=True, check=True).stdout.strip()

    def test_finds_the_root_above_a_package(self) -> None:
        self.assertEqual(os.path.abspath(self.root), release.FindCheckoutRoot(self.package_dir))

    def test_needs_both_version_and_gitmodules(self) -> None:
        os.remove(os.path.join(self.root, '.gitmodules'))
        self.assertIsNone(release.FindCheckoutRoot(self.package_dir))

    def test_not_a_git_repository_has_unknown_revision(self) -> None:
        with mock.patch.object(release, '_git', return_value=None):
            self.assertEqual(release.NornirRelease('1.7.47', release.UNKNOWN), release.CheckoutRelease(self.root))

    @unittest.skipUnless(_git_available(), 'git is not installed')
    def test_clean_and_dirty_revisions(self) -> None:
        with open(os.path.join(self.package_dir, 'a.py'), 'w', encoding='utf-8') as f:
            f.write('x = 1\n')
        self.git('init', '-q')
        self.git('add', '.')
        self.git('commit', '-q', '-m', 'init')
        head = self.git('rev-parse', 'HEAD')
        self.assertEqual(release.NornirRelease('1.7.47', head), release.CheckoutRelease(self.root))

        # A change outside the build packages does not make the checkout dirty; one inside does.
        with open(os.path.join(self.root, 'notes.md'), 'w', encoding='utf-8') as f:
            f.write('notes\n')
        self.assertEqual(head, release.CheckoutRelease(self.root).revision)  # type: ignore[union-attr]
        with open(os.path.join(self.package_dir, 'a.py'), 'w', encoding='utf-8') as f:
            f.write('x = 2\n')
        self.assertEqual(head + release.DIRTY_SUFFIX, release.CheckoutRelease(self.root).revision)  # type: ignore[union-attr]


class TestGetNornirRelease(unittest.TestCase):

    def setUp(self) -> None:
        release.GetNornirRelease.cache_clear()
        self.addCleanup(release.GetNornirRelease.cache_clear)

    def test_checkout_comes_first(self) -> None:
        with mock.patch.object(release, 'FindCheckoutRoot', return_value='root'), \
                mock.patch.object(release, 'CheckoutRelease', return_value=release.NornirRelease('1.7.47', 'abc')), \
                mock.patch.object(release, 'ReadImageInfo') as image_info:
            self.assertEqual(release.NornirRelease('1.7.47', 'abc'), release.GetNornirRelease('x'))
            image_info.assert_not_called()

    def test_image_info_without_a_checkout(self) -> None:
        with mock.patch.object(release, 'FindCheckoutRoot', return_value=None), \
                mock.patch.object(release, 'ReadImageInfo', return_value=release.NornirRelease('1.7.46', 'def')):
            self.assertEqual(release.NornirRelease('1.7.46', 'def'), release.GetNornirRelease('x'))

    def test_package_version_last(self) -> None:
        with mock.patch.object(release, 'FindCheckoutRoot', return_value=None), \
                mock.patch.object(release, 'ReadImageInfo', return_value=None), \
                mock.patch.object(release.importlib.metadata, 'version', return_value='1.6.7'):
            self.assertEqual(release.NornirRelease('1.6.7', release.UNKNOWN),
                             release.GetNornirRelease('nornir_buildmanager'))

    def test_unknown_distribution(self) -> None:
        with mock.patch.object(release, 'FindCheckoutRoot', return_value=None), \
                mock.patch.object(release, 'ReadImageInfo', return_value=None):
            self.assertEqual(release.NornirRelease(release.UNKNOWN, release.UNKNOWN),
                             release.GetNornirRelease('no_such_distribution_xyz'))

    def test_read_once_per_process(self) -> None:
        with mock.patch.object(release, 'FindCheckoutRoot', return_value=None) as find, \
                mock.patch.object(release, 'ReadImageInfo', return_value=release.NornirRelease('1.7.46', 'def')):
            release.GetNornirRelease('x')
            release.GetNornirRelease('x')
            self.assertEqual(1, find.call_count)


if __name__ == '__main__':
    unittest.main()
