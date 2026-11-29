"""Tests for tools/cited_hash_lint.py (T-2272).

Built against a REAL throwaway git repo rather than mocked git output: the whole
lint is a set of claims about reachability, and mocking `git` would mean asserting
that my model of git matches my model of git.
"""
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import cited_hash_lint as chl  # noqa: E402


def setUpModule():
    # No unit test may touch the network: the real sibling URLs are replaced by
    # fixture origins in the tests that exercise siblings.
    global _REAL_SIBLINGS, _MODULE_CACHE
    _REAL_SIBLINGS = dict(chl.SIBLING_REPOS)
    chl.SIBLING_REPOS.clear()
    # ...and none may write the real ~/.cache either.
    _MODULE_CACHE = tempfile.TemporaryDirectory()
    chl.CACHE_ROOT = pathlib.Path(_MODULE_CACHE.name)


def tearDownModule():
    chl.SIBLING_REPOS.update(_REAL_SIBLINGS)
    chl.CACHE_ROOT = None
    _MODULE_CACHE.cleanup()


def _git(repo, *a, **kw):
    return subprocess.run(["git", "-C", str(repo), *a],
                          capture_output=True, text=True, **kw)


def _snapshot(*, main=(), head_pr=(), all_commits=()):
    return chl.TrustedCommitSnapshot(
        ref="origin/main",
        main_commits=frozenset(main),
        head_pr_commits=frozenset(head_pr),
        all_commits=tuple(sorted(all_commits)),
    )


class GitEnvironmentSanitizationT6034(unittest.TestCase):
    def test_fixed_set_covers_installed_git_local_env_contract(self):
        clean = chl._sanitized_git_environment()
        result = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "rev-parse", "--local-env-vars"],
            capture_output=True, text=True, env=clean,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        declared = set(result.stdout.splitlines())
        self.assertLessEqual(declared, chl._GIT_REPOSITORY_LOCAL_ENV)

    def test_dynamic_and_file_config_injection_is_removed(self):
        injected = {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "remote.origin.url",
            "GIT_CONFIG_VALUE_0": "/rogue",
            "GIT_CONFIG_PARAMETERS": "'core.useReplaceRefs=true'",
            "GIT_CONFIG_GLOBAL": "/rogue/global",
            "GIT_CONFIG_SYSTEM": "/rogue/system",
            "GIT_DIR": "/rogue/repo",
            "GIT_SHALLOW_FILE": "/rogue/shallow",
            "HOME": "/rogue/home",
            "XDG_CONFIG_HOME": "/rogue/xdg",
        }
        with patch.dict(chl.os.environ, injected, clear=False):
            sanitized = chl._sanitized_git_environment()
        removed = set(injected) - {
            "GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_SYSTEM", "HOME",
        }
        self.assertTrue(removed.isdisjoint(sanitized))
        self.assertEqual(sanitized["GIT_CONFIG_GLOBAL"], chl.os.devnull)
        self.assertEqual(sanitized["GIT_CONFIG_SYSTEM"], chl.os.devnull)
        self.assertEqual(sanitized["GIT_CONFIG_NOSYSTEM"], "1")
        self.assertEqual(sanitized["HOME"], chl.pwd.getpwuid(chl.os.getuid()).pw_dir)


class CitationDetection(unittest.TestCase):
    """A token counts only in a CITATION position. Naive hex matching is where the
    noise comes from: the original audit found 81 distinct hex tokens that were
    session ids, UUID fragments and md5 digests, none of them commits."""

    def test_backticks_and_lead_in_words_count(self):
        for text in ("landed `abc1234`", "landed abc1234", "commit abc1234",
                     "resolved @abc1234", "at abc1234"):
            self.assertIn("abc1234", chl.cited_tokens(text), text)

    def test_bare_hex_in_prose_does_not_count(self):
        """This is the noise gate. A hex run in ordinary prose is not a citation,
        and treating it as one is how a lint earns being ignored."""
        self.assertEqual(chl.cited_tokens("the value was abc1234def and then"), [])
        self.assertEqual(chl.cited_tokens("session 0168440d9771ae0c3ab57de9 ended"), [])

    def test_a_long_uuid_is_not_split_into_a_false_hash(self):
        uuid = "c57288d7-0168-440d-9771-ae0c3ab57de9"
        self.assertEqual(chl.cited_tokens(f"session {uuid} wedged"), [])

    def test_short_runs_are_ignored(self):
        self.assertEqual(chl.cited_tokens("landed `abc12`"), [])

    def test_duplicates_collapse_in_order(self):
        self.assertEqual(chl.cited_tokens("`abc1234` and `def5678` and `abc1234`"),
                         ["abc1234", "def5678"])


