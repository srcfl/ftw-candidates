#!/usr/bin/env python3
"""Checks for the Core fix workflow (.github/workflows/core-fix-candidate.yml).

The workflow builds a patch an owner's assistant wrote. This helper runs from
this repository's own checkout. It reads patches, archives and logs as data
and never runs them.

  fix-candidate.py input FIX_JSON OUT_DIR --id ID     check Cloud's record, write fix.patch and fix.json
  fix-candidate.py check-tree TREE FIX_JSON           refuse links and submodules the patch touches
  fix-candidate.py check-patch PATCH                  refuse paths a fix may not touch
  fix-candidate.py summarize DIR OUT --stages A,B     one job's bounded result
  fix-candidate.py verify-build DIR TAG SCHEMA --base-bytes ARCH=N ...
                                                      check archives as data
  fix-candidate.py report ...                         the result Cloud receives
"""

import argparse
import hashlib
import json
import re
import sys
import tarfile
from pathlib import Path

MAX_PATCH_BYTES = 128 << 10
MAX_FILES = 200
MAX_ARCHIVE_BYTES = 1 << 30  # Core's nativeupdate.maxArchiveBytes
ARCHIVE_GROWTH = 2  # a fix archive may be at most twice its base release's
MAX_TAIL_BYTES = 16 << 10
MAX_FAILED_TESTS = 20
MAX_STAGES = 20
ARCHES = ("amd64", "arm64")
BUILD_STAGES = ("apply", "build", "package")
TEST_STAGES = ("apply", "vet", "go-test", "web-test")

RELEASE_TAG = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+(?:-beta\.[0-9]+)?")
FIX_ID = re.compile(r"[0-9a-z]{6,32}")
COMMIT = re.compile(r"[0-9a-f]{40}")
DIGEST = re.compile(r"[0-9a-f]{64}")
SAFE_PATH = re.compile(r"[A-Za-z0-9._/@+-]{1,200}")
STAGE_NAME = re.compile(r"[a-z][a-z0-9-]{0,31}")
HUNK = re.compile(r"@@ -[0-9]+(?:,([0-9]+))? \+[0-9]+(?:,([0-9]+))? @@.*")
# A toolchain line in go.mod or go.work picks the Go that builds the fix.
TOOLCHAIN = re.compile(r"[+-]\s*toolchain\s+\S+\s*")

# Paths a fix may not change, with the reason the refusal gives. A fix runs
# Core code on the owner's box for a short trial. It does not change how the
# box builds, installs, updates or falls back, nor how it stores data.
DENIED_PREFIXES = (
    (".github/", "CI workflows and their scripts run with publish rights"),
    ("scripts/", "build, package, release and install scripts run in CI"),
    ("go/cmd/ftw-launcher/", "the launcher's fallback is what makes a trial safe"),
    ("go/internal/nativeupdate/", "the update chain ends the trial and falls back"),
    ("go/internal/selfupdate/", "the update chain ends the trial and falls back"),
    ("go/internal/state/", "the release before the fix must read the stored data again"),
    ("go/vendor/", "Go modules need human review"),
    ("web/vendor/", "third-party code changes only by hand"),
    ("optimizer/native/", "compiled Energyplan workers come only from the Energyplan release"),
    ("drivers/", "bundled drivers are a pinned snapshot; fix drivers in srcfl/device-drivers"),
    ("contract/", "shared names need paired changes in the clients"),
    ("deploy/", "install-time files do not change in a trial"),
)
DENIED_FILES = (
    ("state-schema.json", "a fix cannot change stored data; the release before it must read it again"),
    ("go/cmd/ftw/native_update.go", "the update chain ends the trial and falls back"),
    ("go/cmd/ftw/fix_settings.go", "it puts the settings back after a trial"),
    ("install.sh", "install-time files do not change in a trial"),
    ("LICENSE", "license files change only by hand"),
    ("NOTICE", "license files change only by hand"),
    ("LICENSING.md", "license files change only by hand"),
    ("THIRD-PARTY-NOTICES.txt", "license files change only by hand"),
)
# The only kinds of file a fix may touch: Go, web code, text and data.
# Everything else is refused, so cgo and assembly sources, SWIG files,
# shell scripts and binaries never reach the build.
ALLOWED_EXTENSIONS = frozenset(("go", "js", "mjs", "html", "css", "md", "json", "yaml", "yml", "txt", "svg"))
MAX_JSON_BYTES = 1 << 20  # job results and records this helper reads

