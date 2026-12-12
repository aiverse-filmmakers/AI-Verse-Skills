"""P2: proposing a skill must not reread the whole library, and must not get less safe."""
import collections
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from installer import aiverse_skills as skills
from installer import checked_generation, learning


sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_public_beta_learning  # noqa: E402


class FasterSkillProposalTests(unittest.TestCase):
    setUp, tearDown = test_public_beta_learning.PublicBetaLearningTests.setUp, test_public_beta_learning.PublicBetaLearningTests.tearDown
    _install_one_foundation, _candidate = test_public_beta_learning.PublicBetaLearningTests._install_one_foundation, test_public_beta_learning.PublicBetaLearningTests._candidate

    def submit(self, name):
        return learning.submit_candidate(
            skills, self.root,
            {"kind": "create", "skill_id": name, "summary": "s", "evidence_refs": ["memory:x"],
             "risk": "low", "confidence": 0.95},
            self._candidate(name), trigger="explicit-learn", explicit=True,
        )

    def full_checks(self):
        return patch.object(skills, "pin_active_generation", wraps=skills.pin_active_generation)

    @property
    def generation(self):
        return skills.generation_path(self.root.resolve(), skills.read_active_pointer(self.root)["generation_id"])

    def test_full_check_reads_each_skill_file_once(self):
        reads = collections.Counter()
        original = Path.read_bytes

        def counted(path):
            reads[str(path)] += 1
            return original(path)

        with patch.object(Path, "read_bytes", counted):
            skills.pin_active_generation(self.root, skills.digest)
        packages = {k: v for k, v in reads.items() if "/foundation/" in Path(k).as_posix()}
        self.assertTrue(packages)
        self.assertEqual(set(packages.values()), {1})
        self.assertIsNone(checked_generation._held.files)

    def test_library_is_checked_once_for_many_proposals(self):
        with self.full_checks() as full:
            first = self.submit("one-skill")
            learning.evaluate_proposal(skills, self.root, first["proposal_id"])
            self.submit("two-skill")
        self.assertEqual(full.call_count, 1)

    def test_same_size_edit_with_old_time_put_back_is_refused(self):
        self.submit("one-skill")
        target = self.generation / "foundation/verification-harness/SKILL.md"
        info, data = target.stat(), target.read_bytes()
        target.write_bytes(data[:-1] + (b"x" if data[-1:] != b"x" else b"y"))
        os.utime(target, ns=(info.st_atime_ns, info.st_mtime_ns))
        if sys.platform == "win32":  # no change time there; the full check at apply still catches it
            with self.assertRaises(RuntimeError):
                skills.pin_active_generation(self.root, skills.digest)
            return
        with self.assertRaises(RuntimeError):
            self.submit("two-skill")

    def test_added_removed_and_edited_files_are_refused(self):
        self.submit("one-skill")
        extra = self.generation / "foundation/verification-harness/extra.txt"
        extra.write_text("new", encoding="utf-8")
        with self.assertRaises(RuntimeError):
            self.submit("two-skill")
        extra.unlink()
        self.submit("two-skill")
        (self.generation / "foundation/verification-harness/SKILL.md").unlink()
        with self.assertRaises(RuntimeError):
            self.submit("three-skill")

    def test_new_checker_or_broken_record_means_full_check(self):
        self.submit("one-skill")
        with self.full_checks() as full, patch.object(checked_generation, "_checker_fingerprint", return_value="new"):
            self.submit("two-skill")
        self.assertEqual(full.call_count, 1)
        for text in ("not json", "[]", "{}"):
            (self.root / ".aiverse" / checked_generation.RECORD_FILENAME).write_text(text, encoding="utf-8")
            with self.full_checks() as full:
                self.submit("skill-" + str(len(text)))
            self.assertEqual(full.call_count, 1)

    def test_record_that_cannot_be_saved_does_not_stop_a_proposal(self):
        original = skills._atomic_json_write

        def refuse(path, data):
            if Path(path).name == checked_generation.RECORD_FILENAME:
                raise OSError("read only")
            return original(path, data)

        with patch.object(skills, "_atomic_json_write", refuse):
            self.assertEqual(self.submit("one-skill")["state"], "proposal")
        self.assertFalse((self.root / ".aiverse" / checked_generation.RECORD_FILENAME).exists())

    def test_applying_always_does_the_full_check(self):
        proposal = self.submit("one-skill")
        learning.evaluate_proposal(skills, self.root, proposal["proposal_id"])
        with self.full_checks() as full, patch.object(learning, "pin_for_proposal") as fast:
            learning.apply_proposal(skills, self.root, proposal["proposal_id"], approved_by="operator")
        self.assertGreaterEqual(full.call_count, 1)
        fast.assert_not_called()

    def test_links_are_never_remembered(self):
        folder = self.base / "linked"
        folder.mkdir()
        self.assertFalse(checked_generation._has_link(folder))
        try:
            (folder / "link").symlink_to(self.base)
        except OSError:
            self.skipTest("links are not available here")
        self.assertTrue(checked_generation._has_link(folder))


if __name__ == "__main__":
    unittest.main()
