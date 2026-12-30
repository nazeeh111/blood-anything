"""Upgrade transactions use synthetic archives and never execute their contents."""
from contextlib import contextmanager
import io
import os
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from blood_anything import toolchains as tools
from blood_anything.blood_releases import version_key
from blood_anything.core import Problem, file_hash


def archive(binary, path, *, bad=None):
    def add(tar, name, data, mode=0o644):
        entry = tarfile.TarInfo(name)
        entry.size, entry.mode = len(data), mode
        tar.addfile(entry, io.BytesIO(data))

    with tarfile.open(path, "w:gz") as tar:
        directory = tarfile.TarInfo("sdk")
        directory.type, directory.mode = tarfile.DIRTYPE, 0o755
        tar.addfile(directory)
        add(tar, "sdk/blood", binary, 0o755)
        add(tar, "sdk/std-store/data", b"not a compiler")
        if bad == "traversal":
            add(tar, "../outside", b"escape")
        if bad == "link":
            member = tarfile.TarInfo("sdk/bad")
            member.type, member.linkname = tarfile.SYMTYPE, "../elsewhere"
            tar.addfile(member)
        if bad == "duplicate":
            add(tar, "sdk/blood", b"different")


class ManagedCompiler(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.root / "controlled"
        self.enterContext(patch.dict(os.environ, BA_TOOLCHAIN_HOME=str(self.home), BA_TOOLCHAIN_OFFLINE="",
                                    BA_TOOLCHAIN_CACHE=""))
        self.enterContext(patch.object(tools, "_platform", return_value="linux-x86_64"))
        self.version = "1.5.9"
        self.archive = self.root / "source.tar.gz"
        self.release()
        self.fetch = self.enterContext(patch.object(tools, "latest", side_effect=lambda known: self.info()))
        self.download = self.enterContext(patch.object(tools.subprocess, "run", side_effect=self.transfer))
        self.gate = self.enterContext(patch("blood_anything.compatibility.check_release", side_effect=self.check))

    def release(self, version=None):
        self.version = version or self.version
        archive(self.version.encode(), self.archive)

    def info(self):
        return dict(version=self.version, release_id=1, url="https://github.com/anomalyco/blood/releases",
                    sha256={"linux-x86_64": file_hash(self.archive)})

    def transfer(self, args, **kw):
        Path(args[args.index("--output") + 1]).write_bytes(self.archive.read_bytes())
        return type("Process", (), {"returncode": 0})()

    def check(self, compiler, version, *, wasm=False):
        self.assertEqual(compiler.read_bytes().decode(), version)
        return dict(status="sampled", checks=12, targets=["native", "wasm"] if wasm else ["native"],
                    sha256=file_hash(compiler), version=version)

    def test_no_managed_state_never_contacts_network(self):
        self.assertIsNone(tools.selected())
        self.assertEqual(tools.toolchain("status")["source"], "PATH")
        self.assertFalse(self.home.exists())
        self.fetch.assert_not_called()
        report = tools.toolchain("check")
        self.assertEqual(report["latest"], self.version)
        self.assertFalse(self.home.exists())

    def test_unmanaged_bundled_version_is_available_to_install(self):
        # An archive pin is not an installation.
        self.version = tools.DEFAULT
        result = tools.toolchain("check")
        self.assertTrue(result["available"])
        self.assertIn("No managed compiler", tools.describe(result))
        self.assertFalse(self.home.exists())
        self.download.assert_not_called()

    def test_idempotence_upgrade_rollback_and_offline_pin(self):
        old = tools.toolchain("sync", follow=True)
        exe = Path(old["compiler"])
        self.assertFalse(tools.toolchain("check")["available"])
        self.assertEqual(exe, tools.selected())
        tools.toolchain("sync")
        self.assertEqual((self.gate.call_count, self.download.call_count), (1, 1))
        self.release("1.5.10")
        newer = tools.toolchain("sync", wasm=True)
        self.assertEqual(newer["previous"], old["version"])
        self.assertTrue(exe.is_file())
        self.assertIn("wasm", newer["test"]["targets"])
        self.assertGreater(version_key(newer["version"]), version_key(old["version"]))
        self.fetch.side_effect = AssertionError("offline actions must not query the network")
        self.assertFalse(tools.toolchain("pin")["follow"])
        self.assertEqual(tools.toolchain("rollback")["compiler"], str(exe))
        self.assertTrue(Path(newer["compiler"]).is_file())
        self.assertIsNone(tools.toolchain("rollback")["version"])
        self.assertIsNone(tools.selected())

    def test_previous_needs_a_managed_upgrade_and_never_changes_state(self):
        with self.assertRaisesRegex(Problem, "active managed"):
            tools.previous_compiler(Path(sys.executable))
        self.assertFalse(self.home.exists())
        self.fetch.assert_not_called()

        old = tools.toolchain("sync", follow=True)
        self.assertNotIn("--against previous", tools.describe(old))
        with self.assertRaisesRegex(Problem, "no previous managed"):
            tools.previous_compiler(Path(old["compiler"]))
        self.release("1.5.10")
        new = tools.toolchain("sync")
        self.assertIn("verify --against previous", tools.describe(new))
        self.fetch.side_effect = AssertionError("lookup must not refresh the selection")

        def snapshot():
            return {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in self.home.rglob("*") if p.is_file()}

        initial = snapshot()
        for wrong in (Path(sys.executable), Path(old["compiler"])):
            with self.assertRaisesRegex(Problem, "managed selection"):
                tools.previous_compiler(wrong)
        current = Path(new["compiler"])
        self.assertEqual(tools.previous_compiler(current), Path(old["compiler"]))
        self.assertEqual(initial, snapshot())
        tools.toolchain("pin")
        self.assertEqual(tools.previous_compiler(current), Path(old["compiler"]))
        rolled = tools.toolchain("rollback")
        self.assertNotIn("--against previous", tools.describe(rolled))
        with self.assertRaisesRegex(Problem, "no previous managed"):
            tools.previous_compiler(Path(old["compiler"]))
        self.assertEqual(self.gate.call_count, 2)

    def test_previous_blocks_invalid_version_or_damaged_sdk(self):
        old = tools.toolchain("sync")
        self.release("1.5.10")
        current = Path(tools.toolchain("sync")["compiler"])
        state = tools._state(self.home)
        for conflict in ("1.5.10", "1.5.11"):
            with patch.object(tools, "_state", return_value=dict(state, previous=conflict)):
                with self.assertRaisesRegex(Problem, "no previous managed"):
                    tools.previous_compiler(current)
        old_exe = Path(old["compiler"])
        old_exe.write_bytes(b"altered")
        with self.assertRaisesRegex(Problem, "SDK changed"):
            tools.previous_compiler(current)
        old_exe.write_bytes(old["version"].encode())
        receipt = self.home / "1.5.9-linux-x86_64/receipt.json"
        receipt.write_text("{}")
        with self.assertRaisesRegex(Problem, "receipt.json"):
            tools.previous_compiler(current)
        self.assertEqual(tools.selected(), current)

    def test_previous_rejects_concurrent_update_or_selection_change(self):
        tools.toolchain("sync")
        self.release("1.5.10")
        current = Path(tools.toolchain("sync")["compiler"])
        state = tools._state(self.home)
        with tools._locked(self.home):
            with self.assertRaisesRegex(Problem, "another toolchain update"):
                tools.previous_compiler(current)
        with patch.object(tools, "_state", side_effect=[state, dict(state, previous=None)]):
            with self.assertRaisesRegex(Problem, "selection changed"):
                tools.previous_compiler(current)
        lock = self.home / "sync.lock"
        lock.rename(self.home / "saved.lock")
        with self.assertRaisesRegex(Problem, "toolchain lock"):
            tools.previous_compiler(current)
        self.assertFalse(lock.exists())

    def test_rollback_prevention_and_failed_candidate_leave_exact_selection(self):
        old = tools.toolchain("sync")
        state = self.home / "active.json"
        initial = state.read_bytes()
        self.release("1.5.8")
        with self.assertRaisesRegex(Problem, "downgrade"):
            tools.toolchain("sync")
        self.release("1.6.0")
        self.gate.side_effect = Problem("compiler regression")
        with self.assertRaisesRegex(Problem, "regression"):
            tools.toolchain("sync")
        self.assertEqual(state.read_bytes(), initial)
        self.assertEqual(str(tools.selected()), old["compiler"])
        self.assertFalse((self.home / "1.6.0-linux-x86_64").exists())
        self.assertFalse(list(self.home.glob(".install-*")))

    def test_tampered_sdk_rejected_without_a_new_download(self):
        old = tools.toolchain("sync")
        (Path(old["compiler"]).parent / "std-store/data").write_bytes(b"tampered")
        with self.assertRaisesRegex(Problem, "SDK changed"):
            tools.selected()
        with self.assertRaisesRegex(Problem, "SDK changed"):
            tools.toolchain("sync")
        self.assertEqual(self.download.call_count, 1)

    def test_expiry_follow_updates_once_and_preserves_known_good_on_failure(self):
        with patch.object(tools.time, "time", return_value=100):
            old = tools.toolchain("sync", follow=True)
        self.release("1.6.0")
        with patch.object(tools.time, "time", return_value=100 + 86400):
            with patch.object(tools, "latest", side_effect=Problem("network unavailable")), \
                 patch("sys.stderr", new_callable=io.StringIO) as log:
                self.assertEqual(str(tools.selected()), old["compiler"])
                self.assertIn("Keeping", log.getvalue())
            self.assertEqual(str(tools.selected(refresh=False)), old["compiler"])
            with patch.dict(os.environ, BA_TOOLCHAIN_OFFLINE="1"):
                self.assertEqual(str(tools.selected()), old["compiler"])
            self.assertEqual(tools.selected().read_bytes(), b"1.5.9")
            self.assertEqual(self.fetch.call_count, 1)
        with patch.object(tools.time, "time", return_value=100 + 86400 + 3600):
            self.assertEqual(tools.selected().read_bytes(), b"1.6.0")
            self.assertEqual(tools.selected().read_bytes(), b"1.6.0")
        self.assertEqual(self.download.call_count, 2)
        self.assertEqual(self.fetch.call_count, 2)

    def preview(self):
        with patch.object(tools.time, "time", return_value=100):
            first = tools.toolchain("sync", follow=True, wasm=True)
        active = (self.home / "active.json").read_bytes()
        self.release("1.6.0")
        trial = tools.UpgradeTrial(self.root / "draft")
        compiler = tools.selected(trial=trial)
        self.assertEqual(compiler.read_bytes(), b"1.6.0")
        self.assertEqual((self.home / "active.json").read_bytes(), active)
        self.assertEqual(trial.event, dict(status="not_activated", previous="1.5.9", candidate="1.6.0"))
        self.assertNotIn(str(self.root), (self.home / "replay.json").read_text())
        return trial, Path(first["compiler"]), compiler

    def test_failed_replay_cannot_be_overridden_by_watch_or_another_project(self):
        trial, old, candidate = self.preview()
        trial.finish(dict(status="mismatch"))
        report = tools.toolchain("status")
        self.assertEqual((report["version"], report["pending_replay"]), ("1.5.9", "1.6.0"))
        self.assertIn("original verify run", tools.describe(report))
        with patch("blood_anything.blood_releases.ReleaseFeed") as feed:
            feed.return_value.poll.return_value = self.info()
            event = next(tools.watch())
            self.assertEqual((event["status"], event["version"]), ("deferred", "1.5.9"))
        self.fetch.side_effect = AssertionError("the candidate has already been staged")
        with patch.object(tools.time, "time", return_value=tools.time.time() + 86400):
            self.assertEqual(tools.selected(), old)
            other = tools.UpgradeTrial(self.root / "other")
            self.assertEqual(tools.selected(trial=other), old)
            self.assertEqual(other.event["status"], "pending")
        retry = tools.UpgradeTrial(self.root / "draft")
        with patch.dict(os.environ, BA_TOOLCHAIN_OFFLINE="1"):
            self.assertEqual(tools.selected(trial=retry), old)
        self.assertEqual(tools.selected(trial=retry), candidate)
        retry.finish(dict(status="sampled", compiler=dict(sha256=file_hash(candidate))))
        self.assertEqual(retry.event["status"], "activated")
        report = tools.toolchain("status")
        self.assertNotIn("pending_replay", report)
        self.assertEqual((report["version"], report["previous"]), ("1.6.0", "1.5.9"))
        self.assertEqual(self.download.call_count, 2)
        self.assertEqual(tools.toolchain("rollback")["compiler"], str(old))

    def test_reduced_plan_or_missing_benchmark_cannot_release_an_update(self):
        from blood_anything.build import bind_trial, compiler_session
        with patch.object(tools.time, "time", return_value=100):
            old = tools.toolchain("sync", follow=True)
        self.release("1.6.0")

        def attempt(operation="bench", pairs=11, cases=5):
            trial = tools.UpgradeTrial(self.root / "run.json", operation)
            with compiler_session(trial=trial):
                bind_trial(dict(inputs="private sample"), dict(cases=cases), 2, 123, pairs)
                return trial, tools.selected(trial=trial)

        first, candidate = attempt()
        first.finish(dict(status="mismatch"))
        self.assertNotIn("private sample", (self.home / "replay.json").read_text())
        success = dict(status="sampled", build=dict(compiler=dict(sha256=file_hash(candidate))))
        for trial, used in (attempt("verify", 0), attempt(cases=1), attempt(pairs=1)):
            self.assertEqual(used, Path(old["compiler"]))
            trial.finish(success)
            self.assertEqual(trial.event, dict(status="pending", previous="1.5.9",
                                               candidate="1.6.0", requires="bench"))
        final, used = attempt()
        self.assertEqual(used, candidate)
        final.finish(success)
        self.assertEqual(tools.toolchain("status")["version"], self.version)
        self.assertEqual(self.fetch.call_count, 2)

    def test_only_a_complete_replay_with_the_staged_compiler_can_activate(self):
        trial, old, candidate = self.preview()
        built = dict(compiler=dict(sha256=file_hash(candidate)))
        for result in (dict(status="sampled", partial=True), dict(status="sampled", missing=["x"]),
                       dict(status="kept"), dict(status="checked"), dict(status="blocked")):
            trial.finish({**result, **built})
            self.assertEqual(tools.selected(), old)
        with self.assertRaisesRegex(Problem, "different compiler"):
            trial.finish(dict(status="sampled", compiler=dict(sha256=file_hash(old))))
        trial.finish(dict(status="sampled", build=built))
        self.assertEqual(tools.selected(), candidate)
        self.assertEqual(trial.event["status"], "activated")

    def test_pin_and_later_replays_supersede_a_delayed_success(self):
        trial, old, candidate = self.preview()
        success = dict(status="prepared", benchmark="timings.json", compiler=dict(sha256=file_hash(candidate)))
        newer = tools.UpgradeTrial(self.root / "draft")
        self.assertEqual(tools.selected(trial=newer), candidate)
        trial.finish(success)
        self.assertEqual(trial.event["status"], "superseded")
        self.assertEqual(tools.selected(), old)
        tools.toolchain("pin")
        newer.finish(success)
        self.assertEqual(newer.event["status"], "superseded")
        self.assertEqual(tools.selected(), old)
        self.assertNotIn("pending_replay", tools.toolchain("status"))
        self.assertEqual(tools.toolchain("sync")["version"], "1.6.0")

    def test_changed_candidate_after_replay_cannot_be_selected(self):
        trial, old, candidate = self.preview()
        success = dict(status="sampled", compiler=dict(sha256=file_hash(candidate)))
        (candidate.parent / "std-store/data").write_bytes(b"changed")
        with self.assertRaisesRegex(Problem, "SDK changed"):
            trial.finish(success)
        self.assertEqual(tools.selected(), old)
        self.assertEqual(tools.toolchain("status")["pending_replay"], "1.6.0")
        with self.assertRaisesRegex(Problem, "SDK changed"):
            tools.selected(trial=tools.UpgradeTrial(self.root / "draft"))

    def test_watch_cannot_publish_a_candidate_staged_during_a_poll(self):
        with patch("blood_anything.blood_releases.ReleaseFeed") as feed:
            with patch.object(tools.time, "time", return_value=100):
                first = tools.toolchain("sync", follow=True)
            self.release("1.6.0")

            def during_poll(*, known):
                tools.selected(trial=tools.UpgradeTrial(self.root / "draft"))
                return self.info()

            feed.return_value.poll.side_effect = during_poll
            event = next(tools.watch())
            self.assertEqual((event["status"], event["version"]), ("deferred", first["version"]))
            self.assertEqual(tools.toolchain("status")["pending_replay"], self.version)

    def test_replay_staged_during_lookup_cannot_be_skipped(self):
        with patch.object(tools.time, "time", return_value=100):
            tools.toolchain("sync", follow=True)
        self.release("1.6.0")
        draft = self.root / "draft"

        def during_lookup(known):
            with patch.object(tools, "latest", return_value=self.info()):
                earlier = tools.UpgradeTrial(draft)
                tools.selected(trial=earlier)
                earlier.finish(dict(status="mismatch"))
            return self.info()

        self.fetch.side_effect = during_lookup
        retry = tools.UpgradeTrial(draft)
        self.assertEqual(tools.selected(trial=retry).read_bytes(), b"1.6.0")
        self.assertEqual(retry.event["status"], "not_activated")
        self.assertEqual(tools.toolchain("status")["version"], "1.5.9")

    def test_pin_during_compatibility_probes_prevents_activation(self):
        first = tools.toolchain("sync", follow=True)
        self.release("1.6.0")

        def during_probe(*args, **kwargs):
            self.assertFalse(tools.toolchain("pin")["follow"])
            return self.check(*args, **kwargs)

        self.gate.side_effect = during_probe
        with patch("blood_anything.blood_releases.ReleaseFeed.poll", return_value=self.info()):
            self.assertEqual(next(tools.watch())["status"], "paused")
        self.assertEqual(tools.selected(), Path(first["compiler"]))
        self.assertEqual(tools.toolchain("sync")["version"], self.version)
        self.assertEqual(self.download.call_count, 2)

    def test_no_switch_or_fallback_claim_when_rollback_sdk_changes(self):
        with patch.object(tools.time, "time", return_value=100):
            first = tools.toolchain("sync", follow=True)
        old_selection = (self.home / "active.json").read_bytes()
        self.release("1.6.0")

        def during_probe(*args, **kwargs):
            Path(first["compiler"]).write_bytes(b"corrupt")
            return self.check(*args, **kwargs)

        self.gate.side_effect = during_probe
        with patch("blood_anything.blood_releases.ReleaseFeed.poll", return_value=self.info()):
            with self.assertRaisesRegex(Problem, "SDK changed"):
                next(tools.watch())
        self.assertEqual((self.home / "active.json").read_bytes(), old_selection)
        self.fetch.side_effect = Problem("network down")
        with patch("sys.stderr", new_callable=io.StringIO) as log:
            with self.assertRaisesRegex(Problem, "SDK changed"):
                tools.selected()
        self.assertNotIn("Keeping", log.getvalue())

    def test_same_release_never_creates_a_replay(self):
        with patch.object(tools.time, "time", return_value=100):
            old = tools.toolchain("sync", follow=True)
        trial = tools.UpgradeTrial(self.root / "draft")
        self.assertEqual(tools.selected(trial=trial), Path(old["compiler"]))
        self.assertIsNone(trial.event)
        self.assertFalse((self.home / "replay.json").exists())

    def test_failed_wasm_recheck_never_poisons_the_working_native_receipt(self):
        first = tools.toolchain("sync")
        receipt = self.home / "1.5.9-linux-x86_64/receipt.json"
        initial = receipt.read_bytes()
        self.gate.side_effect = lambda exe, version, **kw: dict(
            self.check(exe, version, wasm=True), checks=0)
        with self.assertRaisesRegex(Problem, "compatibility"):
            tools.toolchain("sync", wasm=True)
        self.assertEqual(receipt.read_bytes(), initial)
        self.assertEqual(tools.selected(), Path(first["compiler"]))
        self.assertEqual(self.download.call_count, 1)

    def test_swapped_compiler_during_metadata_lookup_is_not_probed(self):
        first = tools.toolchain("sync")
        active = self.home / "active.json"
        initial = active.read_bytes()
        original = Path(first["compiler"])

        def replace(known):
            moved = original.with_name("relocated")
            original.rename(moved)
            original.symlink_to(moved)
            return self.info()

        self.fetch.side_effect = replace
        with self.assertRaisesRegex(Problem, "SDK file type"):
            tools.toolchain("sync", wasm=True)
        self.assertEqual(self.gate.call_count, 1)
        self.assertEqual(active.read_bytes(), initial)

    def test_rollback_recovers_from_damaged_current_sdk_offline(self):
        old = tools.toolchain("sync", follow=True)
        self.release("1.5.10")
        new = tools.toolchain("sync", wasm=True)
        self.fetch.side_effect = AssertionError("rollback must stay offline")
        current = Path(new["compiler"])
        current.write_bytes(b"changed")
        with self.assertRaisesRegex(Problem, "SDK changed"):
            tools.selected()
        self.assertEqual(tools.toolchain("rollback")["compiler"], old["compiler"])
        self.assertEqual(tools.toolchain("pin")["compiler"], old["compiler"])
        self.assertEqual(tools.selected(), Path(old["compiler"]))
        self.assertEqual(current.read_bytes(), b"changed")

    def test_rollback_refuses_damaged_or_linked_destination(self):
        old = tools.toolchain("sync")
        self.release("1.5.10")
        new = tools.toolchain("sync")
        target = Path(old["compiler"])
        target.write_bytes(b"changed")
        with self.assertRaisesRegex(Problem, "SDK changed"):
            tools.toolchain("rollback")
        target.rename(target.with_suffix(".copy"))
        target.symlink_to(new["compiler"])
        with self.assertRaisesRegex(Problem, "SDK file type"):
            tools.toolchain("rollback")
        self.assertEqual(tools.selected(), Path(new["compiler"]))

    def test_publish_interruption_never_leaves_an_incomplete_sdk(self):
        first = tools.toolchain("sync")
        self.release("1.5.10")

        def interrupt(src, dest):
            self.assertTrue((src / "sdk").is_dir())
            self.assertTrue((src / "receipt.json").is_file())
            raise OSError("install interrupted")

        with patch.object(tools.os, "rename", side_effect=interrupt):
            with self.assertRaisesRegex(OSError, "interrupted"):
                tools.toolchain("sync")
        self.assertFalse((self.home / "1.5.10-linux-x86_64").exists())
        self.assertEqual(tools.selected(), Path(first["compiler"]))
        self.assertEqual(tools.toolchain("sync")["version"], "1.5.10")

    def test_retry_after_selection_write_failure_reuses_the_verified_sdk(self):
        first = tools.toolchain("sync")
        self.release("1.5.10")
        original = tools.seal

        def interrupt(path, *args, **kwargs):
            if path.name == "active.json":
                raise OSError("no space")
            return original(path, *args, **kwargs)

        with patch.object(tools, "seal", side_effect=interrupt):
            with self.assertRaisesRegex(OSError, "no space"):
                tools.toolchain("sync")
        self.assertEqual(tools.selected(), Path(first["compiler"]))
        self.assertEqual(tools.toolchain("sync")["version"], "1.5.10")
        self.assertEqual((self.gate.call_count, self.download.call_count), (2, 2))

    def test_explicit_sync_bypasses_failure_cooldown_and_keeps_valid_selection(self):
        with patch.object(tools.time, "time", return_value=100):
            first = tools.toolchain("sync", follow=True)
        active = self.home / "active.json"
        initial = active.read_bytes()
        self.release("1.5.10")
        with patch.object(tools.time, "time", return_value=100 + 86400):
            with patch.object(tools, "latest", side_effect=Problem("outage")) as failing, \
                 patch("sys.stderr", new_callable=io.StringIO):
                for _ in range(3):
                    self.assertEqual(tools.selected(), Path(first["compiler"]))
                self.assertEqual(failing.call_count, 1)
            self.assertEqual(active.read_bytes(), initial)
            self.assertEqual(tools.toolchain("sync")["version"], "1.5.10")
            self.assertEqual(tools.selected().read_bytes(), b"1.5.10")

    def test_concurrent_pin_wins_over_a_delayed_automatic_check(self):
        with patch.object(tools.time, "time", return_value=100):
            first = tools.toolchain("sync", follow=True)
        lock = tools._locked

        @contextmanager
        def pause_before_lock(root):
            with lock(root):
                tools.seal(root / "active.json", dict(tools._state(root), follow=False))
                yield

        self.release("1.5.10")
        with patch.object(tools, "_locked", pause_before_lock):
            self.assertEqual(tools.selected(), Path(first["compiler"]))
        self.assertEqual(self.fetch.call_count, 1)
        self.assertFalse(tools.toolchain("status")["follow"])

    def test_locked_or_symlinked_refresh_never_writes_an_unrelated_file(self):
        with patch.object(tools.time, "time", return_value=100):
            first = tools.toolchain("sync", follow=True)
        self.release("1.5.10")
        with tools._locked(self.home), patch("sys.stderr", new_callable=io.StringIO) as log:
            self.assertEqual(tools.selected(), Path(first["compiler"]))
            self.assertIn("another toolchain update", log.getvalue())
        sentinel = self.root / "sentinel"
        sentinel.write_bytes(b"keep")
        (self.home / "retry.json").symlink_to(sentinel)
        with patch("sys.stderr", new_callable=io.StringIO) as log:
            self.assertEqual(tools.selected(), Path(first["compiler"]))
            self.assertIn("symlinked", log.getvalue())
        self.assertEqual(sentinel.read_bytes(), b"keep")
        self.assertEqual(self.fetch.call_count, 1)

    def test_checksum_before_execution_and_archive_restrictions(self):
        original = self.info()
        self.fetch.side_effect = lambda known: original
        self.archive.write_bytes(b"truncated")
        with self.assertRaisesRegex(Problem, "checksum"):
            tools.toolchain("sync")
        self.fetch.side_effect = lambda known: self.info()
        for bad in ("traversal", "link", "duplicate"):
            with self.subTest(bad=bad):
                archive(b"data", self.archive, bad=bad)
                with self.assertRaises(Problem):
                    tools.toolchain("sync")
        self.gate.assert_not_called()
        self.assertFalse((self.home / "active.json").exists())

    def test_foreground_watch_installs_once_and_preserves_rollback(self):
        initial = tools.toolchain("sync", follow=True, wasm=True)
        self.release("1.6.0")
        with patch("blood_anything.blood_releases.ReleaseFeed") as feed, \
                patch.object(tools.time, "sleep") as sleep:
            poll = feed.return_value.poll
            poll.side_effect = [None, self.info(), None]
            events = tools.watch(interval=300)
            self.assertEqual(next(events)["status"], "unchanged")
            self.assertEqual(self.download.call_count, 1)
            update = next(events)
            self.assertEqual((update["status"], update["previous"], update["version"]),
                             ("updated", initial["version"], self.version))
            self.assertEqual(update["test"]["targets"], ["native", "wasm"])
            self.assertEqual(next(events)["status"], "unchanged")
            self.assertEqual(poll.call_args.kwargs["known"], self.info())
            self.assertEqual(self.fetch.call_count, 1)
            self.assertEqual(self.download.call_count, 2)
            self.assertEqual(tools.toolchain("rollback")["version"], initial["version"])
            self.assertEqual(next(events)["status"], "paused")
            self.assertRaises(StopIteration, next, events)
            self.assertEqual(poll.call_count, 3)
            sleep.assert_called_with(300)

    def test_pin_during_automatic_lookup_interrupts_update_before_download(self):
        with patch.object(tools.time, "time", return_value=100):
            current = tools.toolchain("sync", follow=True)

        def pin_while_checking(known):
            self.assertEqual(tools.toolchain("pin")["status"], "pinned")
            return self.info()

        self.release("1.6.0")
        self.fetch.side_effect = pin_while_checking
        with patch.object(tools.time, "time", return_value=4000):
            self.assertEqual(tools.selected(), Path(current["compiler"]))
        self.assertFalse(tools.toolchain("status")["follow"])
        self.assertEqual(self.download.call_count, 1)

    def test_unchanged_upstream_cannot_hide_local_sdk_damage(self):
        current = tools.toolchain("sync", follow=True)

        def damage(*, known):
            Path(current["compiler"]).write_bytes(b"corrupt")

        with patch("blood_anything.blood_releases.ReleaseFeed.poll", side_effect=damage):
            with self.assertRaisesRegex(Problem, "SDK changed"):
                next(tools.watch())

    def test_pin_during_poll_prevents_activation(self):
        tools.toolchain("sync", follow=True)
        self.release("1.6.0")

        def during_poll(*, known):
            tools.toolchain("pin")
            return self.info()

        with patch("blood_anything.blood_releases.ReleaseFeed.poll", side_effect=during_poll):
            self.assertEqual(list(tools.watch()), [dict(status="paused", version="1.5.9", follow=False)])
            self.assertEqual(self.download.call_count, 1)

    def test_watch_never_bypasses_offline_or_paused_state(self):
        with patch("blood_anything.blood_releases.ReleaseFeed.poll") as poll:
            with self.assertRaisesRegex(Problem, "follow"):
                next(tools.watch())
            tools.toolchain("sync", follow=True)
            with patch.dict(os.environ, BA_TOOLCHAIN_OFFLINE="1"), self.assertRaisesRegex(Problem, "offline"):
                next(tools.watch())
            for interval in (True, 0, 299, 86401):
                with self.assertRaisesRegex(Problem, "interval"):
                    next(tools.watch(interval=interval))
            tools.toolchain("pin")
            with self.assertRaisesRegex(Problem, "follow"):
                next(tools.watch())
            poll.assert_not_called()

    def test_watch_defers_rate_limited_and_incompatible_updates(self):
        tools.toolchain("sync", follow=True)
        before = (self.home / "active.json").read_bytes()
        self.release("1.6.0")
        error = Problem("rate limited")
        error.retry_after = 5400
        with patch("blood_anything.blood_releases.ReleaseFeed.poll",
                   side_effect=[error, self.info(), self.info()]), patch.object(tools.time, "sleep") as sleep:
            events = tools.watch()
            first = next(events)
            self.assertEqual((first["status"], first["next_check_seconds"]), ("deferred", 5400))
            self.gate.side_effect = Problem("compatibility check failed")
            self.assertEqual(next(events)["status"], "deferred")
            sleep.assert_called_once_with(5400)
            self.assertEqual((self.home / "active.json").read_bytes(), before)
            self.gate.side_effect = self.check
            self.assertEqual(next(events)["status"], "updated")
            sleep.assert_called_with(3600)

    def test_follow_checks_once_per_hour_of_compiler_use(self):
        with patch.object(tools.time, "time", return_value=100):
            tools.toolchain("sync", follow=True)
        with patch.object(tools.time, "time", return_value=3699):
            tools.selected()
            self.assertEqual(self.fetch.call_count, 1)
        with patch.object(tools.time, "time", return_value=3700):
            tools.selected()
            tools.selected()
            self.assertEqual(self.fetch.call_count, 2)

    def test_hash_checked_cache_is_reused_and_preserved(self):
        dest = self.root / f"blood-{self.version}-linux-x86_64.tar.gz"
        dest.write_bytes(self.archive.read_bytes())
        with patch.dict(os.environ, BA_TOOLCHAIN_CACHE=str(self.root)):
            tools.toolchain("sync", follow=True)
            self.download.assert_not_called()
            self.assertEqual(dest.read_bytes(), self.archive.read_bytes())

    def test_explicit_compiler_overrides_follow_mode(self):
        from blood_anything.build import compiler_session, compiler_info
        with patch.object(tools, "selected", side_effect=AssertionError("unexpected refresh")), \
             patch("blood_anything.build.checked", return_value="blood 1.2.3"), compiler_session():
            path, _ = compiler_info(sys.executable)
            self.assertEqual(path.resolve(), Path(sys.executable).resolve())


if __name__ == "__main__":
    unittest.main()