# File names refused in any directory.
DENIED_NAMES = {
    "go.mod": "Go modules need human review",
    "go.sum": "Go modules need human review",
    "go.work": "Go modules need human review",
    "go.work.sum": "Go modules need human review",
    "package.json": "Node packages need human review",
    "package-lock.json": "Node packages need human review",
    "Makefile": "make runs it",
    "makefile": "make runs it before Makefile",
    "GNUmakefile": "make runs it before Makefile",
    ".gitattributes": "it changes how git reads and writes files",
    ".gitmodules": "it changes how git reads and writes files",
}


class Refused(Exception):
    pass


def denied_reason(path):
    parts = path.split("/")
    if parts[-1] in DENIED_NAMES:
        return DENIED_NAMES[parts[-1]]
    if parts[0] == "go" and "vendor" in parts[1:-1]:
        return "Go modules need human review"
    for prefix, reason in DENIED_PREFIXES:
        if path.startswith(prefix):
            return reason
    for name, reason in DENIED_FILES:
        if path == name or path.startswith(name + "/"):
            return reason
    return None


def check_path(path):
    if (not SAFE_PATH.fullmatch(path) or path.startswith("/")
            or any(part in ("", ".", "..", ".git") for part in path.split("/"))):
        raise Refused(f"unsafe path in patch: {path[:80]!r}")
    reason = denied_reason(path)
    if reason:
        raise Refused(f"{path}: {reason}")
    name = path.rsplit("/", 1)[-1]
    extension = name.rsplit(".", 1)[-1] if "." in name.lstrip(".") else ""
    if extension not in ALLOWED_EXTENSIONS:
        raise Refused(f"{path}: a fix may change only {', '.join('.' + e for e in sorted(ALLOWED_EXTENSIONS))} files")


def header_path(line, prefix):
    """The path in a ---/+++ line, or None for /dev/null."""
    target = line[4:]
    if target == "/dev/null":
        return None
    if not target.startswith(prefix):
        raise Refused(f"patch file header {line[:80]!r} has no {prefix} prefix")
    return target[len(prefix):]


