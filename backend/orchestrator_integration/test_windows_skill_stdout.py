"""Windows 发布回归：Skill 工具不得二次包装并关闭 stdout。"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

from django.test import SimpleTestCase

REPO_ROOT = Path(__file__).resolve().parents[2]
SKILL_TOOLS = (
    ("loca_stude_tools_win_stdout", "bundled_skills/loca_stude_skills/loca_stude_tools.py"),
    ("ui_automation_tools_win_stdout", "bundled_skills/ui-automation-skill/ui_automation_tools.py"),
    ("requirement_tools_win_stdout", "bundled_skills/requirement-review-skill/requirement_tools.py"),
    ("api_automation_tools_win_stdout", "bundled_skills/api-automation-skill/api_automation_tools.py"),
    ("prototype_vision_tools_win_stdout", "bundled_skills/prototype-vision-skill/prototype_vision_tools.py"),
    ("weknora_kb_win_stdout", "bundled_skills/weknora-kb-skill/weknora_kb.py"),
)


def _load_as_windows(module_name: str, relative_path: str):
    path = REPO_ROOT / relative_path
    spec = importlib.util.spec_from_file_location(module_name, path)
    module = importlib.util.module_from_spec(spec)
    real_platform = sys.platform
    sys.platform = "win32"
    try:
        spec.loader.exec_module(module)
    finally:
        sys.platform = real_platform
    return module


class WindowsSkillStdoutTests(SimpleTestCase):
    def test_skill_tools_do_not_replace_stdout_with_text_wrapper(self):
        for _name, relative_path in SKILL_TOOLS:
            text = (REPO_ROOT / relative_path).read_text(encoding="utf-8")
            self.assertNotIn("sys.stdout = io.TextIOWrapper", text, relative_path)
            self.assertNotIn("sys.stdout = TextIOWrapper", text, relative_path)

    def test_reloading_skill_tools_as_windows_keeps_stdout_open(self):
        original_stdout = sys.stdout
        original_stderr = sys.stderr
        try:
            for index, (module_name, relative_path) in enumerate(SKILL_TOOLS):
                _load_as_windows(f"{module_name}_{index}_a", relative_path)
                _load_as_windows(f"{module_name}_{index}_b", relative_path)
                self.assertFalse(
                    getattr(sys.stdout, "closed", False),
                    f"{relative_path} closed stdout",
                )
                self.assertFalse(
                    getattr(sys.stderr, "closed", False),
                    f"{relative_path} closed stderr",
                )
                sys.stdout.write("")
                sys.stdout.flush()
                sys.stderr.write("")
                sys.stderr.flush()
        finally:
            sys.stdout = original_stdout
            sys.stderr = original_stderr
