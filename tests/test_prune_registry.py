"""The registry retention rule (#308): what is kept, what goes, and why."""

from __future__ import annotations

import io
import os
import re
import unittest
from contextlib import redirect_stdout
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

from ci_tools import promote_stable, prune_registry
from ci_tools.common import CiToolError
from ci_tools.prune_registry import KEEP_STABLE, Plan, Version, plan_held_base, plan_versions
from ci_tools.resolve_build_inputs import BASE_IMAGE_LABEL, HELD_BASE_PACKAGE, KERNEL_HOLD_MAX_DAYS
from ci_tools.tagging_context import build_candidate_tag
from tests.test_docs_consistency import workflow_paths

REPO_ROOT = Path(__file__).resolve().parent.parent
PUBLISH_ACTION = REPO_ROOT / ".github" / "actions" / "publish-native-image" / "action.yml"

NOW = datetime(2026, 10, 1, tzinfo=UTC)
OLD = NOW - timedelta(days=30)


def v(vid: int, *tags: str, age_days: float = 30, digest: str | None = None) -> Version:
    return Version(
        id=vid,
        digest=digest or f"sha256:{vid:064x}",
        created=NOW - timedelta(days=age_days),
        tags=tuple(tags),
    )


def sig_for(vid: int, subject: Version, age_days: float = 30) -> Version:
    return v(vid, f"sha256-{subject.digest.split(':', 1)[1]}.sig", age_days=age_days)


class RetentionRule(unittest.TestCase):
    def test_latest_is_never_deleted_however_old(self) -> None:
        plan = plan_versions([v(1, "latest", "candidate-abc123-44", age_days=400)], NOW)
        self.assertIn(1, plan.keep)

    def test_old_throwaway_tags_are_deleted(self) -> None:
        versions = [
            v(1, "candidate-4f4264c-44", "candidate-4f4264c-44-unsigned-33270846007"),
            v(2, "br-my-branch"),
            v(3, "latest-unsigned-123"),
        ]
        plan = plan_versions(versions, NOW)
        self.assertEqual(set(plan.delete), {1, 2, 3})

    def test_anything_younger_than_two_weeks_is_kept(self) -> None:
        plan = plan_versions([v(1, "br-x", age_days=13.9), v(2, "br-y", age_days=14.1)], NOW)
        self.assertIn(1, plan.keep)
        self.assertIn(2, plan.delete)

    def test_only_the_newest_stable_tags_survive(self) -> None:
        stables = [v(i, f"stable-{100 + i}-abc{i:04x}", age_days=200 - i) for i in range(KEEP_STABLE + 3)]
        plan = plan_versions(stables, NOW)
        kept = {s.id for s in stables if s.id in plan.keep}
        # The newest are the ones with the highest i (smallest age).
        self.assertEqual(kept, set(range(3, KEEP_STABLE + 3)))
        self.assertEqual(set(plan.delete), {0, 1, 2})

    def test_an_unknown_tag_keeps_a_version(self) -> None:
        plan = plan_versions([v(1, "candidate-abc-44", "something-new")], NOW)
        self.assertIn(1, plan.keep)

    def test_untagged_versions_are_kept(self) -> None:
        plan = plan_versions([v(1)], NOW)
        self.assertIn(1, plan.keep)