def check_patch(data):
    """Return (files, paths) a git patch changes, or raise Refused.

    files names each changed file once, as it is after the patch. paths adds
    rename and copy sources. Every line must have its place: text git might
    read as another file's header outside a header is refused."""
    if len(data) > MAX_PATCH_BYTES:
        raise Refused(f"patch is {len(data)} bytes; the limit is {MAX_PATCH_BYTES}")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise Refused("patch is not UTF-8 text") from None
    if "\x00" in text or "\r" in text:
        raise Refused("patch is not plain text with LF line ends")
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    files, paths = [], []
    state = "start"  # start, header, hunk, between
    old_left = new_left = 0

    def note(path, changed):
        check_path(path)
        if path not in paths:
            paths.append(path)
        if changed and path not in files:
            files.append(path)

    for line in lines:
        if state == "hunk":
            if line.startswith("\\"):
                continue
            if line == "" or line.startswith(" "):
                old_left, new_left = old_left - 1, new_left - 1
            elif line.startswith("-"):
                if TOOLCHAIN.fullmatch(line):
                    raise Refused("a toolchain line changes the Go that builds the fix")
                old_left -= 1
            elif line.startswith("+"):
                if TOOLCHAIN.fullmatch(line):
                    raise Refused("a toolchain line changes the Go that builds the fix")
                new_left -= 1
            else:
                raise Refused(f"unexpected line in a hunk: {line[:80]!r}")
            if old_left < 0 or new_left < 0:
                raise Refused("a hunk has more lines than its header counts")
            if old_left == 0 and new_left == 0:
                state = "between"
            continue
        if line.startswith("diff --git "):
            match = re.fullmatch(r"diff --git a/(\S+) b/(\S+)", line)
            if not match:
                raise Refused("patch has a quoted or unusual file name")
            note(match.group(1), False)
            note(match.group(2), True)
            state = "header"
            continue
        if state in ("header", "between") and line.startswith("@@"):
            match = HUNK.fullmatch(line)
            if not match:
                raise Refused(f"invalid hunk header: {line[:80]!r}")
            old_left = int(match.group(1) if match.group(1) is not None else 1)
            new_left = int(match.group(2) if match.group(2) is not None else 1)
            state = "hunk" if old_left or new_left else "between"
            continue
        if state == "between":
            if line.startswith("\\"):
                continue
            raise Refused(f"unexpected text after a hunk: {line[:80]!r}")
        if state == "start":
            if line == "":
                continue
            raise Refused("not a git patch: it must start with a 'diff --git' header")
        # state == "header"
        if line.startswith("--- "):
            path = header_path(line, "a/")
            if path is not None:
                note(path, False)
        elif line.startswith("+++ "):
            path = header_path(line, "b/")
            if path is not None:
                note(path, True)
        elif line.startswith(("rename from ", "copy from ")):
            note(line.split(" ", 2)[2], False)
        elif line.startswith(("rename to ", "copy to ")):
            note(line.split(" ", 2)[2], True)
        elif line.startswith(("GIT binary patch", "Binary files ")):
            raise Refused("binary changes are not accepted")
        elif re.fullmatch(r"(new file mode|deleted file mode|old mode|new mode) [0-7]{6}", line):
            if line.rsplit(" ", 1)[-1] not in ("100644", "100755"):
                raise Refused(f"file mode {line.rsplit(' ', 1)[-1]} is not accepted (links and submodules)")
        elif re.fullmatch(r"index [0-9a-f]{7,64}\.\.[0-9a-f]{7,64}( [0-7]{6})?", line):
            mode = line.split(" ")[2] if line.count(" ") == 2 else "100644"
            if mode not in ("100644", "100755"):
                raise Refused(f"file mode {mode} is not accepted (links and submodules)")
        elif re.fullmatch(r"(similarity|dissimilarity) index [0-9]{1,3}%", line):
            pass
        else:
            raise Refused(f"unexpected line in a file header: {line[:80]!r}")
    if state == "hunk":
        raise Refused("the patch ends inside a hunk")
    if not files:
        raise Refused("not a git patch: no 'diff --git' header")
    if len(files) > MAX_FILES:
        raise Refused(f"patch changes {len(files)} files; the limit is {MAX_FILES}")
    return files, paths


def check_tree(tree, paths):
    """Refuse a patch that touches a link or a submodule of the base, or
    anything below one. tree is 'git ls-tree -r -z --full-tree' output."""
    special = {}
    for entry in tree.split(b"\x00"):
        if not entry:
            continue
        meta, _, name = entry.partition(b"\t")
        mode = meta.split(b" ", 1)[0]
        if mode in (b"120000", b"160000"):
            special[name.decode("utf-8", "replace")] = mode.decode()
    for path in paths:
        parts = path.split("/")
        for depth in range(1, len(parts) + 1):
            prefix = "/".join(parts[:depth])
            if prefix in special:
                kind = "a link" if special[prefix] == "120000" else "a submodule"
                raise Refused(f"{path}: {prefix} is {kind} in the base")


