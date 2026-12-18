#!/usr/bin/env python3
"""Collect eco-gotests artifacts.

Handles local operations:
  - Publish one Ginkgo suite JUnit XML per suite into the shared report
    directory (testsuite names renamed to the suite name). That single
    directory is both the rpu input and the JUnit verification input
  - Zip k8sreporter artifacts (excluding XML files). Every exact
    oran-must-gather.tar is sanitized before it enters the zip: the tar is
    unpacked into a private temporary directory, obfuscated with the pinned
    must-gather-clean binary (provisioned next to the suite report directory)
    and repacked under the same zip member name. Source files are never
    modified and no raw tar is ever published; a tar that cannot be cleaned
    is omitted with a generic warning while collection continues
  - Stage junit_eco_gotests_<suite>/ dirs (report XMLs, the renamed suite copy
    and the k8sreporter zip) for the caller to fetch via SCP

Suites are eco-gotests test runs (e.g. the O-RAN runs oran-pre-provision and
oran-provision, or PTP suites like containernshide); each suite's artifacts
are read from <eco-gotest-dir-prefix><suite>/report (default:
/tmp/eco_gotests_<suite>/report).

Source report files are never modified; renames are applied to the copies
written to the output directories.

File transfers to CI artifact_dir are handled by the caller (commands.sh) via SCP.

Collection is best-effort: a failure while processing one suite is logged
and does not stop the remaining suites, but the script exits non-zero at
the end.

Usage:
    python3 collect-eco-gotests-artifacts.py \
        --suites "oran-pre-provision oran-provision" \
        --junit-dir /tmp/eco_gotests_junit \
        --k8s-reporter-dir /tmp/k8sreporter-5.0.1
"""

from argparse import ArgumentParser, Namespace
from contextlib import ExitStack
from glob import glob
from logging import INFO, basicConfig, error, exception, info, warning
from os import makedirs, remove, walk
from os.path import basename, dirname, isdir, isfile, join, relpath
from posixpath import normpath
from re import sub
from shutil import copy2, copyfileobj, rmtree
from subprocess import DEVNULL, run
from sys import exit, stdout
from tarfile import open as tar_open
from tempfile import TemporaryDirectory
from typing import Optional
from zipfile import ZIP_DEFLATED, ZipFile

basicConfig(
    level=INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    stream=stdout,
)

# Exact artifact name produced by the eco-gotests O-RAN must-gather dump.
MUST_GATHER_TAR_NAME = "oran-must-gather.tar"
# Provisioned by the caller next to each suite's report directory; the
# collector only consumes it.
MUST_GATHER_CLEAN_BINARY = "must-gather-clean"
# Generous cap: large hub must-gathers take minutes, not hours, to clean.
MUST_GATHER_CLEAN_TIMEOUT = 1800
# Explicit must-gather-clean policy (v0.0.5 schema): consistent IP/MAC
# obfuscation on file paths and contents, static redaction of O2IMS
# byapikey tokens, Kubernetes Secrets omitted entirely.
MUST_GATHER_CLEAN_POLICY = """\
config:
  obfuscate:
    - type: IP
      replacementType: Consistent
      target: All
    - type: MAC
      replacementType: Consistent
      target: All
    - type: Regex
      target: FileContents
      regex: "byapikey/[A-Za-z0-9._~-]+"
  omit:
    - type: Kubernetes
      kubernetesResource:
        kind: "Secret"
"""


def write_xml_with_renamed_testsuites(src: str, dst: str, suite: str) -> None:
    """Copy an XML file to dst, renaming testsuite attributes to the suite name."""
    with open(src, encoding="utf-8", newline="") as f:
        content = f.read()
    content = sub(r'(testsuites?) name="[^"]*"', rf'\1 name="{suite}"', content)
    with open(dst, "w", encoding="utf-8", newline="") as f:
        f.write(content)
    info("Copied %s → %s", src, dst)


def _safe_member_name(name: str) -> Optional[str]:
    """Normalize a tar member name for extraction, or None when unsafe.

    Member names are archive-controlled: absolute paths, parent
    references, NUL bytes and backslashes are rejected so extraction can
    never write outside the destination directory.
    """
    if not name or "\x00" in name or "\\" in name or name.startswith("/"):
        return None
    normalized = normpath(name)
    if normalized == ".." or normalized.startswith("../"):
        return None
    return normalized