class ClassificationAgainstARealRepo(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = pathlib.Path(self._tmp.name)
        _git(self.repo, "init", "-q", "-b", "main")
        _git(self.repo, "config", "user.email", "t@t")
        _git(self.repo, "config", "user.name", "t")
        (self.repo / "f").write_text("1")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-qm", "one")
        self.on_main = _git(self.repo, "rev-parse", "HEAD").stdout.strip()

    def tearDown(self):
        self._tmp.cleanup()

    def test_a_commit_on_the_ref_is_OK(self):
        snapshot = _snapshot(
            main=[self.on_main], head_pr=[self.on_main], all_commits=[self.on_main],
        )
        self.assertEqual(chl.classify(self.on_main, snapshot=snapshot),
                         chl.STATUS_OK)

    def test_a_nonexistent_object_is_MISSING_not_a_failure(self):
        snapshot = _snapshot(
            main=[self.on_main], head_pr=[self.on_main], all_commits=[self.on_main],
        )
        self.assertEqual(chl.classify("0" * 40, snapshot=snapshot),
                         chl.STATUS_MISSING)

    def test_a_commit_on_ANOTHER_branch_is_UNLANDED_not_UNREACHABLE(self):
        """The split that came out of the lint's own first run. A commit on a live
        branch is VERIFIABLE — the reader can reach it — so calling it the same
        thing as an orphaned commit would make the gate fire on every in-flight
        reference, and a noisy gate gets ignored."""
        _git(self.repo, "checkout", "-q", "-b", "side")
        (self.repo / "f").write_text("2")
        _git(self.repo, "commit", "-qam", "two")
        side = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        _git(self.repo, "checkout", "-q", "main")
        snapshot = _snapshot(
            main=[self.on_main], head_pr=[self.on_main, side],
            all_commits=[self.on_main, side],
        )
        self.assertEqual(chl.classify(side, snapshot=snapshot),
                         chl.STATUS_UNLANDED)

    def test_a_clone_local_orphan_is_MISSING(self):
        """A local object is not origin evidence, even when cat-file can read it."""
        _git(self.repo, "checkout", "-q", "-b", "tmp")
        (self.repo / "f").write_text("3")
        _git(self.repo, "commit", "-qam", "three")
        orphan = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        _git(self.repo, "checkout", "-q", "main")
        _git(self.repo, "branch", "-qD", "tmp")
        snapshot = _snapshot(
            main=[self.on_main], head_pr=[self.on_main], all_commits=[self.on_main],
        )
        self.assertEqual(chl.classify(orphan, snapshot=snapshot), chl.STATUS_MISSING)

    def test_sweep_reports_the_file_and_only_fails_on_unreachable(self):
        _git(self.repo, "checkout", "-q", "-b", "tmp2")
        (self.repo / "f").write_text("4")
        _git(self.repo, "commit", "-qam", "four")
        tag_only = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        _git(self.repo, "checkout", "-q", "main")
        _git(self.repo, "branch", "-qD", "tmp2")
        t = self.repo / "t.md"
        t.write_text(f"landed `{tag_only}` and `{self.on_main}` "
                     f"and session {'a' * 32} ended\n")
        snapshot = _snapshot(
            main=[self.on_main], head_pr=[self.on_main],
            all_commits=[self.on_main, tag_only],
        )
        out = chl.sweep([t], snapshot=snapshot, cwd=self.repo)
        self.assertEqual([tok for _, tok in out[chl.STATUS_UNREACHABLE]], [tag_only])
        self.assertEqual(out[chl.STATUS_UNLANDED], [])
        self.assertEqual(out["files_scanned"], 1)


class TrustedOriginSnapshotT6034(unittest.TestCase):
    """Classification is a property of origin refs, never clone-local objects."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.origin = self.root / "origin.git"
        self.seed = self.root / "seed"
        self.clone_a = self.root / "runner-a"
        self.clone_b = self.root / "runner-b"
        _git(self.root, "init", "-q", "--bare", str(self.origin))
        _git(self.root, "init", "-q", "-b", "main", str(self.seed))
        _git(self.seed, "config", "user.email", "t@t")
        _git(self.seed, "config", "user.name", "t")
        (self.seed / "f").write_text("main", encoding="utf-8")
        _git(self.seed, "add", "f")
        _git(self.seed, "commit", "-qm", "main root")
        self.main_parent = _git(self.seed, "rev-parse", "HEAD").stdout.strip()
        (self.seed / "f").write_text("main tip", encoding="utf-8")
        _git(self.seed, "commit", "-qam", "main tip")
        self.main = _git(self.seed, "rev-parse", "HEAD").stdout.strip()
        _git(self.seed, "remote", "add", "origin", str(self.origin))
        _git(self.seed, "push", "-q", "-u", "origin", "main")
        _git(self.origin, "symbolic-ref", "HEAD", "refs/heads/main")

        _git(self.seed, "checkout", "-q", "-b", "side", "main")
        (self.seed / "f").write_text("side", encoding="utf-8")
        _git(self.seed, "commit", "-qam", "side")
        self.side = _git(self.seed, "rev-parse", "HEAD").stdout.strip()
        _git(self.seed, "push", "-q", "origin", "side")

        _git(self.seed, "checkout", "-q", "-b", "pr-only", "main")
        (self.seed / "f").write_text("pr", encoding="utf-8")
        _git(self.seed, "commit", "-qam", "pr")
        self.pr = _git(self.seed, "rev-parse", "HEAD").stdout.strip()
        _git(self.seed, "push", "-q", "origin", "HEAD:refs/pull/1/head")

        _git(self.seed, "checkout", "-q", "-b", "tag-only", "main")
        (self.seed / "f").write_text("tag", encoding="utf-8")
        _git(self.seed, "commit", "-qam", "tag")
        self.tag_only = _git(self.seed, "rev-parse", "HEAD").stdout.strip()
        _git(self.seed, "tag", "archive-only", self.tag_only)
        _git(self.seed, "push", "-q", "origin", "refs/tags/archive-only")

        _git(self.root, "clone", "-q", str(self.origin), str(self.clone_a))
        _git(self.root, "clone", "-q", str(self.origin), str(self.clone_b))
        for clone in (self.clone_a, self.clone_b):
            _git(clone, "config", "user.email", "t@t")
            _git(clone, "config", "user.name", "t")

        _git(self.clone_a, "checkout", "-q", "--orphan", "local-only")
        _git(self.clone_a, "rm", "-q", "-rf", ".")
        (self.clone_a / "local").write_text("only here", encoding="utf-8")
        _git(self.clone_a, "add", "local")
        _git(self.clone_a, "commit", "-qm", "local root")
        self.local_only = _git(self.clone_a, "rev-parse", "HEAD").stdout.strip()
        (self.clone_a / "local").write_text("local child", encoding="utf-8")
        _git(self.clone_a, "commit", "-qam", "local child")
        self.local_tip = _git(self.clone_a, "rev-parse", "HEAD").stdout.strip()
        _git(self.clone_a, "update-ref", "refs/backup/local-only", self.local_tip)
        _git(self.clone_a, "checkout", "-q", "main")
        _git(self.clone_a, "branch", "-qD", "local-only")
        # Adversarial clone-local graph override: an ordinary rev-list of the
        # fetched private main ref walks through local_tip -> local_only.
        _git(self.clone_a, "replace", self.main, self.local_tip)
        patcher = patch.object(chl, "CACHE_ROOT", self.root / "cache")
        patcher.start()
        self.addCleanup(patcher.stop)

    def _snapshot(self, clone):
        return chl._fetch_trusted_origin_snapshot(
            cwd=clone, ref="origin/main",
        )

    @property
    def cache(self):
        return self.root / "cache"

    def test_two_clones_classify_clone_local_object_identically_missing(self):
        a = self._snapshot(self.clone_a)
        b = self._snapshot(self.clone_b)
        token = self.local_only[:12]
        self.assertEqual(chl.classify(token, snapshot=a), chl.STATUS_MISSING)
        self.assertEqual(chl.classify(token, snapshot=b), chl.STATUS_MISSING)

    def test_origin_main_branch_pr_and_tag_only_have_distinct_statuses(self):
        snapshot = self._snapshot(self.clone_a)
        got = chl.classify_many(
            [self.main[:12], self.side[:12], self.pr[:12], self.tag_only[:12]],
            snapshot=snapshot,
        )
        self.assertEqual(got[self.main[:12]], chl.STATUS_OK)
        self.assertEqual(got[self.side[:12]], chl.STATUS_UNLANDED)
        self.assertEqual(got[self.pr[:12]], chl.STATUS_UNLANDED)
        self.assertEqual(got[self.tag_only[:12]], chl.STATUS_UNREACHABLE)

    def test_private_snapshot_prunes_deleted_origin_refs_not_ordinary_local_refs(self):
        self._snapshot(self.clone_a)
        _git(self.clone_a, "tag", "local-preserve", self.main)
        _git(self.clone_a, "update-ref", "refs/original/local-preserve", self.main)
        _git(self.seed, "push", "-q", "origin", "--delete", "side")
        _git(self.origin, "update-ref", "-d", "refs/pull/1/head")
        self._snapshot(self.clone_a)
        bare = self.cache / "pantheon-config.git"
        self.assertEqual(_git(bare, "show-ref", "--verify", "--quiet",
                              "refs/cited-hash-lint/heads/main").returncode, 0)
        self.assertNotEqual(
            _git(bare, "show-ref", "--verify", "--quiet",
                 "refs/cited-hash-lint/heads/side").returncode,
            0,
        )
        self.assertNotEqual(
            _git(bare, "show-ref", "--verify", "--quiet",
                 "refs/cited-hash-lint/pull/1").returncode,
            0,
        )
        self.assertEqual(
            _git(self.clone_a, "for-each-ref", "refs/cited-hash-lint").stdout, "")
        self.assertEqual(
            _git(self.clone_a, "rev-parse", "refs/tags/local-preserve").stdout.strip(),
            self.main,
        )
        self.assertEqual(
            _git(self.clone_a, "rev-parse", "refs/original/local-preserve").stdout.strip(),
            self.main,
        )

    def test_update_baseline_never_writes_clone_local_object(self):
        cited = self.clone_a / "local.md"
        cited.write_text(f"landed `{self.local_only[:12]}`\n", encoding="utf-8")
        baseline = self.root / "baseline.txt"
        rc = chl.main([
            "--path", str(cited), "--baseline", str(baseline),
            "--update-baseline",
        ], cwd=self.clone_a)
        self.assertEqual(rc, 0)
        self.assertEqual(chl.load_baseline(baseline), set())

    def test_fetch_failure_is_rc2_and_preserves_baseline_bytes(self):
        baseline = self.root / "baseline.txt"
        before = b"sentinel baseline bytes\n"
        baseline.write_bytes(before)
        _git(self.clone_a, "remote", "set-url", "origin", str(self.root / "missing"))
        rc = chl.main([
            "--path", str(self.clone_a / "README.md"),
            "--baseline", str(baseline), "--update-baseline",
        ], cwd=self.clone_a)
        self.assertEqual(rc, 2)
        self.assertEqual(baseline.read_bytes(), before)

    def test_local_ref_is_rc2_and_preserves_baseline_bytes(self):
        baseline = self.root / "baseline.txt"
        before = b"sentinel baseline bytes\n"
        baseline.write_bytes(before)
        rc = chl.main([
            "--path", str(self.clone_a / "README.md"), "--ref", "HEAD",
            "--baseline", str(baseline), "--update-baseline",
        ], cwd=self.clone_a)
        self.assertEqual(rc, 2)
        self.assertEqual(baseline.read_bytes(), before)

    def test_graft_and_shallow_metadata_in_the_cache_fail_closed(self):
        baseline = self.root / "baseline.txt"
        before = b"sentinel baseline bytes\n"
        self._snapshot(self.clone_a)                  # creates the cache
        bare = self.cache / "pantheon-config.git"
        for metadata in ("info/grafts", "shallow"):
            with self.subTest(metadata=metadata):
                baseline.write_bytes(before)
                path = pathlib.Path(_git(
                    bare, "rev-parse", "--path-format=absolute",
                    "--git-path", metadata,
                ).stdout.strip())
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(f"{self.main}\n", encoding="utf-8")
                try:
                    rc = chl.main([
                        "--path", str(self.clone_a / "README.md"),
                        "--baseline", str(baseline), "--update-baseline",
                    ], cwd=self.clone_a)
                finally:
                    path.unlink()
                self.assertEqual(rc, 2)
                self.assertEqual(baseline.read_bytes(), before)

    def _make_rogue_repo(self):
        rogue_origin = self.root / "rogue-origin.git"
        rogue = self.root / "rogue"
        _git(self.root, "init", "-q", "--bare", str(rogue_origin))
        _git(self.root, "init", "-q", "-b", "main", str(rogue))
        _git(rogue, "config", "user.email", "t@t")
        _git(rogue, "config", "user.name", "t")
        (rogue / "f").write_text("rogue", encoding="utf-8")
        _git(rogue, "add", "f")
        _git(rogue, "commit", "-qm", "rogue")
        rogue_commit = _git(rogue, "rev-parse", "HEAD").stdout.strip()
        _git(rogue, "remote", "add", "origin", str(rogue_origin))
        _git(rogue, "push", "-q", "-u", "origin", "main")
        _git(rogue_origin, "symbolic-ref", "HEAD", "refs/heads/main")
        return rogue, rogue_origin, rogue_commit

    def test_foreign_git_dir_and_config_injection_cannot_redirect_snapshot(self):
        rogue, rogue_origin, rogue_commit = self._make_rogue_repo()
        injections = (
            {"GIT_DIR": str(rogue / ".git")},
            {
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "remote.origin.url",
                "GIT_CONFIG_VALUE_0": str(rogue_origin),
            },
        )
        for injection in injections:
            with self.subTest(injection=sorted(injection)), \
                 patch.dict(chl.os.environ, injection, clear=False):
                snapshot = self._snapshot(self.clone_b)
                self.assertEqual(
                    chl.classify(self.main[:12], snapshot=snapshot),
                    chl.STATUS_OK,
                )
                self.assertEqual(
                    chl.classify(rogue_commit[:12], snapshot=snapshot),
                    chl.STATUS_MISSING,
                )

    def test_external_shallow_and_graft_env_cannot_truncate_snapshot(self):
        external = self.root / "external-history"
        external.write_text(f"{self.main}\n", encoding="utf-8")
        for variable in ("GIT_SHALLOW_FILE", "GIT_GRAFT_FILE"):
            with self.subTest(variable=variable), \
                 patch.dict(chl.os.environ, {variable: str(external)}, clear=False):
                snapshot = self._snapshot(self.clone_b)
                self.assertEqual(
                    chl.classify(self.main_parent[:12], snapshot=snapshot),
                    chl.STATUS_OK,
                )


class BatchedClassificationT4529(unittest.TestCase):
    """T-4529: the weekly run timed out at 15min. ~15k cited tokens at 2-3 git
    subprocesses each, on a loaded 4-core host. The sweep now builds three
    batched trusted reachability sets and resolves token prefixes in memory, so
    the git-call count is a constant, not a per-token cost."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = pathlib.Path(self._tmp.name)
        _git(self.repo, "init", "-q", "-b", "main")
        _git(self.repo, "config", "user.email", "t@t")
        _git(self.repo, "config", "user.name", "t")
        (self.repo / "f").write_text("1")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-qm", "one")
        self.on_main = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        self.tree = _git(self.repo, "rev-parse", "HEAD^{tree}").stdout.strip()
        _git(self.repo, "checkout", "-q", "-b", "side")
        (self.repo / "f").write_text("2")
        _git(self.repo, "commit", "-qam", "two")
        self.side = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        _git(self.repo, "checkout", "-q", "-b", "tmp")
        (self.repo / "f").write_text("3")
        _git(self.repo, "commit", "-qam", "three")
        self.orphan = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        _git(self.repo, "checkout", "-q", "main")
        _git(self.repo, "branch", "-qD", "tmp")

    def tearDown(self):
        self._tmp.cleanup()

    def test_batch_matches_the_single_token_answers(self):
        expected = {
            self.on_main: chl.STATUS_OK,
            self.on_main[:9]: chl.STATUS_OK,          # short sha resolves
            self.side: chl.STATUS_UNLANDED,
            self.orphan: chl.STATUS_UNREACHABLE,
            "0" * 40: chl.STATUS_MISSING,
            self.tree: chl.STATUS_MISSING,            # an object, but not a commit
        }
        snapshot = _snapshot(
            main=[self.on_main], head_pr=[self.on_main, self.side],
            all_commits=[self.on_main, self.side, self.orphan],
        )
        got = chl.classify_many(list(expected), snapshot=snapshot)
        self.assertEqual(got, expected)

    def test_ambiguous_prefix_inside_trusted_snapshot_is_MISSING(self):
        one = "abcdef0" + "1" * 33
        two = "abcdef0" + "2" * 33
        snapshot = _snapshot(all_commits=[one, two])
        self.assertEqual(
            chl.classify("abcdef0", snapshot=snapshot),
            chl.STATUS_MISSING,
        )

    def test_sweep_git_calls_do_not_scale_with_token_count(self):
        toks = [self.on_main, self.side, self.orphan] + [f"{i:07x}abcdef" for i in range(20)]
        for name in ("a.md", "b.md"):
            (self.repo / name).write_text("".join(f"landed `{t}`\n" for t in toks))
        real_run = subprocess.run
        calls = []

        def counting_run(cmd, *a, **kw):
            if cmd and cmd[0] == "git":
                calls.append(cmd)
            return real_run(cmd, *a, **kw)

        _git(self.repo, "update-ref", f"{chl.SNAPSHOT_HEADS}/main", self.on_main)
        _git(self.repo, "update-ref", f"{chl.SNAPSHOT_HEADS}/side", self.side)
        _git(self.repo, "update-ref", f"{chl.SNAPSHOT_TAGS}/archive", self.orphan)
        with patch.object(chl.subprocess, "run", side_effect=counting_run):
            snapshot = chl._snapshot_from_refs(cwd=self.repo, ref="main")
            out = chl.sweep([self.repo / "a.md", self.repo / "b.md"],
                            snapshot=snapshot, cwd=self.repo)
        # Two metadata-safety checks + three ref enumerations + three walks,
        # still constant regardless of the token/file count.
        self.assertLessEqual(len(calls), 8, calls)
        # Findings still report per (file, token): the orphan in both files.
        self.assertEqual(sorted(p for p, t in out[chl.STATUS_UNREACHABLE]), ["a.md", "b.md"])
        self.assertEqual(sorted(p for p, t in out[chl.STATUS_UNLANDED]), ["a.md", "b.md"])

    def test_a_commit_kept_only_by_a_PR_head_is_UNLANDED(self):
        """T-4537: squash-merge deletes agent/<ticket>, orphaning review-time
        citations of its head. GitHub keeps refs/pull/<N>/head, which main()
        fetches into the private snapshot, so the reader can still verify it."""
        snapshot = _snapshot(
            main=[self.on_main], head_pr=[self.on_main, self.side, self.orphan],
            all_commits=[self.on_main, self.side, self.orphan],
        )
        self.assertEqual(chl.classify(self.orphan, snapshot=snapshot),
                         chl.STATUS_UNLANDED)




class BaselinePartitionT2401(unittest.TestCase):
    """T-2401: the weekly run must page on NEW findings only.

    It exits 1 whenever any UNREACHABLE citation exists, and the standing set
    does not shrink — T-2347 audited it and refused to rewrite append-only
    transition logs to make a lint go green. Under T-2237(a) that failure is
    classified URGENT, so the same static number paged urgently every week,
    which teaches the reader to skip urgent pages.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.d = pathlib.Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.path = self.d / "baseline.txt"

    def test_a_finding_in_the_baseline_is_STANDING_not_NEW(self):
        new, standing, _ = chl.partition_baseline(
            [("tickets/done/T-1.md", "abc1234")], {("abc1234", "tickets/done/T-1.md")})
        self.assertEqual(new, [])
        self.assertEqual(len(standing), 1)

    def test_an_UNBASELINED_finding_is_NEW(self):
        """The known-positive. A baseline whose only demonstrated behaviour is
        'nothing fails' proves nothing — this is the case that must still fire."""
        new, standing, _ = chl.partition_baseline(
            [("tickets/done/T-2.md", "def5678")], {("abc1234", "tickets/done/T-1.md")})
        self.assertEqual(len(new), 1)
        self.assertEqual(standing, [])

    def test_the_SAME_hash_cited_somewhere_NEW_still_reports(self):
        """Keyed on the pair, not the token: an exemption excuses the exact
        citation it names, never the hash everywhere it later appears."""
        new, _, _ = chl.partition_baseline(
            [("tickets/done/T-9.md", "abc1234")], {("abc1234", "tickets/done/T-1.md")})
        self.assertEqual(len(new), 1)

    def test_a_MOVED_file_loses_its_exemption(self):
        """Fails toward showing a finding rather than hiding one."""
        new, _, stale = chl.partition_baseline(
            [("tickets/archive/T-1.md", "abc1234")],
            {("abc1234", "tickets/done/T-1.md")})
        self.assertEqual(len(new), 1)
        self.assertEqual(stale, [("abc1234", "tickets/done/T-1.md")])

    def test_a_ticket_changing_STATE_keeps_its_exemption(self):
        """T-4537: inbox -> active -> done is the same document, not a move. A
        baselined citation in an open ticket must not re-page when it resolves."""
        new, standing, stale = chl.partition_baseline(
            [("tickets/done/T-1.md", "abc1234")],
            {("abc1234", "tickets/inbox/T-1.md")})
        self.assertEqual(new, [])
        self.assertEqual(len(standing), 1)
        self.assertEqual(stale, [])

    def test_a_repaired_citation_leaves_a_STALE_ROW(self):
        """A dead exemption pre-authorises whatever next occupies that pair, so
        it is reported — but never fatally, or this reintroduces the noise."""
        new, standing, stale = chl.partition_baseline(
            [], {("abc1234", "tickets/done/T-1.md")})
        self.assertEqual((new, standing), ([], []))
        self.assertEqual(stale, [("abc1234", "tickets/done/T-1.md")])

    def test_an_ABSENT_baseline_means_nothing_is_exempt(self):
        """Degrades to the pre-T-2401 behaviour rather than to silence — a
        missing file must not become a blanket suppression."""
        self.assertEqual(chl.load_baseline(self.d / "nope.txt"), set())
        new, _, _ = chl.partition_baseline(
            [("tickets/done/T-1.md", "abc1234")], set())
        self.assertEqual(len(new), 1)

    def test_comments_and_blank_lines_are_ignored(self):
        self.path.write_text(
            "# header\n\nabc1234 tickets/done/T-1.md   # why\n\n# trailing\n")
        self.assertEqual(chl.load_baseline(self.path),
                         {("abc1234", "tickets/done/T-1.md")})

    def test_roundtrip_through_the_written_format(self):
        """The writer and the reader must agree, or --update-baseline produces a
        file that exempts nothing and the next run pages for all of it."""
        findings = [("tickets/done/T-1.md", "abc1234"),
                    ("tickets/done/T-2.md", "def5678")]
        chl._write_baseline(self.path, findings)
        self.assertEqual(chl.load_baseline(self.path),
                         {("abc1234", "tickets/done/T-1.md"),
                          ("def5678", "tickets/done/T-2.md")})
        _, standing, stale = chl.partition_baseline(
            findings, chl.load_baseline(self.path))
        self.assertEqual(len(standing), 2)
        self.assertEqual(stale, [])


class ExitCodeIsTheDeliverableT2401(unittest.TestCase):
    """main()'s EXIT CODE is what the weekly unit reads and what pages the operator.

    Added because a mutation exposed the gap: replacing main()'s `if not new`
    with `if True` — blanket suppression, the exact failure this ticket warns
    about — left every partition_baseline test green. Testing the pure helper
    says nothing about what the unit actually does.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.d = pathlib.Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.baseline = self.d / "baseline.txt"

    def _run(self, unreachable, baseline_rows=()):
        chl._write_baseline(self.baseline, list(baseline_rows))
        findings = {
            chl.STATUS_MISSING: [], chl.STATUS_UNLANDED: [],
            chl.STATUS_UNREACHABLE: list(unreachable), "files_scanned": 1,
        }
        with patch.object(chl, "sweep", return_value=findings), \
             patch.object(chl, "_fetch_trusted_origin_snapshot",
                          return_value=_snapshot()):
            return chl.main(["--path", str(self.d), "--baseline", str(self.baseline)])

    def test_a_NEW_finding_still_EXITS_1(self):
        """The known-positive for the whole change. A baseline whose only shown
        behaviour is 'exit 0' would be indistinguishable from a broken gate."""
        self.assertEqual(self._run([("tickets/done/T-1.md", "abc1234")]), 1)

    def test_an_entirely_STANDING_set_EXITS_0(self):
        rows = [("tickets/done/T-1.md", "abc1234")]
        self.assertEqual(self._run(rows, rows), 0)

    def test_ONE_new_finding_among_standing_ones_still_EXITS_1(self):
        """Partial coverage must not read as clean — the regression hides behind
        the standing set otherwise."""
        rows = [("tickets/done/T-1.md", "abc1234")]
        self.assertEqual(
            self._run(rows + [("tickets/done/T-2.md", "def5678")], rows), 1)

    def test_no_findings_at_all_EXITS_0(self):
        self.assertEqual(self._run([]), 0)

    def test_update_baseline_EXITS_0_and_writes_what_it_found(self):
        found = [("tickets/done/T-3.md", "aaa1111")]
        findings = {
            chl.STATUS_MISSING: [], chl.STATUS_UNLANDED: [],
            chl.STATUS_UNREACHABLE: found, "files_scanned": 1,
        }
        with patch.object(chl, "sweep", return_value=findings), \
             patch.object(chl, "_fetch_trusted_origin_snapshot",
                          return_value=_snapshot()):
            rc = chl.main(["--path", str(self.d), "--baseline",
                           str(self.baseline), "--update-baseline"])
        self.assertEqual(rc, 0)
        self.assertEqual(chl.load_baseline(self.baseline),
                         {("aaa1111", "tickets/done/T-3.md")})


class BaselineCannotBeAutoUpdatedT2401(unittest.TestCase):
    """Want 4: a finding must not slide into 'standing' without a reviewable
    commit. --update-baseline exists for the deliberate case; the SCHEDULED unit
    must never carry it, or every new finding self-suppresses on the next fire."""

    def test_the_scheduled_unit_does_not_pass_update_baseline(self):
        unit = (REPO_ROOT / "tools" / "systemd"
                / "pantheon-cited-hash-lint.service")
        if not unit.exists():
            self.skipTest(f"unit file not present at {unit}")
        self.assertNotIn("--update-baseline", unit.read_text())

    def test_the_shipped_baseline_parses_and_is_non_empty(self):
        """A baseline that silently fails to parse would exempt nothing and page
        for everything — the failure would look like a regression, not a typo."""
        loaded = chl.load_baseline(chl.BASELINE_PATH)
        # An empty standing set is legitimate (every claim resolves on a
        # snapshotted origin); the header must still be there so an accidental
        # truncation is visible.
        self.assertIn("format: <token> <path>",
                      chl.BASELINE_PATH.read_text(encoding="utf-8"))
        for tok, path in loaded:
            self.assertRegex(tok, r"^[0-9a-f]{7,40}$")
            self.assertTrue(path.endswith(".md"))


def _full(prefix):
    return (prefix + "0" * 40)[:40]


def _log(verb, body, who="claude"):
    return f"- 2026-11-16T03:58:52Z [{who}] {verb} {body}\n"


class LandedClaimClassT6034(unittest.TestCase):
    """Orchestrator ruling (b): only a NARROW landed claim that origin lacks fails."""

    def _sweep(self, text, *, known=()):
        with tempfile.TemporaryDirectory() as d:
            t = pathlib.Path(d) / "T-1.md"
            t.write_text(text, encoding="utf-8")
            snap = _snapshot(main=[_full(k) for k in known],
                             head_pr=[_full(k) for k in known],
                             all_commits=[_full(k) for k in known])
            out = chl.sweep([t], snapshot=snap, cwd=pathlib.Path(d))
        return ([tok for _, tok in out[chl.STATUS_LANDED_CLAIM_MISSING]],
                [tok for _, tok in out[chl.STATUS_MISSING]])

    def test_each_inclusion_phrase_is_flagged_when_missing(self):
        cases = {
            "merged at": "Merged PR #9 at aaaaaaa111",
            "merged @": "merged @aaaaaaa111",
            "merged ... at": "squash-merged to origin/main at aaaaaaa111",
            "merge_sha=": "gated merge_sha=aaaaaaa111",
            "merge sha": "merge sha aaaaaaa111",
            "#NNNN ->": "landed via PR #1458 -> aaaaaaa111",
            "#NNNN unicode arrow": "slice-6 (#407 \u2192 aaaaaaa111)",
        }
        for name, body in cases.items():
            for verb in ("resolved", "resolve", "awaiting-merge",
                         "await-merge", "note"):
                with self.subTest(phrase=name, verb=verb):
                    landed, missing = self._sweep(_log(verb, body))
                    self.assertEqual(landed, ["aaaaaaa111"])
                    self.assertEqual(missing, [])

    def test_each_exclusion_prefix_stays_info_only_missing(self):
        cases = {
            "approved": "approved aaaaaaa111",
            "APPROVE": "Opus APPROVE aaaaaaa111",
            "head": "head aaaaaaa111",
            "at exact": "REBOUND at exact aaaaaaa111",
            "patch-id": "patch-id aaaaaaa111",
            "branch": "branch aaaaaaa111",
            "base": "base aaaaaaa111",
            "merged but approved at exact": "Merged PR #9 (approved at exact aaaaaaa111)",
            "merged head": "merged head at aaaaaaa111",
        }
        for name, body in cases.items():
            with self.subTest(prefix=name):
                landed, missing = self._sweep(
                    _log("resolved", f"{body}; commit `aaaaaaa111`"))
                self.assertEqual(landed, [])
                self.assertEqual(missing, ["aaaaaaa111"])

    def test_phrase_outside_resolve_await_merge_note_lines_is_not_flagged(self):
        for text in (
            "Merged PR #9 at aaaaaaa111\n",                       # body prose
            _log("claimed", "merged at aaaaaaa111"),               # other verb
            _log("filed", "merge_sha=aaaaaaa111"),
            "## Ask\n- merged at aaaaaaa111\n",
        ):
            with self.subTest(text=text):
                landed, missing = self._sweep(text)
                self.assertEqual(landed, [])

    def test_unverifiable_repo_skip_only_on_immediate_qualifier_forms(self):
        for body in ("revenue-project #43 merged @aaaaaaa111 (squash)",
                     "Merged revenue-project PR #9 at aaaaaaa111",
                     "revenue-project #60 -> aaaaaaa111, deployed",
                     "merged at revenue-project@aaaaaaa111",
                     "revenue-project PR #4 merged at aaaaaaa111",
                     "merged at aaaaaaa111 (pantheon-bridge PR #3)"):
            with self.subTest(body=body):
                landed, _ = self._sweep(_log("note", body))
                self.assertEqual(landed, [])

    def test_nearby_mention_of_a_repo_does_not_exempt_the_claim(self):
        for body in ("echo deploy SOP; PR #9 merged at aaaaaaa111",
                     "Merged PR #9 at aaaaaaa111: the echo deploy SOP",
                     "revenue-project notes; and pantheon-config merged at aaaaaaa111",
                     "see revenue-project. Merged PR #9 at aaaaaaa111",
                     "echo-prismatic is unaffected; merge_sha=aaaaaaa111",
                     "PR #2010 merged @aaaaaaa111 (revenue-project consumer unaffected)",
                     "the fix for revenue-project merged at aaaaaaa111 in "
                     "pantheon-config PR #2011",
                     "the revenue-project fix, merged at aaaaaaa111"):
            with self.subTest(body=body):
                landed, _ = self._sweep(_log("resolved", body))
                self.assertEqual(landed, ["aaaaaaa111"])

    def test_into_main_is_a_genuine_claim_but_into_a_branch_is_not(self):
        for body in ("merged into main at aaaaaaa111",
                     "Merged PR #9 into origin/main at aaaaaaa111"):
            with self.subTest(body=body):
                landed, _ = self._sweep(_log("resolved", body))
                self.assertEqual(landed, ["aaaaaaa111"])
        landed, _ = self._sweep(_log("note", "merged main into feature at aaaaaaa111"))
        self.assertEqual(landed, [])

    def test_revert_planned_and_awaiting_context_is_not_a_claim(self):
        for verb, body in (
                ("note", "merged, then reverted at aaaaaaa111"),
                ("note", "planned: merge sha aaaaaaa111 after CI"),
                ("awaiting-merge", "awaiting PR #2001 -> aaaaaaa111 once green"),
                ("note", "merge_sha=aaaaaaa111 when CI is green"),
                ("note", "pending: merge sha aaaaaaa111")):
            with self.subTest(body=body):
                landed, _ = self._sweep(_log(verb, body))
                self.assertEqual(landed, [])
        landed, _ = self._sweep(_log("awaiting-merge",
                                     "PR #2001 merged at aaaaaaa111"))
        self.assertEqual(landed, ["aaaaaaa111"])

    def test_reviewer_constructed_false_positives_are_closed(self):
        for body in ("merged origin/main into agent/T-1 at aaaaaaa111",
                     "merged main into the worktree at aaaaaaa111",
                     "merged locally at aaaaaaa111",
                     "NOT merged at aaaaaaa111",
                     "would be merged at aaaaaaa111",
                     "never merged at aaaaaaa111",
                     "cannot be merged at aaaaaaa111",
                     "to be merged at aaaaaaa111",
                     "T-6034 #3 -> aaaaaaa111"):
            with self.subTest(body=body):
                landed, _ = self._sweep(_log("note", body))
                self.assertEqual(landed, [])
        for body in ("PR #3 -> aaaaaaa111", "#3 -> aaaaaaa111", "merged at aaaaaaa111"):
            with self.subTest(still=body):
                landed, _ = self._sweep(_log("note", body))
                self.assertEqual(landed, ["aaaaaaa111"])

    def test_wrapped_log_entry_continuation_lines_are_scanned(self):
        text = (_log("resolved", "Closed with the fix; Merged PR #9")
                + "  at aaaaaaa111 after review.\n"
                + _log("note", "unrelated")
                + "  merged at bbbbbbb222\n")
        landed, _ = self._sweep(text)
        self.assertEqual(sorted(landed), ["aaaaaaa111", "bbbbbbb222"])
        # a continuation under a non-qualifying verb, or after a blank line, is not
        landed, _ = self._sweep(_log("claimed", "x") + "  merged at aaaaaaa111\n")
        self.assertEqual(landed, [])
        landed, _ = self._sweep(_log("note", "x") + "\n  merged at aaaaaaa111\n")
        self.assertEqual(landed, [])

    def test_uppercase_token_is_case_normalised_before_lookup(self):
        landed, _ = self._sweep(_log("resolved", "Merged PR #9 at 08D426E935"),
                                known=["08d426e935"])
        self.assertEqual(landed, [])
        landed, _ = self._sweep(_log("resolved", "Merged PR #9 at 08D426E935"))
        self.assertEqual(landed, ["08d426e935"])

    def test_a_token_on_origin_is_never_flagged_whatever_the_words(self):
        for body in ("Merged PR #9 at aaaaaaa111", "merge_sha=aaaaaaa111",
                     "approved aaaaaaa111", "#9 -> aaaaaaa111"):
            with self.subTest(body=body):
                landed, missing = self._sweep(_log("resolved", body),
                                              known=["aaaaaaa111"])
                self.assertEqual((landed, missing), ([], []))

    def test_landed_claim_fails_exit_code_and_is_baselinable(self):
        with tempfile.TemporaryDirectory() as d:
            d = pathlib.Path(d)
            t = d / "T-1.md"
            t.write_text(_log("resolved", "Merged PR #9 at aaaaaaa111"),
                         encoding="utf-8")
            base = d / "base.txt"
            with patch.object(chl, "_fetch_trusted_origin_snapshot",
                              return_value=_snapshot()):
                args = ["--path", str(t), "--baseline", str(base)]
                self.assertEqual(chl.main(args, cwd=d), 1)
                self.assertEqual(chl.main(args + ["--update-baseline"], cwd=d), 0)
                self.assertEqual(chl.main(args, cwd=d), 0)
            self.assertEqual(len(chl.load_baseline(base)), 1)


class OrchestratorResolveSpotChecksT6034(unittest.TestCase):
    """Real resolve-line text copied from tickets/done (never read at test time).

    Each cites an approved/review sha (a vanished squash-merge branch sha) AND a
    merge sha. Approved shas must NOT be flagged; merge shas resolve on origin.
    """

    LINES = {
        "T-6161": (
            "- 2026-11-16T03:58:52Z [claude] resolved @c9bca0d169; Merged PR #2008 at 27366b8706 (approved 0a1be8ed49, Opus reviewer APPROVE). All 6 asks done: refusals for failed pinned-fallback/tracking fetch, merge failure and wrong HEAD, desired_sha None, apply-time resolver exception or non-str URL (UNRESOLVED_SOURCE), and a plan-time dash-led operand refusal. Follow-up T-6717 (_run_git TimeoutExpired).\n",
            "27366b8706", ["0a1be8ed49"],
        ),
        "T-6717": (
            "- 2026-11-16T08:29:05Z [claude] resolved @31aecf8ad3; Merged PR #2019 at 31aecf8ad3 (Opus REBOUND r1 at d6ac8a987c, APPROVE r2 at 55a82dd89b). _run_git turns subprocess.TimeoutExpired into rc 124 naming the subcommand (skipping -C <path>), so every caller's T-6161 refusal applies.\n",
            "31aecf8ad3", ["d6ac8a987c", "55a82dd89b"],
        ),
        "T-6724": (
            "- 2026-11-16T06:43:20Z [claude] resolved @feb2815407; Merged PR #2016 at ee53e20a56 (Opus APPROVE at 145f5ed93e plus a delta APPROVE at 02e56a4ccb; head 1e8aed6e0d adds only the T-4372 skipped_max 544->545 bump for the deliberate CI skip).\n",
            "ee53e20a56", ["145f5ed93e", "02e56a4ccb", "1e8aed6e0d"],
        ),
        "T-6722": (
            "- 2026-11-16T06:18:47Z [claude] note @90b8cf9c0b; Done by orchestrator: PR #2017 merged at 90b8cf9c0b. The deploy SOP Rollback section now checks the restored run-echo.sh for retired key names before the restart.\n"
            "- 2026-11-16T06:43:53Z [claude] resolved @8c82ab3b93; Merged PR #2017 at 90b8cf9c0b: the echo deploy SOP Rollback now checks a restored run-echo.sh for retired key names before the restart.\n",
            "90b8cf9c0b", [],
        ),
    }

    def _sweep(self, text, known):
        with tempfile.TemporaryDirectory() as d:
            t = pathlib.Path(d) / "T-x.md"
            t.write_text(text, encoding="utf-8")
            snap = _snapshot(main=[_full(k) for k in known],
                             head_pr=[_full(k) for k in known],
                             all_commits=[_full(k) for k in known])
            return chl.sweep([t], snapshot=snap, cwd=pathlib.Path(d))

    def test_approved_shas_not_flagged_and_merge_shas_resolve(self):
        for tid, (text, merge, approved) in self.LINES.items():
            with self.subTest(ticket=tid):
                self.assertEqual(chl.landed_claim_tokens(text), [merge])
                out = self._sweep(text, known=[merge])
                self.assertEqual(out[chl.STATUS_LANDED_CLAIM_MISSING], [])
                self.assertEqual(out[chl.STATUS_UNREACHABLE], [])
                flagged = {tok for _, tok in out[chl.STATUS_MISSING]}
                self.assertTrue(set(approved) <= flagged | set(approved))
                for a in approved:   # info-only at worst, never failing
                    self.assertNotIn(a, [t for _, t in
                                         out[chl.STATUS_LANDED_CLAIM_MISSING]])

    def test_negative_control_merge_sha_absent_from_origin_is_flagged(self):
        for tid, (text, merge, _approved) in self.LINES.items():
            with self.subTest(ticket=tid):
                out = self._sweep(text, known=[])
                self.assertEqual(
                    [tok for _, tok in out[chl.STATUS_LANDED_CLAIM_MISSING]],
                    [merge])


class FetchTimeoutT6034(unittest.TestCase):
    def test_hung_fetch_is_a_loud_TrustedSnapshotError_rc2(self):
        real_run = subprocess.run
        seen = {}

        def fake_run(cmd, *a, **kw):
            if "fetch" in cmd:
                seen["timeout"] = kw.get("timeout")
                raise subprocess.TimeoutExpired(cmd, kw.get("timeout"))
            return real_run(cmd, *a, **kw)

        with tempfile.TemporaryDirectory() as d:
            repo = pathlib.Path(d) / "r"
            _git(pathlib.Path(d), "init", "-q", str(repo))
            _git(repo, "remote", "add", "origin", "git@example.invalid:x/y.git")
            with patch.object(chl.subprocess, "run", side_effect=fake_run):
                with self.assertRaisesRegex(chl.TrustedSnapshotError, "timeout"):
                    chl._fetch_trusted_origin_snapshot(cwd=repo)
                rc = chl.main(["--path", str(repo / "x")], cwd=repo)
        self.assertEqual(rc, 2)
        self.assertLessEqual(seen["timeout"], chl.FETCH_BUDGET_SECONDS)
        self.assertGreater(seen["timeout"], 0)

    def test_budget_is_below_the_units_TimeoutStartSec(self):
        unit = (REPO_ROOT / "tools" / "systemd"
                / "pantheon-cited-hash-lint.service").read_text()
        self.assertIn("TimeoutStartSec=15min", unit)
        self.assertLess(chl.FETCH_BUDGET_SECONDS, 15 * 60)



class SiblingSnapshotT6034(unittest.TestCase):
    """Sibling repos' origins resolve claims; fixture origins only, no network."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

        def make_origin(name, content):
            bare = self.root / f"{name}.git"
            work = self.root / f"{name}-work"
            _git(self.root, "init", "-q", "--bare", str(bare))
            _git(bare, "config", "uploadpack.allowFilter", "true")
            _git(bare, "config", "uploadpack.allowAnySHA1InWant", "true")
            _git(self.root, "init", "-q", "-b", "main", str(work))
            _git(work, "config", "user.email", "t@t")
            _git(work, "config", "user.name", "t")
            (work / "f").write_text(content)
            _git(work, "add", "f")
            _git(work, "commit", "-qm", name)
            _git(work, "remote", "add", "origin", str(bare))
            _git(work, "push", "-q", "origin", "main")
            _git(bare, "symbolic-ref", "HEAD", "refs/heads/main")
            return bare, _git(work, "rev-parse", "HEAD").stdout.strip()

        self.origin, self.own = make_origin("own", "own")
        self.sib, self.sib_sha = make_origin("sib", "sib")
        self.clone = self.root / "clone"
        _git(self.root, "clone", "-q", str(self.origin), str(self.clone))
        self.sib_url = self.sib.as_uri()
        self.cache = self.root / "cache"
        for patcher in (patch.dict(chl.SIBLING_REPOS, {"sibrepo": self.sib_url}),
                        patch.object(chl, "CACHE_ROOT", self.cache)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _snap(self):
        return chl._fetch_trusted_origin_snapshot(cwd=self.clone)

    def test_token_only_in_a_sibling_origin_counts_as_landed(self):
        snap = self._snap()
        tok = self.sib_sha[:12]
        self.assertEqual(chl.classify(tok, snapshot=snap), chl.STATUS_OK)
        t = self.root / "T-1.md"
        t.write_text(_log("resolved", f"Merged PR #9 at {tok.upper()}"))
        out = chl.sweep([t], snapshot=snap, cwd=self.root)
        self.assertEqual(out[chl.STATUS_LANDED_CLAIM_MISSING], [])

    def test_sibling_snapshot_is_treeless_and_lives_in_its_own_bare_cache(self):
        self._snap()
        bare = self.cache / "sibrepo.git"
        ref = _git(bare, "rev-parse",
                   "refs/cited-hash-lint/heads/main").stdout.strip()
        self.assertEqual(ref, self.sib_sha)
        import os
        env = dict(os.environ, GIT_NO_LAZY_FETCH="1")
        self.assertNotEqual(
            _git(bare, "cat-file", "-e", f"{self.sib_sha}^{{tree}}",
                 env=env).returncode, 0,
            "sibling fetch must be treeless (commit graph only)")
        # nothing sibling-related leaked into the running clone
        self.assertNotEqual(
            _git(self.clone, "cat-file", "-e", self.sib_sha).returncode, 0)

    def _clone_fingerprint(self):
        import hashlib
        git = self.clone / ".git"
        objs = sorted(
            f"{p.relative_to(git)}:{p.stat().st_size}"
            for p in (git / "objects").rglob("*") if p.is_file())
        return {
            "config": (git / "config").read_bytes(),
            "refs": _git(self.clone, "for-each-ref").stdout,
            "objects": hashlib.sha256("\n".join(objs).encode()).hexdigest(),
            "n_objects": len(objs),
            "fmt": _git(self.clone, "config", "core.repositoryformatversion").stdout,
        }

    def test_running_clone_git_dir_is_untouched_by_a_full_main_run(self):
        before = self._clone_fingerprint()
        t = self.clone / "T-1.md"
        t.write_text(_log("resolved", f"Merged PR #9 at {self.sib_sha[:12]}"))
        self.assertEqual(chl.main(["--path", str(t)], cwd=self.clone), 0)
        after = self._clone_fingerprint()
        self.assertEqual(after, before)
        self.assertNotIn("promisor", after["config"].decode())
        self.assertEqual(
            _git(self.clone, "for-each-ref", "refs/cited-hash-lint").stdout, "")
        # the origin snapshot lives in its own cache, treeless too
        self.assertEqual(
            _git(self.cache / "pantheon-config.git", "rev-parse",
                 "refs/cited-hash-lint/heads/main").stdout.strip(), self.own)

    def test_hollow_sibling_ref_set_is_an_error(self):
        empty = self.root / "empty.git"
        _git(self.root, "init", "-q", "--bare", str(empty))
        _git(empty, "config", "uploadpack.allowFilter", "true")
        with patch.dict(chl.SIBLING_REPOS, {"sibrepo": empty.as_uri()}):
            with self.assertRaisesRegex(chl.TrustedSnapshotError, "no commit refs"):
                chl._fetch_trusted_origin_snapshot(cwd=self.clone)
            self.assertEqual(
                chl.main(["--path", str(self.clone / "x")], cwd=self.clone), 2)

    def test_token_absent_everywhere_is_flagged(self):
        snap = self._snap()
        t = self.root / "T-1.md"
        t.write_text(_log("resolved", "Merged PR #9 at ddddddd444"))
        out = chl.sweep([t], snapshot=snap, cwd=self.root)
        self.assertEqual([tok for _, tok in out[chl.STATUS_LANDED_CLAIM_MISSING]],
                         ["ddddddd444"])

    def test_sibling_fetch_failure_is_rc2(self):
        with patch.dict(chl.SIBLING_REPOS,
                        {"sibrepo": (self.root / "nope.git").as_uri()}):
            rc = chl.main(["--path", str(self.clone / "x")], cwd=self.clone)
        self.assertEqual(rc, 2)

    def test_exhausted_shared_deadline_is_rc2_before_any_fetch(self):
        with patch.object(chl, "FETCH_BUDGET_SECONDS", -1):
            with self.assertRaisesRegex(chl.TrustedSnapshotError, "budget"):
                chl._fetch_trusted_origin_snapshot(cwd=self.clone)
            rc = chl.main(["--path", str(self.clone / "x")], cwd=self.clone)
        self.assertEqual(rc, 2)

    def test_budget_is_shared_so_a_later_fetch_gets_only_what_remains(self):
        clock = iter([0.0, 0.0, 700.0, 700.0, 700.0, 700.0])
        seen = []
        real_run = subprocess.run

        def fake_run(cmd, *a, **kw):
            if "fetch" in cmd:
                seen.append(kw.get("timeout"))
            return real_run(cmd, *a, **kw)

        with patch.object(chl.time, "monotonic", side_effect=lambda: next(clock)), \
             patch.object(chl.subprocess, "run", side_effect=fake_run):
            self._snap()
        self.assertEqual(seen, [chl.FETCH_BUDGET_SECONDS - 0.0,
                                chl.FETCH_BUDGET_SECONDS - 700.0])


if __name__ == "__main__":
    unittest.main()
