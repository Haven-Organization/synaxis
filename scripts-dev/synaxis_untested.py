#!/usr/bin/env python
#
# List the lines Synaxis adds to stock Synapse that no test runs.
#
# Usage: scripts-dev/synaxis_untested.py <coverage.json> [--summary]
#        scripts-dev/synaxis_untested.py <coverage.json> --baseline <file> [--update]
#
# The coverage file comes from running the Synaxis tests under coverage (see
# scripts-dev/synaxis-check.sh --coverage). The lines compared are those
# added or changed relative to the upstream release in .synaxis/UPSTREAM_BASE,
# so after an upstream merge this shows any Synaxis code the tests no longer
# reach. Lines that are not code (comments, docstrings, blank lines) are never
# listed. See SYNAXIS.md, "Tests for the Synaxis changes".
#
# With --baseline, only lines missing from the baseline file are listed, and
# the exit code is 1 if there are any. Lines are matched by file and text, not
# number, so code moving around does not count as new. --update rewrites the
# baseline with the current list instead.

import json
import re
import subprocess
import sys
from collections import defaultdict


def added_lines(base: str) -> dict[str, set[int]]:
    """Line numbers, per file under synapse/, added or changed since `base`."""
    diff = subprocess.run(
        ["git", "diff", "-U0", base, "--", "synapse/*.py"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    lines: dict[str, set[int]] = defaultdict(set)
    path = None
    for line in diff.splitlines():
        if line.startswith("+++ "):
            path = None if line == "+++ /dev/null" else line[len("+++ b/") :]
        elif line.startswith("@@") and path is not None:
            m = re.match(r"@@ -\S+ \+(\d+)(?:,(\d+))? @@", line)
            assert m is not None
            start, count = int(m.group(1)), int(m.group(2) or "1")
            lines[path].update(range(start, start + count))
    return lines


def untested(files: dict, base: str) -> list[str]:
    """`path: line text` of every untested Synaxis line, sorted."""
    result = []
    for path, added in sorted(added_lines(base).items()):
        report = files.get(path)
        if report is None:
            result.append(f"{path}: <not imported by any Synaxis test>")
            continue
        with open(path) as src:
            text = src.read().splitlines()
        for n in sorted(added & set(report["missing_lines"])):
            result.append(f"{path}: {text[n - 1].strip()}")
    return result


def compare_with_baseline(files: dict, base: str, path: str, update: bool) -> int:
    current = untested(files, base)
    if update:
        with open(path, "w") as f:
            f.write(
                "# Synaxis lines no Synaxis test runs, accepted as such (SYNAXIS.md,\n"
                '# "Tests for the Synaxis changes"). Written by\n'
                "# scripts-dev/synaxis-check.sh --coverage --update-baseline.\n"
            )
            f.writelines(line + "\n" for line in current)
        print(f"Wrote {len(current)} lines to {path}")
        return 0
    with open(path) as f:
        accepted = {line.rstrip("\n") for line in f if not line.startswith("#")}
    new = [line for line in current if line not in accepted]
    gone = sorted(accepted - set(current))
    if gone:
        print(f"Now tested or removed since the baseline ({len(gone)}):")
        for line in gone:
            print(f"    {line}")
    if new:
        print(f"Untested Synaxis lines not in the baseline ({len(new)}):")
        for line in new:
            print(f"    {line}")
        return 1
    print(f"No untested Synaxis lines beyond the {len(accepted)} in the baseline.")
    return 0


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__ or "usage: synaxis_untested.py <coverage.json>", file=sys.stderr)
        return 2
    args = sys.argv[2:]
    summary = "--summary" in args
    baseline_path = args[args.index("--baseline") + 1] if "--baseline" in args else None
    update = "--update" in args

    with open(".synaxis/UPSTREAM_BASE") as f:
        base = re.search(r"^commit: (\S+)", f.read(), re.M)
    assert base is not None, "no commit in .synaxis/UPSTREAM_BASE"

    with open(sys.argv[1]) as f:
        files = json.load(f)["files"]

    if baseline_path is not None:
        return compare_with_baseline(files, base.group(1), baseline_path, update)

    total_added = total_missing = 0
    for path, added in sorted(added_lines(base.group(1)).items()):
        report = files.get(path)
        if report is None:
            # Never imported by the tests at all: every executable line is
            # unknown to coverage, so name the file.
            print(f"{path}: not imported by any Synaxis test")
            continue
        executable = set(report["executed_lines"]) | set(report["missing_lines"])
        ours = added & executable
        missing = sorted(added & set(report["missing_lines"]))
        total_added += len(ours)
        total_missing += len(missing)
        if not missing:
            continue
        if summary:
            print(f"{path}: {len(missing)} of {len(ours)} lines untested")
            continue
        with open(path) as src:
            text = src.read().splitlines()
        print(f"== {path} ({len(missing)} of {len(ours)} lines untested)")
        for n in missing:
            print(f"{n:6}: {text[n - 1]}")

    print(
        f"\nSynaxis code lines: {total_added}, run by the tests: "
        f"{total_added - total_missing}, not run: {total_missing}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
