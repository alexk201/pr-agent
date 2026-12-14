import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

from pr_agent.algo.comment_identity import PRReviewIdentity, add_pr_review_identity
from pr_agent.git_providers.bitbucket_server_provider import BitbucketServerProvider
from pr_agent.git_providers.git_provider import IncrementalPR

REVIEW_TIME = 1_765_600_000_000  # epoch milliseconds
MINUTE = 60_000


def _commit(sha, committed, parent):
    return {"id": sha, "message": f"commit {sha}", "authorTimestamp": committed - 5 * MINUTE,
            "committerTimestamp": committed, "parents": [{"id": parent}]}


def _review_comment(provider, updated=REVIEW_TIME, identity=PRReviewIdentity.REGULAR.value):
    text = add_pr_review_identity("## PR Reviewer Guide\n\nfindings", identity, provider)
    return {"action": "COMMENTED", "comment": {"id": 7, "version": 0, "text": text,
                                               "createdDate": REVIEW_TIME - 10 * MINUTE,
                                               "updatedDate": updated, "comments": []}}


def _provider(commits_newest_first, activities=None, compare=()):
    provider = BitbucketServerProvider.__new__(BitbucketServerProvider)
    provider.workspace_slug = "AAA"
    provider.repo_slug = "my-repo"
    provider.pr_num = 1
    provider.pr_url = "https://bitbucket.example/projects/AAA/repos/my-repo/pull-requests/1"
    provider.bitbucket_server_url = "https://bitbucket.example"
    provider.bitbucket_api_version = None
    provider.pr = SimpleNamespace(fromRef={"latestCommit": "c3"}, toRef={"latestCommit": "main"})
    provider._pr_changes = [
        {"path": {"toString": "src/A.java"}, "type": "MODIFY"},
        {"path": {"toString": "src/B.java"}, "type": "MODIFY"},
        {"path": {"toString": "src/C.java"}, "type": "ADD"},
    ]
    provider.diff_files = None
    client = provider.bitbucket_client = MagicMock()
    client.get_pull_requests_commits.return_value = commits_newest_first
    client.get_pull_requests_activities.return_value = (
        activities if activities is not None else [_review_comment(provider)])
    client.get.return_value = {"values": list(compare), "isLastPage": True}
    files = {("src/B.java", "c1"): "class B { int old; }\n", ("src/B.java", "c3"): "class B { int fixed; }\n",
             ("README.md", "c3"): "readme\n"}
    client.get_content_of_file.side_effect = lambda project, repo, path, ref: files.get((path, ref), "")
    return provider


COMMITS = [
    _commit("c3", REVIEW_TIME + 20 * MINUTE, "c2"),
    _commit("c2", REVIEW_TIME + 10 * MINUTE, "c1"),
    _commit("c1", REVIEW_TIME - 30 * MINUTE, "c0"),
]


def test_commits_after_the_last_review_are_new_and_the_one_before_is_the_base():
    provider = _provider(COMMITS, compare=[{"path": {"toString": "src/B.java"}, "type": "MODIFY"}])
    incremental = IncrementalPR(True)

    provider.get_incremental_commits(incremental)

    assert incremental.is_incremental
    assert [commit.sha for commit in incremental.commits_range] == ["c2", "c3"]
    assert incremental.first_new_commit_sha == "c2"
    assert incremental.last_seen_commit_sha == "c1"
    assert isinstance(incremental.last_seen_commit.commit.author.date, datetime.datetime)
    assert list(provider.unreviewed_files_map) == ["src/B.java"]
    assert provider.previous_review.html_url.endswith("/pull-requests/1/overview?commentId=7")
    provider.bitbucket_client.get.assert_called_once()
    assert provider.bitbucket_client.get.call_args.kwargs["params"]["from"] == "c3"
    assert provider.bitbucket_client.get.call_args.kwargs["params"]["to"] == "c1"


def test_the_diff_covers_only_new_changes_against_the_last_reviewed_commit():
    # README.md changed on the target branch and came in with a merge: not part of the PR, so left out.
    provider = _provider(COMMITS, compare=[{"path": {"toString": "src/B.java"}, "type": "MODIFY"},
                                           {"path": {"toString": "README.md"}, "type": "MODIFY"}])
    provider.get_incremental_commits(IncrementalPR(True))

    [diff_file] = provider.get_diff_files()

    assert diff_file.filename == "src/B.java"
    assert diff_file.base_file == "class B { int old; }\n"
    assert diff_file.head_file == "class B { int fixed; }\n"
    assert "-class B { int old; }" in diff_file.patch and "+class B { int fixed; }" in diff_file.patch


def test_no_new_commits_keeps_an_incremental_run_with_nothing_to_review():
    provider = _provider(COMMITS[2:])
    incremental = IncrementalPR(True)

    provider.get_incremental_commits(incremental)

    assert incremental.is_incremental
    assert incremental.commits_range == []
    assert provider.unreviewed_files_map == {}
    provider.bitbucket_client.get.assert_not_called()


def test_without_a_previous_review_the_whole_pr_is_reviewed():
    lgtm = {"action": "COMMENTED", "comment": {"id": 1, "version": 0, "text": "lgtm"}}
    provider = _provider(COMMITS, activities=[lgtm])
    incremental = IncrementalPR(True)

    provider.get_incremental_commits(incremental)

    assert not incremental.is_incremental
    assert provider.unreviewed_files_map is None


def test_after_a_rebase_every_commit_is_new_so_the_whole_pr_is_reviewed():
    rebased = [_commit("r2", REVIEW_TIME + 5 * MINUTE, "r1"), _commit("r1", REVIEW_TIME + 4 * MINUTE, "main")]
    provider = _provider(rebased)
    incremental = IncrementalPR(True)

    provider.get_incremental_commits(incremental)

    assert not incremental.is_incremental


def test_the_newest_review_comment_is_the_anchor_including_incremental_ones():
    later = REVIEW_TIME + 15 * MINUTE
    provider = _provider(COMMITS)
    incremental_review = _review_comment(provider, updated=later, identity=PRReviewIdentity.INCREMENTAL.value)
    incremental_review["comment"]["id"] = 8
    inline = {"action": "COMMENTED", "comment": {"id": 9, "version": 0,
                                                 "text": incremental_review["comment"]["text"],
                                                 "updatedDate": later + 60 * MINUTE,
                                                 "anchor": {"path": "src/B.java"}}}
    provider.bitbucket_client.get_pull_requests_activities.return_value = [
        _review_comment(provider), incremental_review, inline]
    incremental = IncrementalPR(True)

    provider.get_incremental_commits(incremental)

    assert [commit.sha for commit in incremental.commits_range] == ["c3"]
    assert incremental.last_seen_commit_sha == "c2"


def test_api_errors_fall_back_to_a_full_review():
    provider = _provider(COMMITS)
    provider.bitbucket_client.get_pull_requests_commits.side_effect = RuntimeError("boom")
    incremental = IncrementalPR(True)

    provider.get_incremental_commits(incremental)

    assert not incremental.is_incremental
    assert provider.unreviewed_files_map is None


def test_a_full_review_is_not_narrowed():
    provider = _provider(COMMITS)

    provider.get_incremental_commits(IncrementalPR(False))

    assert provider.unreviewed_files_map is None
    provider.bitbucket_client.get_pull_requests_commits.assert_not_called()
