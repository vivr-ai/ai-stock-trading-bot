"""Stage 1a (plan rev. 4 §3): fail-closed persistent-storage guard.

Real temporary directories are used for every filesystem check (O_NOFOLLOW walks, sentinels,
lost+found); the mount table is synthetic (FakeProc) except in the tests marked REAL, which use
this machine's real /proc to show an ordinary directory is refused.
"""
import json
import os

import pytest

from orchestrator import runner, volume as V
from orchestrator.runner import EXIT_STORAGE
from tests.orchestrator.volume_fixture import FakeProc, VOL_MOUNT_ID, esc, make_volume


def verify(root, vid, proc, state=None):
    return V.verify_state_storage(root, vid, state or f"{root}/state", proc=proc)


def refused(step, fn):
    with pytest.raises(V.StorageError) as ei:
        fn()
    assert ei.value.step == step, (ei.value.step, str(ei.value))
    return ei.value


# ---- mountinfo parsing -----------------------------------------------------------------------
def test_parse_mountinfo_fields_escapes_and_optional_fields():
    text = ("36 35 98:0 /mnt1 /mnt/with\\040space\\011tab\\134bs rw,noatime master:1 shared:7 - ext3 /dev/root rw\n"
            "37 36 0:5 / /plain rw - tmpfs tmpfs rw\n")
    a, b = V.parse_mountinfo(text)
    assert (a.mount_id, a.parent_id, a.major, a.minor) == (36, 35, 98, 0)
    assert a.mount_point == b"/mnt/with space\ttab\\bs" and a.root == b"/mnt1" and a.fstype == "ext3"
    assert b.mount_point == b"/plain" and b.fstype == "tmpfs"


@pytest.mark.parametrize("line", ["36 35 98:0 / /x rw no-separator", "36 35 98:0 / - ext4 x", "x 35 98:0 / /x rw - ext4 /d rw"])
def test_malformed_mountinfo_is_refused(line):
    refused("mountinfo", lambda: V.parse_mountinfo(line))


def test_only_the_four_documented_escapes_are_decoded():
    assert V._decode("/a\\101b") == b"/a\\101b"          # \101 is not a mountinfo escape: kept literally


# ---- success path ------------------------------------------------------------------------------
def test_valid_volume_passes_and_reports_identity(tmp_path):
    root, vid, proc = make_volume(tmp_path)
    s = verify(root, vid, proc)
    try:
        assert s.mount_id == VOL_MOUNT_ID and s.state_dir == f"{root}/state"
        assert s.info["ismount_informational"] is False      # informational only: a bind mount may be False
        st = os.fstat(s.state_fd)
        assert os.stat(f"{root}/state").st_ino == st.st_ino
    finally:
        s.close()


def test_bind_mount_sharing_the_root_filesystem_device_is_accepted(tmp_path):
    """The fake volume reports the SAME major:minor as '/'. Identity comes from the mount id, not st_dev."""
    root, vid, proc = make_volume(tmp_path)
    entries = V.parse_mountinfo(proc.mountinfo())
    assert (entries[0].major, entries[0].minor) == (entries[1].major, entries[1].minor)
    verify(root, vid, proc).close()


def test_mount_point_with_space_is_matched_exactly(tmp_path):
    root, vid, proc = make_volume(tmp_path, name="my vol")
    assert "\\040" in proc.mountinfo()
    verify(root, vid, proc).close()


# ---- REAL /proc: an ordinary directory is refused ---------------------------------------------
def test_REAL_ordinary_directory_is_refused_by_the_real_mount_table(tmp_path):
    root = str(tmp_path / "plain")
    os.mkdir(root)
    os.mkdir(f"{root}/state")
    refused("mount-point", lambda: V.verify_state_storage(root, "x", f"{root}/state"))


def test_REAL_fdinfo_reports_mnt_id_matching_mountinfo():
    p = V.ProcReader()
    fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        mid = p.fd_mnt_id(fd)
    finally:
        os.close(fd)
    assert any(e.mount_id == mid and e.mount_point == b"/" for e in V.parse_mountinfo(p.mountinfo()))


def test_REAL_init_volume_refuses_an_ordinary_directory(tmp_path):
    root = str(tmp_path / "plain")
    os.mkdir(root)
    refused("mount-point", lambda: V.init_volume(root, root))
    assert os.listdir(root) == []