def _safe_extract_tar(tar_path: str, dest_dir: str) -> int:
    """Extract regular files and directories from tar_path into dest_dir.

    Symlinks, hardlinks, special files and unsafe names are omitted:
    must-gather content is plain files, and must-gather-clean would keep
    unredacted symlink targets. Regular file content is preserved
    byte-for-byte. Returns the number of omitted entries; raises on a
    malformed or unreadable archive.
    """
    omitted = 0
    with tar_open(tar_path) as tf:
        for member in tf:
            name = _safe_member_name(member.name)
            if name is None:
                omitted += 1
                continue
            if name == ".":
                # The archive root itself; nothing to create.
                if not member.isdir():
                    omitted += 1
                continue
            if not (member.isdir() or member.isreg()):
                omitted += 1
                continue
            target = join(dest_dir, name)
            if member.isdir():
                makedirs(target, exist_ok=True)
                continue
            source = tf.extractfile(member)
            if source is None:
                omitted += 1
                continue
            makedirs(dirname(target), exist_ok=True)
            with source, open(target, "wb") as destination:
                copyfileobj(source, destination)
    return omitted


def _run_must_gather_cleaner(
    cleaner_path: str, work_dir: str, extracted_dir: str
) -> None:
    """Run the pinned must-gather-clean binary over the extracted tree.

    The confidential report.yaml the binary writes (it maps originals to
    their replacements) is kept inside the private work_dir via -r, and
    all streams are silenced for the same reason. Raises on non-zero
    exit, timeout or missing cleaned output.
    """
    policy_path = join(work_dir, "must-gather-clean-policy.yaml")
    with open(policy_path, "w", encoding="utf-8") as f:
        f.write(MUST_GATHER_CLEAN_POLICY)
    cleaned_dir = join(work_dir, "cleaned")
    run(
        [cleaner_path, "-c", policy_path, "-i", extracted_dir,
         "-o", cleaned_dir, "-r", join(work_dir, "report")],
        check=True,
        stdin=DEVNULL,
        stdout=DEVNULL,
        stderr=DEVNULL,
        timeout=MUST_GATHER_CLEAN_TIMEOUT,
    )
    if not isdir(cleaned_dir):
        raise RuntimeError("must-gather-clean produced no cleaned output")


def _repack_tar(source_dir: str, tar_path: str) -> None:
    """Pack the cleaned tree back into a plain tar at tar_path."""
    with tar_open(tar_path, "w") as tf:
        for root, _, filenames in walk(source_dir):
            for filename in filenames:
                file_path = join(root, filename)
                tf.add(file_path, arcname=relpath(file_path, source_dir))


def _close_scratch(stack: ExitStack, suite: str) -> None:
    """Close the private scratch stack; cleanup failures stay contained.

    The cleaner may leave unreadable files behind. A cleanup failure is
    warned about generically (never with the scratch path or the error
    text, and never failing the run); leftover files stay local to the
    host and are never published. Any exception the caller is already
    propagating passes through untouched.
    """
    try:
        stack.close()
    except Exception:
        warning(
            "Scratch cleanup for %s in suite %s failed; leftover files "
            "remain local only (details suppressed)",
            MUST_GATHER_TAR_NAME, suite,
        )


