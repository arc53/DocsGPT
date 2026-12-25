"""Tests for the triage relay (.github/triage/relay.py): event routing and fact extraction."""

import importlib.util
import json
import sys
from pathlib import Path

import pytest
import yaml

GITHUB_DIR = Path(__file__).resolve().parents[2] / ".github"
RELAY_PATH = GITHUB_DIR / "triage" / "relay.py"
_spec = importlib.util.spec_from_file_location("triage_relay", RELAY_PATH)
relay = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = relay
_spec.loader.exec_module(relay)

BOT = "arc53-machine"
SKIP = relay.Maintainers.from_env(None, None)


def _issue(**overrides):
    issue = {"number": 7, "state": "open", "labels": [], "user": {"login": "reporter", "type": "User"}}
    issue.update(overrides)
    return issue


def _comment(body, login="someone", association="NONE"):
    return {"id": 99, "body": body, "author_association": association, "user": {"login": login, "type": "User"}}


class _FakeGitHub:
    """Answers ``GET /pulls/<n>`` with the given author; nothing else is called."""

    def __init__(self, user: dict) -> None:
        self.user = user

    def get(self, path: str, **params) -> dict:
        assert path.startswith("/pulls/")
        return {"user": self.user}


def _sender(login="someone", kind="User"):
    return {"login": login, "type": kind}


class TestClaims:
    @pytest.mark.parametrize(
        "text",
        [
            "Can I work on this?",
            "Hi, I'd like to work on this issue",
            "I would like to take this one",
            "Please assign this to me",
            "assign me",
            "I'm working on this already",
            "Let me fix it",
            "i want to contribute to this",
        ],
    )
    def test_claims(self, text):
        assert relay.is_claim(text)

    @pytest.mark.parametrize(
        "text",
        ["Can someone fix this?", "Is anyone working on this?", "+1, same here", "This was assigned to me by mistake? no"],
    )
    def test_not_claims(self, text):
        assert not relay.is_claim(text)


class TestRoute:
    def test_issue_opened(self):
        event = {"action": "opened", "issue": _issue(), "sender": _sender()}
        assert relay.route("issues", event, BOT, SKIP) == {"kind": "issue_opened", "number": 7}

    def test_bot_sender_is_skipped(self):
        event = {"action": "opened", "issue": _issue(), "sender": _sender(BOT)}
        assert relay.route("issues", event, BOT, SKIP)["kind"] is None

    def test_claim_comment(self):
        event = {"action": "created", "issue": _issue(), "comment": _comment("can I work on this?"), "sender": _sender()}
        assert relay.route("issue_comment", event, BOT, SKIP) == {
            "kind": "issue_claim", "number": 7, "comment_id": 99,
        }

    def test_maintainer_comment_is_skipped(self):
        event = {
            "action": "created",
            "issue": _issue(),
            "comment": _comment("can I work on this?", association="MEMBER"),
            "sender": _sender(),
        }
        assert relay.route("issue_comment", event, BOT, SKIP)["kind"] is None

    def test_comment_on_pull_request_is_skipped(self):
        event = {
            "action": "created",
            "issue": _issue(pull_request={"url": "x"}),
            "comment": _comment("can I work on this?"),
            "sender": _sender(),
        }
        assert relay.route("issue_comment", event, BOT, SKIP)["kind"] is None

    def test_author_reply_while_waiting(self):
        event = {
            "action": "created",
            "issue": _issue(labels=[{"name": "needs-info"}]),
            "comment": _comment("Here are the logs", login="reporter"),
            "sender": _sender("reporter"),
        }
        assert relay.route("issue_comment", event, BOT, SKIP)["kind"] == "issue_author_reply"

    def test_plain_comment_is_skipped(self):
        event = {"action": "created", "issue": _issue(), "comment": _comment("+1"), "sender": _sender()}
        assert relay.route("issue_comment", event, BOT, SKIP)["kind"] is None

    def test_pull_request_opened(self):
        pr = {"number": 5, "draft": False, "user": {"login": "dev", "type": "User"}, "author_association": "NONE"}
        event = {"action": "opened", "pull_request": pr, "sender": _sender("dev")}
        assert relay.route("pull_request_target", event, BOT, SKIP) == {"kind": "pr_opened", "number": 5}

    @pytest.mark.parametrize(
        "overrides",
        [
            {"draft": True},
            {"user": {"login": "dependabot[bot]", "type": "Bot"}},
            {"user": {"login": BOT, "type": "User"}},
            {"author_association": "MEMBER"},
        ],
    )
    def test_pull_requests_not_triaged(self, overrides):
        pr = {"number": 5, "draft": False, "user": {"login": "dev", "type": "User"}, "author_association": "NONE"}
        pr.update(overrides)
        event = {"action": "opened", "pull_request": pr, "sender": _sender("dev")}
        assert relay.route("pull_request_target", event, BOT, SKIP)["kind"] is None

    def test_coderabbit_check_run(self):
        run = {"head_sha": "abc", "name": "CodeRabbit", "app": {"slug": "coderabbitai"}, "conclusion": "success"}
        event = {"action": "completed", "check_run": run, "sender": _sender("coderabbitai[bot]", "Bot")}
        assert relay.route("check_run", event, BOT, SKIP) == {"kind": "pr_review", "sha": "abc"}

    def test_coderabbit_check_run_lists_same_repository_prs(self):
        run = {"head_sha": "abc", "name": "CodeRabbit", "app": {"slug": "coderabbitai"}, "conclusion": "success"}
        run["pull_requests"] = [{"number": 5}]
        event = {"action": "completed", "check_run": run, "sender": _sender("coderabbitai[bot]", "Bot")}
        assert relay.route("check_run", event, BOT, SKIP) == {"kind": "pr_review", "sha": "abc", "numbers": [5]}

    @pytest.mark.parametrize(
        ("action", "run"),
        [
            ("completed", {"head_sha": "abc", "name": "ruff", "app": {"slug": "github-actions"}}),
            ("created", {"head_sha": "abc", "name": "CodeRabbit", "app": {"slug": "coderabbitai"}}),
            # A failed or cancelled CodeRabbit run has no findings; its rerun on the same commit reviews it.
            *[
                ("completed", {"name": "CodeRabbit", "app": {"slug": "coderabbitai"}, "conclusion": conclusion})
                for conclusion in ("failure", "cancelled", "skipped")
            ],
        ],
    )
    def test_other_check_runs_are_skipped(self, action, run):
        event = {"action": action, "check_run": run, "sender": _sender("coderabbitai[bot]", "Bot")}
        assert relay.route("check_run", event, BOT, SKIP)["kind"] is None

    def test_schedule_sweeps_open_pull_requests(self):
        assert relay.route("schedule", {"schedule": "17 */3 * * *"}, BOT, SKIP) == {"kind": "pr_review", "sweep": True}

    def test_workflow_run_started_by_a_bot(self):
        run = {"event": "pull_request", "head_sha": "def"}
        event = {"action": "completed", "workflow_run": run, "sender": _sender("dependabot[bot]", "Bot")}
        assert relay.route("workflow_run", event, BOT, SKIP)["kind"] == "pr_review"

    def test_bot_comment_is_skipped(self):
        event = {
            "action": "created",
            "issue": _issue(),
            "comment": _comment("can I work on this?", login="coderabbitai[bot]"),
            "sender": _sender("coderabbitai[bot]", "Bot"),
        }
        assert relay.route("issue_comment", event, BOT, SKIP)["kind"] is None

    def test_status_events_are_not_handled(self):
        # A commit status (Vercel's, codecov's) starts nothing.
        sender = _sender("coderabbitai[bot]", "Bot")
        event = {"context": "CodeRabbit", "state": "success", "sha": "abc", "sender": sender}
        assert relay.route("status", event, BOT, SKIP)["kind"] is None

    def test_workflow_run_from_pull_request(self):
        event = {"action": "completed", "workflow_run": {"event": "pull_request", "head_sha": "def"}, "sender": _sender()}
        assert relay.route("workflow_run", event, BOT, SKIP) == {"kind": "pr_review", "sha": "def"}

    def test_workflow_run_from_push_is_skipped(self):
        event = {"action": "completed", "workflow_run": {"event": "push", "head_sha": "def"}, "sender": _sender()}
        assert relay.route("workflow_run", event, BOT, SKIP)["kind"] is None