# ---- mount identity failures -------------------------------------------------------------------
def test_wrong_mount_point_is_refused(tmp_path):
    root, vid, proc = make_volume(tmp_path)
    proc.mount_point = str(tmp_path / "elsewhere")
    refused("mount-point", lambda: verify(root, vid, proc))


def test_device_mismatch_is_refused(tmp_path):
    root, vid, proc = make_volume(tmp_path)
    proc.dev = (999, 9)
    refused("device", lambda: verify(root, vid, proc))


def test_mount_stacked_on_top_is_refused_by_parent_id(tmp_path):
    root, vid, proc = make_volume(tmp_path)
    proc.extra.append(f"5000 {VOL_MOUNT_ID} {proc.dev[0]}:{proc.dev[1]} / {esc(root)} rw - tmpfs t rw")
    refused("top-most", lambda: verify(root, vid, proc))


def test_mount_id_listed_twice_is_refused(tmp_path):
    root, vid, proc = make_volume(tmp_path)
    proc.extra.append(f"{VOL_MOUNT_ID} 1 {proc.dev[0]}:{proc.dev[1]} / /other rw - ext4 x rw")
    refused("mount-identity", lambda: verify(root, vid, proc))


def test_missing_fdinfo_mnt_id_fails_closed(tmp_path):
    root, vid, proc = make_volume(tmp_path)
    proc.fdinfo_error = True
    refused("mount-identity", lambda: verify(root, vid, proc))


def test_unreadable_mountinfo_fails_closed(tmp_path):
    root, vid, proc = make_volume(tmp_path)
    proc.mountinfo_error = True
    refused("mountinfo", lambda: verify(root, vid, proc))


# ---- path syntax and symlinks ------------------------------------------------------------------
@pytest.mark.parametrize("bad", ["", "relative/path", "/", "/a/../b", "/a/./b", "/a/b/", "/a//b"])
def test_root_syntax_is_refused(bad):
    refused("syntax", lambda: V.verify_state_storage(bad, "x", f"{bad}/state", proc=V.ProcReader()))


def test_symlinked_root_is_refused(tmp_path):
    root, vid, proc = make_volume(tmp_path)
    link = str(tmp_path / "link")
    os.symlink(root, link)
    proc.mount_point = link
    refused("open", lambda: verify(link, vid, proc))


