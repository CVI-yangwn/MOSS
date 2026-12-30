import asyncio
import json
import subprocess
from urllib.parse import urlencode

import pytest
from starlette.requests import Request

from moss.api import git_ops


def _git(root, *args):
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / "a.txt").write_text("a\n")
    (tmp_path / "b c.txt").write_text("b\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "init")
    return str(tmp_path)


def test_status_groups_stage_commit_and_discard(repo, tmp_path):
    (tmp_path / "a.txt").write_text("a\nmore\n")
    (tmp_path / "new.txt").write_text("n\n")
    st = git_ops._status(repo)
    assert [f["path"] for f in st["changes"]] == ["a.txt"]
    assert [f["path"] for f in st["untracked"]] == ["new.txt"]

    git_ops._act(repo, "stage", {"paths": ["a.txt"]})
    assert [f["path"] for f in git_ops._status(repo)["staged"]] == ["a.txt"]
    git_ops._act(repo, "unstage", {"paths": ["a.txt"]})
    assert git_ops._status(repo)["staged"] == []

    git_ops._act(repo, "discard", {"tracked": ["a.txt"], "untracked": ["new.txt"]})
    assert git_ops._status(repo)["total"] == 0

    (tmp_path / "b c.txt").write_text("b2\n")
    git_ops._act(repo, "stage", {"paths": ["b c.txt"]})
    assert git_ops._act(repo, "commit", {"message": "second"})["ok"]
    assert git_ops._log(repo, 5, 0)["commits"][0]["subject"] == "second"


def test_paths_cannot_leave_the_repo_or_look_like_options(repo):
    for bad in ("../x", "/etc/passwd", "--hard", ""):
        with pytest.raises(git_ops.GitError):
            git_ops._rel(repo, bad)


def test_empty_commit_message_is_rejected(repo):
    with pytest.raises(git_ops.GitError):
        git_ops._act(repo, "commit", {"message": "  "})


def test_graph_topology_scopes_pagination_and_merge_diff(repo, tmp_path):
    _git(repo, "branch", "-m", "main")
    _git(repo, "checkout", "-qb", "feature/docs")
    (tmp_path / "guide.md").write_text("welcome\n")
    _git(repo, "add", "guide.md")
    _git(repo, "commit", "-qm", "add guide")
    _git(repo, "tag", "v1")
    _git(repo, "checkout", "-q", "main")
    _git(repo, "commit", "--allow-empty", "-qm", "main work")
    _git(repo, "merge", "--no-ff", "feature/docs", "-qm", "merge docs")
    _git(repo, "checkout", "-qb", "other", "HEAD~2")
    _git(repo, "commit", "--allow-empty", "-qm", "not merged")
    _git(repo, "update-ref", "refs/remotes/origin/other", "HEAD")
    _git(repo, "checkout", "-q", "main")
    _git(repo, "branch", "-D", "other")

    first = git_ops._log(repo, 2, 0, "all")
    second = git_ops._log(repo, 10, 2, "all")
    assert first["hasMore"] and not second["hasMore"]
    assert "refs/heads/feature/docs" in first["branches"]
    assert "refs/remotes/origin/other" in first["branches"]
    commits = first["commits"] + second["commits"]
    assert commits == git_ops._log(repo, 10, 0, "all")["commits"]
    positions = {commit["sha"]: index for index, commit in enumerate(commits)}
    assert len(positions) == 5
    for index, commit in enumerate(commits):
        assert all(positions[parent] > index for parent in commit["parents"])
    by_subject = {commit["subject"]: commit for commit in commits}
    merge = by_subject["merge docs"]
    assert merge["parents"] == [by_subject["main work"]["sha"], by_subject["add guide"]["sha"]]
    assert by_subject["init"]["parents"] == []
    assert "HEAD -> main" in merge["refs"] and "tag: v1" in by_subject["add guide"]["refs"]
    assert [commit["subject"] for commit in git_ops._log(repo, 10, 0, "refs/heads/feature/docs")["commits"]] == ["add guide", "init"]
    assert git_ops._log(repo, 10, 0, "refs/remotes/origin/other")["commits"][0]["subject"] == "not merged"
    local = git_ops._log(repo, 10, 0, "all", remotes=False)
    assert local["branches"] == ["refs/heads/feature/docs", "refs/heads/main"]
    assert all(commit["subject"] != "not merged" for commit in local["commits"])
    assert all(commit["subject"] != "not merged" for commit in git_ops._log(repo, 10, 0, "HEAD")["commits"])
    assert git_ops._commit_files(repo, merge["sha"])["files"] == [{"path": "guide.md", "status": "A", "add": "1", "del": "0"}]
    assert "+welcome" in git_ops._diff(repo, "guide.md", False, False, merge["sha"])["diff"]


def test_graph_empty_repo_and_unknown_branch(tmp_path):
    _git(tmp_path, "init", "-q")
    assert git_ops._log(str(tmp_path), 10, 0, "all") == {"commits": [], "branches": [], "hasMore": False}
    with pytest.raises(git_ops.GitError, match="分支不存在"):
        git_ops._log(str(tmp_path), 10, 0, "refs/heads/missing")


@pytest.fixture
def linked_repo(repo, tmp_path, monkeypatch):
    linked = tmp_path.parent / (tmp_path.name + " 其他工作树")
    _git(repo, "worktree", "add", "-qb", "feature/linked", str(linked))
    (tmp_path / "nested").mkdir()
    monkeypatch.setattr(git_ops, "get_agent_session", lambda sid: {"cwd": str(tmp_path / "nested")})
    monkeypatch.setattr(git_ops, "current_user", lambda request: None)
    monkeypatch.setattr(git_ops, "can_read_session", lambda *_: True)
    monkeypatch.setattr(git_ops, "can_write_session", lambda *_: True)
    monkeypatch.setattr(git_ops, "can_manage_session", lambda *_: True)
    return linked


def _request(endpoint, tree="", *, body=None, expected=200, **params):
    async def receive():
        return {"type": "http.request", "body": json.dumps(body).encode()}

    query = urlencode({"worktree": tree}).encode() if tree else b""
    request = Request({"type": "http", "query_string": query, "headers": []}, receive)
    response = asyncio.run(endpoint(session_id="tmux:fixture", request=request, **params))
    assert response.status_code == expected, response.body
    return json.loads(response.body)


def test_worktree_status_diff_actions_and_history_share_the_same_target(repo, tmp_path, linked_repo):
    (tmp_path / "a.txt").write_text("session edit\n")
    (linked_repo / "a.txt").write_text("linked edit\n")
    initial = _request(git_ops.git_status)
    assert initial["repo"] == repo
    assert len(initial["worktrees"]) == 2
    session, linked = initial["worktrees"]
    assert session["session"] and session["id"] == initial["worktree"]
    assert not linked["session"] and linked["branch"] == "feature/linked"
    target = linked["id"]
    status = _request(git_ops.git_status, target)
    assert status["worktree"] == target and status["repo"] == str(linked_repo)
    assert status["branch"] == "feature/linked"
    assert "+linked edit" in _request(git_ops.git_diff, target, path="a.txt")["diff"]
    for action in ("stage", "unstage", "stage"):
        _request(git_ops.git_action, target, body={"paths": ["a.txt"]}, action=action)
        assert bool(_request(git_ops.git_status, target)["staged"]) == (action == "stage")
        assert not _request(git_ops.git_status, session["id"])["staged"]
    _request(git_ops.git_action, target, body={"message": "linked only"}, action="commit")
    commit = _request(git_ops.git_log, target, scope="HEAD")["commits"][0]
    assert commit["subject"] == "linked only" and "HEAD -> feature/linked" in commit["refs"]
    assert _request(git_ops.git_commit, target, sha=commit["sha"])["files"][0]["path"] == "a.txt"
    assert _request(git_ops.git_log)["commits"][0]["subject"] == "init"
    (linked_repo / "a.txt").write_text("another edit\n")
    _request(git_ops.git_action, target, body={"tracked": ["a.txt"]}, action="discard")
    assert (linked_repo / "a.txt").read_text() == "linked edit\n"
    assert (tmp_path / "a.txt").read_text() == "session edit\n"


def test_worktree_scope_rejects_unlisted_removed_and_replaced_trees(repo, tmp_path, linked_repo):
    target = _request(git_ops.git_status)["worktrees"][1]["id"]
    (tmp_path / "a.txt").write_text("keep me\n")
    _request(git_ops.git_status, str(linked_repo), expected=409)
    _request(git_ops.git_status, "../somewhere", expected=409)
    moved = linked_repo.with_name(linked_repo.name + " moved")
    linked_repo.rename(moved)
    _request(git_ops.git_action, target, action="discard", body={"tracked": ["a.txt"]}, expected=409)
    assert (tmp_path / "a.txt").read_text() == "keep me\n"
    _git(repo, "init", "-q", str(linked_repo))
    _request(git_ops.git_status, target, expected=409)


def test_worktree_session_can_be_linked_or_detached(repo, linked_repo, monkeypatch):
    _git(linked_repo, "checkout", "-q", "--detach")
    monkeypatch.setattr(git_ops, "get_agent_session", lambda sid: {"cwd": str(linked_repo)})
    initial = _request(git_ops.git_status)
    main, linked = initial["worktrees"]
    assert initial["detached"] and initial["head"] == linked["head"]
    assert linked["session"] and not linked["branch"] and not main["session"]
    assert _request(git_ops.git_status, main["id"])["repo"] == repo


def test_shared_session_cannot_expand_to_linked_worktrees(linked_repo, monkeypatch):
    target = _request(git_ops.git_status)["worktrees"][1]["id"]
    monkeypatch.setattr(git_ops, "can_manage_session", lambda *_: False)
    assert _request(git_ops.git_status)["worktrees"] == []
    _request(git_ops.git_diff, target, path="a.txt", expected=409)
    _request(git_ops.git_action, target, action="stage", body={"all": True}, expected=409)
    monkeypatch.setattr(git_ops, "can_write_session", lambda *_: False)
    _request(git_ops.git_action, target, action="stage", body={"all": True}, expected=403)
    monkeypatch.setattr(git_ops, "can_read_session", lambda *_: False)
    _request(git_ops.git_status, expected=403)
