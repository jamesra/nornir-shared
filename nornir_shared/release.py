"""Which nornir release this process runs: the release number and the umbrella source revision.

Read once per process (:func:`GetNornirRelease` is cached), from the first source that has it:

1. A source checkout of the umbrella repository that this package was imported from: the ``VERSION`` file at its root
   and ``git rev-parse HEAD``, with ``-dirty`` appended when the build packages have uncommitted changes. This comes
   first because the dev container also carries an image info file, while its packages are editable installs of the
   bind-mounted checkout.
2. The image info file the published Docker images write (``/etc/nornir-image-info``: ``release=``, ``revision=``).
3. The installed version of a Python distribution, with the revision unknown.

Revisions are full 40-character git SHAs, as the images record them.
"""
from __future__ import annotations

import functools
import importlib.metadata
import os
import subprocess
from typing import NamedTuple

IMAGE_INFO_PATH = '/etc/nornir-image-info'
UNKNOWN = 'unknown'
DIRTY_SUFFIX = '-dirty'

#: Umbrella submodules whose uncommitted changes mark a checkout revision dirty: the packages a build imports
#: (the list nornir-docker/install-monorepo-editables.sh installs).
BUILD_PACKAGE_DIRS = ('nornir-shared', 'nornir-pools', 'nornir-imageregistration', 'dm4', 'nornir-buildmanager')

#: Seconds a git query may take before the revision is reported unknown, so a checkout on a share that stopped
#: answering cannot hang start-up. PROVISIONAL: no recorded source; settle by timing `git status` on the shares.
_GIT_TIMEOUT_SECONDS = 30.0


class NornirRelease(NamedTuple):
    """A nornir release number (e.g. ``1.7.47``) and the umbrella git revision it was built from."""
    version: str
    revision: str


def FindCheckoutRoot(start: str) -> str | None:
    """The nearest folder at or above *start* holding the umbrella's ``VERSION`` and ``.gitmodules``, or None."""
    folder = os.path.abspath(start)
    while True:
        if os.path.isfile(os.path.join(folder, 'VERSION')) and os.path.isfile(os.path.join(folder, '.gitmodules')):
            return folder
        parent = os.path.dirname(folder)
        if parent == folder:
            return None
        folder = parent


def _git(root: str, *args: str) -> str | None:
    """Stdout of ``git -C root <args>``, or None when git is missing, fails or times out."""
    try:
        result = subprocess.run(['git', '-C', root, *args], capture_output=True, text=True,
                                timeout=_GIT_TIMEOUT_SECONDS, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout if result.returncode == 0 else None


def CheckoutRelease(root: str) -> NornirRelease | None:
    """The release of the umbrella checkout at *root*: its ``VERSION`` and HEAD revision, or None without a VERSION.

    The revision ends in ``-dirty`` when any of :data:`BUILD_PACKAGE_DIRS` has uncommitted changes (one
    ``git status``), and is ``unknown`` when git cannot read the checkout.
    """
    try:
        with open(os.path.join(root, 'VERSION'), encoding='utf-8') as f:
            version = f.read().strip()
    except OSError:
        return None
    if not version:
        return None

    head = _git(root, 'rev-parse', 'HEAD')
    if head is None or not head.strip():
        return NornirRelease(version, UNKNOWN)
    revision = head.strip()
    status = _git(root, 'status', '--porcelain', '--', *BUILD_PACKAGE_DIRS)
    if status is not None and status.strip():
        revision += DIRTY_SUFFIX
    return NornirRelease(version, revision)


def ReadImageInfo(path: str = IMAGE_INFO_PATH) -> NornirRelease | None:
    """The release recorded in a Docker image's info file (``release=`` and ``revision=`` lines), or None."""
    try:
        with open(path, encoding='utf-8') as f:
            lines = f.read().splitlines()
    except OSError:
        return None
    values: dict[str, str] = {}
    for line in lines:
        (key, sep, value) = line.partition('=')
        if sep:
            values[key.strip()] = value.strip()
    version = values.get('release', '')
    if not version:
        return None
    return NornirRelease(version, values.get('revision') or UNKNOWN)


def DistributionRelease(distribution: str) -> NornirRelease:
    """The installed version of *distribution* with an unknown revision; ``unknown`` when it is not installed."""
    try:
        version = importlib.metadata.version(distribution)
    except importlib.metadata.PackageNotFoundError:
        version = UNKNOWN
    return NornirRelease(version, UNKNOWN)


@functools.cache
def GetNornirRelease(fallback_distribution: str = 'nornir_shared') -> NornirRelease:
    """The nornir release this process runs, read once per process (see the module docstring for the order).

    *fallback_distribution* names the Python distribution whose version is used when neither a checkout nor an image
    info file says which release this is.
    """
    root = FindCheckoutRoot(os.path.dirname(__file__))
    if root is not None:
        release = CheckoutRelease(root)
        if release is not None:
            return release
    release = ReadImageInfo()
    if release is not None:
        return release
    return DistributionRelease(fallback_distribution)
