"""Stage 1a (remediation plan rev. 4 §3): fail-closed persistent-storage guard.

The orchestrator's safety record (R4 run state, lock, notification journal, evidence) is only
meaningful on its own persistent volume. This module proves, before ANY lock, state read or
adapter construction, that the configured state directory lives on a mount whose mount point
is exactly ORCH_VOLUME_ROOT and that carries this deployment's sentinel.

What it proves: the opened directory (by file descriptor, not by path string) belongs to the
mount table entry whose mount point is exactly the configured root; that entry is top-most;
its device id matches; the sentinel id matches; ORCH_STATE_DIR is ROOT/state on that mount.

What it does NOT prove: that the mount is a Railway persistent volume, or that it survives a
redeploy or restart. That is an external (Gate B) validation.

Everything fails closed: any check that cannot be completed raises StorageError.
"""
from __future__ import annotations

import json
import os
import stat
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional, Tuple

SENTINEL = ".orchestrator-volume"
SENTINEL_TMP = ".orchestrator-volume.tmp"
STATE_NAME = "state"
SENTINEL_MAX = 4096
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_ESCAPES = {"040": b" ", "011": b"\t", "012": b"\n", "134": b"\\"}


class StorageError(RuntimeError):
    """Storage validation failed. `step` names the failed check for the banner."""

    def __init__(self, step: str, detail: str):
        super().__init__(f"{step}: {detail}")
        self.step = step
        self.detail = detail


# ---- /proc access (injectable for tests) ------------------------------------------------
class ProcReader:
    """Reads the kernel's mount table and an fd's mount id. Tests inject a fake."""

    def mountinfo(self) -> str:
        with open("/proc/self/mountinfo", "rb") as f:
            return f.read().decode("utf-8", "surrogateescape")

    def fd_mnt_id(self, fd: int) -> int:
        with open(f"/proc/self/fdinfo/{fd}", "rb") as f:
            for line in f.read().decode("ascii", "replace").splitlines():
                if line.startswith("mnt_id:"):
                    return int(line.split(":", 1)[1].strip())
        raise ValueError("no mnt_id line in fdinfo")


@dataclass(frozen=True)
class MountEntry:
    mount_id: int
    parent_id: int
    major: int
    minor: int
    root: bytes
    mount_point: bytes
    fstype: str
    source: str


def _decode(field_: str) -> bytes:
    """Decode mountinfo octal escapes (only \\040 \\011 \\012 \\134); everything else is literal."""
    raw = field_.encode("utf-8", "surrogateescape")
    out, i = bytearray(), 0
    while i < len(raw):
        if raw[i:i + 1] == b"\\" and raw[i + 1:i + 4].decode("ascii", "replace") in _ESCAPES:
            out += _ESCAPES[raw[i + 1:i + 4].decode("ascii")]
            i += 4
        else:
            out += raw[i:i + 1]
            i += 1
    return bytes(out)


def parse_mountinfo(text: str) -> List[MountEntry]:
    entries = []
    for line in text.splitlines():
        if not line.strip():
            continue
        if " - " not in line:
            raise StorageError("mountinfo", "malformed line (no separator)")
        left, right = line.split(" - ", 1)
        f = left.split(" ")
        r = right.split(" ")
        if len(f) < 6 or len(r) < 2:
            raise StorageError("mountinfo", "malformed line (too few fields)")
        try:
            major, minor = (int(x) for x in f[2].split(":"))
            entries.append(MountEntry(int(f[0]), int(f[1]), major, minor, _decode(f[3]), _decode(f[4]),
                                      r[0], r[1]))
        except ValueError as exc:
            raise StorageError("mountinfo", f"malformed numeric field ({exc})") from None
    return entries


# ---- the validated result ------------------------------------------------------------------
@dataclass
class ValidatedStorage:
    root: str
    state_dir: str
    root_fd: int
    state_fd: int
    mount_id: int
    root_identity: Tuple[int, int]            # (st_dev, st_ino) of the opened root
    info: Dict[str, object] = field(default_factory=dict)
    _proc: ProcReader = field(default_factory=ProcReader, repr=False)

    def recheck(self) -> None:
        """Run after the lock is taken: the configured path must still resolve to the same mount
        and directory as the descriptors in use. Detects a remount or swap between check and lock."""
        fd = _open_nofollow_path(self.root)
        try:
            st = os.fstat(fd)
            if (st.st_dev, st.st_ino) != self.root_identity:
                raise StorageError("recheck", "configured root now resolves to a different directory")
            if _mnt_id(self._proc, fd) != self.mount_id:
                raise StorageError("recheck", "configured root now resolves to a different mount")
        finally:
            os.close(fd)

    def close(self) -> None:
        for fd in (self.state_fd, self.root_fd):
            try:
                os.close(fd)
            except OSError:
                pass