def read_fix_input(data, want_id):
    """Validate the fix record Cloud serves to CI."""
    try:
        fix = json.loads(data)
    except ValueError:
        raise Refused("Cloud's fix record is not JSON") from None
    if not isinstance(fix, dict):
        raise Refused("Cloud's fix record is not an object")
    fix_id, base_tag, base_commit, patch = (fix.get(k) for k in ("id", "base_tag", "base_commit", "patch"))
    if not isinstance(fix_id, str) or not FIX_ID.fullmatch(fix_id):
        raise Refused("invalid fix id")
    if fix_id != want_id:
        raise Refused("Cloud answered for another fix")
    if not isinstance(base_tag, str) or not RELEASE_TAG.fullmatch(base_tag):
        raise Refused("base is not a published release tag")
    if not isinstance(base_commit, str) or not COMMIT.fullmatch(base_commit):
        raise Refused("invalid base commit")
    if not isinstance(patch, str):
        raise Refused("no patch")
    return {"id": fix_id, "base_tag": base_tag, "base_commit": base_commit,
            "tag": f"{base_tag}-fix.{fix_id}"}, patch.encode("utf-8")


def tail(text, limit=MAX_TAIL_BYTES):
    data = text.encode("utf-8", "replace")
    if len(data) <= limit:
        return text
    return data[-limit:].decode("utf-8", "ignore")


def summarize_tests(logs):
    log = "\n".join(logs)
    failed_tests = re.findall(r"^\s*--- FAIL: (\S+)", log, re.M)
    return {
        "go_packages_ok": len(re.findall(r"^ok\s", log, re.M)),
        "go_packages_failed": len(re.findall(r"^FAIL\s+\S", log, re.M)),
        "failed_tests": failed_tests[:MAX_FAILED_TESTS],
        "web_tests_passed": sum(int(n) for n in re.findall(r"^ℹ pass (\d+)", log, re.M)),
        "web_tests_failed": sum(int(n) for n in re.findall(r"^ℹ fail (\d+)", log, re.M)),
    }


def summarize(stages_dir, expected):
    """Build one job's bounded result from its stage logs.

    stages.tsv lists one 'name<TAB>exit<TAB>seconds' line per stage."""
    stages_dir = Path(stages_dir)
    stages, logs = [], {}
    failed_log = ""
    table = stages_dir / "stages.tsv"
    lines = table.read_text().splitlines() if table.exists() else []
    for line in lines[:MAX_STAGES]:
        parts = line.split("\t")
        if len(parts) != 3 or not STAGE_NAME.fullmatch(parts[0]):
            continue
        name, code, seconds = parts
        passed = code == "0"
        stages.append({"name": name, "passed": passed,
                       "seconds": int(seconds) if seconds.isdigit() else 0})
        log_path = stages_dir / f"{name}.log"
        logs[name] = log_path.read_text(errors="replace") if log_path.exists() else ""
        if not passed and not failed_log:
            failed_log = logs[name]
    # A job cut short records fewer stages: that is no pass.
    passed = [stage["name"] for stage in stages if stage["passed"]] == list(expected)
    if not passed and not failed_log and stages:
        failed_log = "the job stopped after " + stages[-1]["name"]
    tests = summarize_tests([logs[n] for n in ("go-test", "web-test") if n in logs])
    return {"passed": passed, "stages": stages, "tests": tests,
            "log_tail": tail(failed_log) if not passed else ""}


def sha256_file(path):
    hasher = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1 << 20), b""):
            hasher.update(block)
    return hasher.hexdigest()


