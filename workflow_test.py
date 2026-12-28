#!/usr/bin/env python3
"""Contract tests for ci-screenshots workflows, README examples, and AGENTS.md."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent


def _load_yaml(path: Path) -> dict:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict), f"{path} did not parse to a mapping"
    return data


class WorkflowContractTest(unittest.TestCase):
    def test_reusable_workflow_contract(self) -> None:
        wf = _load_yaml(ROOT / ".github/workflows/post-screenshot-diff.yml")
        self.assertEqual(wf.get("permissions"), {})

        on_block = wf.get("on") or wf.get(True)
        assert isinstance(on_block, dict)
        wcall = on_block["workflow_call"]
        inputs = wcall["inputs"]
        for req in ("snapshot-dir", "head-sha", "base-ref", "pr-number"):
            self.assertTrue(inputs[req]["required"], f"{req} must be required")
        for opt in ("r2-account-id", "r2-bucket", "r2-public-url"):
            self.assertFalse(inputs[opt]["required"], f"{opt} must be optional")
            self.assertEqual(inputs[opt]["default"], "", f"{opt} default must stay empty so vars fallback works")

        job = wf["jobs"]["post-screenshot-diff"]
        self.assertEqual(job["permissions"], {"contents": "read", "pull-requests": "write"})
        self.assertEqual(job["environment"], "${{ inputs.environment }}")
        # An inheriting caller names nothing, so the default is what makes
        # the secrets kept in that environment reach the job.
        self.assertFalse(inputs["environment"]["required"])
        self.assertEqual(inputs["environment"]["default"], "ci-screenshots")

        steps = job["steps"]
        publish_step = steps[-1]
        self.assertTrue(publish_step["continue-on-error"])
        self.assertIn("ci-screenshots", publish_step["env"]["SCREENSHOT_DIFF_R2_BUCKET"])
        for name, sources in {
            "SCREENSHOT_DIFF_R2_TOKEN": ["secrets.r2-token", "secrets.SCREENSHOT_DIFF_R2_TOKEN"],
            "SCREENSHOT_DIFF_R2_ACCOUNT_ID": ["inputs.r2-account-id", "secrets.SCREENSHOT_DIFF_R2_ACCOUNT_ID"],
            "SCREENSHOT_DIFF_R2_PUBLIC_URL": [
                "inputs.r2-public-url",
                "secrets.SCREENSHOT_DIFF_R2_PUBLIC_URL",
                "vars.SCREENSHOT_DIFF_R2_PUBLIC_URL",
            ],
        }.items():
            expression = publish_step["env"][name]
            positions = [expression.find(source) for source in sources]
            self.assertNotIn(-1, positions, f"{name} must read {sources}")
            self.assertEqual(positions, sorted(positions), f"{name} must prefer {sources} in order")
        self.assertEqual(publish_step["run"], "python3 .ci-screenshots/post_screenshot_diff.py")

    def test_readme_yaml_blocks_parse(self) -> None:
        text = (ROOT / "README.md").read_text(encoding="utf-8")
        blocks = re.findall(r"```yaml\n(.*?)```", text, flags=re.DOTALL)
        self.assertGreaterEqual(len(blocks), 2)
        for index, block in enumerate(blocks):
            with self.subTest(block=index):
                parsed = yaml.safe_load(block)
                self.assertIsInstance(parsed, dict)

    def test_agents_md_front_matter_and_symlinks(self) -> None:
        agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
        self.assertLess(len(agents.encode("utf-8")), 22000)
        match = re.match(r"^---\n(.*?)\n---\n", agents, flags=re.DOTALL)
        self.assertIsNotNone(match, "AGENTS.md must start with YAML front matter")
        assert match is not None
        fm = yaml.safe_load(match.group(1))
        self.assertEqual(fm.get("trigger"), "always_on")
        self.assertIs(fm.get("alwaysApply"), True)
        self.assertRegex(str(fm.get("last_modified")), r"^\d{4}-\d{2}-\d{2}$")

        for alias in ("CLAUDE.md", "GEMINI.md"):
            link = ROOT / alias
            self.assertTrue(link.is_symlink(), f"{alias} must be a symlink to AGENTS.md")
            self.assertEqual(link.readlink(), Path("AGENTS.md"))


if __name__ == "__main__":
    unittest.main()
