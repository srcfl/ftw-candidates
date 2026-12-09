import hashlib
import importlib.util
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest


spec = importlib.util.spec_from_file_location("fix_candidate", Path(__file__).with_name("fix-candidate.py"))
fix = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fix)

GOOD_PATCH = """diff --git a/go/internal/mpc/plan.go b/go/internal/mpc/plan.go
index 1111111..2222222 100644
--- a/go/internal/mpc/plan.go
+++ b/go/internal/mpc/plan.go
@@ -1,3 +1,3 @@
 package mpc
-a
+b
 // end
diff --git a/go/internal/mpc/plan_fix_test.go b/go/internal/mpc/plan_fix_test.go
new file mode 100644
index 0000000..3333333
--- /dev/null
+++ b/go/internal/mpc/plan_fix_test.go
@@ -0,0 +1 @@
+package mpc
"""


def change(path, mode=None, index_mode=None):
    header = f"diff --git a/{path} b/{path}\n"
    if mode:
        header += f"new file mode {mode}\n"
    if index_mode:
        header += f"index 1111111..2222222 {index_mode}\n"
    return header + f"--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n-a\n+b\n"


class PatchTest(unittest.TestCase):
    def test_accepts_core_code_and_new_tests(self):
        files, paths = fix.check_patch(GOOD_PATCH.encode())
        self.assertEqual(files, ["go/internal/mpc/plan.go", "go/internal/mpc/plan_fix_test.go"])
        self.assertEqual(paths, files)

    def test_refuses_paths_that_run_in_ci_or_change_the_update_chain_or_storage(self):
        for path in (".github/workflows/test.yml", "scripts/build-core.sh", "Makefile", "go/go.mod",
                     "go/protocol/go.sum", "go/go.work", "go/go.work.sum", "package.json", "web/package.json",
                     "state-schema.json", "go/cmd/ftw-launcher/main.go", "go/internal/nativeupdate/fix.go",
                     "go/internal/selfupdate/fix.go", "go/cmd/ftw/native_update.go", "go/cmd/ftw/fix_settings.go",
                     "go/internal/state/store.go", "go/vendor/x/y.go", "go/protocol/vendor/x/y.go",
                     "web/vendor/ace/ace.js", "GNUmakefile", "makefile", "go/GNUmakefile", ".gitattributes",
                     "web/.gitattributes", ".gitmodules", "optimizer/native/bundle/manifest.json",
                     "drivers/sungrow.lua", "contract/registry.yaml", "install.sh", "LICENSE", "deploy/x"):
            with self.subTest(path=path), self.assertRaises(fix.Refused):
                fix.check_patch(change(path).encode())

    def test_allows_only_go_web_text_and_data_files(self):
        for path in ("go/internal/mpc/plan.go", "web/app.js", "web/settings/tabs/system.test.mjs", "web/index.html",
                     "web/style.css", "docs/self-update.md", "go/test/fixtures/a.json", "docs/a.yaml", "docs/b.yml",
                     "go/internal/x/testdata/a.txt", "web/icons/a.svg", "web/.eslintrc.json"):
            with self.subTest(path=path):
                fix.check_patch(change(path).encode())
        for path in ("go/internal/x/a.c", "go/internal/x/a.h", "go/internal/x/a_amd64.s", "go/internal/x/a.swig",
                     "go/internal/x/a.syso", "go/internal/x/a.cc", "go/internal/x/a.m", "web/a.png", "web/a.wasm",
                     "web/a.sh", "go/internal/x/Dockerfile", "web/.gitignore", "web/a.sql", "go/x.go.bak", "README"):
            with self.subTest(path=path), self.assertRaises(fix.Refused):
                fix.check_patch(change(path).encode())
        # A rename source or a deletion counts too.
        rename = ("diff --git a/go/x.c b/go/x.go\nsimilarity index 100%\nrename from go/x.c\nrename to go/x.go\n")
        deletion = "diff --git a/go/x.s b/go/x.s\ndeleted file mode 100644\n--- a/go/x.s\n+++ /dev/null\n@@ -1 +0,0 @@\n-a\n"
        for patch in (rename, deletion):
            with self.subTest(patch=patch[:30]), self.assertRaises(fix.Refused):
                fix.check_patch(patch.encode())

    def test_refuses_renames_and_copies_into_denied_paths(self):
        for verb in ("rename", "copy"):
            patch = (f"diff --git a/go/x.go b/scripts/x.sh\nsimilarity index 100%\n"
                     f"{verb} from go/x.go\n{verb} to scripts/x.sh\n")
            with self.subTest(verb=verb), self.assertRaises(fix.Refused):
                fix.check_patch(patch.encode())

    def test_refuses_links_submodules_binaries_odd_names_and_size(self):
        for patch in (
            "diff --git a/web/a.png b/web/a.png\nGIT binary patch\nliteral 1\n",
            change("web/link.js", mode="120000"),
            change("web/link.js", index_mode="120000"),
            change("go/sub.go", mode="160000"),
            'diff --git "a/web/a b" "b/web/a b"\n',
            change("go/../etc/passwd"),
            change("go/.git/config"),
            "not a patch\n",
            GOOD_PATCH.replace("\n", "\r\n"),
            GOOD_PATCH + "+" + "x" * fix.MAX_PATCH_BYTES,
        ):
            with self.subTest(patch=patch[:40]), self.assertRaises(fix.Refused):
                fix.check_patch(patch.encode())

    def test_refuses_too_many_files(self):
        patch = "".join(change(f"web/f{i}.js") for i in range(fix.MAX_FILES + 1))
        with self.assertRaises(fix.Refused):
            fix.check_patch(patch.encode())

    def test_refuses_a_toolchain_line(self):
        patch = "diff --git a/go/a.txt b/go/a.txt\n--- a/go/a.txt\n+++ b/go/a.txt\n@@ -1 +1,2 @@\n x\n+toolchain go1.99.0\n"
        with self.assertRaises(fix.Refused):
            fix.check_patch(patch.encode())

    def test_content_lines_that_look_like_headers_stay_content(self):
        # Removing a "-- comment" line gives "--- comment" inside a hunk.
        patch = ("diff --git a/web/a.txt b/web/a.txt\n--- a/web/a.txt\n+++ b/web/a.txt\n"
                 "@@ -1,2 +1,2 @@\n--- comment\n+++ more\n x\n\\ No newline at end of file\n")
        self.assertEqual(fix.check_patch(patch.encode())[0], ["web/a.txt"])

    def test_refuses_a_header_smuggled_past_a_hunk(self):
        # git apply reads a traditional diff after a hunk's counted lines.
        smuggled = GOOD_PATCH + "--- a/scripts/x.sh\n+++ b/scripts/x.sh\n@@ -1 +1 @@\n-a\n+b\n"
        with self.assertRaises(fix.Refused):
            fix.check_patch(smuggled.encode())
        long_hunk = change("go/x.go").replace("@@ -1 +1 @@", "@@ -1 +1,2 @@") + "+c\n+d\n"
        with self.assertRaises(fix.Refused):
            fix.check_patch(long_hunk.encode())
        with self.assertRaises(fix.Refused):
            fix.check_patch(change("go/x.go").replace("+b\n", "").encode())

    def test_refuses_paths_below_a_link_in_the_base(self):
        tree = (b"120000 blob 2b7a412b\t.claude/skills\x00"
                b"100644 blob 1111111\tgo/x.go\x00160000 commit 2222222\tthird/sub\x00")
        fix.check_tree(tree, ["go/x.go"])
        for path in (".claude/skills", ".claude/skills/verify/SKILL.md", "third/sub/a.go"):
            with self.subTest(path=path), self.assertRaises(fix.Refused):
                fix.check_tree(tree, [path])

    def test_reads_cloud_fix_record(self):
        record = {"id": "a1b2c3d4", "base_tag": "v0.182.0-beta.1", "base_commit": "a" * 40,
                  "patch": GOOD_PATCH, "summary": "Fix the plan"}
        meta, patch = fix.read_fix_input(json.dumps(record).encode(), "a1b2c3d4")
        self.assertEqual(meta["tag"], "v0.182.0-beta.1-fix.a1b2c3d4")
        self.assertNotIn("summary", meta)
        self.assertEqual(patch, GOOD_PATCH.encode())
        for key, value in (("id", "UPPER"), ("id", "b1b2c3d4"), ("base_tag", "main"),
                           ("base_tag", "v0.182.0\n"), ("base_commit", "abc"),
                           ("base_commit", "a" * 40 + "\n"), ("patch", None)):
            with self.subTest(key=key, value=value), self.assertRaises(fix.Refused):
                fix.read_fix_input(json.dumps({**record, key: value}).encode(), "a1b2c3d4")