def add_sanitized_must_gather_tar(
    zf: ZipFile, tar_path: str, arcname: str, cleaner_path: str, suite: str
) -> bool:
    """Sanitize one must-gather tar and add the cleaned tar to zf.

    The tar is unpacked into a private temporary directory, cleaned by
    the pinned must-gather-clean binary and repacked under the original
    zip member name; the source tar is never modified. Sanitation fails
    closed: on any failure, including scratch allocation, the tar is
    omitted with a generic warning (no exception text or
    archive-controlled data is logged) and False is returned. Zip write
    errors are not contained and propagate to the caller.
    """
    if not isfile(cleaner_path):
        warning(
            "Omitting %s from suite %s: %s binary not found",
            MUST_GATHER_TAR_NAME, suite, MUST_GATHER_CLEAN_BINARY,
        )
        return False

    stack = ExitStack()
    try:
        try:
            work_dir = stack.enter_context(
                TemporaryDirectory(prefix="eco-gotests-mgc-")
            )
            extracted_dir = join(work_dir, "extracted")
            makedirs(extracted_dir)
            unsafe = _safe_extract_tar(tar_path, extracted_dir)
            if unsafe:
                warning(
                    "Omitted %d unsafe %s (symlink, special file or "
                    "traversal path) from %s in suite %s before cleaning",
                    unsafe, "entry" if unsafe == 1 else "entries",
                    MUST_GATHER_TAR_NAME, suite,
                )
            _run_must_gather_cleaner(cleaner_path, work_dir, extracted_dir)
            cleaned_tar = join(work_dir, MUST_GATHER_TAR_NAME)
            _repack_tar(join(work_dir, "cleaned"), cleaned_tar)
        except Exception:
            # Fail closed: never fall back to the raw tar, never echo the
            # failure (it can carry archive-controlled or confidential data).
            warning(
                "Omitting %s from suite %s: must-gather cleaning failed "
                "(details suppressed)",
                MUST_GATHER_TAR_NAME, suite,
            )
            return False
        # The cleaned tar is fully built before it enters the zip, so a
        # failed repack can never publish a partial tar.
        zf.write(cleaned_tar, arcname)
        info("Sanitized %s for suite %s", MUST_GATHER_TAR_NAME, suite)
        return True
    finally:
        _close_scratch(stack, suite)


def create_k8sreporter_zip(
    suite: str, report_dir: str, k8s_reporter_dir: str
) -> None:
    """Zip all k8sreporter artifacts for a suite, excluding XML files.

    Every exact oran-must-gather.tar is sanitized with the pinned
    must-gather-clean binary (provisioned next to the report directory)
    before it enters the zip; tars that cannot be cleaned are omitted,
    never included raw. The zip is only published when at least one file
    could be added.
    """
    files = [
        join(root, filename)
        for root, _, filenames in walk(report_dir)
        for filename in filenames
        if not filename.endswith(".xml")
    ]

    if not files:
        info("No k8sreporter files found for suite %s", suite)
        return

    zip_path = join(k8s_reporter_dir, f"{suite}_k8sreporter.zip")
    cleaner_path = join(dirname(report_dir), MUST_GATHER_CLEAN_BINARY)
    added = 0
    with ZipFile(zip_path, "w", ZIP_DEFLATED) as zf:
        for file_path in files:
            arcname = relpath(file_path, report_dir)
            if basename(file_path) == MUST_GATHER_TAR_NAME:
                if not add_sanitized_must_gather_tar(
                    zf, file_path, arcname, cleaner_path, suite
                ):
                    continue
            else:
                zf.write(file_path, arcname)
            added += 1

    if not added:
        # Only uncleanable must-gather tars were found; an empty zip would
        # misrepresent the collection as successful.
        remove(zip_path)
        warning("No publishable files for suite %s; removed empty %s",
                suite, basename(zip_path))
        return

    info("Created %s (%d files)", zip_path, added)


def prepare_report_files(
    suite: str, report_dir: str, report_out_dir: str
) -> None:
    """Publish the suite's Ginkgo JUnit report to the shared report directory.

    Only the raw Ginkgo JUnit report is written; the lossy Polarion
    report_testrun aggregate is never copied. One file per suite keeps rpu
    from counting the same specs twice.

    The destination is keyed by the suite name, not by the source basename.
    That matters for O-RAN, where the same eco-gotests feature runs several
    times with different label filters and every run writes an identically
    named ``oran_suite_test_junit.xml`` into its own report dir.
    """
    # Each suite produces a single *suite_test_junit.xml; take the first match.
    ginkgo_matches = glob(join(report_dir, "*suite_test_junit.xml"))
    if ginkgo_matches:
        write_xml_with_renamed_testsuites(
            ginkgo_matches[0],
            join(report_out_dir, f"{suite}_suite_test.xml"),
            suite,
        )