class ProducerTagContract(unittest.TestCase):
    """
    The tags the pipeline writes are the tags the retention rule recognises.

    prune_registry.py spells the tag grammar as regexes, but the tags come from
    elsewhere: tagging_context.py (candidate tags), promote_stable.py
    (the `stable-<run>-<sha>` audit tag and `latest`) and the
    publish-native-image action (`<tag>-unsigned-<run_id>`). The tests above use
    hand-written literals, so a producer can change its format and every one of
    them still passes. Drift fails towards "keep" -- an unrecognised tag keeps
    its version -- so nothing breaks; the registry just grows again, which is
    #308, and only a person reading a dry run's plan would notice. These build
    each tag with the code that really writes it.
    """

    SHA = "4f4264cdeadbeefcafef00d4f4264cdeadbeefca"
    RUN_ID = "33270846007"
    # Tags a removed branch workflow published. Old ones can still be in GHCR.
    OLD_BRANCH_TAGS = ("br-main-44", "br-my-branch-44", "br-feature-zfs-2.4-44", "br-branch-44")

    def candidate_tag(self) -> str:
        return build_candidate_tag(github_sha=self.SHA, fedora_version="44")

    def promoted_tags(self) -> list[str]:
        """The destination tags promote_stable.main() copies to, in order."""

        env = {
            "GITHUB_REPOSITORY_OWNER": "Danathar",
            "REGISTRY_ACTOR": "actor",
            "REGISTRY_TOKEN": "token",
            "FEDORA_VERSION": "44",
            "IMAGE_NAME": "zfs-kinoite-complex",
            "GITHUB_RUN_NUMBER": "1234",
            "GITHUB_SHA": self.SHA,
            "CANDIDATE_DIGEST": "sha256:abc",
        }
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(promote_stable, "skopeo_inspect_digest", return_value="sha256:abc"),
            mock.patch.object(promote_stable, "skopeo_copy") as skopeo_copy,
            mock.patch.object(promote_stable, "run_cmd"),
            mock.patch.object(promote_stable, "list_repository_tags", return_value=[]),
            # An unheld candidate with no `latest` yet: no line or base comparison
            # applies, so promotion goes through. The candidate still needs the
            # `zfs-version` label every image this pipeline builds carries.
            mock.patch.object(
                promote_stable,
                "skopeo_inspect_json",
                return_value={"Labels": {promote_stable.ZFS_VERSION_LABEL: "2.4.3"}},
            ),
            mock.patch.object(promote_stable, "skopeo_inspect_json_optional", return_value=None),
            redirect_stdout(io.StringIO()),
        ):
            promote_stable.main()
        return [call.args[1].rsplit(":", 1)[1] for call in skopeo_copy.call_args_list]

    def transient_tags(self, image_tag: str) -> list[str]:
        """Every `-unsigned-` tag the publish action spells, for one input tag."""

        templates = re.findall(
            r"^\s+\w+: (\$\{\{ inputs\.image_tag \}\}-unsigned-.*)$",
            PUBLISH_ACTION.read_text(),
            re.MULTILINE,
        )
        self.assertTrue(templates, "publish-native-image no longer spells a -unsigned- tag")
        return [
            t.replace("${{ inputs.image_tag }}", image_tag).replace(
                "${{ github.run_id }}", self.RUN_ID
            )
            for t in templates
        ]

    def assert_deleted_when_old(self, tag: str) -> None:
        plan = plan_versions([v(1, "latest"), v(2, tag)], NOW)
        self.assertIn(
            2, plan.delete, f"{tag!r} is not a tag the retention rule deletes: {plan.keep.get(2)}"
        )

    def test_publish_is_only_ever_given_a_candidate_tag(self) -> None:
        # The candidate tag is the whole input to the publish action; a second
        # would be a tag family nothing here builds.
        passed: set[str] = set()
        for workflow in workflow_paths():
            lines = workflow.read_text().splitlines()
            for i, line in enumerate(lines):
                if line.strip() != "uses: ./.github/actions/publish-native-image":
                    continue
                for following in lines[i + 1 : i + 20]:
                    if following.strip().startswith("image_tag:"):
                        passed.add(following.split(":", 1)[1].strip())
                        break
                else:
                    self.fail(f"{workflow.name}: a publish-native-image call with no image_tag")
        self.assertEqual(
            passed,
            {"${{ steps.tags.outputs.candidate_tag }}"},
        )

    def test_an_old_candidate_tag_is_deleted(self) -> None:
        self.assert_deleted_when_old(self.candidate_tag())

    def test_an_old_br_tag_is_still_deleted(self) -> None:
        for tag in self.OLD_BRANCH_TAGS:
            with self.subTest(tag=tag):
                self.assert_deleted_when_old(tag)

    def test_an_old_transient_tag_is_deleted_for_every_published_tag(self) -> None:
        for image_tag in [self.candidate_tag(), *self.OLD_BRANCH_TAGS]:
            for tag in self.transient_tags(image_tag):
                with self.subTest(tag=tag):
                    self.assert_deleted_when_old(tag)

    def test_promotion_writes_latest_and_a_stable_rollback_tag(self) -> None:
        audit, stable = self.promoted_tags()
        self.assertEqual(stable, "latest")
        self.assertTrue(prune_registry.LATEST_RE.match(stable))
        self.assertTrue(
            prune_registry.STABLE_RE.match(audit), f"{audit!r} is not a stable-* tag to the rule"
        )

    def test_a_promoted_version_is_a_counted_rollback_target(self) -> None:
        # A promoted version carries its candidate tag and its audit tag. It
        # must count toward the newest KEEP_STABLE, and go once it falls out
        # of them -- kept as "unrecognised" would be the #308 growth again.
        audit, _ = self.promoted_tags()
        promoted = v(99, audit, self.candidate_tag(), age_days=20)
        older = [v(i, f"stable-{i}-abc{i:04x}", age_days=20 + i) for i in range(1, KEEP_STABLE)]
        plan = plan_versions([v(0, "latest"), promoted, *older], NOW)
        self.assertEqual(plan.keep[99], f"one of the newest {KEEP_STABLE} stable-* tags")

        promoted = v(99, audit, self.candidate_tag(), age_days=200)
        newer = [v(i, f"stable-{i}-abc{i:04x}", age_days=20 + i) for i in range(1, KEEP_STABLE + 1)]
        plan = plan_versions([v(0, "latest"), promoted, *newer], NOW)
        self.assertIn(99, plan.delete)

class Signatures(unittest.TestCase):
    def test_a_signature_follows_its_image(self) -> None:
        kept = v(1, "latest")
        gone = v(2, "br-old")
        plan = plan_versions([kept, gone, sig_for(3, kept), sig_for(4, gone)], NOW)
        self.assertIn(3, plan.keep)
        self.assertIn(4, plan.delete)

    def test_an_old_orphan_signature_goes_and_a_young_one_stays(self) -> None:
        missing = v(99, "latest")  # not passed in: its image is gone
        plan = plan_versions([sig_for(1, missing), sig_for(2, missing, age_days=1), v(3, "latest")], NOW)
        self.assertIn(1, plan.delete)
        self.assertIn(2, plan.keep)

    def test_a_signature_is_never_treated_as_an_image_tag(self) -> None:
        # A version carrying only a .sig tag must not reach the throwaway check.
        kept = v(1, "stable-1-abc")
        plan = plan_versions([kept, sig_for(2, kept, age_days=500)], NOW)
        self.assertIn(2, plan.keep)