def write_archive(directory, tag, arch, schema=7, extra=None, padding=0):
    path = Path(directory) / f"ftw-linux-{arch}.tar.gz"
    with tarfile.open(path, "w:gz") as archive:
        files = {"ftw": b"binary", "release-version.json":
                 json.dumps({"version": tag, "arch": arch, "state_schema": schema}).encode()}
        if padding:
            files["pad"] = bytes(hashlib.sha256(str(i).encode()).digest()[0] for i in range(padding))
        files.update(extra or {})
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    path.with_name(path.name + ".sha256").write_text(f"{digest}  {path.name}\n")
    return digest, path.stat().st_size


class BuildTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dir = Path(self.temp.name)
        self.tag = "v0.182.0-fix.a1b2c3d4"
        self.base = {"amd64": 1 << 20, "arm64": 1 << 20}

    def test_verifies_both_archives(self):
        want = {arch: write_archive(self.dir, self.tag, arch) for arch in fix.ARCHES}
        got = fix.verify_build(self.dir, self.tag, 7, self.base)
        self.assertEqual(got["sha256"], {a: want[a][0] for a in fix.ARCHES})
        self.assertEqual(got["bytes"], {a: want[a][1] for a in fix.ARCHES})

    def test_refuses_wrong_identity_schema_checksum_entries_and_size(self):
        cases = (
            lambda: write_archive(self.dir, "v0.182.0", "arm64"),
            lambda: write_archive(self.dir, self.tag, "arm64", schema=8),
            lambda: write_archive(self.dir, self.tag, "arm64", extra={"../x": b"x"}),
            lambda: (write_archive(self.dir, self.tag, "arm64"),
                     (self.dir / "ftw-linux-arm64.tar.gz.sha256").write_text("0" * 64 + "  ftw-linux-arm64.tar.gz\n")),
            lambda: write_archive(self.dir, self.tag, "arm64", padding=4096),
        )
        for make in cases:
            write_archive(self.dir, self.tag, "amd64")
            make()
            with self.assertRaises(fix.Refused):
                fix.verify_build(self.dir, self.tag, 7, {"amd64": 1 << 20, "arm64": 1024})
        with self.assertRaises(fix.Refused):
            fix.verify_build(self.dir, self.tag, 7, {"amd64": 1 << 20})
        with self.assertRaises(fix.Refused):
            fix.base_sizes(["arm64=0"])
        self.assertEqual(fix.base_sizes(["amd64=5", "arm64=6"]), {"amd64": 5, "arm64": 6})

    def test_summarizes_stage_logs(self):
        (self.dir / "stages.tsv").write_text("apply\t0\t1\nvet\t0\t9\ngo-test\t1\t90\n")
        (self.dir / "go-test.log").write_text("ok  \tgithub.com/srcfl/ftw/go/internal/a\t0.1s\n"
                                              "--- FAIL: TestPlan (0.00s)\nFAIL\tgithub.com/srcfl/ftw/go/internal/mpc\t0.2s\n")
        result = fix.summarize(self.dir, fix.TEST_STAGES)
        self.assertFalse(result["passed"])
        self.assertEqual(result["tests"]["go_packages_ok"], 1)
        self.assertEqual(result["tests"]["failed_tests"], ["TestPlan"])
        self.assertIn("--- FAIL: TestPlan", result["log_tail"])

    def test_a_job_cut_short_does_not_pass(self):
        (self.dir / "stages.tsv").write_text("apply\t0\t1\nbuild\t0\t90\n")
        result = fix.summarize(self.dir, fix.BUILD_STAGES)
        self.assertFalse(result["passed"])
        self.assertIn("stopped after build", result["log_tail"])
        self.assertFalse(fix.bounded_job({**result, "passed": True}, fix.BUILD_STAGES)["passed"])

    def test_a_huge_or_deep_job_file_does_not_stop_the_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            deep, big, good = Path(tmp, "deep.json"), Path(tmp, "big.json"), Path(tmp, "good.json")
            deep.write_text("[" * 200_000 + "]" * 200_000)
            big.write_text('{"log_tail": "' + "x" * fix.MAX_JSON_BYTES + '"}')
            good.write_text('{"passed": true}')
            self.assertIsNone(fix.read_json(str(deep)))
            self.assertIsNone(fix.read_json(str(big)))
            self.assertIsNone(fix.read_json(str(Path(tmp, "missing.json"))))
            self.assertEqual(fix.read_json(str(good)), {"passed": True})

    def test_report_bounds_untrusted_job_output(self):
        meta = {"id": "a1b2c3d4", "tag": self.tag, "base_tag": "v0.182.0", "base_commit": "a" * 40}
        build = {"passed": True, "stages": [{"name": n, "passed": True, "seconds": 3} for n in fix.BUILD_STAGES],
                 "tests": {}, "log_tail": ""}
        test = {"passed": True, "stages": [{"name": n, "passed": True, "seconds": True, "extra": "x"} for n in fix.TEST_STAGES],
                "tests": {"go_packages_ok": 3, "failed_tests": [], "evil": "x", "web_tests_passed": True},
                "log_tail": "y" * 100_000}
        published = {"sha256": {"amd64": "b" * 64, "arm64": "c" * 64}, "fix_commit": "d" * 40}
        url = "https://github.com/srcfl/ftw-candidates/actions/runs/1"
        result = fix.report(meta, "", build, "success", test, "success", published, url)
        self.assertEqual(result["state"], "published")
        self.assertEqual(result["sha256"]["arm64"], "c" * 64)
        self.assertEqual([s["name"] for s in result["stages"]], ["apply", "build", "package", "vet", "go-test", "web-test"])
        self.assertEqual(result["stages"][-1]["seconds"], 0)
        self.assertNotIn("evil", result["tests"])
        self.assertNotIn("web_tests_passed", result["tests"])
        self.assertLessEqual(len(result["log_tail"].encode()), fix.MAX_TAIL_BYTES)
        refused = fix.report(meta, "scripts/x: not allowed", None, "", None, "", None, url)
        self.assertEqual(refused["state"], "refused")
        self.assertEqual(fix.report(None, "", None, "", None, "", None, url)["state"], "refused")
        # The untrusted test result cannot claim a pass the job did not have.
        failed = fix.report(meta, "", build, "success", test, "failure", None, url)
        self.assertEqual((failed["state"], failed["error"]), ("failed", "Core's tests failed with the patch"))
        broken = fix.report(meta, "", {**build, "log_tail": "compile error"}, "failure", test, "success", None, url)
        self.assertEqual((broken["error"], broken["log_tail"]), ("the patch did not apply or build", "compile error"))


if __name__ == "__main__":
    unittest.main()
