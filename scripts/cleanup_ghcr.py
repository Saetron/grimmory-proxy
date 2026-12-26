#!/usr/bin/env python3
"""Safely prune old and orphaned GHCR container package versions.

Designed for multi-arch OCI image indexes and BuildKit attestation manifests:
kept tagged versions are inspected via the GHCR OCI Registry v2 API so any
referenced untagged child manifests are preserved. If manifest inspection fails
for any kept version while untagged deletion is enabled, untagged deletions are
skipped as a fail-safe.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
from pathlib import Path
import sys
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

GITHUB_API_VERSION = "2022-11-28"
MANIFEST_ACCEPT = ", ".join(
    [
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    ]
)


def _api_owner_segment(owner_type: str) -> str:
    return "orgs" if owner_type == "org" else "users"


def _package_settings_url(owner: str, package: str, owner_type: str) -> str:
    seg = "orgs" if owner_type == "org" else "users"
    return f"https://github.com/{seg}/{owner}/packages/container/{package}/settings"


def _version_tags(version: dict[str, Any]) -> list[str]:
    meta = version.get("metadata") or {}
    container = meta.get("container") or {}
    tags = container.get("tags") or []
    return [str(t) for t in tags if t]


def _sort_key(version: dict[str, Any]) -> tuple[str, int]:
    ts = str(version.get("updated_at") or version.get("created_at") or "")
    try:
        vid = int(version.get("id") or 0)
    except (TypeError, ValueError):
        vid = 0
    return (ts, vid)


def _short_digest(digest: str) -> str:
    if digest.startswith("sha256:") and len(digest) > 19:
        return digest[:19]
    return digest


def _format_entry(version: dict[str, Any], reason: str) -> dict[str, Any]:
    return {
        "id": version.get("id"),
        "name": str(version.get("name") or ""),
        "tags": _version_tags(version),
        "updated_at": str(version.get("updated_at") or version.get("created_at") or ""),
        "reason": reason,
    }


def list_package_versions(
    owner: str,
    package: str,
    token: str,
    owner_type: str = "user",
) -> list[dict[str, Any]]:
    """Fetch all container package versions via the GitHub REST API."""
    seg = _api_owner_segment(owner_type)
    encoded_pkg = quote(package, safe="")
    versions: list[dict[str, Any]] = []
    page = 1

    while True:
        url = (
            f"https://api.github.com/{seg}/{owner}/packages/container/"
            f"{encoded_pkg}/versions?per_page=100&page={page}"
        )
        req = Request(
            url,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token}",
                "X-GitHub-Api-Version": GITHUB_API_VERSION,
                "User-Agent": "grimmory-proxy-ghcr-cleanup",
            },
            method="GET",
        )
        try:
            with urlopen(req, timeout=30) as resp:
                batch = json.loads(resp.read().decode("utf-8"))
        except HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace").strip()
            if exc.code == 403:
                settings_url = _package_settings_url(owner, package, owner_type)
                raise RuntimeError(
                    f"HTTP 403 listing package versions for {owner}/{package}. "
                    f"Ensure this repository has Admin access under Manage Actions access at "
                    f"{settings_url} (or use a token with read:packages/delete:packages). "
                    f"Details: {body}"
                ) from exc
            raise RuntimeError(
                f"HTTP {exc.code} listing package versions for {owner}/{package}: {body}"
            ) from exc
        except URLError as exc:
            raise RuntimeError(f"Network error listing package versions: {exc}") from exc

        if not isinstance(batch, list):
            raise RuntimeError(f"Unexpected package versions response: {batch!r}")

        versions.extend(batch)
        if len(batch) < 100:
            break
        page += 1

    return versions


def delete_package_version(
    owner: str,
    package: str,
    version_id: int | str,
    token: str,
    owner_type: str = "user",
) -> tuple[bool, int, str]:
    """Delete a single container package version by numeric ID."""
    seg = _api_owner_segment(owner_type)
    encoded_pkg = quote(package, safe="")
    url = (
        f"https://api.github.com/{seg}/{owner}/packages/container/"
        f"{encoded_pkg}/versions/{version_id}"
    )
    req = Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": GITHUB_API_VERSION,
            "User-Agent": "grimmory-proxy-ghcr-cleanup",
        },
        method="DELETE",
    )
    try:
        with urlopen(req, timeout=30) as resp:
            return (200 <= resp.status < 300, resp.status, "")
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace").strip()
        if exc.code == 403:
            settings_url = _package_settings_url(owner, package, owner_type)
            body = (
                f"{body} (verify Admin role under Manage Actions access at {settings_url})"
            )
        return (False, exc.code, body)
    except URLError as exc:
        return (False, 0, str(exc))


def get_ghcr_registry_token(owner: str, package: str, token: str) -> str:
    """Exchange a GitHub token for a GHCR pull bearer token."""
    repo = f"{owner.lower()}/{package.lower()}"
    url = f"https://ghcr.io/token?scope=repository:{quote(repo, safe='/')}:pull&service=ghcr.io"
    basic = base64.b64encode(f"{owner}:{token}".encode("utf-8")).decode("ascii")
    req = Request(
        url,
        headers={
            "Authorization": f"Basic {basic}",
            "User-Agent": "grimmory-proxy-ghcr-cleanup",
        },
        method="GET",
    )
    try:
        with urlopen(req, timeout=30) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"HTTP {exc.code} obtaining GHCR registry token: {body}") from exc
    except URLError as exc:
        raise RuntimeError(f"Network error obtaining GHCR registry token: {exc}") from exc

    reg_token = payload.get("token")
    if not reg_token:
        raise RuntimeError("GHCR token response did not include a 'token' field")
    return str(reg_token)


def fetch_referenced_child_digests(
    owner: str,
    package: str,
    digest: str,
    registry_token: str,
    visited: set[str] | None = None,
) -> set[str]:
    """Recursively collect child manifest digests referenced by an OCI index/list."""
    if visited is None:
        visited = set()
    if not digest or digest in visited:
        return set()
    visited.add(digest)

    repo = f"{owner.lower()}/{package.lower()}"
    url = f"https://ghcr.io/v2/{repo}/manifests/{quote(digest, safe=':')}"
    req = Request(
        url,
        headers={
            "Authorization": f"Bearer {registry_token}",
            "Accept": MANIFEST_ACCEPT,
            "User-Agent": "grimmory-proxy-ghcr-cleanup",
        },
        method="GET",
    )
    try:
        with urlopen(req, timeout=30) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"HTTP {exc.code} fetching manifest {digest}: {body}") from exc
    except URLError as exc:
        raise RuntimeError(f"Network error fetching manifest {digest}: {exc}") from exc

    refs: set[str] = set()
    manifests = payload.get("manifests")
    if isinstance(manifests, list):
        for entry in manifests:
            if not isinstance(entry, dict):
                continue
            child_digest = str(entry.get("digest") or "")
            if not child_digest:
                continue
            refs.add(child_digest)
            refs.update(
                fetch_referenced_child_digests(
                    owner, package, child_digest, registry_token, visited=visited
                )
            )
    return refs


def plan_cleanup(
    versions: list[dict[str, Any]],
    keep_tags: int = 5,
    pinned_tags: tuple[str, ...] = ("latest",),
    delete_untagged: bool = True,
    protected_digests: set[str] | None = None,
    untagged_inspection_failed: bool = False,
) -> dict[str, list[dict[str, Any]]]:
    """Compute which GHCR package versions to keep vs. delete.

    Pinned tags (default: ``latest``) are always kept. In addition, the newest
    ``keep_tags`` tagged versions that carry at least one non-pinned tag are
    kept. If a pinned tag is co-tagged on one of the newest releases, that
    version counts toward ``keep_tags`` (e.g. ``1.14.10/latest`` + next 4).
    If a pinned tag lives on its own digest, it is kept alongside the newest
    ``keep_tags`` release versions.

    Deletions are ordered with tagged versions first and orphaned untagged
    manifests second.
    """
    if keep_tags < 0:
        raise ValueError("keep_tags must be >= 0")

    pinned = {t.strip() for t in pinned_tags if t and t.strip()}
    protected = set(protected_digests or set())

    tagged = [v for v in versions if _version_tags(v)]
    untagged = [v for v in versions if not _version_tags(v)]

    tagged.sort(key=_sort_key, reverse=True)
    untagged.sort(key=_sort_key, reverse=True)

    keep_entries: list[dict[str, Any]] = []
    delete_tagged: list[dict[str, Any]] = []
    delete_untagged_entries: list[dict[str, Any]] = []

    release_kept_count = 0
    for version in tagged:
        tags = _version_tags(version)
        has_pinned = any(t in pinned for t in tags)
        has_non_pinned = any(t not in pinned for t in tags)

        if has_pinned:
            reason = "pinned tag"
            if has_non_pinned:
                release_kept_count += 1
            keep_entries.append(_format_entry(version, reason))
        elif has_non_pinned and release_kept_count < keep_tags:
            release_kept_count += 1
            keep_entries.append(
                _format_entry(version, f"recent tagged release ({release_kept_count}/{keep_tags})")
            )
        else:
            delete_tagged.append(_format_entry(version, "older tagged release"))

    for version in untagged:
        digest = str(version.get("name") or "")
        if digest and digest in protected:
            keep_entries.append(_format_entry(version, "referenced by kept tag"))
        elif not delete_untagged:
            keep_entries.append(_format_entry(version, "untagged deletion disabled"))
        elif untagged_inspection_failed:
            keep_entries.append(_format_entry(version, "skipped: manifest inspection failed"))
        else:
            delete_untagged_entries.append(_format_entry(version, "orphaned untagged"))

    return {
        "keep": keep_entries,
        "delete": delete_tagged + delete_untagged_entries,
    }


def _render_report(
    owner: str,
    package: str,
    plan: dict[str, list[dict[str, Any]]],
    dry_run: bool,
    untagged_inspection_failed: bool,
    deletion_results: list[tuple[dict[str, Any], bool, int, str]] | None = None,
) -> tuple[str, str]:
    kept = plan["keep"]
    to_delete = plan["delete"]
    delete_tagged_count = sum(1 for item in to_delete if item["tags"])
    delete_untagged_count = sum(1 for item in to_delete if not item["tags"])
    protected_count = sum(1 for item in kept if item["reason"] == "referenced by kept tag")
    mode_label = "DRY RUN" if dry_run else "LIVE RUN"

    lines = [
        f"GHCR Cleanup ({mode_label}) for ghcr.io/{owner.lower()}/{package.lower()}",
        f"Keep: {len(kept)} (including {protected_count} referenced untagged child manifest(s))",
        f"Delete: {len(to_delete)} ({delete_tagged_count} tagged, {delete_untagged_count} orphaned untagged)",
    ]
    if untagged_inspection_failed:
        lines.append(
            "WARNING: Manifest inspection failed for one or more kept versions; "
            "untagged manifest deletions were skipped as a fail-safe."
        )

    lines.append("\nKept versions:")
    if not kept:
        lines.append("  (none)")
    for item in kept:
        tag_str = ", ".join(item["tags"]) if item["tags"] else "<untagged>"
        lines.append(
            f"  KEEP id={item['id']} {_short_digest(item['name'])} "
            f"tags=[{tag_str}] updated={item['updated_at']} reason={item['reason']}"
        )

    action_word = "Would delete" if dry_run else "Planned deletions"
    lines.append(f"\n{action_word}:")
    if not to_delete:
        lines.append("  (none)")
    for item in to_delete:
        tag_str = ", ".join(item["tags"]) if item["tags"] else "<untagged>"
        prefix = "WOULD_DELETE" if dry_run else "DELETE"
        lines.append(
            f"  {prefix} id={item['id']} {_short_digest(item['name'])} "
            f"tags=[{tag_str}] updated={item['updated_at']} reason={item['reason']}"
        )

    md_lines = [
        f"## GHCR Cleanup ({mode_label}) — `ghcr.io/{owner.lower()}/{package.lower()}`",
        "",
        f"- **Kept:** {len(kept)} ({protected_count} referenced child manifest(s))",
        f"- **{'Would delete' if dry_run else 'Deleted/Attempted'}:** {len(to_delete)} "
        f"({delete_tagged_count} tagged, {delete_untagged_count} orphaned untagged)",
    ]
    if untagged_inspection_failed:
        md_lines.append(
            "- **Warning:** Manifest inspection failed for at least one kept tag; "
            "untagged deletions were skipped as a fail-safe."
        )
    if deletion_results is not None:
        ok_count = sum(1 for _, ok, _, _ in deletion_results if ok)
        fail_count = sum(1 for _, ok, _, _ in deletion_results if not ok)
        md_lines.append(f"- **Result:** {ok_count} succeeded, {fail_count} failed")

    md_lines.extend(
        [
            "",
            "### Kept Versions",
            "",
            "| ID | Digest | Tags | Updated | Reason |",
            "| --- | --- | --- | --- | --- |",
        ]
    )
    for item in kept:
        tag_str = ", ".join(item["tags"]) if item["tags"] else "`<untagged>`"
        md_lines.append(
            f"| `{item['id']}` | `{_short_digest(item['name'])}` | {tag_str} | "
            f"{item['updated_at']} | {item['reason']} |"
        )

    md_lines.extend(
        [
            "",
            f"### {'Would Delete' if dry_run else 'Deletions'}",
            "",
        ]
    )
    if not to_delete:
        md_lines.append("Nothing to delete.")
    else:
        md_lines.extend(
            [
                "| ID | Digest | Tags | Updated | Reason |",
                "| --- | --- | --- | --- | --- |",
            ]
        )
        for item in to_delete:
            tag_str = ", ".join(item["tags"]) if item["tags"] else "`<untagged>`"
            md_lines.append(
                f"| `{item['id']}` | `{_short_digest(item['name'])}` | {tag_str} | "
                f"{item['updated_at']} | {item['reason']} |"
            )

    return ("\n".join(lines), "\n".join(md_lines) + "\n")


def _write_step_summary(markdown: str) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if not summary_path:
        return
    try:
        with Path(summary_path).open("a", encoding="utf-8") as fh:
            fh.write(markdown)
    except OSError as exc:
        print(f"Warning: could not write GITHUB_STEP_SUMMARY: {exc}", file=sys.stderr)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Safely prune old and orphaned GHCR container package versions."
    )
    parser.add_argument(
        "--owner",
        default=os.environ.get("GITHUB_REPOSITORY_OWNER", "Saetron"),
        help="GitHub username or organization owning the package.",
    )
    parser.add_argument(
        "--owner-type",
        choices=("user", "org"),
        default="user",
        help="Account type owning the package (default: user).",
    )
    parser.add_argument(
        "--package",
        default="grimmory-proxy",
        help="Container package name (default: grimmory-proxy).",
    )
    parser.add_argument(
        "--keep-tags",
        type=int,
        default=5,
        help="Number of most recent tagged releases to keep (in addition to pinned tags).",
    )
    parser.add_argument(
        "--pinned-tags",
        default="latest",
        help="Comma-separated list of tags that are always kept (default: latest).",
    )
    parser.add_argument(
        "--delete-untagged",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Delete orphaned untagged manifests not referenced by kept tags (default: true).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Preview versions to keep and delete without issuing DELETE requests.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    token = (os.environ.get("GITHUB_TOKEN") or os.environ.get("CR_PAT") or "").strip()
    if not token:
        print("Error: GITHUB_TOKEN or CR_PAT environment variable is required.", file=sys.stderr)
        return 1

    pinned_tags = tuple(t.strip() for t in str(args.pinned_tags).split(",") if t.strip())

    try:
        versions = list_package_versions(
            owner=args.owner,
            package=args.package,
            token=token,
            owner_type=args.owner_type,
        )
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    print(f"Fetched {len(versions)} package version(s) for {args.owner}/{args.package}.")

    # First pass to identify kept tagged versions so we only inspect manifests we need to preserve.
    initial_plan = plan_cleanup(
        versions,
        keep_tags=args.keep_tags,
        pinned_tags=pinned_tags,
        delete_untagged=False,
    )
    kept_tagged_digests = [
        item["name"] for item in initial_plan["keep"] if item["tags"] and item["name"]
    ]

    protected_digests: set[str] = set()
    untagged_inspection_failed = False

    if args.delete_untagged and kept_tagged_digests:
        try:
            reg_token = get_ghcr_registry_token(args.owner, args.package, token)
            for digest in kept_tagged_digests:
                refs = fetch_referenced_child_digests(
                    args.owner, args.package, digest, reg_token
                )
                if refs:
                    print(
                        f"Protected {len(refs)} referenced child manifest(s) for {_short_digest(digest)}."
                    )
                protected_digests.update(refs)
        except RuntimeError as exc:
            untagged_inspection_failed = True
            print(
                f"WARNING: Failed to inspect kept manifests ({exc}); "
                "skipping untagged manifest deletions as a fail-safe.",
                file=sys.stderr,
            )

    final_plan = plan_cleanup(
        versions,
        keep_tags=args.keep_tags,
        pinned_tags=pinned_tags,
        delete_untagged=args.delete_untagged,
        protected_digests=protected_digests,
        untagged_inspection_failed=untagged_inspection_failed,
    )

    deletion_results: list[tuple[dict[str, Any], bool, int, str]] | None = None
    had_failure = False

    if not args.dry_run and final_plan["delete"]:
        deletion_results = []
        print("\nExecuting deletions...")
        for item in final_plan["delete"]:
            tag_str = ", ".join(item["tags"]) if item["tags"] else "<untagged>"
            ok, status, err = delete_package_version(
                owner=args.owner,
                package=args.package,
                version_id=item["id"],
                token=token,
                owner_type=args.owner_type,
            )
            deletion_results.append((item, ok, status, err))
            if ok:
                print(f"  DELETED id={item['id']} {_short_digest(item['name'])} tags=[{tag_str}] (HTTP {status})")
            else:
                had_failure = True
                print(
                    f"  FAILED  id={item['id']} {_short_digest(item['name'])} tags=[{tag_str}] "
                    f"(HTTP {status}): {err}",
                    file=sys.stderr,
                )

    text_report, md_report = _render_report(
        owner=args.owner,
        package=args.package,
        plan=final_plan,
        dry_run=args.dry_run,
        untagged_inspection_failed=untagged_inspection_failed,
        deletion_results=deletion_results,
    )
    print("\n" + text_report)
    _write_step_summary(md_report)

    return 1 if had_failure else 0


if __name__ == "__main__":
    raise SystemExit(main())