class UntaggedPruning(unittest.TestCase):
    def test_untagged_versions_are_kept_unless_the_package_allows_pruning(self) -> None:
        self.assertIn(1, plan_versions([v(1)], NOW).keep)
        self.assertIn(1, plan_versions([v(1)], NOW, prune_untagged=True).delete)

    def test_a_young_untagged_version_is_kept(self) -> None:
        self.assertIn(1, plan_versions([v(1, age_days=3)], NOW, prune_untagged=True).keep)

    def test_an_untagged_child_of_a_tagged_index_is_kept(self) -> None:
        child = v(2)
        plan = plan_versions([v(1, "main-44"), child], NOW, True, frozenset({child.digest}))
        self.assertIn(2, plan.keep)
        self.assertIn(1, plan.keep)  # an unknown tag keeps the index itself

    def test_old_kernel_specific_cache_tags_are_deleted(self) -> None:
        index = v(1, "main-44-7.1.8-200.fc44")
        child = v(2, "main-44-7.1.8-200.fc44.x86_64")
        plan = plan_versions([index, child, sig_for(3, index)], NOW, prune_untagged=True)
        self.assertEqual(set(plan.delete), {1, 2, 3})

    def test_the_moving_cache_tags_keep_the_current_kernel_build(self) -> None:
        # The current build also carries main-<fedora> and main-<fedora>-<arch>;
        # the kernel pattern must match neither.
        index = v(1, "main-44-7.2.8-200.fc44", "main-44")
        child = v(2, "main-44-7.2.8-200.fc44.x86_64", "main-44-x86_64")
        plan = plan_versions([index, child], NOW, True, frozenset({child.digest}))
        self.assertEqual(set(plan.keep), {1, 2})
        self.assertEqual(plan.delete, {})

    def test_a_deletable_tagged_child_of_an_index_waits_for_the_index(self) -> None:
        child = v(2, "main-44-7.1.8-200.fc44.x86_64")
        plan = plan_versions([v(1, "main-44"), child], NOW, True, frozenset({child.digest}))
        self.assertIn(2, plan.keep)

    def test_a_young_kernel_specific_cache_build_is_kept(self) -> None:
        plan = plan_versions([v(1, "main-44-7.2.8-200.fc44", age_days=3)], NOW, prune_untagged=True)
        self.assertIn(1, plan.keep)

    def test_the_kernel_tag_family_matches_only_kernel_builds(self) -> None:
        # The tags the akmods cache really carries (read from the registry on
        # 2026-10-03), and the neighbours the kernel pattern must not swallow.
        # `main-<fedora>-<arch>` is why the existing moving-tag test cannot
        # stand in for this: its child is also referenced, so it is kept even
        # when the pattern matches the arch tag.
        kernel_builds = (
            "main-44-7.1.8-200.fc44",
            "main-44-7.1.8-200.fc44.x86_64",
            "main-44-7.1.10-200.fc44",
            "main-44-7.2.8-200.fc44.aarch64",
        )
        not_kernel_builds = (
            "main-44",
            "main-44-x86_64",
            "main-44-aarch64",
            "main-44-7",
            "xmain-44-7.1.8-200.fc44",
            "stable-44-7.1.8-200.fc44",
        )
        for tag in kernel_builds:
            with self.subTest(tag=tag):
                plan = plan_versions([v(1, tag)], NOW, prune_untagged=True)
                self.assertIn(1, plan.delete)
        for tag in not_kernel_builds:
            with self.subTest(tag=tag):
                plan = plan_versions([v(1, tag)], NOW, prune_untagged=True)
                self.assertEqual(plan.keep.get(1), "has a tag this tool does not recognise")

    def test_a_pruned_untagged_versions_signature_goes_with_it(self) -> None:
        old = v(1)
        plan = plan_versions([old, sig_for(2, old)], NOW, prune_untagged=True)
        self.assertEqual(set(plan.delete), {1, 2})


