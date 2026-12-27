import json
import re
import tomllib
import unittest

from media_api_mcp import __version__
from media_api_mcp.settings import Operation, Settings

from .support import ROOT


class TestDocs(unittest.TestCase):
    def test_profiles_and_readme_examples(self):
        for example in (ROOT / "examples").glob("*.json"):
            Settings.model_validate_json(example.read_bytes())
        for readme in ROOT.glob("README*.md"):
            text = readme.read_text("utf-8")
            for block in re.findall(r"```json\n(.*?)\n```", text, re.S):
                data = json.loads(block)
                if "profiles" in data:
                    Settings.model_validate(data)
                elif "path" in data:
                    Operation.model_validate(data)
            for link in re.findall(r"\]\(([^)]+)\)", text):
                if "://" not in link:
                    self.assertTrue((ROOT / link).is_file(), link)

    def test_schema_has_all_model_fields(self):
        published = json.loads((ROOT / "docs" / "config.schema.json").read_bytes())
        current = Settings.model_json_schema()
        self.assertEqual(set(published["properties"]), set(current["properties"]))
        for name, obj in current["$defs"].items():
            self.assertEqual(set(published["$defs"][name]["properties"]), set(obj["properties"]))

    def test_package_version(self):
        metadata = tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))
        self.assertEqual(metadata["project"]["version"], __version__)