# ---- checks ---------------------------------------------------------------------------------
def _check_syntax(root: str) -> None:
    if not root or not isinstance(root, str):
        raise StorageError("syntax", "ORCH_VOLUME_ROOT is not set")
    if len(root.encode("utf-8", "surrogateescape")) > 4096:
        raise StorageError("syntax", "ORCH_VOLUME_ROOT is too long")
    if not root.startswith("/") or root == "/":
        raise StorageError("syntax", "ORCH_VOLUME_ROOT must be an absolute path other than /")
    if root.endswith("/") or "//" in root:
        raise StorageError("syntax", "ORCH_VOLUME_ROOT must be normalised (no trailing or double slash)")
    parts = root.split("/")[1:]
    if any(p in (".", "..", "") for p in parts):
        raise StorageError("syntax", "ORCH_VOLUME_ROOT must not contain . or .. components")
    if os.path.normpath(root) != root:
        raise StorageError("syntax", "ORCH_VOLUME_ROOT is not normalised")


def _open_nofollow_path(root: str) -> int:
    """Open every component with O_NOFOLLOW relative to its parent: a symlink anywhere fails."""
    fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for comp in root.split("/")[1:]:
            nfd = os.open(comp, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = nfd
    except OSError as exc:
        os.close(fd)
        raise StorageError("open", f"cannot open the configured root without following symlinks "
                                   f"({exc.strerror})") from None
    return fd


def _mnt_id(proc: ProcReader, fd: int) -> int:
    try:
        return int(proc.fd_mnt_id(fd))
    except (OSError, ValueError) as exc:
        raise StorageError("mount-identity", f"fd mount id unavailable ({type(exc).__name__})") from None


def _select_entry(proc: ProcReader, root_fd: int, root: str) -> Tuple[MountEntry, List[MountEntry]]:
    mid = _mnt_id(proc, root_fd)
    try:
        entries = parse_mountinfo(proc.mountinfo())
    except OSError as exc:
        raise StorageError("mountinfo", f"unreadable ({type(exc).__name__})") from None
    matches = [e for e in entries if e.mount_id == mid]
    if len(matches) != 1:
        raise StorageError("mount-identity", "the opened root's mount id is not in the mount table exactly once")
    e = matches[0]
    if e.mount_point != os.fsencode(root):
        raise StorageError("mount-point", "the configured root is not itself a mount point "
                                          "(an ordinary directory, or the wrong path)")
    if any(o.parent_id == e.mount_id and o.mount_point == e.mount_point for o in entries):
        raise StorageError("top-most", "another mount is stacked on top of the configured root")
    return e, entries


def _check_device(root_fd: int, e: MountEntry) -> os.stat_result:
    st = os.fstat(root_fd)
    if (os.major(st.st_dev), os.minor(st.st_dev)) != (e.major, e.minor):
        raise StorageError("device", "st_dev of the opened root does not match the mount table "
                                     f"({os.major(st.st_dev)}:{os.minor(st.st_dev)} vs {e.major}:{e.minor})")
    return st


def _check_sentinel(root_fd: int, volume_id: str) -> None:
    try:
        fd = os.open(SENTINEL, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=root_fd)
    except OSError as exc:
        raise StorageError("sentinel", f"volume sentinel missing or not a regular file ({exc.strerror}); "
                                       "uninitialised or unidentified volume") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise StorageError("sentinel", "sentinel is not a regular file")
        if st.st_uid != os.getuid():
            raise StorageError("sentinel", "sentinel is not owned by this process's user")
        if st.st_size > SENTINEL_MAX:
            raise StorageError("sentinel", "sentinel is too large")
        raw = os.read(fd, SENTINEL_MAX + 1)
    finally:
        os.close(fd)
    try:
        d = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise StorageError("sentinel", "sentinel is not valid JSON") from None
    if not isinstance(d, dict) or d.get("format") != 1 or d.get("volume_id") != volume_id:
        raise StorageError("sentinel", "sentinel volume id does not match ORCH_VOLUME_ID "
                                       "(a different or unidentified volume)")


def verify_state_storage(root: str, volume_id: str, state_dir: str,
                         proc: Optional[ProcReader] = None) -> ValidatedStorage:
    """The full rev. 4 §3 sequence. Returns open descriptors; the caller must close() them."""
    proc = proc or ProcReader()
    _check_syntax(root)
    if not volume_id:
        raise StorageError("syntax", "ORCH_VOLUME_ID is not set")
    if state_dir != f"{root}/{STATE_NAME}":
        raise StorageError("syntax", "ORCH_STATE_DIR must equal ORCH_VOLUME_ROOT/state exactly")
    root_fd = _open_nofollow_path(root)
    state_fd = -1
    try:
        e, _ = _select_entry(proc, root_fd, root)
        st = _check_device(root_fd, e)
        _check_sentinel(root_fd, volume_id)
        try:
            state_fd = os.open(STATE_NAME, _DIR_FLAGS, dir_fd=root_fd)
        except OSError as exc:
            raise StorageError("state", f"state directory missing or not a real directory ({exc.strerror})") from None
        if os.fstat(state_fd).st_dev != st.st_dev or _mnt_id(proc, state_fd) != e.mount_id:
            raise StorageError("state", "state directory is not on the validated mount")
        info = {"mount_id": e.mount_id, "device": f"{e.major}:{e.minor}", "fstype": e.fstype,
                "ismount_informational": os.path.ismount(root)}
        return ValidatedStorage(root, state_dir, root_fd, state_fd, e.mount_id, (st.st_dev, st.st_ino), info, proc)
    except BaseException:
        if state_fd >= 0:
            os.close(state_fd)
        os.close(root_fd)
        raise


# ---- one-time, attended initialisation -------------------------------------------------------
def init_volume(root: str, confirm_root: str, proc: Optional[ProcReader] = None,
                clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> str:
    """Create ROOT/state and the sentinel on an EMPTY, exact, top-most mount. Never formats,
    deletes, cleans, overwrites or adopts. Returns the new volume id (to set as ORCH_VOLUME_ID)."""
    proc = proc or ProcReader()
    if root != confirm_root:
        raise StorageError("init", "--root and --confirm-root differ")
    _check_syntax(root)
    root_fd = _open_nofollow_path(root)
    try:
        e, _ = _select_entry(proc, root_fd, root)
        _check_device(root_fd, e)
        names = sorted(os.listdir(root_fd))
        if SENTINEL in names:
            raise StorageError("init", "a sentinel already exists; refusing to overwrite or adopt")
        unexpected = [n for n in names if n != "lost+found"]
        if unexpected:
            raise StorageError("init", f"volume not empty ({len(unexpected)} unidentified entries); nothing changed")
        if "lost+found" in names:
            st = os.stat("lost+found", dir_fd=root_fd, follow_symlinks=False)
            if not stat.S_ISDIR(st.st_mode) or st.st_uid != 0:
                raise StorageError("init", "lost+found is not a root-owned directory; nothing changed")
            lf = os.open("lost+found", _DIR_FLAGS, dir_fd=root_fd)
            try:
                if os.listdir(lf):
                    raise StorageError("init", "lost+found is not empty; nothing changed")
            finally:
                os.close(lf)
        vid = str(uuid.uuid4())
        body = json.dumps({"format": 1, "volume_id": vid, "created_at": clock().isoformat(),
                           "purpose": "staging-orchestrator state volume"}, sort_keys=True).encode()
        os.mkdir(STATE_NAME, 0o700, dir_fd=root_fd)
        sfd = os.open(STATE_NAME, _DIR_FLAGS, dir_fd=root_fd)
        try:
            os.fsync(sfd)
        finally:
            os.close(sfd)
        tfd = os.open(SENTINEL_TMP, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600,
                      dir_fd=root_fd)
        try:
            os.write(tfd, body)
            os.fsync(tfd)
        finally:
            os.close(tfd)
        os.link(SENTINEL_TMP, SENTINEL, src_dir_fd=root_fd, dst_dir_fd=root_fd, follow_symlinks=False)
        os.unlink(SENTINEL_TMP, dir_fd=root_fd)
        os.fsync(root_fd)
        return vid
    finally:
        os.close(root_fd)