def stage_suite_artifacts(
    suite: str,
    report_dir: str,
    junit_dir: str,
    k8s_reporter_dir: str,
    artifacts_dir: str,
) -> None:
    """Stage junit_eco_gotests_<suite>/ for the caller to fetch via SCP.

    Holds every XML from the suite's report dir (original names), the renamed
    suite report published to the shared report directory and the k8sreporter
    zip.
    """
    suite_dir = join(artifacts_dir, f"junit_eco_gotests_{suite}")
    makedirs(suite_dir, exist_ok=True)

    for xml_path in glob(join(report_dir, "*.xml")):
        copy2(xml_path, join(suite_dir, basename(xml_path)))

    suite_report = join(junit_dir, f"{suite}_suite_test.xml")
    if isfile(suite_report):
        copy2(suite_report, join(suite_dir, basename(suite_report)))

    zip_path = join(k8s_reporter_dir, f"{suite}_k8sreporter.zip")
    if isfile(zip_path):
        copy2(zip_path, suite_dir)


def reset_directories(*paths: str) -> None:
    """Remove and recreate each directory."""
    for path in paths:
        rmtree(path, ignore_errors=True)
        makedirs(path, exist_ok=True)


def parse_arguments() -> Namespace:
    parser = ArgumentParser(
        description="Collect eco-gotests artifacts on the bastion"
    )
    parser.add_argument("--suites", required=True,
                        help="Space-separated, unique suite names; artifacts are read "
                             "from <prefix><suite>/report for each. The suite name keys "
                             "the published report, so repeated runs of the same "
                             "feature (e.g. O-RAN label filters) stay separate")
    parser.add_argument("--junit-dir", default="/tmp/eco_gotests_junit",
                        help="Unified JUnit directory on bastion")
    parser.add_argument("--k8s-reporter-dir", required=True,
                        help="Versioned k8sreporter directory (e.g. /tmp/k8sreporter-5.0.1)")
    parser.add_argument("--eco-gotest-dir-prefix", default="/tmp/eco_gotests_",
                        help="Bastion path prefix for suite directories")
    # Accepted for compatibility with older callers; the suite reports are
    # written to --junit-dir now.
    parser.add_argument("--report-portal-dir", "--report-polarion-dir",
                        dest="report_portal_dir", default=None,
                        help="Deprecated and ignored; suite reports go to --junit-dir")
    # Accepted for compatibility with older callers; Polarion reporting is gone.
    parser.add_argument("--report-junit-dir", default=None,
                        help="Deprecated and ignored; Polarion reporting was removed")
    parser.add_argument("--artifacts-dir", default="/tmp/eco_gotests_artifacts",
                        help="Bastion dir where junit_eco_gotests_<suite>/ dirs are staged "
                             "for the caller to fetch")
    return parser.parse_args()


def main() -> None:
    args = parse_arguments()
    if args.report_junit_dir is not None:
        warning(
            "--report-junit-dir=%s is deprecated and ignored; "
            "suite reports go to --junit-dir",
            args.report_junit_dir,
        )

    if args.report_portal_dir is not None:
        warning(
            "--report-portal-dir=%s is deprecated and ignored; "
            "suite reports go to --junit-dir",
            args.report_portal_dir,
        )

    suites = args.suites.split()
    duplicates = sorted({suite for suite in suites if suites.count(suite) > 1})
    if duplicates:
        error(
            "Duplicate suite names in --suites (%s); each run needs a unique "
            "name because all runs publish into the same report directory",
            ", ".join(duplicates),
        )
        exit(1)

    reset_directories(
        args.junit_dir,
        args.k8s_reporter_dir,
        args.artifacts_dir,
    )

    failed_suites = []
    for suite in suites:
        report_dir = join(f"{args.eco_gotest_dir_prefix}{suite}", "report")
        if not isdir(report_dir):
            info("No report directory for suite %s, skipping", suite)
            continue

        info("Processing suite: %s", suite)
        try:
            prepare_report_files(suite, report_dir, args.junit_dir)
            create_k8sreporter_zip(suite, report_dir, args.k8s_reporter_dir)
            stage_suite_artifacts(
                suite, report_dir, args.junit_dir, args.k8s_reporter_dir, args.artifacts_dir
            )
        except Exception:
            # Best-effort collection: keep processing the remaining suites,
            # then fail the run at the end so partial artifacts are kept.
            exception("Failed to collect artifacts for suite %s", suite)
            failed_suites.append(suite)

    if failed_suites:
        error("Artifact collection failed for suite(s): %s",
              ", ".join(failed_suites))
        exit(1)

    info("Done")


if __name__ == "__main__":
    main()
