import pytest

from tgdrive.sync.planner import (LocalEntry, MassDeletion, Preferences, RemoteEntry, SyncedEntry, conflict_copy_name,
                                  ignored, ignored_dir, plan, portable, safe_relative, validate_patterns)


def L(path, h="l1", size=10):
    return LocalEntry(path, h, size, 1)


def R(path, h="r1", size=10, mid=1):
    return RemoteEntry(path, h, size, mid, 1)


def S(path, lh="l1", rh="r1", status="synced", mid=1):
    return SyncedEntry(path, lh, rh, 10, mid, status)


def run(local=(), remote=(), synced=(), direction="bidirectional", **prefs):
    return {o.path: o for o in plan({e.path: e for e in local}, {e.path: e for e in remote},
                                    {e.path: e for e in synced}, direction, Preferences(**prefs))}


def act(ops, path):
    return ops[path].action if path in ops else None


# ------------------------------------------------------------------ decision table

def test_new_files_flow_to_the_other_side():
    ops = run(local=[L("a.txt")], remote=[R("b.txt")])
    assert act(ops, "a.txt") == "upload"
    assert act(ops, "b.txt") == "download"


def test_unchanged_synced_file_is_a_noop():
    assert run(local=[L("a")], remote=[R("a")], synced=[S("a")]) == {}


def test_one_sided_edits_propagate():
    assert act(run(local=[L("a", "l2")], remote=[R("a")], synced=[S("a")]), "a") == "upload"
    ops = run(local=[L("a")], remote=[R("a", "r2")], synced=[S("a")])
    assert act(ops, "a") == "download" and ops["a"].expected_local_hash == "l1"


def test_both_sides_changed_is_a_conflict_never_an_overwrite():
    ops = run(local=[L("a", "l2")], remote=[R("a", "r2")], synced=[S("a")])
    assert act(ops, "a") == "conflict"


def test_same_path_on_both_sides_without_history_is_a_conflict():
    assert act(run(local=[L("a")], remote=[R("a")]), "a") == "conflict"


def test_deletions_are_not_propagated_by_default():
    ops = run(local=[L("a")], synced=[S("a"), S("b"), S("c")])
    assert act(ops, "a") == "skip"
    ops = run(remote=[R("a")], synced=[S("a"), S("b"), S("c")])
    assert act(ops, "a") == "skip"


def test_deletions_propagate_when_enabled():
    synced = [S("a"), S("b"), S("c")]
    assert act(run(local=[L("a"), L("b"), L("c")], remote=[R("b"), R("c")], synced=synced,
                   propagate_deletions=True), "a") == "delete_local"
    assert act(run(local=[L("b"), L("c")], remote=[R("a"), R("b"), R("c")], synced=synced,
                   propagate_deletions=True), "a") == "delete_remote"


def test_edit_versus_delete_is_a_conflict():
    ops = run(local=[L("a", "l2")], synced=[S("a")], propagate_deletions=True)
    assert act(ops, "a") == "conflict"
    ops = run(remote=[R("a", "r2")], synced=[S("a")], propagate_deletions=True)
    assert act(ops, "a") == "conflict"


def test_mass_deletion_guard():
    synced = [S(f"f{i}") for i in range(10)]
    local = [L(f"f{i}") for i in range(10)]
    remote = [R(f"f{i}") for i in range(4)]  # 6 of 10 vanished remotely
    with pytest.raises(MassDeletion):
        run(local=local, remote=remote, synced=synced, propagate_deletions=True)
    # without propagation the same situation is harmless
    ops = run(local=local, remote=remote, synced=synced)
    assert all(o.action == "skip" for o in ops.values())


def test_pending_upload_without_remote_hash_retries_upload():
    ops = run(local=[L("a")], synced=[S("a", rh=None)])
    assert act(ops, "a") == "upload"


# ------------------------------------------------------------------ directions

def test_upload_only_never_downloads_or_deletes_locally():
    ops = run(local=[L("a"), L("c")], remote=[R("b"), R("c", "r2")], synced=[S("c"), S("x"), S("y"), S("z")],
              direction="upload_only")
    assert act(ops, "a") == "upload"
    assert act(ops, "b") == "skip"
    assert act(ops, "c") == "skip"


def test_upload_only_reuploads_file_deleted_remotely():
    ops = run(local=[L("a")], synced=[S("a"), S("b"), S("c")], direction="upload_only", propagate_deletions=True)
    assert act(ops, "a") == "upload"


def test_download_only_never_uploads():
    ops = run(local=[L("a"), L("c", "l2")], remote=[R("b"), R("c")], synced=[S("c")], direction="download_only")
    assert act(ops, "a") == "skip"
    assert act(ops, "b") == "download"
    assert act(ops, "c") == "skip"


# ------------------------------------------------------------------ resolutions

@pytest.mark.parametrize("status,expected", [("keep_local", "upload"), ("keep_remote", "download"),
                                             ("keep_both", "download")])
def test_conflict_resolutions(status, expected):
    ops = run(local=[L("a", "l2")], remote=[R("a", "r2")], synced=[S("a", status=status)], direction="upload_only")
    assert act(ops, "a") == expected
    if status == "keep_both":
        assert ops["a"].keep_both


def test_unresolved_conflict_stays_a_conflict():
    ops = run(local=[L("a")], remote=[R("a")], synced=[S("a", status="conflict")])
    assert act(ops, "a") == "conflict"


def test_conflict_copy_name():
    assert conflict_copy_name("dir/photo.jpg", "abcd1234") == "dir/photo.remote-conflict-abcd1234.jpg"
    assert conflict_copy_name("Makefile", "abcd1234") == "Makefile.remote-conflict-abcd1234"
    assert conflict_copy_name(".bashrc", "abcd1234") == ".bashrc.remote-conflict-abcd1234"


# ------------------------------------------------------------------ paths & ignores

def test_safe_relative():
    assert safe_relative("a/b.txt")
    for bad in ("", "/etc/passwd", "../x", "a/../b", "a//b", "a\\b", "a/./b", "a\0b"):
        assert not safe_relative(bad), bad


def test_portable():
    assert portable("photos/2024/img.jpg")
    for bad in ("con.txt", "a/aux", "trailing.", "trailing ", "what?.txt", "a:b"):
        assert not portable(bad), bad


def test_ignores():
    pats = Preferences().ignore_patterns
    assert ignored(".git/config", pats)
    assert ignored("src/node_modules/x/index.js", pats)
    assert ignored("photos/.DS_Store", pats)
    assert not ignored("photos/git.png", pats)
    assert ignored_dir("node_modules", pats)
    assert ignored("tmp/a.log", ["*.log"])
    assert ignored("build/out.o", ["build/"])
    assert not ignored("rebuild/out.o", ["build/"])


def test_validate_patterns_rejects_escapes():
    assert validate_patterns(["*.tmp", " ", "cache/"]) == ["*.tmp", "cache/"]
    for bad in ["/abs", "../up", "a\\b", "x/../y"]:
        with pytest.raises(ValueError):
            validate_patterns([bad])
