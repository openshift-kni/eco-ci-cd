"""Verify IBI seed source selection without accessing a registry."""

import hashlib
import runpy
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/ran/ibi-seed-images.py"
mirror = runpy.run_path(str(SCRIPT))
MANIFEST = b'{"schemaVersion":2}'
DIGEST = "sha256:" + hashlib.sha256(MANIFEST).hexdigest()
RELEASE = "quay.io/release@" + DIGEST
OPERATOR = "registry.redhat.io/proxy@" + DIGEST
SOURCE = {"quay.io": "local/ocp", "registry.redhat.io": "local/operators"}
TARGET = {"quay.io": "target/ocp", "registry.redhat.io": "target/operators"}
FOUND = subprocess.CompletedProcess([], 0, MANIFEST, b"")
MISSING = subprocess.CompletedProcess([], 2, b"", b"reading manifest: manifest unknown")


class SeedMirrorSourcesTest(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        (Path(work.name) / "config.json").write_text('{"registry":"local","endpoint":"target"}')
        self.images = mirror["SeedImages"](work.name, "", 60)

    def plan(self, refs, results, catalogs=None):
        with patch("subprocess.run", side_effect=results):
            return self.images.plan_dependencies(refs, SOURCE, TARGET, catalogs or {})

    def test_missing_source_preserves_both_targets_in_either_order(self):
        for refs, results in [([RELEASE, OPERATOR], [MISSING, FOUND]),
                              ([OPERATOR, RELEASE], [FOUND, MISSING])]:
            with self.subTest(refs=refs):
                images = self.plan(refs, results)
                self.assertEqual([item["reference"] for item in images], refs)
                self.assertEqual({item["source"] for item in images}, {"local/operators/proxy@" + DIGEST})
                self.assertEqual({item["target"] for item in images},
                                 {"target/ocp/release@" + DIGEST, "target/operators/proxy@" + DIGEST})

    def test_both_present_keep_their_own_sources(self):
        images = self.plan([RELEASE, OPERATOR], [FOUND, FOUND])
        self.assertEqual([item["source"] for item in images],
                         ["local/ocp/release@" + DIGEST, "local/operators/proxy@" + DIGEST])

    def test_no_verified_alternate_fails(self):
        other = "registry.redhat.io/proxy@sha256:" + hashlib.sha256(b"other").hexdigest()
        with self.assertRaises(mirror["ManifestNotFound"]):
            self.plan([RELEASE, OPERATOR], [MISSING, MISSING])
        with self.assertRaises(mirror["ManifestNotFound"]):
            self.plan([other, RELEASE], [subprocess.CompletedProcess([], 0, b"other", b""), MISSING])

    def test_other_errors_are_fatal_even_with_verified_alternate(self):
        for failure in (subprocess.CompletedProcess([], 1, b"", b"denied: private details"),
                        subprocess.CompletedProcess([], 2, b"", b"other error"),
                        subprocess.CompletedProcess([], 0, b"wrong digest", b""),
                        subprocess.TimeoutExpired("skopeo", 90)):
            with self.subTest(failure=failure):
                with self.assertRaises(mirror["MirrorError"]) as error:
                    self.plan([OPERATOR, RELEASE], [FOUND, failure])
                self.assertNotIn("private details", str(error.exception))

    def test_catalog_tags_cannot_supply_or_use_fallback(self):
        tag = "registry.redhat.io/catalog:latest"
        lock = {"local/operators/catalog:latest": DIGEST}
        with self.assertRaises(mirror["ManifestNotFound"]):
            self.plan([RELEASE, tag], [MISSING, FOUND, FOUND], lock)
        with self.assertRaises(mirror["ManifestNotFound"]):
            self.plan([RELEASE, tag], [FOUND, FOUND, MISSING], lock)
        with self.assertRaises(mirror["ManifestNotFound"]):
            self.plan([RELEASE, tag], [FOUND, MISSING], lock)


if __name__ == "__main__":
    unittest.main()
