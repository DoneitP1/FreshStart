"""Keep the editor schema aligned with the local contract loader."""
import json
from pathlib import Path
import tempfile
import unittest

from freshstart.contract import FIELDS, MAX_RULES, MAX_TEXT, load_contract

try:
    from jsonschema import Draft202012Validator
except ImportError:
    Draft202012Validator = None

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = json.loads((ROOT / "schemas/release-contract.schema.json").read_text(encoding="utf-8"))


class ContractSchemaTests(unittest.TestCase):
    def test_fields_and_limits_match_loader(self):
        self.assertEqual(set(SCHEMA["properties"]), FIELDS)
        self.assertFalse(SCHEMA["additionalProperties"])
        self.assertEqual(SCHEMA["$defs"]["rules"]["maxItems"], MAX_RULES)
        self.assertEqual(SCHEMA["$defs"]["text"]["maxLength"], MAX_TEXT)

    @unittest.skipIf(Draft202012Validator is None, "optional jsonschema package not installed")
    def test_schema_and_loader_agree(self):
        Draft202012Validator.check_schema(SCHEMA)
        validator = Draft202012Validator(SCHEMA)
        demo = json.loads((ROOT / "demo/release-contract.json").read_text(encoding="utf-8"))
        valid = [
            demo, {"package": "a"}, {"package": "a.b_c-d"}, {"version": "1.0+build.1"},
            {"required_entrypoints": ["a", "b.c_d-"]},
            {"required_files": ["pkg/*.json", ".meta/manifest", "三/日.txt"]},
            {"max_size_bytes": 1, "max_uncompressed_bytes": 536870912},
            {"required_files": ["x" * MAX_TEXT]},
            {"forbidden_files": [str(i) for i in range(MAX_RULES)]},
        ]
        invalid = [
            None, [], {}, {"$schema": "schema.json"}, {"version": None}, {"version": ""},
            {"version": " 1.0"}, {"version": "1.0\u00a0"}, {"package": "-pkg"},
            {"package": "pkg."}, {"package": "non/ascii"}, {"package": "é"},
            {"required_files": "pkg/*.txt"}, {"required_entrypoints": ["./tool"]},
        ]
        for key in ("required_files", "forbidden_files", "required_entrypoints"):
            invalid.extend({key: value} for value in
                           ([], [None], [""], ["x", "x"], ["x" * (MAX_TEXT + 1)],
                            ["x\n"], ["x\x7f"], [str(i) for i in range(MAX_RULES + 1)]))
        for key in ("required_files", "forbidden_files"):
            invalid.extend({key: [value]} for value in
                           ("/a", "a/", "a//b", "a/./b", "../b", "a/..", "a\\b", "C:a"))
        for key in ("max_size_bytes", "max_uncompressed_bytes"):
            invalid.extend({key: value} for value in (0, -1, 536870913, "42", False, 1.5))

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "contract.json"
            for expected, cases in ((True, valid), (False, invalid)):
                for data in cases:
                    with self.subTest(contract=data):
                        self.assertEqual(validator.is_valid(data), expected)
                        path.write_text(json.dumps(data), encoding="utf-8")
                        if expected:
                            load_contract(path)
                        else:
                            with self.assertRaises(ValueError):
                                load_contract(path)