class TestFacts:
    def test_media(self):
        assert relay.has_media("![shot](https://github.com/user-attachments/assets/abc)")
        assert relay.has_media('<img src="x.png">')
        assert relay.has_media("demo: https://example.com/demo.gif")
        assert not relay.has_media("No screenshots, backend only.")

    def test_linked_issues(self):
        body = "Fixes #12. Closes https://github.com/arc53/DocsGPT/issues/34, related to #12"
        assert relay.linked_issues(body) == [12, 34]

    def test_link_domains_ignore_github(self):
        body = "See https://memcode.in/docs and https://github.com/x/y and https://memcode.in/pricing"
        assert relay.link_domains(body) == ["memcode.in"]

    def test_title_keywords_drop_template_prefix(self):
        assert relay.title_keywords("🐛 Bug Report: RstParser does not remove directives") == [
            "rstparser", "remove", "directives",
        ]

    def test_parse_marker_takes_last(self):
        body = (
            "<!-- docsgpt-triage sha=aaa ci=pending verdict=opened -->\n"
            "text\n<!-- docsgpt-triage sha=bbb ci=success verdict=ready -->"
        )
        assert relay.parse_marker(body) == {"sha": "bbb", "ci": "success", "verdict": "ready"}
        assert relay.parse_marker("no marker") is None

    def test_classify_paths(self):
        facts = relay.classify_paths(
            ["frontend/src/settings/Foo.tsx", "frontend/src/locale/en.json", "tests/test_x.py", "docsgpt/app.py"]
        )
        assert facts["areas"] == ["backend", "frontend", "tests"]
        assert facts["ui_changed"] is True
        assert facts["locales_touched"] == ["en"]
        assert facts["locales_missing"] == ["de", "es", "fr", "jp", "ru", "zh", "zh-TW"]

    def test_classify_paths_without_locales(self):
        assert relay.classify_paths(["docsgpt/app.py"])["locales_missing"] == []

    def test_dependency_changes(self):
        files = [
            {
                "filename": "pyproject.toml",
                "patch": '@@\n+    "torch>=2.4",\n-    "flask==3.0.0",\n+    "flask==3.1.0",\n+testpaths = ["tests"]',
            },
            {
                "filename": "frontend/package.json",
                "patch": '@@\n+    "lodash": "^4.17.21",\n+    "build": "vite build",\n+  "version": "1.2.0",',
            },
            {"filename": "README.md", "patch": '+    "requests>=2",'},
        ]
        result = relay.dependency_changes(files)
        assert result["added"] == [
            {"file": "pyproject.toml", "name": "torch", "spec": ">=2.4"},
            {"file": "frontend/package.json", "name": "lodash", "spec": "^4.17.21"},
        ]
        assert result["changed"] == [{"file": "pyproject.toml", "name": "flask", "from": "==3.0.0", "to": "==3.1.0"}]
        assert result["removed"] == []

    def test_new_settings(self):
        files = [
            {"filename": "docsgpt/core/settings/retrieval.py", "patch": "+    RRF_K: int = Field(default=60)\n+    x = 1"},
            {"filename": "docsgpt/app.py", "patch": "+    OTHER: int = 1"},
        ]
        assert relay.new_settings(files) == ["RRF_K"]

    def test_clean_bot_text(self):
        text = "<!-- hidden -->_⚠️ Potential issue_ | _🟠 Major_\n<details>long</details>\nFix it."
        assert relay.clean_bot_text(text) == "_⚠️ Potential issue_ | _🟠 Major_\n\nFix it."

    def test_truncate(self):
        assert relay.truncate("abc", 5) == "abc"
        assert relay.truncate("abcdef", 3).startswith("abc\n…[truncated, 3 more chars]")


class TestCiState:
    def test_awaiting_approval(self):
        runs = [{"name": "Python linting", "conclusion": "action_required"}]
        assert relay.ci_state([], runs, [])["state"] == "awaiting_approval"

    def test_failure_wins(self):
        checks = [
            {"name": "ruff", "status": "completed", "conclusion": "success"},
            {"name": "pytest", "status": "completed", "conclusion": "failure"},
        ]
        result = relay.ci_state(checks, [], [])
        assert result["state"] == "failure"
        assert result["failed"] == ["pytest"]

    def test_pending(self):
        checks = [{"name": "pytest", "status": "in_progress", "conclusion": None}]
        assert relay.ci_state(checks, [], [])["state"] == "pending"

    def test_vercel_coderabbit_and_labeler_ignored(self):
        checks = [{"name": "triage", "status": "completed", "conclusion": "success"}]
        statuses = [
            {"context": "Vercel – docs", "state": "failure"},
            {"context": "CodeRabbit", "state": "pending"},
        ]
        assert relay.ci_state(checks, [], statuses)["state"] == "none"

    def test_success(self):
        checks = [{"name": "pytest", "status": "completed", "conclusion": "success"}]
        assert relay.ci_state(checks, [], [{"context": "ci/other", "state": "success"}])["state"] == "success"

    def test_coderabbit_check_is_not_ci_that_ran(self):
        # A first-time contributor's fork: CodeRabbit reviewed it, every workflow waits for approval.
        checks = [{"name": "CodeRabbit", "status": "completed", "conclusion": "success"}]
        runs = [{"name": "Python linting", "conclusion": "action_required"}]
        assert relay.ci_state(checks, runs, [])["state"] == "awaiting_approval"

    def test_runs_waiting_for_approval_mean_ci_is_not_done(self):
        checks = [{"name": "zizmor", "status": "completed", "conclusion": "success"}]
        runs = [{"name": "Run python tests with pytest", "conclusion": "action_required"}]
        assert relay.ci_state(checks, runs, [])["state"] == "awaiting_approval"

    def test_coverage_previews_and_our_own_checks_are_not_ci(self):
        checks = [
            {"name": "pytest", "status": "completed", "conclusion": "success"},
            {"name": "CodeRabbit", "status": "in_progress", "conclusion": None},
            {"name": "Vercel – oss-docsgpt", "status": "completed", "conclusion": "failure"},
            {"name": "codecov/patch", "status": "completed", "conclusion": "failure"},
            {"name": "relay", "status": "completed", "conclusion": "failure"},
        ]
        statuses = [{"context": "codecov/project", "state": "failure"}]
        result = relay.ci_state(checks, [], statuses)
        assert (result["state"], result["failed"], result["pending"]) == ("success", [], [])


class TestCodeRabbitStatus:
    @pytest.mark.parametrize(
        ("check", "expected"),
        [
            ({"status": "in_progress", "conclusion": None}, "pending"),
            ({"status": "queued", "conclusion": None}, "pending"),
            ({"status": "completed", "conclusion": "success"}, "success"),
            ({"status": "completed", "conclusion": "skipped"}, "skipped"),
        ],
    )
    def test_from_the_check_run(self, check, expected):
        checks = [{"name": "ruff", "status": "completed", "conclusion": "success"}, {"name": "CodeRabbit", **check}]
        assert relay.coderabbit_status(checks, []) == expected

    def test_falls_back_to_a_commit_status(self):
        assert relay.coderabbit_status([], [{"context": "CodeRabbit", "state": "pending"}]) == "pending"

    def test_absent(self):
        assert relay.coderabbit_status([{"name": "ruff", "status": "completed"}], []) == "absent"


