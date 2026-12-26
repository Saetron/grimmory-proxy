"""Unit tests for scripts/cleanup_ghcr.py planning and safety logic."""

from scripts.cleanup_ghcr import plan_cleanup


def _ver(vid: int, digest: str, tags: list[str], updated_at: str) -> dict:
    return {
        "id": vid,
        "name": digest,
        "updated_at": updated_at,
        "created_at": updated_at,
        "metadata": {"container": {"tags": tags}},
    }


def test_plan_cleanup_co_tagged_latest_counts_toward_keep_tags():
    versions = [
        _ver(7, "sha256:777", ["latest", "1.14.10"], "2026-12-26T10:00:00Z"),
        _ver(6, "sha256:666", ["1.14.9"], "2026-12-25T10:00:00Z"),
        _ver(5, "sha256:555", ["1.14.8"], "2026-12-24T10:00:00Z"),
        _ver(4, "sha256:444", ["1.14.7"], "2026-12-23T10:00:00Z"),
        _ver(3, "sha256:333", ["1.14.6"], "2026-12-22T10:00:00Z"),
        _ver(2, "sha256:222", ["1.14.5"], "2026-12-21T10:00:00Z"),
        _ver(1, "sha256:111", ["1.14.4"], "2026-12-20T10:00:00Z"),
    ]

    plan = plan_cleanup(versions, keep_tags=5, pinned_tags=("latest",), delete_untagged=True)

    assert [item["id"] for item in plan["keep"]] == [7, 6, 5, 4, 3]
    assert [item["id"] for item in plan["delete"]] == [2, 1]
    assert all(item["reason"] == "older tagged release" for item in plan["delete"])


def test_plan_cleanup_separate_latest_digest_kept_plus_top_five():
    versions = [
        _ver(100, "sha256:aaa", ["latest"], "2026-12-26T12:00:00Z"),
        _ver(7, "sha256:777", ["1.14.10"], "2026-12-26T10:00:00Z"),
        _ver(6, "sha256:666", ["1.14.9"], "2026-12-25T10:00:00Z"),
        _ver(5, "sha256:555", ["1.14.8"], "2026-12-24T10:00:00Z"),
        _ver(4, "sha256:444", ["1.14.7"], "2026-12-23T10:00:00Z"),
        _ver(3, "sha256:333", ["1.14.6"], "2026-12-22T10:00:00Z"),
        _ver(2, "sha256:222", ["1.14.5"], "2026-12-21T10:00:00Z"),
    ]

    plan = plan_cleanup(versions, keep_tags=5, pinned_tags=("latest",), delete_untagged=True)

    assert [item["id"] for item in plan["keep"]] == [100, 7, 6, 5, 4, 3]
    assert [item["id"] for item in plan["delete"]] == [2]


def test_plan_cleanup_protects_referenced_untagged_child_manifests():
    versions = [
        _ver(10, "sha256:idx10", ["latest", "1.14.10"], "2026-12-26T10:00:00Z"),
        _ver(11, "sha256:child_amd64", [], "2026-12-26T10:00:00Z"),
        _ver(12, "sha256:child_attest", [], "2026-12-26T10:00:00Z"),
        _ver(13, "sha256:orphan_old", [], "2026-12-01T10:00:00Z"),
    ]

    plan = plan_cleanup(
        versions,
        keep_tags=5,
        pinned_tags=("latest",),
        delete_untagged=True,
        protected_digests={"sha256:child_amd64", "sha256:child_attest"},
    )

    kept_ids = {item["id"]: item["reason"] for item in plan["keep"]}
    assert kept_ids == {
        10: "pinned tag",
        11: "referenced by kept tag",
        12: "referenced by kept tag",
    }
    assert [item["id"] for item in plan["delete"]] == [13]
    assert plan["delete"][0]["reason"] == "orphaned untagged"


def test_plan_cleanup_failsafe_skips_untagged_when_inspection_failed():
    versions = [
        _ver(3, "sha256:333", ["latest", "1.14.10"], "2026-12-26T10:00:00Z"),
        _ver(2, "sha256:222", ["1.14.9"], "2026-12-25T10:00:00Z"),
        _ver(1, "sha256:111", ["1.14.8"], "2026-12-24T10:00:00Z"),
        _ver(99, "sha256:untagged", [], "2026-12-26T09:00:00Z"),
    ]

    plan = plan_cleanup(
        versions,
        keep_tags=2,
        pinned_tags=("latest",),
        delete_untagged=True,
        untagged_inspection_failed=True,
    )

    kept_ids = {item["id"]: item["reason"] for item in plan["keep"]}
    assert kept_ids[99] == "skipped: manifest inspection failed"
    assert [item["id"] for item in plan["delete"]] == [1]


def test_plan_cleanup_orders_tagged_deletions_before_untagged():
    versions = [
        _ver(5, "sha256:untagged_new", [], "2026-12-26T11:00:00Z"),
        _ver(4, "sha256:444", ["latest", "1.14.10"], "2026-12-26T10:00:00Z"),
        _ver(3, "sha256:333", ["1.14.9"], "2026-12-25T10:00:00Z"),
        _ver(2, "sha256:222", ["1.14.8"], "2026-12-24T10:00:00Z"),
        _ver(1, "sha256:untagged_old", [], "2026-12-20T10:00:00Z"),
    ]

    plan = plan_cleanup(
        versions,
        keep_tags=1,
        pinned_tags=("latest",),
        delete_untagged=True,
        protected_digests=set(),
    )

    # Older tagged versions (3, 2) must come before untagged versions (5, 1)
    assert [item["id"] for item in plan["delete"]] == [3, 2, 5, 1]