def api_item(vid: int, *tags: str, age_days: float = 30) -> dict:
    created = (datetime.now(UTC) - timedelta(days=age_days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"id": vid, "name": f"sha256:{vid:064x}", "created_at": created, "metadata": {"container": {"tags": list(tags)}}}


class FakeApi:
    """Stands in for _request: serves canned version pages and records every call."""

    def __init__(self, pages: dict[str, list[list[dict]]], fail_list: str | None = None) -> None:
        self.pages = pages
        self.fail_list = fail_list
        self.calls: list[tuple[str, str]] = []

    def __call__(self, method: str, path: str, token: str):
        self.calls.append((method, path))
        if method == "DELETE":
            return None, ""
        package = path.split("/container/", 1)[1].split("/", 1)[0]
        if package == self.fail_list:
            raise OSError("listing failed")
        page = int(path.rsplit("page=", 1)[1])
        pages = self.pages[package]
        link = '<next>; rel="next"' if page < len(pages) else ""
        return pages[page - 1], link

    def deletes(self) -> list[str]:
        return [path for method, path in self.calls if method == "DELETE"]


IMAGE = "zfs-kinoite-complex"
AKMODS = "zfs-kinoite-complex-akmods"


class FakeRegistry:
    """Stands in for _registry_get: a pull token, then manifests by digest."""

    def __init__(self, children: dict[str, list[str]] | None = None, fail: bool = False) -> None:
        self.children = children or {}
        self.fail = fail

    def __call__(self, url: str, accept: str = "", bearer: str = ""):
        if self.fail:
            raise OSError("registry unreachable")
        if "/token?" in url:
            return {"token": "anon"}
        digest = url.rsplit("/manifests/", 1)[1]
        kids = self.children.get(digest)
        return {"manifests": [{"digest": d} for d in kids]} if kids else {"layers": []}


def run_main(api: FakeApi, delete: bool, registry: FakeRegistry | None = None) -> str:
    env = {"GITHUB_TOKEN": "t", "PACKAGE_OWNER": "o", "PRUNE_DELETE": "true" if delete else "false", "PACKAGES": f"{IMAGE} {AKMODS}"}
    out = io.StringIO()
    with (
        mock.patch.dict(os.environ, env, clear=False),
        mock.patch.object(prune_registry, "_request", api),
        mock.patch.object(prune_registry, "_registry_get", registry or FakeRegistry()),
        redirect_stdout(out),
    ):
        prune_registry.main()
    return out.getvalue()


class Main(unittest.TestCase):
    def pages(self) -> dict[str, list[list[dict]]]:
        # Two pages for the image, so pagination is exercised too.
        return {
            IMAGE: [[api_item(1, "latest"), api_item(2, "br-old")], [api_item(3, "candidate-abc123-44")]],
            AKMODS: [[api_item(10, "main-44")]],
        }

    def test_a_dry_run_lists_both_packages_and_deletes_nothing(self) -> None:
        api = FakeApi(self.pages())
        output = run_main(api, delete=False)
        self.assertEqual(api.deletes(), [])
        self.assertIn("delete 2", output)
        self.assertIn("delete 3", output)
        self.assertIn("mode: dry run (nothing deleted)", output)

    def test_a_delete_run_removes_exactly_the_planned_versions(self) -> None:
        api = FakeApi(self.pages())
        run_main(api, delete=True)
        self.assertEqual(
            sorted(api.deletes()),
            [f"/users/o/packages/container/{IMAGE}/versions/2", f"/users/o/packages/container/{IMAGE}/versions/3"],
        )

    def test_every_package_is_planned_before_anything_is_deleted(self) -> None:
        api = FakeApi(self.pages(), fail_list=AKMODS)
        with self.assertRaises(OSError):
            run_main(api, delete=True)
        self.assertEqual(api.deletes(), [], "a failure listing the second package must leave the first untouched")

    def test_no_latest_in_the_image_package_refuses_before_deleting(self) -> None:
        pages = {IMAGE: [[api_item(2, "br-old")]], AKMODS: [[]]}
        api = FakeApi(pages)
        with self.assertRaises(CiToolError):
            run_main(api, delete=True)
        self.assertEqual(api.deletes(), [])


    def test_old_untagged_akmods_versions_go_but_an_index_child_stays(self) -> None:
        pages = {
            IMAGE: [[api_item(1, "latest")]],
            # 13 is the signature of the kept index 10, so it stays too.
            AKMODS: [[api_item(10, "main-44"), api_item(11), api_item(12), api_item(13, f"sha256-{10:064x}.sig")]],
        }
        child = f"sha256:{11:064x}"
        api = FakeApi(pages)
        run_main(api, delete=True, registry=FakeRegistry({f"sha256:{10:064x}": [child]}))
        self.assertEqual(api.deletes(), [f"/users/o/packages/container/{AKMODS}/versions/12"])

    def test_an_unreadable_registry_stops_the_run_before_any_delete(self) -> None:
        api = FakeApi(self.pages())
        with self.assertRaises(OSError):
            run_main(api, delete=True, registry=FakeRegistry(fail=True))
        self.assertEqual(api.deletes(), [])


    def test_the_old_child_of_a_young_untagged_index_is_kept(self) -> None:
        # A rebuild can leave a young untagged index that the plan keeps. Its
        # platform manifest may be older; deleting that would break the index.
        pages = {
            IMAGE: [[api_item(1, "latest")]],
            AKMODS: [[api_item(20, age_days=3), api_item(21, age_days=30)]],
        }
        api = FakeApi(pages)
        run_main(api, delete=True, registry=FakeRegistry({f"sha256:{20:064x}": [f"sha256:{21:064x}"]}))
        self.assertEqual(api.deletes(), [])


    def test_an_old_kernel_build_goes_index_first_then_its_child_next_run(self) -> None:
        # A kernel bump leaves the old build with only its per-kernel tags.
        # The index and its signature go first; its child is still pointed at
        # by that index while this run plans, so it waits for the next run.
        # The current build keeps everything.
        old_index, old_child, old_sig = 30, 31, 32
        new_index, new_child = 40, 41
        registry = FakeRegistry(
            {
                f"sha256:{old_index:064x}": [f"sha256:{old_child:064x}"],
                f"sha256:{new_index:064x}": [f"sha256:{new_child:064x}"],
            }
        )
        current = [
            api_item(new_index, "main-44", "main-44-7.2.8-200.fc44", age_days=20),
            api_item(new_child, "main-44-x86_64", "main-44-7.2.8-200.fc44.x86_64", age_days=20),
        ]
        first = FakeApi(
            {
                IMAGE: [[api_item(1, "latest")]],
                AKMODS: [
                    [
                        api_item(old_index, "main-44-7.1.8-200.fc44"),
                        api_item(old_child, "main-44-7.1.8-200.fc44.x86_64"),
                        api_item(old_sig, f"sha256-{old_index:064x}.sig"),
                        *current,
                    ]
                ],
            }
        )
        run_main(first, delete=True, registry=registry)
        self.assertEqual(
            first.deletes(),
            [f"/users/o/packages/container/{AKMODS}/versions/{old_index}", f"/users/o/packages/container/{AKMODS}/versions/{old_sig}"],
        )

        second = FakeApi(
            {
                IMAGE: [[api_item(1, "latest")]],
                AKMODS: [[api_item(old_child, "main-44-7.1.8-200.fc44.x86_64"), *current]],
            }
        )
        run_main(second, delete=True, registry=registry)
        self.assertEqual(second.deletes(), [f"/users/o/packages/container/{AKMODS}/versions/{old_child}"])


class FailingDeleteApi(FakeApi):
    """A FakeApi whose DELETE of the given version IDs raises, as a 403 or 5xx would."""

    def __init__(self, pages: dict[str, list[list[dict]]], fail_ids: set[int]) -> None:
        super().__init__(pages)
        self.fail_ids = fail_ids

    def __call__(self, method: str, path: str, token: str):
        if method == "DELETE" and int(path.rsplit("/", 1)[1]) in self.fail_ids:
            self.calls.append((method, path))
            raise OSError("delete refused")
        return super().__call__(method, path, token)


class RecordingRegistry(FakeRegistry):
    def __init__(self) -> None:
        super().__init__()
        self.urls: list[str] = []

    def __call__(self, url: str, accept: str = "", bearer: str = ""):
        self.urls.append(url)
        return super().__call__(url, accept, bearer)


class MainEdges(unittest.TestCase):
    def test_the_retention_numbers_are_the_ones_decided_on_308(self) -> None:
        self.assertEqual(prune_registry.KEEP_STABLE, 20)
        self.assertEqual(prune_registry.MIN_AGE, timedelta(days=14))
        self.assertEqual(prune_registry.PRUNE_UNTAGGED, frozenset({AKMODS}))

    def test_a_missing_token_or_owner_is_refused_before_any_call(self) -> None:
        for token, owner in (("", "o"), ("t", "")):
            env = {"GITHUB_TOKEN": token, "PACKAGE_OWNER": owner, "GITHUB_REPOSITORY_OWNER": ""}
            api = FakeApi({})
            with (
                self.subTest(token=token, owner=owner),
                mock.patch.dict(os.environ, env, clear=False),
                mock.patch.object(prune_registry, "_request", api),
                self.assertRaises(CiToolError),
            ):
                prune_registry.main()
            self.assertEqual(api.calls, [])

    def test_an_old_untagged_image_version_is_never_deleted(self) -> None:
        # Only the akmods cache prunes untagged versions. In the image package
        # they can be the platform manifests of a multi-arch image, and no
        # index lookup runs for it, so main() must not hand it the flag.
        pages = {IMAGE: [[api_item(1, "latest"), api_item(4)]], AKMODS: [[api_item(10, "main-44")]]}
        api = FakeApi(pages)
        run_main(api, delete=True)
        self.assertEqual(api.deletes(), [])

    def test_a_failed_delete_fails_the_run_after_trying_the_rest(self) -> None:
        pages = {IMAGE: [[api_item(1, "latest"), api_item(2, "br-old"), api_item(3, "br-older")]], AKMODS: [[]]}
        api = FailingDeleteApi(pages, fail_ids={2})
        with self.assertRaises(CiToolError):
            run_main(api, delete=True)
        self.assertEqual(
            sorted(api.deletes()),
            [f"/users/o/packages/container/{IMAGE}/versions/2", f"/users/o/packages/container/{IMAGE}/versions/3"],
        )

    def test_the_registry_repository_is_lowercased(self) -> None:
        # GHCR repository names are lowercase; the owner login is not.
        pages = {IMAGE: [[api_item(1, "latest")]], AKMODS: [[api_item(10, "main-44")]]}
        registry = RecordingRegistry()
        env = {"PACKAGE_OWNER": "Danathar"}
        with mock.patch.dict(os.environ, env, clear=False):
            run_main_owner(FakeApi(pages), registry)
        self.assertTrue(registry.urls)
        self.assertTrue(all(f"danathar/{AKMODS}" in u for u in registry.urls), registry.urls)

    def test_a_signature_is_kept_when_deleting_its_image_failed(self) -> None:
        # Deleting the signature of an image that is still there leaves a
        # published image unsigned. FAILS on c09935c: phase 2 deletes the
        # signature regardless.
        sig = f"sha256-{2:064x}.sig"
        pages = {IMAGE: [[api_item(1, "latest"), api_item(2, "br-old"), api_item(5, sig)]], AKMODS: [[]]}
        api = FailingDeleteApi(pages, fail_ids={2})
        with self.assertRaises(CiToolError):
            run_main(api, delete=True)
        self.assertNotIn(f"/users/o/packages/container/{IMAGE}/versions/5", api.deletes())

    def test_a_signature_goes_after_its_image_in_the_same_run(self) -> None:
        # The signature is listed before its image, so a run that deletes in
        # listing order would reach it while the image is still published.
        sig = f"sha256-{2:064x}.sig"
        pages = {IMAGE: [[api_item(1, "latest"), api_item(5, sig), api_item(2, "br-old")]], AKMODS: [[]]}
        api = FakeApi(pages)
        output = run_main(api, delete=True)
        self.assertEqual(
            api.deletes(),
            [f"/users/o/packages/container/{IMAGE}/versions/2", f"/users/o/packages/container/{IMAGE}/versions/5"],
        )
        self.assertNotIn("kept signature", output)

    def test_an_old_orphan_signature_is_deleted(self) -> None:
        # Its image is already gone from the package, so nothing is left for
        # it to sign. Keeping it would keep it forever.
        sig = f"sha256-{99:064x}.sig"
        pages = {IMAGE: [[api_item(1, "latest"), api_item(5, sig)]], AKMODS: [[]]}
        api = FakeApi(pages)
        run_main(api, delete=True)
        self.assertEqual(api.deletes(), [f"/users/o/packages/container/{IMAGE}/versions/5"])

    def test_a_version_with_an_image_tag_is_not_a_signature_in_the_delete_loop(self) -> None:
        # plan_versions() calls a version a signature only when every tag is a
        # .sig tag; one throwaway image tag makes it an image. The delete loop
        # must agree, or it keeps this version as "the signature" of latest.
        sig = f"sha256-{1:064x}.sig"
        pages = {IMAGE: [[api_item(1, "latest"), api_item(6, "br-old", sig)]], AKMODS: [[]]}
        api = FakeApi(pages)
        output = run_main(api, delete=True)
        self.assertEqual(api.deletes(), [f"/users/o/packages/container/{IMAGE}/versions/6"])
        self.assertNotIn("kept signature", output)


def run_main_owner(api: FakeApi, registry: FakeRegistry) -> str:
    env = {"GITHUB_TOKEN": "t", "PRUNE_DELETE": "false", "PACKAGES": f"{IMAGE} {AKMODS}"}
    out = io.StringIO()
    with (
        mock.patch.dict(os.environ, env, clear=False),
        mock.patch.object(prune_registry, "_request", api),
        mock.patch.object(prune_registry, "_registry_get", registry),
        redirect_stdout(out),
    ):
        prune_registry.main()
    return out.getvalue()


def digest(vid: int) -> str:
    return f"sha256:{vid:064x}"


def base_label(vid: int) -> str:
    return f"quay.io/fedora-ostree-desktops/kinoite@{digest(vid)}"


class HeldBaseRule(unittest.TestCase):
    """The held-base copy rule (#632): keep what a kept build stands on, or the hold may need."""

    OLD = KERNEL_HOLD_MAX_DAYS + 30

    def test_the_hold_window_is_the_kernel_hold_constant(self) -> None:
        self.assertEqual(KERNEL_HOLD_MAX_DAYS, 90)
        self.assertEqual(prune_registry.HELD_BASE_MIN_AGE, timedelta(days=KERNEL_HOLD_MAX_DAYS))

    def test_the_copy_under_latest_is_kept_at_any_age(self) -> None:
        copy = v(1, "44.20250101.0", age_days=900)
        plan = plan_held_base([copy], NOW, {copy.digest: "base of :latest"}, {})
        self.assertEqual(plan.keep, {1: "base of :latest"})
        self.assertEqual(plan.delete, {})

    def test_a_copy_under_a_kept_stable_image_is_kept(self) -> None:
        copy = v(1, "44.20250101.0", age_days=self.OLD)
        why = "base of kept rollback image stable-12-abc"
        plan = plan_held_base([copy], NOW, {copy.digest: why}, {})
        self.assertEqual(plan.keep, {1: why})

    def test_a_copy_younger_than_the_hold_window_is_kept(self) -> None:
        young = v(1, "44.20261001.0", age_days=KERNEL_HOLD_MAX_DAYS - 0.1)
        old = v(2, "44.20260601.0", age_days=KERNEL_HOLD_MAX_DAYS + 0.1)
        plan = plan_held_base([young, old], NOW, {}, {})
        self.assertEqual(plan.keep, {1: "copy younger than 90 days (KERNEL_HOLD_MAX_DAYS)"})
        self.assertIn(2, plan.delete)

    def test_an_old_copy_that_is_no_kept_base_is_planned_for_deletion_with_its_reason(self) -> None:
        plan = plan_held_base([v(1, "44.20250101.0", age_days=self.OLD)], NOW, {}, {})
        self.assertEqual(
            plan.delete[1],
            "copy older than 90 days, the base of neither :latest nor a kept stable-* image: "
            "44.20250101.0",
        )

    def test_an_unrecognised_tag_keeps_an_old_copy(self) -> None:
        for tag in ("latest", "44.20250101", "sha256-" + "a" * 64 + ".sig"):
            with self.subTest(tag=tag):
                plan = plan_held_base([v(1, "44.20250101.0", tag, age_days=self.OLD)], NOW, {}, {})
                self.assertEqual(plan.keep, {1: "has a tag this tool does not recognise"})

    def test_an_old_untagged_copy_goes(self) -> None:
        plan = plan_held_base([v(1, age_days=self.OLD)], NOW, {}, {})
        self.assertTrue(plan.delete[1].endswith(": untagged"))

    def test_an_index_s_children_follow_the_index(self) -> None:
        kept, kept_child = v(1, "44.20261101.0", age_days=10), v(2, age_days=self.OLD)
        gone, gone_child = v(3, "44.20250101.0", age_days=self.OLD), v(4, age_days=self.OLD)
        children = {kept.digest: frozenset({kept_child.digest}), gone.digest: frozenset({gone_child.digest})}
        # Children listed first: the rule must still decide them after their index.
        plan = plan_held_base([kept_child, gone_child, kept, gone], NOW, {}, children)
        self.assertEqual(set(plan.keep), {1, 2})
        self.assertEqual(plan.keep[2], "child manifest of a copy this plan keeps")
        self.assertEqual(list(plan.delete), [3, 4], "an index is deleted before its child")
        self.assertEqual(plan.delete[4], "child manifest of a copy this plan deletes")
        self.assertEqual(plan.after, {4: frozenset({gone.digest})})

    def test_a_child_shared_with_a_kept_index_is_kept(self) -> None:
        kept, gone, shared = v(1, "44.20261101.0", age_days=10), v(2, "44.20250101.0", age_days=self.OLD), v(3)
        children = {kept.digest: frozenset({shared.digest}), gone.digest: frozenset({shared.digest})}
        plan = plan_held_base([kept, gone, shared], NOW, {}, children)
        self.assertIn(2, plan.delete)
        self.assertIn(3, plan.keep)
        self.assertEqual(plan.after, {})

    def test_an_unreadable_base_keeps_every_copy(self) -> None:
        index, child = v(1, "44.20250101.0", age_days=self.OLD), v(2, age_days=self.OLD)
        plan = plan_held_base([index, child], NOW, {}, {index.digest: frozenset({child.digest})}, "why")
        self.assertEqual(plan.keep, {1: "why", 2: "why"})
        self.assertEqual(plan.delete, {})


class HeldBaseRegistry(FakeRegistry):
    """
    Image manifests whose config carries a base label, and held-base indexes.

    `labels` maps an image digest to its base label; `platforms` makes an image
    digest an index of (digest, architecture) children.
    """

    def __init__(
        self,
        labels: dict[str, str],
        children: dict[str, list[str]] | None = None,
        platforms: dict[str, list[tuple[str, str]]] | None = None,
    ) -> None:
        super().__init__(children)
        self.labels = labels
        self.platforms = platforms or {}
        self.bearers: list[str] = []

    def __call__(self, url: str, accept: str = "", bearer: str = ""):
        self.bearers.append(bearer)
        if f"/{IMAGE}/blobs/" in url:
            image = url.rsplit("/blobs/", 1)[1].removeprefix("cfg-")
            labels = {BASE_IMAGE_LABEL: self.labels[image]} if image in self.labels else {}
            return {"config": {"Labels": labels}}
        if f"/{IMAGE}/manifests/" in url:
            image = url.rsplit("/manifests/", 1)[1]
            if image in self.platforms:
                return {
                    "manifests": [
                        {"digest": d, "platform": {"architecture": arch}} for d, arch in self.platforms[image]
                    ]
                }
            return {"config": {"digest": "cfg-" + image}}
        return super().__call__(url, accept, bearer)


def run_held(api: FakeApi, delete: bool, registry: FakeRegistry, packages: str = "") -> str:
    env = {
        "GITHUB_TOKEN": "t",
        "PACKAGE_OWNER": "o",
        "PRUNE_DELETE": "true" if delete else "false",
        "PACKAGES": packages or f"{IMAGE} {AKMODS} {HELD_BASE_PACKAGE}",
    }
    out = io.StringIO()
    with (
        mock.patch.dict(os.environ, env, clear=False),
        mock.patch.object(prune_registry, "_request", api),
        mock.patch.object(prune_registry, "_registry_get", registry),
        redirect_stdout(out),
    ):
        prune_registry.main()
    return out.getvalue()


def held_path(vid: int) -> str:
    return f"/users/o/packages/container/{HELD_BASE_PACKAGE}/versions/{vid}"


class HeldBaseMain(unittest.TestCase):
    OLD = KERNEL_HOLD_MAX_DAYS + 30

    def setUp(self) -> None:
        # latest (1) stands on copy 50, the kept rollback image (2) on copy 60.
        # Copy 70 is old and the base of neither; 80 is young. Each copy is an
        # index with one child (5x -> 5x+1).
        self.pages = {
            IMAGE: [[api_item(1, "latest", "stable-9-abc"), api_item(2, "stable-8-abc")]],
            AKMODS: [[]],
            HELD_BASE_PACKAGE: [
                [
                    api_item(50, "44.20250101.0", age_days=self.OLD),
                    api_item(51, age_days=self.OLD),
                    api_item(60, "44.20250201.0", age_days=self.OLD),
                    api_item(61, age_days=self.OLD),
                    api_item(70, "44.20250301.0", age_days=self.OLD),
                    api_item(71, age_days=self.OLD),
                    api_item(80, "44.20261101.0", age_days=10),
                    api_item(81, age_days=10),
                ]
            ],
        }
        self.registry = HeldBaseRegistry(
            {digest(1): base_label(50), digest(2): base_label(60)},
            {digest(i): [digest(i + 1)] for i in (50, 60, 70, 80)},
        )

    def test_the_default_packages_include_the_copies_last(self) -> None:
        self.assertEqual(prune_registry.DEFAULT_PACKAGES, (IMAGE, AKMODS, HELD_BASE_PACKAGE))

    def test_a_scheduled_run_deletes_nothing_and_names_each_copy_s_reason(self) -> None:
        api = FakeApi(self.pages)
        output = run_held(api, delete=False, registry=self.registry)
        self.assertEqual(api.deletes(), [])
        self.assertIn("mode: dry run (nothing deleted)", output)
        held = output.split(f"== {HELD_BASE_PACKAGE}:", 1)[1]
        self.assertIn("8 versions, keep 6, delete 2", held)
        self.assertIn("keep 50 ", held)
        self.assertIn("(base of :latest)", held)
        self.assertIn("(base of kept rollback image stable-8-abc)", held)
        self.assertIn("(copy younger than 90 days (KERNEL_HOLD_MAX_DAYS))", held)
        self.assertIn("delete 70 ", held)
        self.assertIn("delete 71 ", held)
        self.assertIn("(child manifest of a copy this plan deletes)", held)
        self.assertEqual(held.count("\n  keep "), 6)

    def test_a_delete_run_removes_the_old_copy_index_first(self) -> None:
        api = FakeApi(self.pages)
        run_held(api, delete=True, registry=self.registry)
        self.assertEqual(api.deletes(), [held_path(70), held_path(71)])

    def test_a_failed_index_delete_keeps_its_child(self) -> None:
        api = FailingDeleteApi(self.pages, fail_ids={70})
        with self.assertRaises(CiToolError):
            run_held(api, delete=True, registry=self.registry)
        self.assertEqual(api.deletes(), [held_path(70)])

    def test_a_failed_index_delete_prints_why_the_child_stayed(self) -> None:
        api = FailingDeleteApi(self.pages, fail_ids={70})
        out = io.StringIO()
        env = {
            "GITHUB_TOKEN": "t",
            "PACKAGE_OWNER": "o",
            "PRUNE_DELETE": "true",
            "PACKAGES": f"{IMAGE} {HELD_BASE_PACKAGE}",
        }
        with (
            mock.patch.dict(os.environ, env, clear=False),
            mock.patch.object(prune_registry, "_request", api),
            mock.patch.object(prune_registry, "_registry_get", self.registry),
            redirect_stdout(out),
            self.assertRaises(CiToolError),
        ):
            prune_registry.main()
        self.assertIn("kept child manifest 71: an index pointing at it was not deleted", out.getvalue())

    def test_a_stable_image_the_image_plan_deletes_protects_no_copy(self) -> None:
        versions = [v(1, "latest"), v(2, "stable-8-abc")]
        plan = Plan(keep={1: "tagged latest"}, delete={2: "old"})
        registry = HeldBaseRegistry({digest(1): base_label(50), digest(2): base_label(60)})
        with mock.patch.object(prune_registry, "_registry_get", registry):
            bases, unknown = prune_registry.kept_image_bases("O", versions, plan)
        self.assertEqual(bases, {digest(50): "base of :latest"})
        self.assertEqual(unknown, "")

    def test_an_untagged_or_young_image_protects_no_copy(self) -> None:
        # Only :latest and stable-* images name bases to keep.
        versions = [v(1, "latest"), v(2), v(3, "candidate-abc-44")]
        plan = Plan(keep={1: "a", 2: "b", 3: "c"})
        registry = HeldBaseRegistry({digest(i): base_label(50 + i) for i in (1, 2, 3)})
        with mock.patch.object(prune_registry, "_registry_get", registry):
            bases, _ = prune_registry.kept_image_bases("O", versions, plan)
        self.assertEqual(set(bases), {digest(51)})

    def test_latest_names_its_copy_even_when_a_stable_image_shares_the_base(self) -> None:
        versions = [v(2, "stable-8-abc", age_days=1), v(1, "latest", age_days=5)]
        plan = Plan(keep={1: "a", 2: "b"})
        registry = HeldBaseRegistry({digest(1): base_label(50), digest(2): base_label(50)})
        with mock.patch.object(prune_registry, "_registry_get", registry):
            bases, _ = prune_registry.kept_image_bases("O", versions, plan)
        self.assertEqual(bases, {digest(50): "base of :latest"})

    def test_the_newest_stable_image_names_a_shared_copy(self) -> None:
        versions = [v(3, "stable-7-abc", age_days=9), v(2, "stable-8-abc", age_days=1)]
        plan = Plan(keep={2: "a", 3: "b"})
        registry = HeldBaseRegistry({digest(2): base_label(60), digest(3): base_label(60)})
        with mock.patch.object(prune_registry, "_registry_get", registry):
            bases, _ = prune_registry.kept_image_bases("O", versions, plan)
        self.assertEqual(bases, {digest(60): "base of kept rollback image stable-8-abc"})

    def test_a_kept_image_with_no_base_digest_keeps_every_copy(self) -> None:
        for label in (None, "quay.io/fedora-ostree-desktops/kinoite:44", "x@md5:abc"):
            with self.subTest(label=label):
                labels = {digest(1): base_label(50)}
                if label is not None:
                    labels[digest(2)] = label
                api = FakeApi(self.pages)
                output = run_held(api, delete=True, registry=HeldBaseRegistry(labels, self.registry.children))
                self.assertEqual(api.deletes(), [])
                self.assertIn(
                    f"(stable-8-abc records no base digest in {BASE_IMAGE_LABEL}, so no copy can be ruled out)",
                    output,
                )

    def test_a_multi_arch_image_is_read_through_its_amd64_image(self) -> None:
        # Index 1's arm64 child (91) carries no label, its amd64 child (92) does.
        registry = HeldBaseRegistry(
            {digest(92): base_label(50)},
            platforms={digest(1): [(digest(91), "arm64"), (digest(92), "amd64")]},
        )
        with mock.patch.object(prune_registry, "_registry_get", registry):
            bases, unknown = prune_registry.kept_image_bases("O", [v(1, "latest")], Plan(keep={1: "a"}))
        self.assertEqual((bases, unknown), ({digest(50): "base of :latest"}, ""))
        self.assertEqual(set(registry.bearers), {"", "anon"})

    def test_an_index_with_no_amd64_image_is_read_through_its_first(self) -> None:
        registry = HeldBaseRegistry(
            {digest(91): base_label(50)},
            platforms={digest(1): [(digest(91), "arm64"), (digest(92), "s390x")]},
        )
        with mock.patch.object(prune_registry, "_registry_get", registry):
            bases, _ = prune_registry.kept_image_bases("O", [v(1, "latest")], Plan(keep={1: "a"}))
        self.assertEqual(bases, {digest(50): "base of :latest"})

    def test_the_copies_are_never_planned_without_the_image_package(self) -> None:
        api = FakeApi(self.pages)
        with self.assertRaises(CiToolError):
            run_held(api, delete=True, registry=self.registry, packages=f"{AKMODS} {HELD_BASE_PACKAGE}")
        self.assertEqual(api.deletes(), [])

    def test_an_unreadable_image_label_stops_the_run_before_any_delete(self) -> None:
        api = FakeApi(self.pages)
        with self.assertRaises(OSError):
            run_held(api, delete=True, registry=FakeRegistry(fail=True), packages=f"{IMAGE} {HELD_BASE_PACKAGE}")
        self.assertEqual(api.deletes(), [])

    def test_a_copy_exactly_as_old_as_the_hold_window_goes(self) -> None:
        plan = plan_held_base([v(1, "44.20250101.0", age_days=KERNEL_HOLD_MAX_DAYS)], NOW, {}, {})
        self.assertIn(1, plan.delete)

    def test_each_listed_copy_line_names_its_date_digest_and_tags(self) -> None:
        stamp = (datetime.now(UTC) - timedelta(days=self.OLD)).strftime("%Y-%m-%d")
        output = run_held(FakeApi(self.pages), delete=False, registry=self.registry)
        why = "(child manifest of a copy this plan deletes)"
        self.assertIn(f"\n  delete 71 {stamp} {digest(71)[:19]} -  {why}\n", output)
        self.assertIn(f"\n  delete 70 {stamp} {digest(70)[:19]} 44.20250301.0  (copy older than ", output)

    def test_the_copies_are_planned_wherever_they_sit_in_packages(self) -> None:
        api = FakeApi(self.pages)
        packages = f"{HELD_BASE_PACKAGE} {IMAGE} {AKMODS}"
        run_held(api, delete=True, registry=self.registry, packages=packages)
        self.assertEqual(api.deletes(), [held_path(70), held_path(71)])

    def test_a_failed_index_delete_does_not_stop_the_other_copies(self) -> None:
        self.pages[HELD_BASE_PACKAGE][0] += [
            api_item(72, "44.20250401.0", age_days=self.OLD),
            api_item(73, age_days=self.OLD),
        ]
        self.registry.children[digest(72)] = [digest(73)]
        api = FailingDeleteApi(self.pages, fail_ids={70})
        with self.assertRaises(CiToolError):
            run_held(api, delete=True, registry=self.registry)
        self.assertEqual(api.deletes(), [held_path(70), held_path(72), held_path(73)])

    def test_the_first_listed_stable_tag_names_the_image_in_the_reason(self) -> None:
        versions = [v(1, "stable-9-abc", "stable-8-abc")]
        with mock.patch.object(prune_registry, "_registry_get", HeldBaseRegistry({})):
            _, unknown = prune_registry.kept_image_bases("O", versions, Plan(keep={1: "a"}))
        self.assertTrue(unknown.startswith("stable-9-abc records no base digest"), unknown)

    def test_an_image_that_names_no_base_does_not_hide_a_later_one(self) -> None:
        # Newest first: an untagged one and one the plan deletes come before the stable image.
        versions = [v(3, age_days=1), v(4, "stable-9-abc", age_days=2), v(1, "stable-8-abc", age_days=5)]
        plan = Plan(keep={1: "a", 3: "b"}, delete={4: "c"})
        registry = HeldBaseRegistry({digest(i): base_label(50 + i) for i in (1, 3, 4)})
        with mock.patch.object(prune_registry, "_registry_get", registry):
            bases, unknown = prune_registry.kept_image_bases("O", versions, plan)
        self.assertEqual(bases, {digest(51): "base of kept rollback image stable-8-abc"})
        self.assertEqual(unknown, "")

    def test_the_first_listing_of_the_image_package_is_the_one_read_for_bases(self) -> None:
        listings = [
            [api_item(1, "latest")],
            [api_item(1, "latest"), api_item(2, "stable-8-abc")],
        ]

        class TwoListings(FakeApi):
            def __call__(self, method: str, path: str, token: str):
                if method == "GET" and f"/container/{IMAGE}/" in path:
                    page = int(path.rsplit("page=", 1)[1])
                    self.pages[IMAGE] = [listings[min(self.listed, 1)]]
                    self.listed += page == 1
                return super().__call__(method, path, token)

        api = TwoListings(self.pages)
        api.listed = 0
        packages = f"{IMAGE} {IMAGE} {HELD_BASE_PACKAGE}"
        output = run_held(api, delete=False, registry=self.registry, packages=packages)
        self.assertIn("\n  delete 60 ", output)


class RegistryGet(unittest.TestCase):
    def test_the_token_is_not_forwarded_on_a_redirect(self) -> None:
        # A blob read is redirected to storage; the registry token stays behind.
        seen = []

        class Response(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def urlopen(req, timeout):
            seen.append(req)
            return Response(b"{}")

        with mock.patch.object(prune_registry.urllib.request, "urlopen", urlopen):
            prune_registry._registry_get("https://ghcr.io/v2/x/blobs/sha256:1", "a/b", "tok")
            prune_registry._registry_get("https://ghcr.io/token")
        self.assertEqual(seen[0].unredirected_hdrs, {"Authorization": "Bearer tok"})
        self.assertNotIn("Authorization", seen[0].headers)
        self.assertEqual(seen[0].get_header("Accept"), "a/b")
        self.assertEqual(seen[1].unredirected_hdrs, {})
        self.assertEqual(seen[1].headers, {})

    def test_a_registry_read_gives_up_after_thirty_seconds(self) -> None:
        timeouts = []

        def urlopen(req, timeout):
            timeouts.append(timeout)
            return io.BytesIO(b"{}")

        with mock.patch.object(prune_registry.urllib.request, "urlopen", urlopen):
            prune_registry._registry_get("https://ghcr.io/token")
        self.assertEqual(timeouts, [30])


if __name__ == "__main__":
    unittest.main()
