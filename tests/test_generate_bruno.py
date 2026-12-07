import ast
import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import generate_bruno  # noqa: E402


class TestGenerateBruno(unittest.TestCase):
    def setUp(self) -> None:
        self.mythic_dir = REPO_ROOT / "mythic"

    def test_extracts_all_graphql_post_functions(self) -> None:
        requests, subscriptions, scripting_version = generate_bruno.extract_mythic_api(
            self.mythic_dir
        )
        self.assertTrue(scripting_version)
        self.assertGreater(len(requests), 50)
        self.assertGreater(len(subscriptions), 0)

        src = (self.mythic_dir / "mythic.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        expected_fns = {
            fn.name
            for fn in tree.body
            if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))
            and fn.name != "execute_custom_query"
            and "graphql_post(" in (ast.get_source_segment(src, fn) or "")
        }
        extracted_fns = {r.function_name for r in requests}
        self.assertEqual(expected_fns - extracted_fns, set())

    def test_extracted_queries_have_balanced_braces(self) -> None:
        requests, _, _ = generate_bruno.extract_mythic_api(self.mythic_dir)
        for req in requests:
            with self.subTest(request=f"{req.folder}/{req.name}"):
                self.assertEqual(req.query.count("{"), req.query.count("}"))
                self.assertGreater(req.query.count("{"), 0)
                # Ensure variables serialize to valid JSON
                json.dumps(req.variables)

    def test_write_collection_and_determinism(self) -> None:
        requests, subscriptions, version = generate_bruno.extract_mythic_api(
            self.mythic_dir
        )
        with tempfile.TemporaryDirectory() as tmp1, tempfile.TemporaryDirectory() as tmp2:
            out1, out2 = Path(tmp1) / "bruno", Path(tmp2) / "bruno"
            c1 = generate_bruno.write_bruno_collection(
                out1, requests, subscriptions, version
            )
            c2 = generate_bruno.write_bruno_collection(
                out2, requests, subscriptions, version
            )
            self.assertEqual(c1, c2)
            self.assertEqual(c1, len(requests) + 3)

            # Required metadata and REST files exist
            self.assertTrue((out1 / "bruno.json").is_file())
            self.assertTrue((out1 / "collection.bru").is_file())
            self.assertTrue((out1 / "environments" / "Mythic.bru").is_file())
            self.assertTrue((out1 / "Auth" / "login.bru").is_file())
            self.assertTrue((out1 / "Files" / "register_file.bru").is_file())
            self.assertTrue((out1 / "Files" / "download_file.bru").is_file())

            # Output is byte-for-byte deterministic
            files1 = sorted(p.relative_to(out1) for p in out1.rglob("*") if p.is_file())
            files2 = sorted(p.relative_to(out2) for p in out2.rglob("*") if p.is_file())
            self.assertEqual(files1, files2)
            for rel in files1:
                self.assertEqual(
                    (out1 / rel).read_bytes(),
                    (out2 / rel).read_bytes(),
                    f"Non-deterministic output in {rel}",
                )


if __name__ == "__main__":
    unittest.main()
