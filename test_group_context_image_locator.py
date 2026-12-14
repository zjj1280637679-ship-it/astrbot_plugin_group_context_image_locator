from __future__ import annotations

import ast
import sys
import tempfile
import unittest
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent
PLUGINS_PARENT = PLUGIN_DIR.parent
ASTRBOT_CORE = PLUGIN_DIR.parents[2]
for p in (str(ASTRBOT_CORE), str(PLUGINS_PARENT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from astrbot_plugin_group_context_image_locator.main import (  # noqa: E402
    LOCATOR_RE,
    PLUGIN_NAME,
    TOOL_NAME,
)
from astrbot_plugin_group_context_image_locator.store import ImageLocatorStore  # noqa: E402


class TestGroupContextImageLocator(unittest.TestCase):
    def test_1_locator_regex_and_constants(self):
        self.assertEqual(PLUGIN_NAME, "astrbot_plugin_group_context_image_locator")
        self.assertEqual(TOOL_NAME, "qq_context_image")
        self.assertIsNotNone(LOCATOR_RE.search("看下这张图 ctximg:0123456789abcdef 谢谢"))
        self.assertIsNone(LOCATOR_RE.search("ctximg:short"))

    def test_2_store_initializes_cleanly_in_temp_dir(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            store = ImageLocatorStore(Path(td))
            self.assertTrue((Path(td) / "index.sqlite3").exists())
            self.assertTrue((Path(td) / "blobs").is_dir())

    def test_3_static_astrbot_log_audit(self):
        for py in PLUGIN_DIR.glob("*.py"):
            if py.name.startswith("test_"):
                continue
            tree = ast.parse(py.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                    self.assertNotEqual(node.func.id, "print")
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertNotIn(alias.name, ("logging", "loguru"))


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(TestGroupContextImageLocator)
    res = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if res.wasSuccessful() else 1)