def verify_archive(path, tag, arch, schema, base_bytes):
    size = path.stat().st_size
    limit = min(MAX_ARCHIVE_BYTES, ARCHIVE_GROWTH * base_bytes)
    if size == 0 or size > limit:
        raise Refused(f"{path.name} is {size} bytes; the limit is {limit}, twice the base release's archive")
    digest = sha256_file(path)
    checksum = path.with_name(path.name + ".sha256")
    if not checksum.exists() or checksum.read_text() != f"{digest}  {path.name}\n":
        raise Refused(f"{checksum.name} does not match the archive")
    with tarfile.open(path, "r:gz") as archive:
        version_info = None
        for member in archive:
            name = member.name
            if name.startswith("/") or ".." in name.split("/") or not (member.isfile() or member.isdir()):
                raise Refused(f"{path.name} holds an unsafe entry")
            if name == "release-version.json":
                version_info = member
        if version_info is None or version_info.size > 4096:
            raise Refused(f"{path.name} has no release-version.json")
        version = json.loads(archive.extractfile(version_info).read())
    if version != {"version": tag, "arch": arch, "state_schema": schema}:
        raise Refused(f"{path.name} names {version}, not {tag}/{arch} with state schema {schema}")
    return {"sha256": digest, "bytes": size}


def verify_build(directory, tag, schema, base_bytes):
    directory = Path(directory)
    if set(base_bytes) != set(ARCHES) or not all(isinstance(n, int) and n > 0 for n in base_bytes.values()):
        raise Refused("the base release's archive sizes are unknown")
    out = {arch: verify_archive(directory / f"ftw-linux-{arch}.tar.gz", tag, arch, schema, base_bytes[arch])
           for arch in ARCHES}
    return {"sha256": {a: out[a]["sha256"] for a in ARCHES}, "bytes": {a: out[a]["bytes"] for a in ARCHES}}


def bounded_job(job, expected):
    """Keep only expected fields of an untrusted job result."""
    if not isinstance(job, dict):
        return {"passed": False, "stages": [], "tests": {}, "log_tail": ""}
    stages = []
    raw_stages = job.get("stages") if isinstance(job.get("stages"), list) else []
    for stage in raw_stages[:MAX_STAGES]:
        if isinstance(stage, dict) and isinstance(stage.get("name"), str) and STAGE_NAME.fullmatch(stage["name"]):
            seconds = stage.get("seconds")
            stages.append({"name": stage["name"], "passed": stage.get("passed") is True,
                           "seconds": seconds if isinstance(seconds, int) and not isinstance(seconds, bool)
                           and 0 <= seconds < 86400 else 0})
    tests = {}
    raw_tests = job.get("tests") if isinstance(job.get("tests"), dict) else {}
    for key in ("go_packages_ok", "go_packages_failed", "web_tests_passed", "web_tests_failed"):
        value = raw_tests.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 1_000_000:
            tests[key] = value
    failed = raw_tests.get("failed_tests") if isinstance(raw_tests.get("failed_tests"), list) else []
    tests["failed_tests"] = [name[:200] for name in failed[:MAX_FAILED_TESTS] if isinstance(name, str)]
    log_tail = job.get("log_tail") if isinstance(job.get("log_tail"), str) else ""
    passed = job.get("passed") is True and [s["name"] for s in stages if s["passed"]] == list(expected)
    return {"passed": passed, "stages": stages, "tests": tests, "log_tail": tail(log_tail)}


def report(fix, fetch_error, build, build_result, test, test_result, published, run_url):
    """The result CI posts to Cloud. state is one of refused, failed, published.

    build and test come from job artifacts and are only data; build_result,
    test_result and published come from the workflow's own job results."""
    result = {"run_url": run_url, "state": "failed"}
    if fix:
        result.update({"tag": fix["tag"], "base_tag": fix["base_tag"], "base_commit": fix["base_commit"]})
    if fetch_error or not fix:
        result.update({"state": "refused", "error": (fetch_error or "CI could not fetch or check the fix")[:1000]})
        return result
    build = bounded_job(build, BUILD_STAGES)
    test = bounded_job(test, TEST_STAGES)
    result.update({"stages": (build["stages"] + [s for s in test["stages"] if s["name"] != "apply"])[:MAX_STAGES],
                   "tests": test["tests"],
                   "log_tail": build["log_tail"] if build_result != "success" else test["log_tail"]})
    sha = published.get("sha256") if isinstance(published, dict) else None
    if isinstance(sha, dict) and all(isinstance(sha.get(a), str) and DIGEST.fullmatch(sha[a]) for a in ARCHES):
        fix_commit = str(published.get("fix_commit", ""))
        result.update({"state": "published", "sha256": {a: sha[a] for a in ARCHES},
                       "release_url": str(published.get("release_url", ""))[:300],
                       "fix_commit": fix_commit if COMMIT.fullmatch(fix_commit) else ""})
    elif build_result != "success":
        result["error"] = "the patch did not apply or build"
    elif test_result != "success":
        result["error"] = "Core's tests failed with the patch"
    elif isinstance(published, dict) and isinstance(published.get("error"), str):
        result["error"] = published["error"][:1000]
    else:
        result["error"] = "the build passed but did not publish"
    return result