def test_symlinked_intermediate_component_is_refused(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    root, vid, proc = make_volume(real)
    os.symlink(str(real), str(tmp_path / "alias"))
    via = str(tmp_path / "alias" / "vol")
    proc.mount_point = via
    refused("open", lambda: verify(via, vid, proc))


def test_symlinked_state_directory_is_refused(tmp_path):
    root, vid, proc = make_volume(tmp_path)
    os.rename(f"{root}/state", f"{root}/state-real")
    os.symlink(f"{root}/state-real", f"{root}/state")
    refused("state", lambda: verify(root, vid, proc))


def test_state_dir_must_equal_root_state_exactly(tmp_path):
    root, vid, proc = make_volume(tmp_path)
    refused("syntax", lambda: verify(root, vid, proc, state=str(tmp_path / "elsewhere")))
    refused("syntax", lambda: verify(root, vid, proc, state=f"{root}/state/sub"))


def test_missing_state_directory_is_refused(tmp_path):
    root, vid, proc = make_volume(tmp_path)
    os.rmdir(f"{root}/state")
    refused("state", lambda: verify(root, vid, proc))


def test_separate_mount_on_state_is_refused(tmp_path):
    root, vid, proc = make_volume(tmp_path)
    proc.map_dir(f"{root}/state", mount_id=777)
    refused("state", lambda: verify(root, vid, proc))


# ---- sentinel ----------------------------------------------------------------------------------
def test_missing_sentinel_is_refused(tmp_path):
    root, vid, proc = make_volume(tmp_path)
    os.unlink(f"{root}/{V.SENTINEL}")
    refused("sentinel", lambda: verify(root, vid, proc))


def test_wrong_volume_id_is_refused(tmp_path):
    root, vid, proc = make_volume(tmp_path)
    refused("sentinel", lambda: verify(root, "00000000-0000-0000-0000-000000000000", proc))
    refused("syntax", lambda: verify(root, "", proc))


def test_symlinked_sentinel_is_refused(tmp_path):
    root, vid, proc = make_volume(tmp_path)
    os.rename(f"{root}/{V.SENTINEL}", str(tmp_path / "s.json"))
    os.symlink(str(tmp_path / "s.json"), f"{root}/{V.SENTINEL}")
    refused("sentinel", lambda: verify(root, vid, proc))


@pytest.mark.parametrize("body", ["x" * (V.SENTINEL_MAX + 1), "not json", json.dumps({"format": 2, "volume_id": "v"})])
def test_oversized_or_malformed_sentinel_is_refused(tmp_path, body):
    root, vid, proc = make_volume(tmp_path)
    with open(f"{root}/{V.SENTINEL}", "w") as f:
        f.write(body)
    refused("sentinel", lambda: verify(root, vid, proc))


def test_sentinel_owner_check_compares_against_the_process_uid(tmp_path, monkeypatch):
    root, vid, proc = make_volume(tmp_path)
    monkeypatch.setattr(V.os, "getuid", lambda: os.stat(f"{root}/{V.SENTINEL}").st_uid + 1)
    refused("sentinel", lambda: verify(root, vid, proc))


# ---- init-volume -------------------------------------------------------------------------------
def _fresh(tmp_path, name="vol"):
    root = str(tmp_path / name)
    os.mkdir(root)
    return root, FakeProc(root)


def test_init_volume_creates_state_and_sentinel_atomically(tmp_path):
    root, proc = _fresh(tmp_path)
    vid = V.init_volume(root, root, proc=proc)
    assert sorted(os.listdir(root)) == [V.SENTINEL, "state"]
    d = json.load(open(f"{root}/{V.SENTINEL}"))
    assert d["volume_id"] == vid and d["format"] == 1
    assert oct(os.stat(f"{root}/state").st_mode & 0o777) == "0o700"
    assert oct(os.stat(f"{root}/{V.SENTINEL}").st_mode & 0o777) == "0o600"


def test_init_volume_refuses_an_existing_sentinel_and_never_overwrites(tmp_path):
    root, vid, proc = make_volume(tmp_path)
    before = open(f"{root}/{V.SENTINEL}").read()
    e = refused("init", lambda: V.init_volume(root, root, proc=proc))
    assert "sentinel already exists" in str(e)
    assert open(f"{root}/{V.SENTINEL}").read() == before


@pytest.mark.parametrize("entry", ["file.txt", "dir", V.SENTINEL_TMP, "state"])
def test_init_volume_refuses_unidentified_contents_and_changes_nothing(tmp_path, entry):
    root, proc = _fresh(tmp_path)
    p = os.path.join(root, entry)
    (os.mkdir(p) if entry in ("dir", "state") else open(p, "w").close())
    refused("init", lambda: V.init_volume(root, root, proc=proc))
    assert os.listdir(root) == [entry]


def _lost_found_uid(monkeypatch, uid):
    real_stat = V.os.stat

    def fake_stat(p, *a, **k):
        st = real_stat(p, *a, **k)
        if p == "lost+found":
            return os.stat_result((st.st_mode, st.st_ino, st.st_dev, st.st_nlink, uid) + tuple(st)[5:10])
        return st
    monkeypatch.setattr(V.os, "stat", fake_stat)


def test_init_volume_accepts_an_empty_root_owned_lost_and_found(tmp_path, monkeypatch):
    root, proc = _fresh(tmp_path)
    os.mkdir(f"{root}/lost+found")
    _lost_found_uid(monkeypatch, 0)                    # as created by mkfs (simulated; no root needed)
    V.init_volume(root, root, proc=proc)
    assert sorted(os.listdir(root)) == [V.SENTINEL, "lost+found", "state"]


def test_init_volume_refuses_a_non_empty_lost_and_found(tmp_path):
    root, proc = _fresh(tmp_path)
    os.mkdir(f"{root}/lost+found")
    open(f"{root}/lost+found/x", "w").close()
    refused("init", lambda: V.init_volume(root, root, proc=proc))
    assert os.listdir(root) == ["lost+found"]


def test_init_volume_refuses_lost_and_found_not_owned_by_root(tmp_path, monkeypatch):
    root, proc = _fresh(tmp_path)
    os.mkdir(f"{root}/lost+found")
    _lost_found_uid(monkeypatch, 1000)
    refused("init", lambda: V.init_volume(root, root, proc=proc))
    assert os.listdir(root) == ["lost+found"]


def test_init_volume_requires_the_root_typed_twice(tmp_path):
    root, proc = _fresh(tmp_path)
    refused("init", lambda: V.init_volume(root, root + "x", proc=proc))
    assert os.listdir(root) == []


def test_cli_init_volume_refuses_an_ordinary_directory(tmp_path, capsys):
    from orchestrator.__main__ import main
    root = str(tmp_path / "plain")
    os.mkdir(root)
    assert main(["init-volume", "--root", root, "--confirm-root", root]) == 3
    assert "REFUSED" in capsys.readouterr().out and os.listdir(root) == []


# ---- runner: nothing happens after a refusal -----------------------------------------------------
def _spies(monkeypatch):
    calls = {"runstate": 0, "lock": 0}
    real_rs, real_lock = runner.RunState, runner.ProcessLock

    def rs(*a, **k):
        calls["runstate"] += 1
        return real_rs(*a, **k)

    def lk(*a, **k):
        calls["lock"] += 1
        return real_lock(*a, **k)
    monkeypatch.setattr(runner, "RunState", rs)
    monkeypatch.setattr(runner, "ProcessLock", lk)
    return calls


def test_storage_refusal_reads_writes_and_calls_nothing(tmp_path, monkeypatch, capsys):
    from tests.orchestrator.test_recovery_gate import _m
    root, vid, proc = make_volume(tmp_path)
    os.unlink(f"{root}/{V.SENTINEL}")                                       # uninitialised volume
    calls = _spies(monkeypatch)
    alerts = []
    code, msg = runner.run_locked(lambda: verify(root, vid, proc), _m(),
                                  lambda st, lk: pytest.fail("adapters must not be built"),
                                  fatal_notify=lambda w: pytest.fail("no journalled path"),
                                  emergency_notify=lambda w: alerts.append(w) or {"telegram": True, "healthchecks": False})
    err = capsys.readouterr().err
    assert code == EXIT_STORAGE and "storage validation failed (sentinel)" in msg
    assert calls == {"runstate": 0, "lock": 0}
    assert os.listdir(f"{root}/state") == []                                # no lock file, no state file
    assert "STORAGE VALIDATION FAILED (sentinel)" in err and "UNJOURNALLED EMERGENCY ALERT" in err
    assert "NOT durably recorded" in err and "telegram=yes" in err and "healthchecks=no" in err
    assert len(alerts) == 1 and "STORAGE VALIDATION FAILED" in alerts[0]


def test_storage_refusal_without_emergency_notifier_says_so(tmp_path, capsys):
    from tests.orchestrator.test_recovery_gate import _m
    root = str(tmp_path / "missing")
    code, _ = runner.run_locked(lambda: V.verify_state_storage(root, "x", f"{root}/state", proc=V.ProcReader()),
                                _m(), lambda st, lk: pytest.fail("adapters must not be built"))
    assert code == EXIT_STORAGE and "No emergency alert attempted" in capsys.readouterr().err
    assert not os.path.exists(root)                                          # never created


def test_run_locked_refuses_a_bare_path():
    from tests.orchestrator.test_recovery_gate import _m
    with pytest.raises(TypeError):
        runner.run_locked("/tmp/state", _m(), lambda st, lk: pytest.fail("never"))


def test_path_swapped_after_validation_is_refused_after_the_lock(tmp_path, capsys):
    from tests.orchestrator.test_recovery_gate import _m
    root, vid, proc = make_volume(tmp_path)

    def check_then_swap():
        s = verify(root, vid, proc)
        os.rename(root, root + ".old")                                      # the path now points elsewhere
        os.mkdir(root)
        return s
    code, msg = runner.run_locked(check_then_swap, _m(), lambda st, lk: pytest.fail("adapters must not be built"))
    assert code == EXIT_STORAGE and "recheck" in msg
    assert not any(n.endswith(".jsonl") for n in os.listdir(root + ".old/state"))   # no state read or created
    assert os.listdir(root) == []                                            # nothing written via the new path


def test_state_files_are_written_through_the_validated_descriptor(tmp_path, monkeypatch):
    """A full run on a valid volume puts the lock and run state inside the validated state dir."""
    from orchestrator import engine as E
    from tests.orchestrator.test_engine import World
    from tests.orchestrator.test_recovery_gate import _m
    root, vid, proc = make_volume(tmp_path)
    w, m = World(), _m()
    w.t = w.t.replace(day=2)                                                 # a Saturday: no session, quick
    code, _ = runner.run_locked(lambda: verify(root, vid, proc), m,
                                lambda st, lk: E.Deps(alpaca=w, db=w, railway=w, notifier=w, state=st,
                                                      now=w.now, sleep=w.sleep, lock=lk))
    assert code == 0 and "orchestrator.lock" in os.listdir(f"{root}/state")


def test_evidence_sink_writes_through_the_state_descriptor(tmp_path):
    from orchestrator.evidence import file_sink
    root, vid, proc = make_volume(tmp_path)
    s = verify(root, vid, proc)
    try:
        sink = file_sink("evidence", "B1", emit=lambda _: None, dir_fd=s.state_fd)
        sink({"scenario": "T6", "outcome": "PASS"})
    finally:
        s.close()
    assert os.listdir(f"{root}/state/evidence") == ["B1-T6-PASS.json"]


def test_dry_run_storage_report_is_read_only(tmp_path, monkeypatch):
    from orchestrator import __main__ as M
    root, vid, proc = make_volume(tmp_path)
    monkeypatch.setattr(V, "ProcReader", lambda: proc)
    monkeypatch.setenv("ORCH_VOLUME_ROOT", root)
    monkeypatch.setenv("ORCH_VOLUME_ID", vid)
    monkeypatch.setenv("ORCH_STATE_DIR", f"{root}/state")
    before = sorted(os.listdir(f"{root}/state"))
    rep = M._storage_report()
    assert rep["ok"] is True and rep["mount_id"] == VOL_MOUNT_ID
    assert sorted(os.listdir(f"{root}/state")) == before
    monkeypatch.setenv("ORCH_VOLUME_ID", "wrong")
    assert M._storage_report() == {"ok": False, "step": "sentinel", "detail": M._storage_report()["detail"]}


def test_recheck_detects_a_different_directory_on_the_same_mount(tmp_path):
    """Only the (st_dev, st_ino) identity can catch this: the mount id is unchanged."""
    from tests.orchestrator.test_recovery_gate import _m
    root, vid, proc = make_volume(tmp_path)

    def check_then_swap_same_mount():
        s = verify(root, vid, proc)
        os.rename(root, root + ".old")
        os.mkdir(root)
        proc.map_dir(root)                                                  # same mount id, different directory
        return s
    code, msg = runner.run_locked(check_then_swap_same_mount, _m(), lambda st, lk: pytest.fail("never"))
    assert code == EXIT_STORAGE and "recheck" in msg


def test_runner_opens_lock_and_run_state_through_the_validated_descriptor(tmp_path, monkeypatch):
    from orchestrator import engine as E
    from tests.orchestrator.test_engine import World
    from tests.orchestrator.test_recovery_gate import _m
    root, vid, proc = make_volume(tmp_path)
    seen = {}
    real_rs, real_lock = runner.RunState, runner.ProcessLock

    def rs(path, *a, **k):
        seen["rs"] = (path, k.get("dir_fd"))
        return real_rs(path, *a, **k)

    def lk(state_dir, *a, **k):
        seen["lock"] = k.get("dir_fd")
        return real_lock(state_dir, *a, **k)
    monkeypatch.setattr(runner, "RunState", rs)
    monkeypatch.setattr(runner, "ProcessLock", lk)
    storage = {}

    def check():
        storage["s"] = verify(root, vid, proc)
        return storage["s"]
    w, m = World(), _m()
    w.t = w.t.replace(day=2)
    runner.run_locked(check, m, lambda st, l: E.Deps(alpaca=w, db=w, railway=w, notifier=w, state=st,
                                                     now=w.now, sleep=w.sleep, lock=l))
    assert seen["lock"] == storage["s"].state_fd
    assert seen["rs"] == (f"{m.batch_id}.jsonl", storage["s"].state_fd)
