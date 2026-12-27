"""Safety regressions using disposable repositories and caches only."""

import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import tarfile
import tempfile
import time
import unittest
from unittest.mock import patch


spec = importlib.util.spec_from_file_location("housekeeping", Path(__file__).with_name("housekeeping.py"))
hk = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hk)


class LiveSockets(unittest.TestCase):
    def test_idle_directory_holding_a_bound_socket_is_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            live, stale = Path(tmp) / "daemon-dir", Path(tmp) / "leftover"
            live.mkdir()
            stale.mkdir()
            with socket.socket(socket.AF_UNIX) as server:
                server.bind(str(live / "s"))
                old = time.time() - 3 * 86400
                for path in (live / "s", live, stale):
                    os.utime(path, (old, old))
                self.assertIn(live / "s", hk.bound_sockets())
                # No process refers to it by path; only the socket table does.
                with patch.object(hk, "inspect_process", return_value=None), contextlib.redirect_stdout(io.StringIO()):
                    hk.cleanup_tmp(Path(tmp), 6, 0, True)
            self.assertTrue(live.exists())
            self.assertFalse(stale.exists())


class WorktreeSafety(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "main"
        self.command("git", "init", "-q", str(self.repo))
        self.command("git", "-C", str(self.repo), "config", "user.name", "Fixture")
        self.command("git", "-C", str(self.repo), "config", "user.email", "fixture@example.invalid")
        (self.repo / "tracked").write_text("original\n")
        (self.repo / ".gitignore").write_text("node_modules/\ndata/\n")
        self.command("git", "-C", str(self.repo), "add", ".")
        self.command("git", "-C", str(self.repo), "commit", "-qm", "base")
        self.common = self.repo / ".git"

    def command(self, *args):
        return subprocess.run(args, capture_output=True, text=True, check=True).stdout

    def tree(self, name="old clean tree", branch=None):
        path = self.root / name
        args = ["git", "-C", str(self.repo), "worktree", "add", "-q"]
        args += ["-b", branch] if branch else ["--detach"]
        self.command(*args, str(path), "HEAD")
        return path

    def age(self, path):
        old = time.time() - 5 * 86400
        admin = hk.admin_directory(self.common, path)
        for entry in [path, path / ".git", admin, admin / "index", admin / "HEAD", admin / "logs/HEAD"]:
            if entry.exists():
                os.utime(entry, (old, old))

    def reason(self, path):
        entry = next(e for e in hk.worktrees(self.repo) if e["worktree"] == str(path))
        with patch.object(hk, "process_snapshot", return_value=(set(), False)):
            return hk.eligible(self.repo, self.common, entry, [self.root], 3, time.time())

    def clean(self, apply):
        with patch.object(hk, "process_snapshot", return_value=(set(), False)), contextlib.redirect_stdout(io.StringIO()):
            return hk.cleanup_worktrees([self.root], 3, apply)

    def test_preview_does_not_delete_and_apply_retains_branch(self):
        path = self.tree(branch="retained-feature")
        self.age(path)
        self.assertEqual(self.clean(False), 1)
        self.assertTrue(path.is_dir())
        self.assertEqual(self.clean(True), 1)
        self.assertFalse(path.exists())
        self.command("git", "-C", str(self.repo), "show-ref", "--verify", "refs/heads/retained-feature")
        self.assertTrue((self.repo / "tracked").is_file())

    def test_dirty_tracked_work_is_preserved(self):
        path = self.tree()
        (path / "tracked").write_text("user edits\n")
        self.age(path)
        self.assertIn("uncommitted", self.reason(path))
        self.assertEqual(self.clean(True), 0)
        self.assertEqual((path / "tracked").read_text(), "user edits\n")

    def test_untracked_work_is_preserved(self):
        path = self.tree()
        (path / "notes").write_text("user notes")
        self.age(path)
        self.assertIn("untracked", self.reason(path))

    def test_ignored_data_is_preserved(self):
        path = self.tree()
        (path / "data").mkdir()
        (path / "data/tutor.db").write_text("learner state")
        self.age(path)
        self.assertIn("local data", self.reason(path))

    def test_ignored_dependencies_allow_removal(self):
        path = self.tree()
        (path / "node_modules").mkdir()
        (path / "node_modules/package").write_text("regenerable")
        self.age(path)
        self.assertIsNone(self.reason(path))
        self.assertEqual(self.clean(True), 1)

    def test_new_worktree_is_preserved(self):
        path = self.tree()
        self.assertIn("age limit", self.reason(path))

    def test_recent_index_activity_is_preserved(self):
        path = self.tree()
        self.age(path)
        (hk.admin_directory(self.common, path) / "index").touch()
        self.assertIn("age limit", self.reason(path))

    def test_active_process_reference_is_preserved(self):
        path = self.tree()
        self.age(path)
        entry = hk.worktrees(self.repo)[1]
        with patch.object(hk, "process_snapshot", return_value=({path / "tracked"}, False)):
            self.assertIn("live process", hk.eligible(self.repo, self.common, entry, [self.root], 3, time.time()))

    def test_unmerged_branch_is_preserved(self):
        path = self.tree(branch="unfinished")
        (path / "tracked").write_text("new committed work")
        self.command("git", "-C", str(path), "commit", "-qam", "unfinished")
        self.age(path)
        self.assertIn("not merged", self.reason(path))

    def test_locked_worktree_is_preserved(self):
        path = self.tree()
        self.age(path)
        self.command("git", "-C", str(self.repo), "worktree", "lock", str(path))
        self.assertIn("locked", self.reason(path))

    def test_prune_preserves_unreferenced_missing_commit(self):
        path = self.tree()
        (path / "tracked").write_text("detached unique commit")
        self.command("git", "-C", str(path), "commit", "-qam", "unique")
        self.age(path)
        import shutil
        shutil.rmtree(path)
        self.assertEqual(self.clean(True), 0)
        self.assertEqual(len(hk.worktrees(self.repo)), 2)

    def test_prune_removes_safe_missing_registration(self):
        path = self.tree()
        self.age(path)
        import shutil
        shutil.rmtree(path)
        self.clean(True)
        self.assertEqual(len(hk.worktrees(self.repo)), 1)

    def test_idle_lockfile_backed_artifact_is_removed_but_checkout_stays(self):
        (self.repo / "package-lock.json").write_text("{}")
        self.command("git", "-C", str(self.repo), "add", "package-lock.json")
        self.command("git", "-C", str(self.repo), "commit", "-qm", "lock")
        artifact = self.repo / "node_modules/package"
        artifact.parent.mkdir()
        artifact.write_text("downloaded")
        old = time.time() - 15 * 86400
        for path in [artifact, artifact.parent]:
            os.utime(path, (old, old))
        for name in filter(None, hk.git(self.repo, "ls-files", "-z").split("\0")):
            os.utime(self.repo / name, (old, old))
        for path in [self.repo, self.repo / ".git/index", self.repo / ".git/logs/HEAD"]:
            os.utime(path, (old, old))
        with patch.object(hk, "process_snapshot", return_value=(set(), False)), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(hk.cleanup_idle_artifacts([self.root], 14, False), 1)
            self.assertTrue(artifact.exists())
            self.assertEqual(hk.cleanup_idle_artifacts([self.root], 14, True), 1)
        self.assertFalse(artifact.exists())
        self.assertTrue((self.repo / "tracked").exists())

    def test_project_an_installed_tool_runs_from_keeps_its_parts(self):
        (self.repo / "package-lock.json").write_text("{}")
        self.command("git", "-C", str(self.repo), "add", "package-lock.json")
        self.command("git", "-C", str(self.repo), "commit", "-qm", "lock")
        artifact = self.repo / "node_modules/package"
        artifact.parent.mkdir()
        artifact.write_text("downloaded")
        old = time.time() - 15 * 86400
        for path in [artifact, artifact.parent, self.repo / "tracked", self.repo / ".gitignore",
                     self.repo / "package-lock.json", self.repo, self.repo / ".git/index", self.repo / ".git/logs/HEAD"]:
            os.utime(path, (old, old))
        home = self.root / "home"
        command, unit = home / ".local/bin/tool", home / ".config/systemd/user/tool.service"
        command.parent.mkdir(parents=True)
        unit.parent.mkdir(parents=True)
        (home / "project").symlink_to(self.repo)
        with patch.object(hk, "process_snapshot", return_value=(set(), False)), contextlib.redirect_stdout(io.StringIO()):
            def selected():
                return hk.cleanup_idle_artifacts([self.root], 14, False, installed=hk.installed_tool_paths(home))
            self.assertEqual(selected(), 1)
            command.symlink_to(self.repo / "bin/tool")
            self.assertEqual(selected(), 0)
            command.unlink()
            command.write_text('#!/bin/sh\nexec "$HOME/project/bin/tool" "$@"\n')
            self.assertEqual(selected(), 0)
            command.unlink()
            unit.write_text("[Service]\nExecStart=%h/project/bin/tool\n")
            self.assertEqual(selected(), 0)
            unit.write_text(f"[Service]\nExecStart={self.repo}-other/bin/tool\n")
            self.assertEqual(selected(), 1)

    def test_worktree_an_installed_tool_runs_from_is_kept(self):
        path = self.tree()
        self.age(path)
        with patch.object(hk, "process_snapshot", return_value=(set(), False)), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(hk.cleanup_worktrees([self.root], 3, False, installed={path / "bin/tool"}), 0)
            self.assertEqual(hk.cleanup_worktrees([self.root], 3, False), 1)

    def test_artifact_without_lockfile_is_preserved(self):
        artifact = self.repo / "node_modules/package"
        artifact.parent.mkdir()
        artifact.write_text("downloaded")
        old = time.time() - 15 * 86400
        for name in filter(None, hk.git(self.repo, "ls-files", "-z").split("\0")):
            os.utime(self.repo / name, (old, old))
        for path in [self.repo, self.repo / ".git/index", self.repo / ".git/logs/HEAD"]:
            os.utime(path, (old, old))
        with patch.object(hk, "process_snapshot", return_value=(set(), False)), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(hk.cleanup_idle_artifacts([self.root], 14, True), 0)
        self.assertTrue(artifact.exists())

    def test_idle_dirty_worktree_is_archived_then_removed(self):
        path = self.tree()
        (path / "tracked").write_text("user edits\n")
        (path / "notes").write_text("user notes")
        (path / "node_modules").mkdir()
        (path / "node_modules/package").write_text("regenerable")
        old = time.time() - 5 * 86400
        for entry in [path / "tracked", path / ".gitignore", path / "notes"]:
            os.utime(entry, (old, old))
        self.age(path)
        head = hk.git(path, "rev-parse", "HEAD").strip()
        archives = self.root / "archives"
        with patch.object(hk, "process_snapshot", return_value=(set(), False)), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(hk.cleanup_worktrees([self.root], 3, False, archive_days=3, archive_root=archives), 1)
            self.assertTrue(path.is_dir())
            self.assertEqual(hk.cleanup_worktrees([self.root], 3, True, archive_days=3, archive_root=archives), 1)
        self.assertFalse(path.exists())
        [archive] = archives.iterdir()
        self.assertIn(b"user edits", (archive / "tracked.patch").read_bytes())
        import tarfile
        with tarfile.open(archive / "untracked.tar.gz") as saved:
            self.assertEqual(saved.getnames(), ["notes"])
        ref = f"refs/housekeeping/{archive.name}"
        self.assertEqual(hk.git(self.repo, "rev-parse", ref).strip(), head)

    def test_recently_edited_dirty_worktree_is_not_archived(self):
        path = self.tree()
        (path / "tracked").write_text("user edits\n")
        self.age(path)
        archives = self.root / "archives"
        with patch.object(hk, "process_snapshot", return_value=(set(), False)), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(hk.cleanup_worktrees([self.root], 3, True, archive_days=3, archive_root=archives), 0)
        self.assertEqual((path / "tracked").read_text(), "user edits\n")
        self.assertFalse(archives.exists())

    def test_nested_manifest_only_venv_in_dirty_checkout_is_removed(self):
        project = self.repo / "services/api"
        project.mkdir(parents=True)
        (project / "pyproject.toml").write_text("[project]\nname = 'api'\n")
        (self.repo / ".gitignore").write_text(".venv/\n")
        self.command("git", "-C", str(self.repo), "add", ".")
        self.command("git", "-C", str(self.repo), "commit", "-qm", "api")
        (self.repo / "tracked").write_text("uncommitted user work")
        venv = project / ".venv/lib"
        venv.mkdir(parents=True)
        (venv / "module.py").write_text("installed")
        old = time.time() - 15 * 86400
        for path in [venv / "module.py", venv, venv.parent]:
            os.utime(path, (old, old))
        for name in filter(None, hk.git(self.repo, "ls-files", "-z").split("\0")):
            os.utime(self.repo / name, (old, old))
        for path in [self.repo, self.repo / ".git/index", self.repo / ".git/logs/HEAD"]:
            os.utime(path, (old, old))
        with patch.object(hk, "process_snapshot", return_value=(set(), False)), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(hk.cleanup_idle_artifacts([self.root], 7, True), 1)
        self.assertFalse((project / ".venv").exists())
        self.assertEqual((self.repo / "tracked").read_text(), "uncommitted user work")

    def test_oversized_rust_target_prunes_only_old_incremental_with_source_edits(self):
        (self.repo / ".gitignore").write_text("target/\n")
        (self.repo / "Cargo.lock").write_text("# fixture\n")
        self.command("git", "-C", str(self.repo), "add", ".")
        self.command("git", "-C", str(self.repo), "commit", "-qm", "rust")
        (self.repo / "tracked").write_text("uncommitted user work")
        incremental = self.repo / "target/debug/incremental"
        incremental.mkdir(parents=True)
        (incremental / "cache").write_bytes(b"x" * 8192)
        binary = self.repo / "target/debug/application"
        binary.write_text("keep compiled binary")
        old = time.time() - 3 * 86400
        for path in [incremental, incremental / "cache"]:
            os.utime(path, (old, old))
        with patch.object(hk, "process_snapshot", return_value=(set(), False)), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(hk.cleanup_idle_artifacts([self.root], 14, False, rust_max_bytes=1), 1)
            self.assertTrue(incremental.exists())
            self.assertEqual(hk.cleanup_idle_artifacts([self.root], 14, True, rust_max_bytes=1), 1)
        self.assertFalse(incremental.exists())
        self.assertTrue(binary.exists())
        self.assertEqual((self.repo / "tracked").read_text(), "uncommitted user work")

    def test_active_build_protects_incremental_cache(self):
        target = self.repo / "target"
        incremental = target / "debug/incremental"
        incremental.mkdir(parents=True)
        old = time.time() - 3 * 86400
        os.utime(incremental, (old, old))
        with patch.object(hk, "process_snapshot", return_value=(set(), True)), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(hk.cleanup_incremental(target, 2, True), 0)
        self.assertTrue(incremental.exists())


class CacheSafety(unittest.TestCase):
    def test_bun_removes_only_the_configured_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            cache = home / ".bun/install/cache"
            cache.mkdir(parents=True)
            (cache / "package").write_bytes(b"x" * 8192)
            outside = home / "important"
            outside.mkdir()
            (outside / "file").write_text("keep")
            (cache / "linked").symlink_to(outside, target_is_directory=True)
            with patch.dict(os.environ, {"BUN_INSTALL_CACHE_DIR": str(cache)}), patch.object(hk, "tool", side_effect=lambda name, home: Path("/usr/bin/bun") if name == "bun" else None), patch.object(hk, "process_snapshot", return_value=(set(), False)), patch.object(hk, "run") as run, contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(hk.cleanup_caches(home, 2, True, max_bytes=1), 1)
                run.assert_not_called()
            self.assertFalse(cache.exists())
            self.assertTrue((outside / "file").exists())

    def test_server_safe_prunes_uv_and_active_pnpm_store_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            for name in (".cache/uv", ".local/share/pnpm/store", ".pnpm-store", ".npm/_npx/old"):
                (home / name).mkdir(parents=True)
                (home / name / "entry").write_bytes(b"x" * 8192)
            with patch.dict(os.environ, {"XDG_CACHE_HOME": str(home / ".cache"), "UV_CACHE_DIR": str(home / ".cache/uv")}), patch.object(hk, "tool", return_value=Path("/usr/bin/tool")), patch.object(hk, "process_snapshot", return_value=(set(), False)), patch.object(hk, "run", return_value=subprocess.CompletedProcess([], 0, "", "")) as run, contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(hk.cleanup_caches(home, 2, True, max_bytes=1, server_safe=True), 2)
            self.assertEqual([call.args[0][1:3] for call in run.call_args_list], [["cache", "prune"], ["store", "prune"]])
            self.assertTrue((home / ".pnpm-store/entry").exists())
            self.assertTrue((home / ".npm/_npx/old/entry").exists())

    def test_oversized_recent_uv_cache_uses_clean(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            cache = home / ".cache/uv"
            cache.mkdir(parents=True)
            (cache / "download").write_bytes(b"x" * 8192)
            with patch.dict(os.environ, {"XDG_CACHE_HOME": str(home / ".cache"), "UV_CACHE_DIR": str(cache)}), patch.object(hk, "tool", return_value=Path("/usr/bin/uv")), patch.object(hk, "process_snapshot", return_value=(set(), False)), patch.object(hk, "run", return_value=subprocess.CompletedProcess([], 0, "", "")) as run, contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(hk.cleanup_caches(home, 7, True, max_bytes=4096), 1)
            self.assertEqual(run.call_args.args[0][1:3], ["cache", "clean"])

    def test_stale_download_removal_keeps_recent_cache_and_external_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            parent = home / ".npm/_npx"
            old, recent, outside = parent / "old", parent / "recent", home / "important"
            for path in [old, recent, outside]:
                path.mkdir(parents=True)
                (path / "file").write_text("keep unless stale")
            (parent / "link").symlink_to(outside, target_is_directory=True)
            stale = time.time() - 10 * 86400
            for path in [old, old / "file"]:
                os.utime(path, (stale, stale))
            with patch.object(hk, "tool", return_value=None), patch.object(hk, "process_snapshot", return_value=(set(), False)), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(hk.cleanup_caches(home, 7, False), 1)
                self.assertTrue(old.exists())
                self.assertEqual(hk.cleanup_caches(home, 7, True), 1)
            self.assertFalse(old.exists())
            self.assertTrue(recent.exists())
            self.assertTrue((outside / "file").exists())

    def test_active_old_cache_is_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            path = home / ".npm/_npx/old"
            path.mkdir(parents=True)
            stale = time.time() - 10 * 86400
            os.utime(path, (stale, stale))
            with patch.object(hk, "tool", return_value=None), patch.object(hk, "process_snapshot", return_value=({path / "live.js"}, False)):
                self.assertEqual(hk.cleanup_caches(home, 7, True), 0)
            self.assertTrue(path.exists())

    def test_opaque_application_blocks_cleanup_but_supervisors_do_not(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manager, pam, app = root / "41", root / "42", root / "43"
            for path in [manager, pam, app]:
                path.mkdir()
                (path / "fd").mkdir()
            (manager / "comm").write_text("systemd")
            (manager / "cmdline").write_bytes(b"/usr/lib/systemd/systemd\0--user\0")
            (pam / "comm").write_text("(sd-pam)")
            (pam / "cmdline").write_bytes(b"(sd-pam)\0")
            (pam / "status").write_text("PPid:\t41\n")
            (app / "comm").write_text("application")
            (app / "cmdline").write_bytes(b"/usr/bin/application\0")
            with patch.object(hk.os, "readlink", side_effect=PermissionError):
                with self.assertRaisesRegex(RuntimeError, "Cannot inspect own process"):
                    hk.process_snapshot(root)
                import shutil
                shutil.rmtree(app)
                self.assertEqual(hk.process_snapshot(root), (set(), False))

    def test_gcr_ssh_agent_is_a_supervisor_but_a_lookalike_is_not(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gcr, agent = root / "51", root / "52"
            for path in [gcr, agent]:
                path.mkdir()
                (path / "fd").mkdir()
            (gcr / "comm").write_text("gcr-ssh-agent")
            (gcr / "cmdline").write_bytes(b"/usr/libexec/gcr-ssh-agent\0--base-dir\0/run/user/1000/gcr\0")
            (agent / "comm").write_text("ssh-agent")
            (agent / "cmdline").write_bytes(b"/usr/bin/ssh-agent\0-D\0")
            (agent / "status").write_text("PPid:\t51\n")
            def opaque_agent(entry):
                if "52" in {entry.parent.name, entry.parent.parent.name}:
                    raise PermissionError
                return "/"
            with patch.object(hk.os, "readlink", side_effect=opaque_agent):
                self.assertEqual(hk.process_snapshot(root)[0], {Path("/"), Path("/usr/libexec/gcr-ssh-agent"), Path("/run/user/1000/gcr")})
                # A vanished or differently named parent must not exempt the agent.
                for parent in ["1", "51"]:
                    (agent / "status").write_text(f"PPid:\t{parent}\n")
                    (gcr / "comm").write_text("bash")
                    with self.assertRaisesRegex(RuntimeError, "Cannot inspect own process 52"):
                        hk.process_snapshot(root)

    def test_supervised_gpg_only_accepts_systemd_parent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            parent, agent = root / "51", root / "52"
            parent.mkdir()
            agent.mkdir()
            (parent / "comm").write_text("systemd")
            (parent / "cmdline").write_bytes(b"/usr/lib/systemd/systemd\0--user\0")
            (agent / "status").write_text("PPid:\t51\n")
            self.assertTrue(hk.supervisor(agent, "gpg-agent", ["/usr/bin/gpg-agent", "--supervised"]))
            (parent / "comm").write_text("bash")
            self.assertFalse(hk.supervisor(agent, "gpg-agent", ["/usr/bin/gpg-agent", "--supervised"]))

    def test_bun_run_is_not_a_package_install(self):
        with tempfile.TemporaryDirectory() as tmp:
            process = Path(tmp)
            (process / "fd").mkdir()
            (process / "comm").write_text("bun")
            (process / "cmdline").write_bytes(b"/usr/bin/bun\0run\0server.ts\0")
            self.assertFalse(hk.inspect_process(process)[1])
            (process / "cmdline").write_bytes(b"/usr/bin/bun\0install\0")
            self.assertTrue(hk.inspect_process(process)[1])

    def test_briefly_opaque_process_is_retried(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app = root / "61"
            (app / "fd").mkdir(parents=True)
            (app / "comm").write_text("sudo")
            (app / "cmdline").write_bytes(b"/usr/bin/sudo\0")
            with patch.object(hk.os, "readlink", side_effect=[PermissionError, "/work", "/usr/bin/sudo"]):
                self.assertEqual(hk.process_snapshot(root, delay=0)[0], {Path("/usr/bin/sudo"), Path("/work")})
            with patch.object(hk.os, "readlink", side_effect=PermissionError):
                with self.assertRaisesRegex(RuntimeError, r"own process 61 \(sudo\)"):
                    hk.process_snapshot(root, delay=0)

    def test_zombie_with_inaccessible_file_descriptors_is_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            zombie = root / "61"
            zombie.mkdir()
            (zombie / "comm").write_text("python3")
            (zombie / "cmdline").write_bytes(b"")
            (zombie / "status").write_text("Name:\tpython3\nState:\tZ (zombie)\n")
            # There is no fd directory. A zombie has no open descriptors.
            self.assertEqual(hk.process_snapshot(root, delay=0), (set(), False))

    def test_first_busy_attempt_eventually_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first, load = root / "first", root / "load"
            first.touch()
            load.write_text(f"9 {(os.cpu_count() or 1) * 2} 9 1/1 1\n")
            self.assertIn("CPU busy", hk.due_skip_reason(root / "missing", 20, 0.7, 72, loadavg=load, first_attempt=first))
            os.utime(first, (time.time() - 73 * 3600,) * 2)
            self.assertIsNone(hk.due_skip_reason(root / "missing", 20, 0.7, 72, loadavg=load, first_attempt=first))

    def test_daily_when_idle_waits_for_interval_and_idle_cpu(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stamp, loadavg = root / "last-success", root / "loadavg"
            cpus = os.cpu_count() or 1
            loadavg.write_text(f"9 {cpus * 0.1} 9 1/1 1\n")
            self.assertIsNone(hk.due_skip_reason(stamp, 20, 0.25, 72, loadavg=loadavg))
            stamp.touch()
            now = stamp.stat().st_mtime
            self.assertIn("last successful run", hk.due_skip_reason(stamp, 20, 0.25, 72, now + 3600, loadavg))
            self.assertIsNone(hk.due_skip_reason(stamp, 20, 0.25, 72, now + 21 * 3600, loadavg))
            loadavg.write_text(f"0 {cpus * 0.5} 0 1/1 1\n")
            self.assertIn("CPU busy", hk.due_skip_reason(stamp, 20, 0.25, 72, now + 21 * 3600, loadavg))
            self.assertIsNone(hk.due_skip_reason(stamp, 20, 0.25, 72, now + 73 * 3600, loadavg))

    def test_idle_cache_uses_mtime_and_honours_granular_layout(self):
        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory)
            old = time.time() - 30 * 86400
            for name in ["stale/file", "fresh/file", "uv/file", "x-growth/browser/run-a/profile", "x-growth/browser/run-b/profile"]:
                (cache / name).parent.mkdir(parents=True, exist_ok=True)
                (cache / name).write_text("data")
            for name in ["stale/file", "stale", "uv/file", "uv", "x-growth/browser/run-a/profile", "x-growth/browser/run-a"]:
                os.utime(cache / name, (time.time(), old))
            with patch.object(hk, "process_snapshot", return_value=(set(), False)), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(hk.cleanup_idle_cache_dirs(cache, 14, True), 2)
            self.assertFalse((cache / "stale").exists())
            self.assertFalse((cache / "x-growth/browser/run-a").exists())
            for name in ["fresh", "uv", "x-growth/browser/run-b"]:
                self.assertTrue((cache / name).exists(), name)

    def test_codex_releases_keep_current_newest_and_running(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            releases = home / ".codex/packages/daemon/releases"
            for index, name in enumerate(["1", "2", "3", "4", "5"]):
                (releases / name).mkdir(parents=True)
                (releases / name / "codex").write_text("binary")
                stamp = time.time() - (10 - index) * 86400
                os.utime(releases / name / "codex", (stamp, stamp))
                os.utime(releases / name, (stamp, stamp))
            (releases.parent / "current").symlink_to(releases / "3")
            with patch.object(hk, "process_snapshot", return_value=({releases / "1/codex"}, False)), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(hk.cleanup_codex_releases(home, 2, True), 2)
            self.assertEqual(sorted(path.name for path in releases.iterdir()), ["1", "3", "5"])

    def test_codex_releases_keep_recent_versions_for_one_day(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            releases = home / ".codex/packages/daemon/releases"
            now = time.time()
            for name, age in [("1", 5), ("2", 4), ("3", 3), ("4", 0.5), ("5", 0.1)]:
                path = releases / name
                path.mkdir(parents=True)
                (path / "binary").write_text("binary")
                for item in (path / "binary", path):
                    os.utime(item, (now - age * 86400, now - age * 86400))
            (releases.parent / "current").symlink_to(releases / "3")
            with patch.object(hk, "process_snapshot", return_value=(set(), False)), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(hk.cleanup_codex_releases(home, 1, True), 2)
            self.assertEqual(sorted(path.name for path in releases.iterdir()), ["3", "4", "5"])

    def test_obsolete_tool_versions_keep_selected_recent_newest_and_running(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            now = time.time()
            t3 = home / ".t3/runtime/versions"
            for version, age in [("0.1.0", 12), ("0.1.1", 11), ("0.1.2", 10), ("0.1.3", 0.3), ("0.1.4", 0.1)]:
                path = t3 / version
                path.mkdir(parents=True)
                (path / "t3").write_text("binary")
                # The cleanup clock advances three days below to age real file ctimes.
                stamp = (now + 3 * 86400 if age < 1 else now) - age * 86400
                for item in (path / "t3", path):
                    os.utime(item, (stamp, stamp))
            (home / ".local/bin").mkdir(parents=True)
            (home / ".local/bin/t3").symlink_to(t3 / "0.1.0/t3")
            web = home / ".local/opt/codex-chatgpt-web"
            for version, age in [("6.1.16", 12), ("6.1.17", 11)]:
                path = web / version
                path.mkdir(parents=True)
                os.utime(path, (now - age * 86400, now - age * 86400))
            (home / ".local/bin/codex-chatgpt-web").symlink_to(web / "6.1.17/bin/codex-chatgpt-web")
            server = home / ".vscode-server/cli/servers"
            old_server, new_server = server / ("Stable-" + "a" * 40), server / ("Stable-" + "b" * 40)
            for path, age in [(old_server, 10), (new_server, 2)]:
                path.mkdir(parents=True)
                os.utime(path, (now - age * 86400, now - age * 86400))
            code_root = home / ".vscode-server"
            old_code, running_code, latest_code = (code_root / ("code-" + char * 40) for char in "acb")
            for path in (old_code, running_code, latest_code):
                path.write_bytes(b"binary")
                os.utime(path, (now - 10 * 86400, now - 10 * 86400))
            outside = home / "important"
            outside.mkdir()
            (outside / "keep").write_text("valuable")
            (server / ("Stable-" + "c" * 40)).symlink_to(outside, target_is_directory=True)
            running = {t3 / "0.1.1/t3", running_code}
            # Simulate a run several days later so the CLI binaries' ctime ages too.
            with patch.object(hk.time, "time", return_value=now + 3 * 86400), patch.object(hk, "process_snapshot", return_value=(running, False)), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(hk.cleanup_binary_versions(home, 1, False), 4)
                self.assertTrue((t3 / "0.1.2").exists())
                self.assertEqual(hk.cleanup_binary_versions(home, 1, True), 4)
            self.assertEqual(sorted(path.name for path in t3.iterdir()), ["0.1.0", "0.1.1", "0.1.3", "0.1.4"])
            self.assertFalse((web / "6.1.16").exists())
            self.assertTrue((web / "6.1.17").exists())
            self.assertFalse(old_server.exists())
            self.assertTrue(new_server.exists())
            self.assertFalse(old_code.exists())
            self.assertTrue(running_code.exists())
            self.assertTrue(latest_code.exists())
            self.assertTrue((outside / "keep").exists())

    def test_obsolete_pnpm_stores_keep_active_recent_and_busy(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            standard = home / ".local/share/pnpm/store"
            legacy = home / ".pnpm-store"
            current = standard / "v11"
            old = [standard / "v9", legacy / "v10"]
            recent = standard / "v10"
            running = legacy / "v9"
            for path in [current, *old, recent, running]:
                path.mkdir(parents=True)
                (path / "entry").write_text("data")
                if path != recent:
                    stale = time.time() - 10 * 86400
                    for item in (path / "entry", path):
                        os.utime(item, (stale, stale))
            outside = home / "important"
            outside.mkdir()
            (legacy / "v8").symlink_to(outside, target_is_directory=True)
            with patch.object(hk, "tool", return_value=Path("/usr/bin/pnpm")), patch.object(hk, "run", return_value=subprocess.CompletedProcess([], 0, str(current) + "\n", "")), contextlib.redirect_stdout(io.StringIO()):
                with patch.object(hk, "process_snapshot", return_value=(set(), True)):
                    self.assertEqual(hk.cleanup_old_pnpm_stores(home, 1, True), 0)
                with patch.object(hk, "process_snapshot", return_value=({running / "open"}, False)):
                    self.assertEqual(hk.cleanup_old_pnpm_stores(home, 1, False), 2)
                    self.assertEqual(hk.cleanup_old_pnpm_stores(home, 1, True), 2)
            for path in old:
                self.assertFalse(path.exists())
            for path in [current, recent, running]:
                self.assertTrue(path.exists())
            self.assertTrue((legacy / "v8").is_symlink())
            self.assertTrue(outside.exists())

    def test_server_safe_skips_rules_meant_for_the_wsl_pc(self):
        rules = ("cleanup_old_versions", "cleanup_superseded_builds", "cleanup_agent_leftovers", "cleanup_compiler_caches",
                 "cleanup_claive_sessions", "cleanup_relay_artifacts", "cleanup_idle_cache_dirs", "cleanup_worktrees")
        with tempfile.TemporaryDirectory() as directory, contextlib.ExitStack() as stack:
            shared = {name: stack.enter_context(patch.object(hk, name, return_value=0)) for name in (*rules, "cleanup_caches", "cleanup_idle_artifacts")}
            stack.enter_context(patch.object(hk.Path, "home", return_value=Path(directory)))
            stack.enter_context(patch.object(hk, "host_usage", return_value=None))
            stack.enter_context(patch.dict(os.environ, {"XDG_STATE_HOME": f"{directory}/state", "XDG_CACHE_HOME": f"{directory}/cache"}))
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            self.assertEqual(hk.main(["--server-safe", "--skip-tmp"]), 0)
            self.assertEqual([name for name in rules if shared[name].called], [])
            self.assertTrue(shared["cleanup_idle_artifacts"].call_args.kwargs["block_busy"])
            self.assertEqual(hk.main(["--skip-tmp"]), 0)
            self.assertEqual([name for name in rules if not shared[name].called], [])
            self.assertFalse(shared["cleanup_idle_artifacts"].call_args.kwargs["block_busy"])

    def test_server_safe_invokes_one_day_obsolete_cleanups(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            with patch.object(hk.Path, "home", return_value=home), patch.object(hk, "cleanup_caches", return_value=0), patch.object(hk, "cleanup_codex_releases", return_value=0) as codex, patch.object(hk, "cleanup_binary_versions", return_value=0) as binaries, patch.object(hk, "cleanup_old_pnpm_stores", return_value=0) as pnpm, patch.object(hk, "host_usage", return_value=None), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(hk.main(["--server-safe", "--skip-artifacts", "--skip-tmp"]), 0)
            for cleanup in (codex, binaries, pnpm):
                self.assertEqual(cleanup.call_args.args[:3], (home, 1, False))

    def test_package_manager_in_progress_preserves_caches(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            cache = home / ".cache/uv"
            cache.mkdir(parents=True)
            with patch.dict(os.environ, {"XDG_CACHE_HOME": str(home / ".cache"), "UV_CACHE_DIR": str(cache)}), patch.object(hk, "tool", return_value=Path("/usr/bin/uv")), patch.object(hk, "process_snapshot", return_value=(set(), True)), patch.object(hk, "run") as run:
                self.assertEqual(hk.cleanup_caches(home, 7, True), 0)
                run.assert_not_called()


class TempSafety(unittest.TestCase):
    def test_deletion_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            temp = root / "tmp"
            temp.mkdir()
            old = temp / "old"
            old.write_bytes(b"x" * 8192)
            stale = time.time() - 2 * 86400
            os.utime(old, (stale, stale))
            ledger = hk.DeletionLedger(root)
            with patch.object(hk, "process_snapshot", return_value=(set(), False)), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(hk.cleanup_tmp(temp, 1, 16 * hk.GIB, True, ledger), 1)
            ledger.close()
            record = json.loads(ledger.path.read_text().strip())
            self.assertEqual((record["category"], record["path"]), ("temp", str(old)))
            self.assertFalse(old.exists())

    def test_stale_entries_and_nested_claude_scratch_are_removed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            temp = root / "tmp"
            temp.mkdir()
            old, recent, protected = temp / "old", temp / "recent", temp / "tmux-123"
            satori = temp / f"satori-{os.getuid()}"
            satori_temp = temp / "satori-registry-abc"
            claude = temp / f"claude-{os.getuid()}"
            nested = claude / "old-project"
            outside = root / "important"
            for path in [old, recent, protected, satori, satori_temp, nested, outside]:
                path.mkdir(parents=True)
                (path / "file").write_text("keep or remove")
            (temp / "linked").symlink_to(outside, target_is_directory=True)
            stale = time.time() - 2 * 86400
            for path in [old, old / "file", protected, protected / "file", satori, satori / "file", satori_temp, satori_temp / "file", nested, nested / "file"]:
                os.utime(path, (stale, stale))
            with patch.object(hk, "process_snapshot", return_value=(set(), False)), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(hk.cleanup_tmp(temp, 1, 16 * hk.GIB, False), 3)
                self.assertTrue(old.exists())
                self.assertEqual(hk.cleanup_tmp(temp, 1, 16 * hk.GIB, True), 3)
            self.assertFalse(old.exists())
            self.assertFalse(satori_temp.exists())
            self.assertFalse(nested.exists())
            self.assertTrue(recent.exists())
            self.assertTrue(protected.exists())
            self.assertTrue(satori.exists())
            self.assertTrue(outside.exists())
            self.assertTrue((temp / "linked").is_symlink())

    def test_live_reference_preserves_old_temp(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old = root / "old"
            old.mkdir()
            (old / "file").write_text("live")
            stale = time.time() - 2 * 86400
            for path in [old, old / "file"]:
                os.utime(path, (stale, stale))
            with patch.object(hk, "process_snapshot", return_value=({old / "file"}, False)), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(hk.cleanup_tmp(root, 1, 16 * hk.GIB, True), 0)
            self.assertTrue((old / "file").exists())

    def test_stale_read_only_temp_tree_is_removed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            frozen = root / "frozen"
            examples = frozen / "examples"
            examples.mkdir(parents=True)
            frame = examples / "frame"
            frame.write_text("fixture")
            stale = time.time() - 2 * 86400
            for path in (frame, examples, frozen):
                os.utime(path, (stale, stale))
            examples.chmod(0o555)
            frozen.chmod(0o555)

            with patch.object(hk, "process_snapshot", return_value=(set(), False)), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(hk.cleanup_tmp(root, 1, 16 * hk.GIB, False), 1)
                self.assertEqual(examples.stat().st_mode & 0o777, 0o555)
                self.assertEqual(hk.cleanup_tmp(root, 1, 16 * hk.GIB, True), 1)
            self.assertFalse(frozen.exists())

    def test_temp_permission_error_does_not_block_other_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            blocked = root / "blocked"
            removable = root / "removable"
            blocked.mkdir()
            marker = blocked / "keep"
            marker.write_bytes(b"x" * 8192)
            removable.write_text("stale")
            stale = time.time() - 2 * 86400
            for path in (marker, blocked, removable):
                os.utime(path, (stale, stale))

            output = io.StringIO()
            with patch.object(hk, "process_snapshot", return_value=(set(), False)), patch.object(
                hk, "remove_tree", side_effect=PermissionError("fixture permission denied")
            ) as remove_tree, contextlib.redirect_stdout(output):
                self.assertEqual(hk.cleanup_tmp(root, 1, 16 * hk.GIB, True), 1)
            remove_tree.assert_called_once_with(blocked)
            self.assertIn(f"KEEP temp {str(blocked)!r}", output.getvalue())
            self.assertTrue(marker.exists())
            self.assertFalse(removable.exists())


class RelayArtifacts(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.agent = self.home / ".local/share/dot-relay/artifacts/dot2/film/lead"
        self.state = self.home / ".local/state/dot-relay"
        self.state.mkdir(parents=True)
        self.route(ticket="AB-3")
        for patcher in (
            patch.dict(os.environ, {"XDG_STATE_HOME": str(self.home / ".local/state")}),
            patch.object(hk, "process_snapshot", return_value=(set(), False)),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def route(self, **state):
        (self.state / "AB.json").write_text(json.dumps(state))

    def ticket(self, name, days):
        path = self.agent / name / "C1/frames"
        path.mkdir(parents=True)
        (path / "0001.png").write_text("frame")
        (path.parent / "result.md").write_text("finding")
        old = time.time() - days * 86400
        for entry in [*(self.agent / name).rglob("*"), self.agent / name]:
            os.utime(entry, (old, old))
        return self.agent / name

    def test_each_ticket_is_judged_alone_and_reports_survive(self):
        old, recent, current = self.ticket("AB-1", 3), self.ticket("AB-2", 0), self.ticket("AB-3", 3)
        self.assertEqual(hk.cleanup_relay_artifacts(self.home, 1, False), 1)
        self.assertTrue(old.exists())
        self.assertEqual(hk.cleanup_relay_artifacts(self.home, 1, True), 1)
        self.assertFalse(old.exists())
        self.assertTrue(recent.exists() and current.exists())
        archive, = (self.home / ".local/state/wsl-housekeeping/relay-reports").glob("*.tar.gz")
        with tarfile.open(archive) as bundle:
            self.assertEqual(bundle.getnames(), ["dot2/film/lead/AB-1/C1/result.md"])

    def test_retired_route_ticket_is_removed_unless_pending(self):
        current = self.ticket("AB-3", 3)
        self.route(ticket="AB-3", retired=True, pending={"ref": "x"})
        self.assertEqual(hk.cleanup_relay_artifacts(self.home, 1, True), 0)
        self.route(ticket="AB-3", retired=True)
        self.assertEqual(hk.cleanup_relay_artifacts(self.home, 1, True), 1)
        self.assertFalse(current.exists())

    def test_unreadable_route_state_keeps_everything(self):
        old = self.ticket("AB-1", 3)
        (self.state / "AB.json").write_text("{")
        self.assertEqual(hk.cleanup_relay_artifacts(self.home, 1, True), 0)
        self.assertTrue(old.exists())

    def test_live_process_keeps_ticket(self):
        old = self.ticket("AB-1", 3)
        with patch.object(hk, "process_snapshot", return_value=({old / "C1"}, False)):
            self.assertEqual(hk.cleanup_relay_artifacts(self.home, 1, True), 0)
        self.assertTrue(old.exists())

    def test_failed_report_archive_keeps_ticket(self):
        old = self.ticket("AB-1", 3)
        with patch.object(hk.tarfile, "open", side_effect=PermissionError("full")):
            self.assertEqual(hk.cleanup_relay_artifacts(self.home, 1, True), 0)
        self.assertTrue(old.exists())

    def test_read_only_directories_are_removed(self):
        old = self.ticket("AB-1", 3)
        (old / "C1/frames").chmod(0o555)
        (old / "C1").chmod(0o555)
        self.assertEqual(hk.cleanup_relay_artifacts(self.home, 1, True), 1)
        self.assertFalse(old.exists())


class AggressiveRules(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.boot = time.time() - 100 * 3600
        for patcher in (
            patch.object(hk, "process_snapshot", side_effect=lambda: (self.live, False)),
            patch.object(hk, "boot_time", side_effect=lambda: self.boot),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.live = set()

    def aged(self, relative, hours, size=1, directory=False):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        inner = path
        if directory:
            path.mkdir()
            inner = path / "file"
        inner.write_bytes(b"x" * size)
        old = time.time() - hours * 3600
        for entry in {inner, path}:
            os.utime(entry, (old, old))
        return path

    def quiet(self, function, *args):
        with contextlib.redirect_stdout(io.StringIO()):
            return function(*args)

    def clean(self, hours=6):
        return self.quiet(hk.cleanup_tmp, self.root, hours, 16 * hk.GIB, True)

    def test_pressure_tightens_the_temp_limit(self):
        self.assertEqual(hk.disk_pressure(100 * hk.GIB, 12), ("normal", 12))
        self.assertEqual(hk.disk_pressure(39 * hk.GIB, 12), ("low", 6))
        self.assertEqual(hk.disk_pressure(3 * hk.GIB, 12), ("critical", 3))
        self.assertEqual(hk.disk_pressure(3 * hk.GIB, 1), ("critical", 1))
        self.assertEqual(hk.disk_pressure(None, 12), ("normal", 12))

    def test_temp_uses_hours_and_restart_does_not_age_work(self):
        old, recent = self.aged("render-a", 7, directory=True), self.aged("render-b", 5, directory=True)
        self.boot = time.time() - 3600
        self.assertEqual(self.clean(), 0)
        self.boot = time.time() - 100 * 3600
        self.assertEqual(self.clean(), 1)
        self.assertFalse(old.exists())
        self.assertTrue(recent.exists())

    def test_day_old_temp_goes_even_after_a_restart(self):
        old = self.aged("render", 25, directory=True)
        self.boot = time.time() - 60
        self.assertEqual(self.clean(), 1)
        self.assertFalse(old.exists())

    def test_disposable_names_need_one_hour_but_lookalikes_do_not_match(self):
        gone = [self.aged(name, 2, directory=True) for name in ("com.google.Chrome.AbC123", ".com.google.Chrome.x1", "puppeteer_dev_profile-1")]
        kept = [self.aged(name, 2, directory=True) for name in ("fixture-draft-1", "fixture-aB3", "com.google.Chrome")]
        self.assertEqual(self.clean(), len(gone))
        self.assertFalse(any(path.exists() for path in gone))
        self.assertTrue(all(path.exists() for path in kept))

    def test_local_file_adds_disposable_names(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            self.assertEqual(hk.disposable_names(home).pattern, hk.DISPOSABLE_TMP.pattern)
            names = home / hk.DISPOSABLE_FILE
            names.parent.mkdir(parents=True)
            names.write_text("# mine\n\nfixture-\\w+\n")
            pattern = hk.disposable_names(home)
        self.assertTrue(pattern.fullmatch("fixture-aB3") and pattern.fullmatch("puppeteer_dev-1"))
        self.assertFalse(pattern.fullmatch("my-fixture-aB3") or pattern.fullmatch("anything"))

    def test_marker_live_use_and_checkouts_protect_temp(self):
        marked, live, checkout = (self.aged(name, 8, directory=True) for name in ("marked", "live", "checkout"))
        (marked / hk.KEEP_MARKER).touch()
        old = time.time() - 8 * 3600
        for path in (marked / hk.KEEP_MARKER, marked):
            os.utime(path, (old, old))
        (checkout / ".git").mkdir()
        for path in (checkout / ".git", checkout):
            os.utime(path, (old, old))
        self.live = {live / "file"}
        self.assertEqual(self.clean(), 0)
        self.assertTrue(marked.exists() and live.exists() and checkout.exists())

    def test_large_finished_scratch_goes_while_the_session_stays(self):
        scratch = f"claude-{os.getuid()}/project/session/scratchpad"
        with patch.object(hk, "CLAUDE_SCRATCH_MIN", 64 * 1024):
            large, small = self.aged(f"{scratch}/large", 8, 200_000, True), self.aged(f"{scratch}/small", 8, 1, True)
            running = self.aged(f"{scratch}/running", 1, 200_000, True)
            self.assertEqual(self.clean(), 1)
        self.assertFalse(large.exists())
        self.assertTrue(small.exists() and running.exists())

    def test_superseded_builds_keep_newest_linked_and_recent(self):
        build = ".local/share/aistudio2api-build"
        versions = [self.aged(f"{build}/aistudio2api.v0.{n}", 24 * (10 - n)) for n in range(1, 6)]
        backups = [self.aged(f"repo/aistudio2api/aistudio2api-v1/aistudio2api.bak-{n}", 24 * (10 - n)) for n in (1, 2)]
        original = self.aged("repo/aistudio2api/aistudio2api-v1/aistudio2api.orig", 900)
        packages = self.aged(f"{build}/source-v1/web/node_modules", 72, directory=True)
        source = self.aged(f"{build}/source-v1/main.go", 72)
        (self.root / ".local/bin").mkdir(parents=True)
        (self.root / ".local/bin/tool").symlink_to(versions[0])
        self.assertEqual(self.quiet(hk.cleanup_superseded_builds, self.root, True), 4)
        self.assertEqual([path.exists() for path in versions], [True, False, False, True, True])
        self.assertEqual([path.exists() for path in backups], [False, True])
        self.assertFalse(packages.exists())
        self.assertTrue(source.exists() and original.exists())

    def test_agent_leftovers_keep_open_recent_and_unknown_files(self):
        logs = ".t3/userdata/logs/provider"
        rotated, opened = self.aged(f"{logs}/a.log.1", 72), self.aged(f"{logs}/b.log.2", 72)
        current, unknown = self.aged(f"{logs}/c.log", 72), self.aged(f"{logs}/notes.sqlite", 900)
        clone, other = self.aged(".codex/.tmp/git-aB3xYz", 48, directory=True), self.aged(".codex/.tmp/plugins", 900, directory=True)
        self.live = {opened}
        self.assertEqual(self.quiet(hk.cleanup_agent_leftovers, self.root, False), 2)
        self.assertTrue(rotated.exists() and clone.exists())
        self.assertEqual(self.quiet(hk.cleanup_agent_leftovers, self.root, True), 2)
        self.assertFalse(rotated.exists() or clone.exists())
        self.assertTrue(opened.exists() and current.exists() and unknown.exists() and other.exists())

    def test_compiler_cache_goes_only_when_idle_or_oversized_and_unused(self):
        cache = self.aged("go-build", 1, 9000, directory=True)
        self.assertEqual(self.quiet(hk.cleanup_compiler_caches, self.root, 2, True), 0)
        with patch.dict(hk.COMPILER_CACHES, {"go-build": 4096}):
            with patch.object(hk, "process_snapshot", return_value=(set(), {"go"})):
                self.assertEqual(self.quiet(hk.cleanup_compiler_caches, self.root, 2, True), 0)
            self.assertEqual(self.quiet(hk.cleanup_compiler_caches, self.root, 2, True), 1)
        self.assertFalse(cache.exists())

    def test_idle_cache_with_git_work_is_kept(self):
        plain = self.aged("cache/plain", 400, directory=True)
        bundle = self.aged("cache/parked/work.bundle", 400)
        checkout = self.aged("cache/clone/.git", 400, directory=True)
        old = time.time() - 400 * 3600
        for path in (bundle.parent, checkout.parent):
            os.utime(path, (old, old))
        self.assertEqual(self.quiet(hk.cleanup_idle_cache_dirs, self.root / "cache", 7, True), 1)
        self.assertFalse(plain.exists())
        self.assertTrue(bundle.exists() and checkout.exists())

    def test_one_package_manager_does_not_protect_another(self):
        self.assertFalse(hk.package_busy("pnpm", {"uv"}))
        self.assertTrue(hk.package_busy("uv", {"uv"}))
        self.assertTrue(hk.package_busy("pnpm", True))
        self.assertFalse(hk.package_busy("pnpm", False))

    def test_package_managers_are_recognised_from_command_lines(self):
        process = self.root / "77"
        (process / "fd").mkdir(parents=True)
        (process / "status").write_text("State:\tS (sleeping)\n")
        for comm, command, expected in (("node", b"node\0/usr/lib/npm-cli.js\0", {"npm"}), ("node", b"node\0/x/pnpm.cjs\0", {"pnpm"}),
                                        ("uvx", b"uvx\0", {"uv"}), ("pip3", b"pip3\0", {"pip"}), ("node", b"node\0/x/server.js\0", set())):
            (process / "comm").write_text(comm)
            (process / "cmdline").write_bytes(command)
            self.assertEqual(hk.inspect_process(process)[1], expected)


class HostReport(unittest.TestCase):
    def test_only_wsl_budget_emits_a_threshold_warning(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            hk.print_host_usage("Before:", (1 * hk.GIB, 151 * hk.GIB, 1), 150 * hk.GIB)
        self.assertIn("Windows C: 1.00 GiB free", output.getvalue())
        self.assertIn("WSL VHD allocation exceeds", output.getvalue())
        self.assertNotIn("C: is below", output.getvalue())

    def test_zombie_process_is_skipped_without_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp) / "999999"
            proc.mkdir()
            (proc / "status").write_text("Name:\tpython\nState:\tZ (zombie)\n")
            (proc / "comm").write_text("python\n")
            (proc / "cmdline").write_bytes(b"")
            self.assertIsNone(hk.inspect_process(proc))
            paths, busy = hk.process_snapshot(proc_root=Path(tmp))
            self.assertEqual(paths, set())
            self.assertFalse(busy)

    def test_prune_old_ledgers_keeps_recent_and_deletes_stale(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            old_ts = time.time() - 40 * 86400
            for i in range(5):
                p = state / f"deletions-{i}.jsonl"
                p.write_text("{}\n")
                if i < 3:
                    os.utime(p, (old_ts + i, old_ts + i))
            removed = hk.prune_old_ledgers(state, keep=2, max_age_days=30, apply=True)
            self.assertEqual(removed, 3)
            self.assertEqual(len(list(state.glob("deletions-*.jsonl"))), 2)


if __name__ == "__main__":
    unittest.main()