def read_json(path):
    """A job's JSON file, or None. The test job ran patched code, so its
    file may be huge or deeply nested; neither stops the report."""
    if not path:
        return None
    try:
        with open(path, "rb") as f:
            data = f.read(MAX_JSON_BYTES + 1)
        if len(data) > MAX_JSON_BYTES:
            return None
        return json.loads(data)
    except (OSError, ValueError, RecursionError):
        return None


def base_sizes(values):
    sizes = {}
    for value in values or []:
        arch, _, size = value.partition("=")
        if arch not in ARCHES or not re.fullmatch(r"[1-9][0-9]{0,11}", size):
            raise Refused(f"invalid base archive size {value!r}")
        sizes[arch] = int(size)
    return sizes


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("input")
    p.add_argument("fix_json")
    p.add_argument("out_dir")
    p.add_argument("--id", required=True)
    p = sub.add_parser("check-tree")
    p.add_argument("tree")
    p.add_argument("fix_json")
    p = sub.add_parser("check-patch")
    p.add_argument("patch")
    p = sub.add_parser("summarize")
    p.add_argument("stages_dir")
    p.add_argument("out")
    p.add_argument("--stages", choices=("build", "test"), required=True)
    p = sub.add_parser("verify-build")
    p.add_argument("dir")
    p.add_argument("tag")
    p.add_argument("schema", type=int)
    p.add_argument("--base-bytes", action="append", required=True)
    p = sub.add_parser("report")
    p.add_argument("--fix")
    p.add_argument("--fetch-error", default="")
    p.add_argument("--build")
    p.add_argument("--build-result", default="")
    p.add_argument("--test")
    p.add_argument("--test-result", default="")
    p.add_argument("--published")
    p.add_argument("--run-url", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "input":
            fix, patch = read_fix_input(Path(args.fix_json).read_bytes(), args.id)
            files, paths = check_patch(patch)
            record = {**fix, "files": files, "paths": paths}
            out = Path(args.out_dir)
            out.mkdir(parents=True, exist_ok=True)
            (out / "fix.patch").write_bytes(patch)
            (out / "fix.json").write_text(json.dumps(record, indent=2) + "\n")
            print(json.dumps(record))
        elif args.command == "check-tree":
            record = json.loads(Path(args.fix_json).read_text())
            check_tree(Path(args.tree).read_bytes(), record["paths"])
        elif args.command == "check-patch":
            files, _ = check_patch(Path(args.patch).read_bytes())
            print(json.dumps({"files": files}))
        elif args.command == "summarize":
            expected = BUILD_STAGES if args.stages == "build" else TEST_STAGES
            Path(args.out).write_text(json.dumps(summarize(args.stages_dir, expected), indent=2) + "\n")
        elif args.command == "verify-build":
            print(json.dumps(verify_build(args.dir, args.tag, args.schema, base_sizes(args.base_bytes))))
        elif args.command == "report":
            print(json.dumps(report(read_json(args.fix), args.fetch_error, read_json(args.build), args.build_result,
                                    read_json(args.test), args.test_result, read_json(args.published), args.run_url)))
    except Refused as refused:
        print(f"refused: {refused}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
