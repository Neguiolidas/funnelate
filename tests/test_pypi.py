"""The package on PyPI and the workflow that publishes it, checked against the repository."""
import json
import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent

try:
    import tomllib
except ImportError:                                  # Python 3.10 and older
    tomllib = None


@unittest.skipUnless(tomllib, "needs tomllib (Python 3.11+)")
class Package(unittest.TestCase):
    def setUp(self):
        self.py = tomllib.loads((ROOT / "pyproject.toml").read_text())
        self.project = self.py["project"]

    def test_name_and_version_are_the_release(self):
        self.assertEqual(self.project["name"], "funnelate")
        v = re.search(r"^## (\S+)", (ROOT / "CHANGELOG.md").read_text(), re.M).group(1)
        self.assertEqual(self.project["version"], v)
        self.assertEqual(self.project["version"], json.loads((ROOT / "client/.claude-plugin/plugin.json").read_text())["version"])

    def test_metadata_a_page_can_use(self):
        self.assertEqual(self.project["readme"], "README.md")
        self.assertEqual(self.project["license"], "Apache-2.0")
        self.assertTrue((ROOT / "LICENSE").read_text().startswith("                                 Apache License"))
        self.assertIn("funnelate-tsfunnel", self.project["scripts"])
        self.assertIn("funnelate-bridge", self.project["scripts"])

    def test_the_scripts_are_the_ones_the_release_pins(self):
        # the machine runs these two files; pip must ship the same ones, not a copy of a copy
        self.assertEqual(self.py["tool"]["setuptools"]["script-files"], ["tsfunnel.py", "http-bridge.py"])
        for name in ("tsfunnel.py", "http-bridge.py"):
            self.assertTrue((ROOT / name).is_file(), name)


class Workflow(unittest.TestCase):
    def setUp(self):
        self.text = (ROOT / ".github/workflows/release.yml").read_text()

    def test_name_is_what_pypi_trusts(self):
        self.assertTrue((ROOT / ".github/workflows/release.yml").is_file())
        self.assertIn("tags: [\"v*\"]", self.text)

    def test_publishes_with_trusted_publishing(self):
        self.assertIn("environment: pypi", self.text)
        self.assertIn("id-token: write", self.text)
        self.assertIn("pypa/gh-action-pypi-publish", self.text)
        self.assertIn("python -m build", self.text)
        self.assertNotIn("password:", self.text)
        self.assertNotIn("PYPI_API_TOKEN", self.text)
        self.assertNotIn("secrets.", self.text)


if __name__ == "__main__":
    unittest.main()
