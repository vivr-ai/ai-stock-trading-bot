"""Test helper for the Stage 1a storage guard.

A real temporary directory plays the volume; a FakeProc describes it as a mount in a synthetic
/proc/self/mountinfo and reports its mount id for descriptors opened on it (matched by the
descriptor's real (st_dev, st_ino), never by path). No real mount is created and no privileges
are needed. The real ProcReader is used separately to show an ordinary directory is refused.
"""
from __future__ import annotations

import os
from typing import Dict, Optional, Tuple

from orchestrator import volume as V

ROOT_MOUNT_ID, VOL_MOUNT_ID = 1, 4242


def esc(path: str) -> str:
    return path.replace("\\", "\\134").replace(" ", "\\040").replace("\t", "\\011").replace("\n", "\\012")


class FakeProc(V.ProcReader):
    def __init__(self, root: str, extra_lines: Tuple[str, ...] = (), device: Optional[Tuple[int, int]] = None,
                 mount_point: Optional[str] = None, ids: Optional[Dict[Tuple[int, int], int]] = None,
                 fdinfo_error: bool = False, mountinfo_error: bool = False):
        st = os.stat(root)
        self.dev = device or (os.major(st.st_dev), os.minor(st.st_dev))
        self.root = root
        self.mount_point = root if mount_point is None else mount_point
        self.extra = list(extra_lines)
        self.ids = dict(ids or {})
        self.ids.setdefault((st.st_dev, st.st_ino), VOL_MOUNT_ID)
        self.fdinfo_error, self.mountinfo_error = fdinfo_error, mountinfo_error

    def map_dir(self, path: str, mount_id: int = VOL_MOUNT_ID) -> None:
        st = os.stat(path)
        self.ids[(st.st_dev, st.st_ino)] = mount_id

    def mountinfo(self) -> str:
        if self.mountinfo_error:
            raise OSError("unreadable")
        d = f"{self.dev[0]}:{self.dev[1]}"
        lines = [f"{ROOT_MOUNT_ID} 0 {d} / / rw,relatime shared:1 - ext4 /dev/root rw",
                 f"{VOL_MOUNT_ID} {ROOT_MOUNT_ID} {d} / {esc(self.mount_point)} rw,relatime shared:2 - ext4 /dev/vol rw"]
        return "\n".join(lines + self.extra) + "\n"

    def fd_mnt_id(self, fd: int) -> int:
        if self.fdinfo_error:
            raise ValueError("no mnt_id line in fdinfo")
        st = os.fstat(fd)
        return self.ids.get((st.st_dev, st.st_ino), ROOT_MOUNT_ID)


def make_volume(base, name: str = "vol") -> Tuple[str, str, FakeProc]:
    """Create and initialise a volume under `base`. Returns (root, volume_id, proc)."""
    root = os.path.join(str(base), name)
    os.mkdir(root)
    proc = FakeProc(root)
    vid = V.init_volume(root, root, proc=proc)
    proc.map_dir(os.path.join(root, V.STATE_NAME))
    return root, vid, proc


def storage_check(base, name: str = "vol"):
    """A run_locked storage_check over a freshly initialised test volume."""
    root, vid, proc = make_volume(base, name)
    return (lambda: V.verify_state_storage(root, vid, f"{root}/state", proc=proc)), f"{root}/state"


def existing_check(root: str, vid: str, proc: FakeProc):
    return lambda: V.verify_state_storage(root, vid, f"{root}/state", proc=proc)


def check_for_state_dir(state) -> "callable":
    """Storage check for an existing test volume, given its state directory (root/state)."""
    import json
    state = str(state)
    root = os.path.dirname(state)
    with open(os.path.join(root, V.SENTINEL)) as f:
        vid = json.load(f)["volume_id"]
    proc = FakeProc(root)
    proc.map_dir(state)
    return lambda: V.verify_state_storage(root, vid, state, proc=proc)


def volume_state_dir(base):
    """Initialise a test volume under `base` and return its state directory as a pathlib.Path."""
    import pathlib
    root, _, _ = make_volume(base)
    return pathlib.Path(root) / V.STATE_NAME
