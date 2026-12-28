"""Exercise project-local skill installation and read-only diagnostics."""
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from blood_anything.command import install_skill
from blood_anything.core import Problem

SKILL = Path("skills/blood-anything/SKILL.md")
AGENTS = {"codex": ".agents", "claude": ".claude", "opencode": ".opencode"}


class SkillInstall(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(prefix="ba-skill-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.content = (ROOT / "src/blood_anything" / SKILL).read_bytes()

    def test_inspection_leaves_empty_project_untouched(self):
        result = install_skill("all", self.root, check=True)
        self.assertEqual(result, {"agent": "all", "current": False, "skills": [
            {"agent": name, "file": str(Path(folder) / SKILL), "state": "missing"}
            for name, folder in AGENTS.items()]})
        self.assertEqual(list(self.root.iterdir()), [])

    def test_single_install_compatible_and_all_idempotent(self):
        target = Path(".agents") / SKILL
        single = install_skill("codex", self.root)
        self.assertEqual(single, {"agent": "codex", "file": str(target)})
        self.assertTrue(install_skill("codex", self.root, check=True)["current"])
        before = (self.root / target).stat()
        result = install_skill("all", self.root)
        self.assertTrue(result["current"])
        self.assertEqual(result, install_skill("all", self.root, check=True))
        self.assertEqual(result, install_skill("all", self.root))
        after = (self.root / target).stat()
        self.assertEqual((before.st_ino, before.st_mtime_ns), (after.st_ino, after.st_mtime_ns))
        for folder in AGENTS.values():
            self.assertEqual((self.root / folder / SKILL).read_bytes(), self.content)

    def test_conflicting_last_agent_blocks_entire_install(self):
        local = self.root / ".opencode" / SKILL
        local.parent.mkdir(parents=True)
        changed = b"!" + self.content[1:]
        local.write_bytes(changed)
        report = install_skill("all", self.root, check=True)
        self.assertFalse(report["current"])
        self.assertEqual([s["state"] for s in report["skills"]], ["missing", "missing", "different"])
        with self.assertRaisesRegex(Problem, r"\.opencode/skills/blood-anything/SKILL.md"):
            install_skill("all", self.root)
        self.assertEqual(list(self.root.iterdir()), [self.root / ".opencode"])
        self.assertEqual(local.read_bytes(), changed)

    def test_matching_link_dangling_link_and_nonfiles_are_conflicts(self):
        target = self.root / ".claude" / SKILL
        target.parent.mkdir(parents=True)
        outside = self.root / "outside"
        outside.write_bytes(self.content)
        target.symlink_to(outside)
        for state in ("linked", "dangling", "fifo", "directory"):
            with self.subTest(state=state):
                if state == "dangling":
                    outside.unlink()
                elif state == "fifo":
                    target.unlink()
                    os.mkfifo(target)
                elif state == "directory":
                    target.unlink()
                    target.mkdir()
                result = install_skill("claude", self.root, check=True)
                self.assertEqual(result["skills"][0]["state"], "different")
                with self.assertRaises(Problem):
                    install_skill("claude", self.root)
                self.assertFalse((self.root / ".agents").exists())

    def test_linked_ancestor_cannot_redirect_writes(self):
        external = self.root / "external"
        external.mkdir()
        base = self.root / ".opencode"
        base.mkdir()
        (base / "skills").symlink_to(external, target_is_directory=True)
        result = install_skill("opencode", self.root, check=True)
        self.assertEqual(result["skills"][0]["state"], "different")
        with self.assertRaisesRegex(Problem, "symlinks"):
            install_skill("all", self.root)
        self.assertEqual(list(external.iterdir()), [])
        self.assertFalse((self.root / ".agents").exists())
        self.assertFalse((self.root / ".claude").exists())