class TestRateLimit:
    def test_retry_after(self):
        assert relay.rate_limit_wait(403, {"Retry-After": "20"}) == 20

    def test_capped(self):
        assert relay.rate_limit_wait(429, {"Retry-After": "600"}) == 65

    def test_reset_header(self, monkeypatch):
        monkeypatch.setattr(relay.time, "time", lambda: 1000)
        headers = {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1010"}
        assert relay.rate_limit_wait(403, headers) == 11

    def test_secondary_limit_without_headers(self):
        body = b'{"message": "You have exceeded a secondary rate limit. Please wait a few minutes"}'
        assert relay.rate_limit_wait(403, {}, body) == relay.SECONDARY_LIMIT_WAIT

    def test_plain_forbidden_is_not_retried(self):
        assert relay.rate_limit_wait(403, {}) is None
        assert relay.rate_limit_wait(404, {"Retry-After": "5"}) is None


class TestReviewIsDue:
    def _facts(self, **overrides):
        facts = {
            "draft": False,
            "author": {"association": "NONE", "login": "dev"},
            "ci": {"state": "awaiting_approval"},
            "coderabbit": {"status": "success"},
            "head_sha": "abc123",
            "last_bot_review": None,
        }
        facts.update(overrides)
        return facts

    def test_due(self):
        assert relay.review_is_due(self._facts(), SKIP, BOT) is None

    def test_waits_for_running_checks(self):
        assert "running" in relay.review_is_due(self._facts(coderabbit={"status": "pending"}), SKIP, BOT)

    def test_skips_a_commit_already_reviewed(self):
        last = {"sha": "abc123", "ci": "awaiting_approval", "verdict": "changes_needed"}
        assert "already reviewed" in relay.review_is_due(self._facts(last_bot_review=last), SKIP, BOT)

    def test_reviews_again_when_ci_changes(self):
        last = {"sha": "abc123", "ci": "awaiting_approval", "verdict": "changes_needed"}
        assert relay.review_is_due(self._facts(last_bot_review=last, ci={"state": "success"}), SKIP, BOT) is None

    def test_maintainer_pr_is_skipped(self):
        facts = self._facts(author={"association": "MEMBER", "login": "dartpain"})
        assert relay.review_is_due(facts, SKIP, BOT) is not None


class TestWriteJob:
    def test_writes_payload_and_job_line(self, tmp_path):
        out = tmp_path / "triage"
        first = relay.write_job(str(out), 0, "pr_review", 12, {"kind": "pr_review", "title": "Ünïcode"}, "pr-12-abc")
        relay.write_job(str(out), 1, "pr_review", 13, {"kind": "pr_review"}, "k" * 300)
        assert json.loads(Path(first).read_text(encoding="utf-8")) == {"kind": "pr_review", "title": "Ünïcode"}
        lines = (out / "jobs.tsv").read_text(encoding="utf-8").splitlines()
        assert lines[0] == f"pr-12-abc\t{first}"
        key, path = lines[1].split("\t")
        assert len(key) == 256
        assert path.endswith("01-pr_review-13.json")


class TestShaEvents:
    def test_workflow_run_uses_its_listed_pull_requests(self):
        run = {"event": "pull_request", "head_sha": "def", "pull_requests": [{"number": 5}, {"number": 6}]}
        event = {"action": "completed", "workflow_run": run, "sender": _sender()}
        assert relay.route("workflow_run", event, BOT, SKIP) == {"kind": "pr_review", "sha": "def", "numbers": [5, 6]}

    def test_only_prs_whose_head_is_the_event_sha_are_reviewed(self, monkeypatch):
        heads = {5: "def", 6: "other"}

        def facts(gh, number, bot):
            return {
                "number": number,
                "head_sha": heads[number],
                "draft": False,
                "author": {"association": "NONE", "login": "dev"},
                "ci": {"state": "success"},
                "coderabbit": {"status": "success"},
                "last_bot_review": None,
            }

        monkeypatch.setattr(relay, "pr_facts", facts)
        monkeypatch.setattr(relay, "prs_for_sha", lambda gh, sha: [5, 6])
        human = _FakeGitHub({"login": "dev", "type": "User"})
        jobs = relay.jobs_for(human, {"kind": "pr_review", "sha": "def"}, {}, BOT, SKIP)
        assert [job[1]["number"] for job in jobs] == [5]


class TestMaintainers:
    def test_listed_login_with_private_membership(self):
        assert SKIP.includes("dartpain", "CONTRIBUTOR")
        assert SKIP.includes("ManishMadan2882", None)

    def test_association_counts_without_the_list(self):
        assert SKIP.includes("someone-new", "MEMBER")

    def test_contributor_is_not_a_maintainer(self):
        assert not SKIP.includes("someone-new", "CONTRIBUTOR")

    def test_list_from_env_is_case_insensitive(self):
        maintainers = relay.Maintainers.from_env(" Alice , bob ", "OWNER")
        assert maintainers.includes("alice") and maintainers.includes("BOB")
        assert not maintainers.includes("dartpain", "MEMBER")

    def test_claim_from_a_private_member_is_skipped(self):
        event = {
            "action": "created",
            "issue": _issue(),
            "comment": _comment("I'll take this", login="pabik", association="CONTRIBUTOR"),
            "sender": _sender("pabik"),
        }
        assert relay.route("issue_comment", event, BOT, SKIP)["kind"] is None

    def test_pull_request_from_a_private_member_is_skipped(self):
        pr = {"number": 5, "draft": False, "user": {"login": "dartpain", "type": "User"}, "author_association": "CONTRIBUTOR"}
        event = {"action": "opened", "pull_request": pr, "sender": _sender("dartpain")}
        assert relay.route("pull_request_target", event, BOT, SKIP)["kind"] is None

    def test_issue_opened_by_a_maintainer_is_still_triaged(self):
        event = {"action": "opened", "issue": _issue(user={"login": "dartpain", "type": "User"}), "sender": _sender("dartpain")}
        assert relay.route("issues", event, BOT, SKIP) == {"kind": "issue_opened", "number": 7}

    def test_review_skips_a_private_member(self):
        facts = {
            "draft": False,
            "author": {"association": "CONTRIBUTOR", "login": "dartpain"},
            "ci": {"state": "success"},
            "coderabbit": {"status": "success"},
            "head_sha": "abc",
            "last_bot_review": None,
        }
        assert relay.review_is_due(facts, SKIP, BOT) is not None

    def test_mark_maintainer(self):
        assert relay.mark_maintainer({"login": "dartpain", "association": "CONTRIBUTOR"}, SKIP)["is_maintainer"]
        assert not relay.mark_maintainer({"login": "dev", "association": "NONE"}, SKIP)["is_maintainer"]


class TestBotAuthoredPullRequests:
    def test_ci_finishing_on_a_dependabot_pr_is_not_reviewed(self, monkeypatch):
        def facts(gh, number, bot):
            return {
                "number": number,
                "head_sha": "def",
                "draft": False,
                "author": {"association": "NONE", "login": "dependabot[bot]", "type": "Bot"},
                "ci": {"state": "success"},
                "coderabbit": {"status": "success"},
                "last_bot_review": None,
            }

        monkeypatch.setattr(relay, "pr_facts", facts)
        decision = {"kind": "pr_review", "sha": "def", "numbers": [9]}
        bot_author = _FakeGitHub({"login": "dependabot[bot]", "type": "Bot"})
        assert relay.jobs_for(bot_author, decision, {}, BOT, SKIP) == []
        # Facts already collected (a manual run) still keep a bot's PR out of automatic review.
        assert relay.review_is_due(facts(None, 9, BOT), SKIP, BOT) == "authored by a bot"

    def test_a_human_pr_from_the_same_event_is_reviewed(self, monkeypatch):
        def facts(gh, number, bot):
            return {
                "number": number,
                "head_sha": "def",
                "draft": False,
                "author": {"association": "NONE", "login": "dev", "type": "User"},
                "ci": {"state": "success"},
                "coderabbit": {"status": "success"},
                "last_bot_review": None,
            }

        monkeypatch.setattr(relay, "pr_facts", facts)
        decision = {"kind": "pr_review", "sha": "def", "numbers": [9]}
        human = _FakeGitHub({"login": "dev", "type": "User"})
        assert [job[1]["number"] for job in relay.jobs_for(human, decision, {}, BOT, SKIP)] == [9]

    def test_a_refused_search_counts_as_unknown(self):
        class Refusing:
            def count(self, query: str) -> int:
                raise relay.urllib.error.HTTPError("u", 422, "refused", {}, None)

        assert relay.count_or_none(Refusing(), "is:pr author:dependabot[bot]") is None

    def test_a_refused_optional_search_gives_no_items(self):
        class Refusing:
            def search(self, query: str, limit: int = 5) -> dict:
                raise relay.urllib.error.HTTPError("u", 403, "rate limited", {}, None)

        assert relay.search_items(Refusing(), "is:pr is:open bump", 6) == []
        assert relay.similar_items(Refusing(), 1, "Bump the uv group across directories") == []


def _claim_comment(login: str, number: int, at: str, body: str = "I would like to take this issue, please assign me") -> dict:
    return {
        "user": {"login": login},
        "html_url": f"https://github.com/arc53/DocsGPT/issues/{number}#issuecomment-1",
        "created_at": at,
        "body": body,
    }


class TestPendingClaims:
    # Three claims seconds apart, all triaged in parallel before any assignment lands.
    COMMENTS = [
        _claim_comment("sujal", 2902, "2026-10-02T14:44:50Z"),
        _claim_comment("sujal", 2908, "2026-10-02T14:44:55Z"),
        _claim_comment("sujal", 2911, "2026-10-02T14:44:58Z"),
        _claim_comment("someone", 2903, "2026-10-02T14:44:52Z"),
        _claim_comment("sujal", 2875, "2026-10-02T14:44:53Z").copy(),
    ]

    def setup_method(self) -> None:
        self.COMMENTS[-1]["html_url"] = "https://github.com/arc53/DocsGPT/pull/2875#issuecomment-2"

    def test_each_claim_counts_the_earlier_ones(self):
        first = relay.pending_claims(self.COMMENTS, "sujal", "2026-10-02T14:44:50Z", 2902, [])
        third = relay.pending_claims(self.COMMENTS, "sujal", "2026-10-02T14:44:58Z", 2911, [])
        assert first == []
        assert third == [2902, 2908]

    def test_claims_already_assigned_are_not_counted_twice(self):
        assert relay.pending_claims(self.COMMENTS, "sujal", "2026-10-02T14:44:58Z", 2911, [2902]) == [2908]

    def test_old_and_non_claim_comments_are_ignored(self):
        comments = [
            _claim_comment("sujal", 2800, "2026-10-02T13:00:00Z"),
            _claim_comment("sujal", 2801, "2026-10-02T14:40:00Z", body="Thanks, that worked"),
        ]
        assert relay.pending_claims(comments, "sujal", "2026-10-02T14:44:58Z", 2911, []) == []


class TestAssignedOpenIssues:
    def test_counts_issues_only_from_the_issues_api(self):
        class Pages:
            def pages(self, path: str, limit: int = 300, **params) -> list:
                assert path == "/issues" and params == {"assignee": "sujal", "state": "open"}
                return [{"number": 1}, {"number": 2, "pull_request": {}}, {"number": 3}]

        assert relay.assigned_open_issues(Pages(), "sujal") == [1, 3]

    def test_unavailable_is_none(self):
        class Refusing:
            def pages(self, path: str, limit: int = 300, **params) -> list:
                raise relay.urllib.error.HTTPError("u", 403, "rate limited", {}, None)

        assert relay.assigned_open_issues(Refusing(), "sujal") is None


class TestMentions:
    @pytest.mark.parametrize(
        "text",
        ["@arc53-machine can you check again?", "Thanks @Arc53-Machine.", "(@arc53-machine)", "cc @arc53-machine"],
    )
    def test_mentions(self, text):
        assert relay.mentions(text, BOT)

    @pytest.mark.parametrize("text", ["arc53-machine said so", "@arc53-machine-two", "mail me@arc53-machine", None])
    def test_not_mentions(self, text):
        assert not relay.mentions(text, BOT)

    def _event(self, body, login="someone", association="NONE", **issue):
        comment = _comment(body, login=login, association=association)
        return {"action": "created", "issue": _issue(**issue), "comment": comment, "sender": _sender(login)}

    def test_mention_on_a_pull_request(self):
        event = self._event("@arc53-machine Done, check again", pull_request={"url": "x"})
        assert relay.route("issue_comment", event, BOT, SKIP) == {"kind": "pr_mention", "number": 7, "comment_id": 99}

    def test_mention_on_an_issue(self):
        event = self._event("@arc53-machine is this still wanted?")
        assert relay.route("issue_comment", event, BOT, SKIP)["kind"] == "issue_mention"

    def test_mention_on_a_closed_issue(self):
        event = self._event("@arc53-machine why was this closed?", state="closed")
        assert relay.route("issue_comment", event, BOT, SKIP)["kind"] == "issue_mention"

    def test_mention_from_a_maintainer(self):
        event = self._event("@arc53-machine label this as a bug", login="dartpain")
        assert relay.route("issue_comment", event, BOT, SKIP)["kind"] == "issue_mention"

    def test_claim_that_mentions_the_bot_is_a_claim(self):
        event = self._event("Hey @arc53-machine, I'd like to work on this issue")
        assert relay.route("issue_comment", event, BOT, SKIP)["kind"] == "issue_claim"

    def test_bot_mentioning_itself_is_skipped(self):
        event = self._event("@arc53-machine", login=BOT)
        event["sender"] = _sender(BOT)
        assert relay.route("issue_comment", event, BOT, SKIP)["kind"] is None


class TestWillingToSubmitPr:
    @pytest.mark.parametrize(
        "body",
        [
            "### 🔗 Are you willing to submit PR?\n\nYes, I am willing to submit a PR!",
            "### Are you willing to submit PR?\n\nYes I am willing to submit a PR!",
        ],
    )
    def test_form_answers(self, body):
        assert relay.willing_to_submit_pr(body)

    @pytest.mark.parametrize("body", ["### 🔗 Are you willing to submit PR?\n\nNo", "", None])
    def test_no_answer(self, body):
        assert not relay.willing_to_submit_pr(body)


class _IssueGitHub:
    """Answers the calls ``issue_facts`` makes, for one issue."""

    def __init__(self, issue: dict, comments: list, timeline: list) -> None:
        self.issue, self.comments, self.timeline = issue, comments, timeline
        self.queries: list[str] = []

    def get(self, path: str, **params) -> dict:
        if path.startswith("users/"):
            return {"type": "User", "created_at": "2020-01-01T00:00:00Z"}
        return self.issue

    def pages(self, path: str, limit: int = 300, **params) -> list:
        if path.endswith("/comments"):
            return self.comments
        if path.endswith("/timeline"):
            return self.timeline
        return []

    def search(self, query: str, limit: int = 5) -> dict:
        self.queries.append(query)
        if "is:merged merged:>=" in query:
            return {"items": [{"number": 2837, "title": "isolate deploy tests", "state": "closed", "labels": []}]}
        return {"items": [], "total_count": 0}

    def count(self, query: str) -> int:
        return 0


class TestIssueFacts:
    def _issue(self, body):
        return {
            "number": 3067,
            "html_url": "https://github.com/arc53/DocsGPT/issues/3067",
            "title": "Idempotency lockout on manage_source_files",
            "state": "open",
            "body": body,
            "labels": [],
            "created_at": "2026-10-11T23:37:12Z",
            "updated_at": "2026-10-11T23:57:25Z",
            "user": {"login": "diya"},
            "author_association": "NONE",
            "assignees": [],
            "comments": 1,
        }

    def _claim(self, login, at, number=1):
        return {
            "id": number,
            "body": "I would love to work on this issue",
            "created_at": at,
            "author_association": "NONE",
            "user": {"login": login, "type": "User"},
        }

    def test_author_willing_to_submit_pr_claims_first(self):
        gh = _IssueGitHub(
            self._issue("Yes, I am willing to submit a PR!"), [self._claim("satanic", "2026-10-11T23:56:23Z")], []
        )
        facts = relay.issue_facts(gh, 3067, BOT, SKIP)
        assert facts["author_willing_to_submit_pr"] is True
        assert [c["login"] for c in facts["claimants"]] == ["diya", "satanic"]
        assert facts["claimants"][0] == {
            "login": "diya", "at": "2026-10-11T23:37:12Z", "comment_id": None, "source": "issue_form",
        }

    def test_author_who_also_comments_is_listed_once(self):
        gh = _IssueGitHub(
            self._issue("Yes, I am willing to submit a PR!"),
            [self._claim("satanic", "2026-10-11T23:56:23Z"), self._claim("diya", "2026-10-12T03:09:27Z", 2)],
            [],
        )
        assert [c["login"] for c in relay.issue_facts(gh, 3067, BOT, SKIP)["claimants"]] == ["diya", "satanic"]

    def test_author_not_willing_has_no_claim(self):
        gh = _IssueGitHub(self._issue("No"), [self._claim("satanic", "2026-10-11T23:56:23Z")], [])
        facts = relay.issue_facts(gh, 3067, BOT, SKIP)
        assert facts["author_willing_to_submit_pr"] is False
        assert [c["login"] for c in facts["claimants"]] == ["satanic"]

    def test_maintainer_author_is_never_a_claimant(self):
        issue = self._issue("Yes, I am willing to submit a PR!")
        issue["user"] = {"login": "dartpain"}
        assert relay.issue_facts(_IssueGitHub(issue, [], []), 3067, BOT, SKIP)["claimants"] == []

    def test_merged_prs_that_fix_it(self):
        timeline = [
            {
                "event": "cross-referenced",
                "source": {
                    "issue": {
                        "number": 3070,
                        "title": "fix(sources): prevent idempotency lockout",
                        "state": "closed",
                        "user": {"login": "satanic"},
                        "pull_request": {"merged_at": "2026-10-12T05:00:00Z"},
                    }
                },
            }
        ]
        gh = _IssueGitHub(self._issue("No"), [], timeline)
        facts = relay.issue_facts(gh, 3067, BOT, SKIP)
        assert facts["merged_prs_referencing"] == [
            {"number": 3070, "title": "fix(sources): prevent idempotency lockout", "merged_at": "2026-10-12T05:00:00Z"}
        ]
        assert facts["open_prs_referencing"] == []
        assert [pr["number"] for pr in facts["similar_merged_prs"]] == [2837]
        assert any(q.startswith("is:pr is:merged merged:>=") for q in gh.queries)


class _CompareGitHub:
    """Answers ``/compare`` calls from a parent map and the set of commits on the base branch."""

    def __init__(self, parents: dict, on_base: set, status: str = "ahead") -> None:
        self.parents, self.on_base, self.status = parents, on_base, status

    def get(self, path: str, **params) -> dict:
        left, right = path.removeprefix("/compare/").split("...")
        if left == "main":
            return {"status": "behind" if right in self.on_base else "diverged"}
        commits = [{"sha": sha, "parents": [{"sha": p} for p in ps]} for sha, ps in self.parents.items()]
        return {"status": self.status, "commits": commits}


class TestBaseMergesOnly:
    # PR chain: reviewed -> m1 (merges main1) -> m2 (merges main2); main1/main2 came in from main.
    PARENTS = {"main1": ["main0"], "main2": ["main1"], "m1": ["reviewed", "main1"], "m2": ["m1", "main2"]}

    def test_only_merges_of_the_base_branch(self):
        gh = _CompareGitHub(self.PARENTS, {"main1", "main2"})
        assert relay.base_merges_only(gh, "reviewed", "m2", "main")

    def test_a_commit_of_the_pr_own(self):
        parents = {**self.PARENTS, "fix": ["m2"]}
        assert not relay.base_merges_only(_CompareGitHub(parents, {"main1", "main2"}), "reviewed", "fix", "main")

    def test_a_merge_of_another_branch(self):
        assert not relay.base_merges_only(_CompareGitHub(self.PARENTS, {"main1"}), "reviewed", "m2", "main")

    def test_rewritten_history(self):
        gh = _CompareGitHub(self.PARENTS, {"main1", "main2"}, status="diverged")
        assert not relay.base_merges_only(gh, "reviewed", "m2", "main")

    def test_compare_refused(self):
        class Refusing:
            def get(self, path: str, **params) -> dict:
                raise relay.urllib.error.HTTPError("u", 404, "not found", {}, None)

        assert not relay.base_merges_only(Refusing(), "reviewed", "m2", "main")

    def test_review_is_skipped_after_base_merges(self):
        facts = {
            "draft": False,
            "author": {"association": "NONE", "login": "dev"},
            "ci": {"state": "awaiting_approval"},
            "coderabbit": {"status": "success"},
            "head_sha": "m2",
            "base": "main",
            "last_bot_review": {"sha": "reviewed", "ci": "awaiting_approval", "verdict": "ready"},
            "base_merges_only_since_review": True,
        }
        assert "only main merged in" in relay.review_is_due(facts, SKIP, BOT)


class _FilesCompare:
    """Answers the ``/compare`` calls: the files changed since the review, and the PR's files at the review."""

    def __init__(self, status: str, files: list, reviewed: tuple[str, ...] = ()) -> None:
        self.status, self.files, self.reviewed = status, files, reviewed

    def get(self, path: str, **params) -> dict:
        if path == "/compare/main...reviewed":
            return {"status": "diverged", "files": [{"filename": name} for name in self.reviewed]}
        assert path == "/compare/reviewed...head"
        return {"status": self.status, "files": self.files}


class TestChangesSinceReview:
    FILES = [
        {"filename": "docsgpt/api.py", "changes": 1, "patch": "+    return 1"},
        {"filename": "docsgpt/merged_from_main.py", "changes": 1, "patch": "+x = 2"},
        {"filename": "frontend/src/logo.svg", "changes": 3},
        # The same content on both sides once main was merged in.
        {"filename": "docsgpt/untouched.py", "changes": 0},
    ]

    def test_only_the_pr_own_files(self):
        gh = _FilesCompare("ahead", self.FILES)
        paths = ["docsgpt/api.py", "frontend/src/logo.svg", "docsgpt/untouched.py"]
        changes = relay.changes_since_review(gh, "reviewed", "head", "main", paths)
        assert changes == {
            "files": ["docsgpt/api.py", "frontend/src/logo.svg"],
            "diff": [{"file": "docsgpt/api.py", "patch": "+    return 1"}],
        }

    def test_a_file_restored_since_the_review_is_listed(self):
        # Reverting a file the review objected to takes it out of the PR's own list.
        gh = _FilesCompare("ahead", self.FILES, reviewed=("docsgpt/api.py", "frontend/src/logo.svg"))
        changes = relay.changes_since_review(gh, "reviewed", "head", "main", ["frontend/src/logo.svg"])
        assert changes["files"] == ["docsgpt/api.py", "frontend/src/logo.svg"]
        assert changes["diff"] == [{"file": "docsgpt/api.py", "patch": "+    return 1"}]

    def test_a_reviewed_file_list_at_the_cap_is_unknown(self):
        reviewed = tuple(f"f{n}.py" for n in range(relay.COMPARE_FILES_CAP))
        gh = _FilesCompare("ahead", self.FILES, reviewed=reviewed)
        assert relay.changes_since_review(gh, "reviewed", "head", "main", ["docsgpt/api.py"]) is None

    def test_more_pr_files_than_the_relay_reads_is_unknown(self):
        paths = [f"f{n}.py" for n in range(relay.COMPARE_FILES_CAP)]
        assert relay.changes_since_review(_FilesCompare("ahead", self.FILES), "reviewed", "head", "main", paths) is None

    def test_a_compare_at_github_file_cap_is_unknown(self):
        files = [{"filename": f"f{n}.py", "changes": 1, "patch": "+x"} for n in range(relay.COMPARE_FILES_CAP)]
        assert relay.changes_since_review(_FilesCompare("ahead", files), "reviewed", "head", "main", ["f1.py"]) is None

    def test_rewritten_history_is_unknown(self):
        assert relay.changes_since_review(_FilesCompare("diverged", self.FILES), "reviewed", "head", "main", []) is None

    def test_compare_refused(self):
        class Refusing:
            def get(self, path: str, **params) -> dict:
                raise relay.urllib.error.HTTPError("u", 404, "not found", {}, None)

        assert relay.changes_since_review(Refusing(), "reviewed", "head", "main", []) is None

    def test_long_diffs_are_cut(self):
        files = [{"filename": f"f{n}.py", "changes": 1, "patch": "+" + "x" * relay.PATCH_LIMIT} for n in range(10)]
        paths = [item["filename"] for item in files]
        changes = relay.changes_since_review(_FilesCompare("ahead", files), "reviewed", "head", "main", paths)
        assert len(changes["files"]) == 10
        assert sum(len(item["patch"]) for item in changes["diff"]) <= relay.CHANGES_LIMIT + 100


class TestPrMentionJob:
    def test_mention_job_carries_the_comment(self, monkeypatch):
        def pr_facts(gh, number, bot):
            return {"number": number, "author": {"login": "dev", "association": "NONE"}}

        def author_facts(gh, login, association):
            return {"login": login, "association": association}

        monkeypatch.setattr(relay, "pr_facts", pr_facts)
        monkeypatch.setattr(relay, "author_facts", author_facts)

        class Comments:
            def get(self, path: str, **params) -> dict:
                assert path == "/issues/comments/99"
                return _comment("@arc53-machine Done", login="dev") | {"created_at": "2026-10-06T20:21:37Z"}

        decision = {"kind": "pr_mention", "number": 3009, "comment_id": 99}
        [(kind, facts, key, trigger)] = relay.jobs_for(Comments(), decision, {}, BOT, SKIP)
        assert (kind, facts["number"], key) == ("pr_mention", 3009, "pr-3009-pr_mention-99")
        assert trigger["comment"]["body"] == "@arc53-machine Done"
        assert trigger["commenter"]["is_maintainer"] is False


def _bot_comment(body: str, at: str, comment_id: int = 1, login: str = BOT) -> dict:
    return {"id": comment_id, "body": body, "created_at": at, "user": {"login": login}}


class TestLastBotReview:
    def test_carries_the_text_of_the_last_review(self):
        comments = [
            _bot_comment(
                "- Add tests\n<!-- docsgpt-triage sha=aaa ci=failure verdict=changes_needed -->",
                "2026-12-01T00:00:00Z",
                1,
            ),
            _bot_comment("Thanks, done", "2026-12-02T00:00:00Z", 2, login="dev"),
            _bot_comment(
                "Reviewed again at bbb1234:\n- Restore `docs/data/swagger.json`\n\n<sub>Automated triage.</sub>\n"
                "<!-- docsgpt-triage sha=bbb ci=success verdict=changes_needed -->",
                "2026-12-03T00:00:00Z",
                3,
            ),
        ]
        last = relay.last_bot_review(comments, BOT)
        assert (last["sha"], last["verdict"], last["comment_id"]) == ("bbb", "changes_needed", 3)
        assert last["reviews_posted"] == 2
        assert last["body"].startswith("Reviewed again at bbb1234:\n- Restore `docs/data/swagger.json`")
        assert "docsgpt-triage" not in last["body"]

    def test_the_quick_pass_is_not_a_review(self):
        quick = "Please add a screenshot.\n<!-- docsgpt-triage sha=aaa ci=pending verdict=opened -->"
        assert relay.last_bot_review([_bot_comment(quick, "2026-12-01T00:00:00Z")], BOT) is None

    def test_reviews_after_the_quick_pass_count_alone(self):
        quick = "Add a screenshot.\n<!-- docsgpt-triage sha=aaa ci=pending verdict=opened -->"
        review = "- Add tests\n<!-- docsgpt-triage sha=bbb ci=success verdict=changes_needed -->"
        comments = [_bot_comment(quick, "2026-12-01", 1), _bot_comment(review, "2026-12-02", 2)]
        last = relay.last_bot_review(comments, BOT)
        assert (last["sha"], last["reviews_posted"]) == ("bbb", 1)

    def test_a_reply_updates_the_list_but_not_the_reviewed_commit(self):
        review = "- Add tests\n- Drop the setting\n<!-- docsgpt-triage sha=aaa ci=failure verdict=changes_needed -->"
        reply = (
            "@dev Agreed, the setting stays. Still open:\n- Add tests\n"
            "<!-- docsgpt-triage kind=reply sha=bbb ci=success verdict=changes_needed -->"
        )
        last = relay.last_bot_review([_bot_comment(review, "2026-12-01", 1), _bot_comment(reply, "2026-12-02", 2)], BOT)
        assert (last["sha"], last["ci"], last["reviews_posted"], last["comment_id"]) == ("aaa", "failure", 1, 2)
        assert last["body"].startswith("@dev Agreed, the setting stays. Still open:")

    def test_a_reply_can_change_the_verdict(self):
        review = "- Add tests\n<!-- docsgpt-triage sha=aaa ci=success verdict=changes_needed -->"
        reply = "@dev Right, the tests are there.\n<!-- docsgpt-triage kind=reply verdict=ready -->"
        last = relay.last_bot_review([_bot_comment(review, "2026-12-01", 1), _bot_comment(reply, "2026-12-02", 2)], BOT)
        assert (last["sha"], last["verdict"]) == ("aaa", "ready")

    def test_a_reply_before_any_review_is_ignored(self):
        reply = "@dev Still open:\n- Add tests\n<!-- docsgpt-triage kind=reply verdict=changes_needed -->"
        assert relay.last_bot_review([_bot_comment(reply, "2026-12-01")], BOT) is None

    def test_a_marker_someone_else_pasted_is_not_a_review(self):
        pasted = "<!-- docsgpt-triage sha=zzz ci=success verdict=ready -->"
        comments = [_bot_comment(pasted, "2026-12-01T00:00:00Z", login="dev")]
        assert relay.last_bot_review(comments, BOT) is None

    def test_long_reviews_are_cut(self):
        body = "x" * (relay.LAST_REVIEW_LIMIT + 500) + "\n<!-- docsgpt-triage sha=a ci=none verdict=changes_needed -->"
        last = relay.last_bot_review([_bot_comment(body, "2026-12-01T00:00:00Z")], BOT)
        assert len(last["body"]) < relay.LAST_REVIEW_LIMIT + 100


class TestSweepSkipReason:
    def _facts(
        self, last: dict | None = None, ci: str = "success", coderabbit: str = "success", head: str = "abc123"
    ) -> dict:
        return {
            "draft": False,
            "author": {"association": "NONE", "login": "dev"},
            "ci": {"state": ci},
            "coderabbit": {"status": coderabbit},
            "head_sha": head,
            "last_bot_review": last,
        }

    def test_never_reviewed(self):
        assert relay.sweep_skip_reason(self._facts(), SKIP, BOT) is None

    def test_never_reviewed_while_ci_waits_for_approval(self):
        assert relay.sweep_skip_reason(self._facts(ci="awaiting_approval"), SKIP, BOT) is None

    def test_pushed_since_the_review(self):
        last = {"sha": "old", "ci": "failure", "verdict": "changes_needed"}
        assert relay.sweep_skip_reason(self._facts(last), SKIP, BOT) is None

    def test_ci_finished_after_approval(self):
        last = {"sha": "abc123", "ci": "awaiting_approval", "verdict": "ready"}
        assert relay.sweep_skip_reason(self._facts(last, ci="failure"), SKIP, BOT) is None

    def test_reviewed_commit_whose_ci_reading_changed_is_left_alone(self):
        # Reviewed with CI read as failure (codecov), read as success now: a comment would reset the stale clock.
        last = {"sha": "abc123", "ci": "failure", "verdict": "changes_needed"}
        assert "already reviewed" in relay.sweep_skip_reason(self._facts(last), SKIP, BOT)

    def test_checks_still_running(self):
        assert "running" in relay.sweep_skip_reason(self._facts(coderabbit="pending"), SKIP, BOT)


class _SweepGitHub:
    """Answers the calls ``sweep_candidates`` makes."""

    def __init__(self, prs: list, comments: dict, committed: str = "2026-01-01T00:00:00Z") -> None:
        self.prs, self.comments, self.committed = prs, comments, committed

    def pages(self, path: str, limit: int = 300, **params) -> list:
        if path == "/pulls":
            assert params["state"] == "open"
            return self.prs
        if path.startswith("/issues/"):
            return self.comments.get(int(path.split("/")[2]), [])
        return []

    def get(self, path: str, **params) -> dict:
        if path.startswith("/compare/"):
            return {"status": "diverged"}
        if path.startswith("/commits/") and not path.endswith("/status"):
            return {"commit": {"committer": {"date": self.committed}}}
        assert path.endswith("/status")
        return {"statuses": []}


def _open_pr(
    number: int,
    login: str = "dev",
    association: str = "NONE",
    draft: bool = False,
    labels: tuple[str, ...] = (),
    kind: str = "User",
) -> dict:
    return {
        "number": number,
        "draft": draft,
        "user": {"login": login, "type": kind},
        "author_association": association,
        "labels": [{"name": name} for name in labels],
        "head": {"sha": f"sha{number}"},
        "base": {"ref": "main"},
    }


class TestSweepCandidates:
    def test_only_contributor_prs_without_a_review_of_their_head(self):
        prs = [
            _open_pr(1),
            _open_pr(2, draft=True),
            _open_pr(3, login="dependabot[bot]", kind="Bot"),
            _open_pr(4, login="dartpain", association="CONTRIBUTOR"),
            _open_pr(5, labels=["blocked"]),
            _open_pr(6),
            _open_pr(7),
        ]
        reviewed = "<!-- docsgpt-triage sha={} ci=none verdict=changes_needed -->"
        comments = {
            6: [_bot_comment(reviewed.format("sha6"), "2026-12-01T00:00:00Z")],
            7: [_bot_comment(reviewed.format("older"), "2026-12-01T00:00:00Z")],
        }
        assert list(relay.sweep_candidates(_SweepGitHub(prs, comments), BOT, SKIP)) == [1, 7]

    def test_a_review_an_earlier_sweep_sent_is_not_sent_again(self):
        # A review that ended without a comment (not_a_fit, nothing new) leaves no marker to go by.
        sent = frozenset({"pr-1-pr_review-sha1-none"})
        assert list(relay.sweep_candidates(_SweepGitHub([_open_pr(1), _open_pr(2)], {}), BOT, SKIP, sent)) == [2]

    @pytest.mark.parametrize(
        ("minutes", "check", "expected"),
        [
            (5, None, []),  # just pushed: reviewed now, CodeRabbit's findings would come too late to count
            (90, None, [1]),  # CodeRabbit never came
            (5, {"status": "completed", "conclusion": "skipped"}, [1]),  # paused, or no files to review
            (5, {"status": "completed", "conclusion": "success"}, [1]),
        ],
    )
    def test_a_fresh_commit_waits_for_coderabbit_to_start(self, minutes, check, expected):
        class Pushed(_SweepGitHub):
            def pages(self, path: str, limit: int = 300, **params) -> list:
                if path == "/actions/runs":
                    at = relay.now_utc() - relay.timedelta(minutes=minutes)
                    return [{"name": "Python linting", "created_at": at.strftime("%Y-%m-%dT%H:%M:%SZ")}]
                if path.endswith("/check-runs"):
                    return [{"name": "CodeRabbit", **check}] if check else []
                return super().pages(path, limit, **params)

        assert list(relay.sweep_candidates(Pushed([_open_pr(1)], {}), BOT, SKIP)) == expected

    @pytest.mark.parametrize(("minutes", "expected"), [(1, []), (90, [1])])
    def test_a_commit_without_workflow_runs_waits_from_its_own_date(self, minutes, expected):
        # Pushed a moment ago, or a PR whose workflows never run, as with a merge conflict. The PR's
        # last update would not do: every comment moves it.
        now = relay.now_utc()
        committed = (now - relay.timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")
        pr = {**_open_pr(1), "updated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ")}
        assert list(relay.sweep_candidates(_SweepGitHub([pr], {}, committed), BOT, SKIP)) == expected

    def test_only_the_base_branch_merged_in_since_the_review(self, monkeypatch):
        calls = []

        def merges_only(gh: object, since_sha: str, head_sha: str, base: str) -> bool:
            calls.append((since_sha, head_sha, base))
            return True

        monkeypatch.setattr(relay, "base_merges_only", merges_only)
        reviewed = _bot_comment("<!-- docsgpt-triage sha=older ci=none verdict=changes_needed -->", "2026-12-01")
        assert list(relay.sweep_candidates(_SweepGitHub([_open_pr(7)], {7: [reviewed]}), BOT, SKIP)) == []
        assert calls == [("older", "sha7", "main")]

    def test_a_github_error_on_one_pr_leaves_the_others(self):
        class Flaky(_SweepGitHub):
            def pages(self, path: str, limit: int = 300, **params) -> list:
                if path == "/commits/sha1/check-runs":
                    raise relay.urllib.error.HTTPError("u", 502, "bad gateway", {}, None)
                return super().pages(path, limit, **params)

        assert list(relay.sweep_candidates(Flaky([_open_pr(1), _open_pr(2)], {}), BOT, SKIP)) == [2]


class TestSweepKey:
    KEY = "pr-1-pr_review-a-none"

    @pytest.mark.parametrize(
        ("sent", "expected"),
        [
            ([], KEY),
            ([KEY], None),
            # The webhook answers a repeated key with the failed run, so the retry needs its own.
            ([f"{KEY}-failed"], f"{KEY}-retry1"),
            ([f"{KEY}-failed", f"{KEY}-retry1"], None),
            ([f"{KEY}-failed", f"{KEY}-retry1-failed"], f"{KEY}-retry2"),
            ([f"{KEY}-failed", f"{KEY}-retry1-failed", f"{KEY}-retry2-failed"], None),
        ],
    )
    def test_a_failed_review_is_retried_under_a_new_key(self, sent, expected):
        assert relay.sweep_key(self.KEY, frozenset(sent)) == expected


class TestLoadSent:
    def test_one_key_a_line(self, tmp_path):
        path = tmp_path / "sent.txt"
        path.write_text("live-pr-1-pr_review-a-none\n\nlive-pr-2-pr_review-b-success\n", encoding="utf-8")
        assert relay.load_sent(str(path), "live") == {"pr-1-pr_review-a-none", "pr-2-pr_review-b-success"}

    def test_what_shadow_mode_sent_is_still_due_in_live_mode(self, tmp_path):
        path = tmp_path / "sent.txt"
        path.write_text("shadow-pr-1-pr_review-a-none\nlive-pr-2-pr_review-b-success\n", encoding="utf-8")
        assert relay.load_sent(str(path), "live") == {"pr-2-pr_review-b-success"}
        assert relay.load_sent(str(path), "shadow") == {"pr-1-pr_review-a-none"}

    def test_nothing_sent_yet(self, tmp_path):
        assert relay.load_sent(str(tmp_path / "sent.txt"), "live") == frozenset()
        assert relay.load_sent(None, "live") == frozenset()


class TestSentKeys:
    @pytest.mark.parametrize("mode", ["shadow", "live"])
    def test_a_sweep_skips_what_it_wrote_in_the_same_mode(self, monkeypatch, tmp_path, mode):
        """The key ``main`` writes for the webhook is the one the next sweep reads back."""
        sent_file, seen = tmp_path / "sent.txt", []

        def jobs_for(gh, decision, event, bot, maintainers, manual, sent):
            seen.append(sent)
            return [("pr_review", {"number": 1}, "pr-1-pr_review-a-none", {})]

        monkeypatch.setattr(relay, "jobs_for", jobs_for)
        monkeypatch.setattr(relay, "labels_available", lambda gh: [])
        monkeypatch.setenv("TRIAGE_MODE", mode)
        monkeypatch.setenv("TRIAGE_SENT_FILE", str(sent_file))
        assert relay.main(["--sweep", "--out", str(tmp_path / "out")]) == 0
        key = (tmp_path / "out" / "jobs.tsv").read_text(encoding="utf-8").split("\t")[0]
        assert key == f"{mode}-pr-1-pr_review-a-none"
        sent_file.write_text(f"{key}\n", encoding="utf-8")
        relay.main(["--sweep", "--out", str(tmp_path / "out")])
        assert seen == [frozenset(), {"pr-1-pr_review-a-none"}]


class TestActionsPolicy:
    @pytest.mark.parametrize("workflow", ["triage.yml", "labeler.yml"])
    def test_readme_lists_every_event_the_policy_must_allow(self, workflow):
        """The policy is an allowlist: an event missing from it no longer starts the workflow."""
        config = yaml.safe_load((GITHUB_DIR / "workflows" / workflow).read_text(encoding="utf-8"))
        events = set(config[True])  # YAML 1.1 reads the key ``on`` as a boolean
        readme = (GITHUB_DIR / "triage" / "README.md").read_text(encoding="utf-8")
        row = next(line for line in readme.splitlines() if line.strip().startswith(f"| `.github/workflows/{workflow}`"))
        assert set(relay.re.findall(r"`([a-z_]+)`", row.split("|")[2])) == events


def _sweep_facts(gh: object, number: int, bot: str) -> dict:
    return {
        "number": number,
        "head_sha": f"sha{number}",
        "draft": False,
        "author": {"association": "NONE", "login": "dev"},
        "ci": {"state": "awaiting_approval"},
        "coderabbit": {"status": "success"},
        "last_bot_review": None,
    }


class TestSweepJobs:
    def test_stops_at_the_limit(self, monkeypatch):
        monkeypatch.setattr(relay, "pr_facts", _sweep_facts)
        monkeypatch.setattr(relay, "sweep_candidates", lambda *args: {n: f"sha{n}" for n in range(1, 20)})
        human = _FakeGitHub({"login": "dev", "type": "User"})
        jobs = relay.jobs_for(human, {"kind": "pr_review", "sweep": True}, {}, BOT, SKIP)
        assert [job[1]["number"] for job in jobs] == list(range(1, relay.SWEEP_LIMIT + 1))
        assert jobs[0][2] == "pr-1-pr_review-sha1-awaiting_approval"

    def test_a_github_error_on_one_pr_leaves_the_others(self, monkeypatch):
        def facts(gh: object, number: int, bot: str) -> dict:
            if number == 2:
                raise relay.urllib.error.HTTPError("u", 404, "not found", {}, None)
            return _sweep_facts(gh, number, bot)

        monkeypatch.setattr(relay, "pr_facts", facts)
        monkeypatch.setattr(relay, "sweep_candidates", lambda *args: {n: f"sha{n}" for n in (1, 2, 3)})
        human = _FakeGitHub({"login": "dev", "type": "User"})
        jobs = relay.jobs_for(human, {"kind": "pr_review", "sweep": True}, {}, BOT, SKIP)
        assert [job[1]["number"] for job in jobs] == [1, 3]

    def test_a_head_pushed_during_the_sweep_waits_for_the_next(self, monkeypatch):
        # Only the commit the sweep judged had its CodeRabbit wait checked.
        monkeypatch.setattr(relay, "pr_facts", _sweep_facts)
        monkeypatch.setattr(relay, "sweep_candidates", lambda *args: {1: "older", 2: "sha2"})
        human = _FakeGitHub({"login": "dev", "type": "User"})
        jobs = relay.jobs_for(human, {"kind": "pr_review", "sweep": True}, {}, BOT, SKIP)
        assert [job[1]["number"] for job in jobs] == [2]

    def test_a_failed_review_is_sent_again_under_a_new_key(self, monkeypatch):
        monkeypatch.setattr(relay, "pr_facts", _sweep_facts)
        monkeypatch.setattr(relay, "sweep_candidates", lambda *args: {1: "sha1"})
        human = _FakeGitHub({"login": "dev", "type": "User"})
        sent = frozenset({"pr-1-pr_review-sha1-awaiting_approval-failed"})
        jobs = relay.jobs_for(human, {"kind": "pr_review", "sweep": True}, {}, BOT, SKIP, sent=sent)
        assert [job[2] for job in jobs] == ["pr-1-pr_review-sha1-awaiting_approval-retry1"]

    @pytest.mark.parametrize("decision", [{"sweep": True}, {"sha": "sha1", "numbers": [1]}])
    def test_a_pr_closed_in_the_meantime_is_left_alone(self, monkeypatch, decision):
        monkeypatch.setattr(relay, "pr_facts", lambda gh, n, bot: {**_sweep_facts(gh, n, bot), "state": "closed"})
        monkeypatch.setattr(relay, "sweep_candidates", lambda *args: {1: "sha1"})
        human = _FakeGitHub({"login": "dev", "type": "User"})
        decision = {"kind": "pr_review", **decision}
        assert relay.jobs_for(human, decision, {}, BOT, SKIP) == []
        assert len(relay.jobs_for(human, {"kind": "pr_review", "number": 1}, {}, BOT, SKIP, manual=True)) == 1

    def test_an_event_review_still_fails_on_a_github_error(self, monkeypatch):
        def facts(gh: object, number: int, bot: str) -> dict:
            raise relay.urllib.error.HTTPError("u", 502, "bad gateway", {}, None)

        monkeypatch.setattr(relay, "pr_facts", facts)
        human = _FakeGitHub({"login": "dev", "type": "User"})
        with pytest.raises(relay.urllib.error.HTTPError):
            relay.jobs_for(human, {"kind": "pr_review", "number": 5}, {}, BOT, SKIP)

    def test_passes_on_what_earlier_sweeps_sent(self, monkeypatch):
        seen = {}

        def candidates(gh, bot, maintainers, sent):
            seen["sent"] = sent
            return {}

        monkeypatch.setattr(relay, "sweep_candidates", candidates)
        relay.jobs_for(None, {"kind": "pr_review", "sweep": True}, {}, BOT, SKIP, sent=frozenset({"pr-1"}))
        assert seen["sent"] == {"pr-1"}


class TestPrAuthorReply:
    def _event(self, body="Fixed the locale keys", login="dev", labels=("waiting-on-author",), state="open"):
        issue = _issue(
            user={"login": "dev", "type": "User"},
            labels=[{"name": name} for name in labels],
            state=state,
            pull_request={"url": "x"},
        )
        return {"action": "created", "issue": issue, "comment": _comment(body, login=login), "sender": _sender(login)}

    @pytest.mark.parametrize("labels", [("waiting-on-author",), ("waiting-on-author", "stale"), ("stale",)])
    def test_author_replies_while_the_pr_waits_on_them(self, labels):
        assert relay.route("issue_comment", self._event(labels=labels), BOT, SKIP) == {
            "kind": "pr_author_reply", "number": 7, "comment_id": 99,
        }

    @pytest.mark.parametrize(
        "overrides",
        [
            {"labels": ("maintainer-review",)},
            {"labels": ()},
            {"login": "someone-else"},
            {"state": "closed"},
        ],
    )
    def test_other_pull_request_comments_are_skipped(self, overrides):
        assert relay.route("issue_comment", self._event(**overrides), BOT, SKIP)["kind"] is None

    def test_a_command_to_coderabbit_is_skipped(self):
        assert relay.route("issue_comment", self._event(body="@coderabbitai review"), BOT, SKIP)["kind"] is None

    def test_a_mention_from_the_author_stays_a_mention(self):
        event = self._event(body="@arc53-machine done, please check")
        assert relay.route("issue_comment", event, BOT, SKIP)["kind"] == "pr_mention"

    def test_job_carries_the_comment(self, monkeypatch):
        monkeypatch.setattr(relay, "pr_facts", lambda gh, number, bot: {"number": number, "author": {"login": "dev"}})
        monkeypatch.setattr(relay, "author_facts", lambda gh, login, association: {"login": login})

        class Comments:
            def get(self, path: str, **params) -> dict:
                return _comment("Fixed the locale keys", login="dev") | {"created_at": "2026-12-22T10:00:00Z"}

        decision = {"kind": "pr_author_reply", "number": 3523, "comment_id": 99}
        [(kind, facts, key, trigger)] = relay.jobs_for(Comments(), decision, {}, BOT, SKIP)
        assert (kind, key) == ("pr_author_reply", "pr-3523-pr_author_reply-99")
        assert trigger["comment"]["body"] == "Fixed the locale keys"

    @pytest.mark.parametrize(
        ("overrides", "sent"),
        [
            ({"ci": {"state": "pending"}}, False),
            ({"coderabbit": {"status": "pending"}}, False),
            # The new commit's checks are done: its review may already have run without the comment.
            ({}, True),
            # No review of a new commit is coming, so the comment would stay unanswered.
            ({"ci": {"state": "pending"}, "head_sha": "old"}, True),
            ({"ci": {"state": "pending"}, "base_merges_only_since_review": True}, True),
            ({"ci": {"state": "pending"}, "draft": True}, True),
            ({"ci": {"state": "pending"}, "last_bot_review": None}, True),
        ],
    )
    def test_a_comment_on_a_new_commit_waits_for_its_review(self, monkeypatch, overrides, sent):
        facts = {
            "number": 7,
            "author": {"login": "dev"},
            "draft": False,
            "head_sha": "new",
            "ci": {"state": "success"},
            "coderabbit": {"status": "success"},
            "last_bot_review": {"sha": "old", "ci": "success"},
            **overrides,
        }
        monkeypatch.setattr(relay, "pr_facts", lambda gh, number, bot: facts)
        monkeypatch.setattr(relay, "author_facts", lambda gh, login, association: {"login": login})

        class Comments:
            def get(self, path: str, **params) -> dict:
                return _comment("Done", login="dev") | {"created_at": "2026-12-22T10:00:00Z"}

        decision = {"kind": "pr_author_reply", "number": 7, "comment_id": 99}
        assert bool(relay.jobs_for(Comments(), decision, {}, BOT, SKIP)) is sent
