#!/usr/bin/env python3
"""Bump grimmory-proxy version across VERSION, README.md, SECURITY.md, docs/openapi.json, and changelogs."""

import argparse
from datetime import date
import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parent.parent
_VERSION_RE = re.compile(r"^\d+\.\d+(?:\.\d+)?$")


def bump_release(version: str, release_date: str, dry_run: bool = False) -> dict[str, str]:
    ver = str(version or "").strip().lstrip("v")
    if not _VERSION_RE.match(ver):
        raise ValueError(f"Invalid SemVer version '{version}' (expected X.Y or X.Y.Z)")

    summary: dict[str, str] = {}

    def _write(path: Path, content: str, label: str) -> None:
        if not dry_run:
            path.write_text(content, encoding="utf-8")
        summary[label] = "would update" if dry_run else "updated"

    # 1. VERSION
    ver_file = ROOT / "VERSION"
    _write(ver_file, ver + "\n", "VERSION")

    # 2. README.md badge
    readme_file = ROOT / "README.md"
    if readme_file.exists():
        txt = readme_file.read_text(encoding="utf-8")
        new_txt = re.sub(
            r"badge/Version-v[0-9.]+-orange\.svg",
            f"badge/Version-v{ver}-orange.svg",
            txt,
        )
        _write(readme_file, new_txt, "README.md")

    # 3. SECURITY.md supported version table
    sec_file = ROOT / "SECURITY.md"
    if sec_file.exists():
        minor_series = ".".join(ver.split(".")[:2])
        sec_txt = sec_file.read_text(encoding="utf-8")
        new_sec = re.sub(
            r"\| [0-9.]+\.x\s*\| :white_check_mark:",
            f"| {minor_series}.x  | :white_check_mark:",
            sec_txt,
        )
        new_sec = re.sub(
            r"\| < [0-9.]+\s*\| :x:",
            f"| < {minor_series}  | :x:",
            new_sec,
        )
        _write(sec_file, new_sec, "SECURITY.md")

    # 4. docs/openapi.json info.version
    oa_file = ROOT / "docs" / "openapi.json"
    if oa_file.exists():
        oa = json.loads(oa_file.read_text(encoding="utf-8"))
        if isinstance(oa.get("info"), dict):
            oa["info"]["version"] = ver
            _write(oa_file, json.dumps(oa, indent=2), "docs/openapi.json")

    # 5. CHANGELOG.md + docs/changelog.md
    cl_file = ROOT / "CHANGELOG.md"
    if cl_file.exists():
        cl_txt = cl_file.read_text(encoding="utf-8")
        if f"## [{ver}]" not in cl_txt:
            m_unrel = re.search(r"## \[Unreleased\]\s*\n(.*?)(?=\n---\s*\n\n## \[)", cl_txt, re.S)
            if m_unrel:
                unrel_body = m_unrel.group(1).strip()
                replacement = (
                    f"## [Unreleased]\n\n---\n\n## [{ver}] - {release_date}\n\n{unrel_body}\n"
                    if unrel_body
                    else f"## [Unreleased]\n\n---\n\n## [{ver}] - {release_date}\n"
                )
                cl_txt = cl_txt[: m_unrel.start()] + replacement + cl_txt[m_unrel.end() :]
            # Update [Unreleased] compare link & insert [ver] release link
            repo_url = "https://github.com/Saetron/grimmory-proxy"
            cl_txt = re.sub(
                r"^\[Unreleased\]:\s*https://github\.com/[^/]+/[^/]+/compare/v[^.]*(?:\.[^.]*)*\.\.\.HEAD$",
                f"[Unreleased]: {repo_url}/compare/v{ver}...HEAD\n[{ver}]: {repo_url}/releases/tag/v{ver}",
                cl_txt,
                count=1,
                flags=re.M,
            )
            _write(cl_file, cl_txt, "CHANGELOG.md")
            _write(ROOT / "docs" / "changelog.md", cl_txt, "docs/changelog.md")
        else:
            summary["CHANGELOG.md"] = f"already contains ## [{ver}]"
            docs_cl = ROOT / "docs" / "changelog.md"
            if docs_cl.read_text(encoding="utf-8") != cl_txt:
                _write(docs_cl, cl_txt, "docs/changelog.md")
            else:
                summary["docs/changelog.md"] = "already in sync"

    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Bump grimmory-proxy release version consistently.")
    parser.add_argument("version", help="Target version (e.g. 1.14.11 or 1.15.0)")
    parser.add_argument("--date", default=date.today().isoformat(), help="Release date YYYY-MM-DD")
    parser.add_argument("--dry-run", action="store_true", help="Validate and report without writing files")
    args = parser.parse_args(argv)

    try:
        res = bump_release(args.version, args.date, dry_run=args.dry_run)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    mode = "DRY RUN" if args.dry_run else "RELEASE BUMP"
    print(f"[{mode}] v{args.version.lstrip('v')} ({args.date})")
    for k, v in res.items():
        print(f"  - {k}: {v}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
