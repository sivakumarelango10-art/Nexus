"""In-memory GitHub (git data + pulls + checks) for writer / repair / merge-gate tests."""

from __future__ import annotations

import base64
import difflib
import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import unquote

import httpx

from tests.conftest import OWNER


def _sha(*parts: str) -> str:
    return hashlib.sha1("|".join(parts).encode()).hexdigest()  # noqa: S324 - test ids only


@dataclass
class Repo:
    default: str = "main"
    refs: dict[str, str] = field(default_factory=dict)
    commits: dict[str, dict[str, Any]] = field(default_factory=dict)
    trees: dict[str, dict[str, str]] = field(default_factory=dict)
    tree_entries: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    pulls: dict[int, dict[str, Any]] = field(default_factory=dict)
    workflows: int = 0
    check_runs: list[dict[str, Any]] = field(default_factory=list)
    statuses: list[dict[str, Any]] = field(default_factory=list)
    comments: list[str] = field(default_factory=list)
    mergeable: bool | None = True
    mergeable_state: str = "clean"
    private: bool = True
    fork: bool = False
    archived: bool = False
    disabled: bool = False
    can_push: bool | None = True
    default_protected: bool = True
    protection_status: int | None = None
    protection_payload: dict[str, Any] | None = None
    branch_rules: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    rulesets: list[dict[str, Any]] = field(default_factory=list)


class FakeRemote:
    def __init__(self) -> None:
        self.repos: dict[str, Repo] = {}
        self.blobs: dict[str, str] = {}
        self.requests: list[tuple[str, str, Any]] = []
        self.login = OWNER
        # one-shot canned responses: (method, regex on the path, response), first match wins
        self.inject: list[tuple[str, str, httpx.Response]] = []
        self._params: dict[str, str] = {}

    # -------------------------------------------------------------- setup helpers
    def add_repo(self, full_name: str, files: dict[str, str]) -> str:
        repo = Repo()
        tree = _sha("tree", json.dumps(files, sort_keys=True))
        repo.trees[tree] = dict(files)
        commit = _sha("commit", tree, "root")
        repo.commits[commit] = {"tree": tree, "parents": []}
        repo.refs[repo.default] = commit
        self.repos[full_name] = repo
        return commit

    def files_at(self, full_name: str, ref: str) -> dict[str, str]:
        repo = self.repos[full_name]
        return repo.trees[repo.commits[repo.refs[ref]]["tree"]]

    def writes(self) -> list[tuple[str, str, Any]]:
        return [r for r in self.requests if r[0] != "GET"]

    # -------------------------------------------------------------- transport
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        path = request.url.path
        self.requests.append((request.method, path, body))
        self._params = dict(request.url.params)
        for i, (method, pattern, response) in enumerate(self.inject):
            if method == request.method and re.search(pattern, path):
                del self.inject[i]
                return response
        try:
            return self._route(request.method, path, body)
        except KeyError:
            return httpx.Response(404, json={"message": "Not Found"})

    def _route(self, method: str, path: str, body: Any) -> httpx.Response:
        if path == "/user":
            return httpx.Response(200, json={"login": self.login})
        if method == "POST" and path == "/user/repos":
            full = f"{self.login}/{body['name']}"
            self.add_repo(full, {"README.md": f"# {body['name']}\n"})
            return httpx.Response(201, json={"full_name": full, "private": body["private"],
                                             "owner": {"login": self.login}})
        m = re.match(r"^/repos/([^/]+/[^/]+)(/.*)?$", path)
        if not m:
            return httpx.Response(404, json={"message": "Not Found"})
        full, rest = m.group(1), m.group(2) or ""
        repo = self.repos[full]
        if rest == "" and method == "GET":
            data: dict[str, Any] = {
                "full_name": full, "private": repo.private, "default_branch": repo.default,
                "fork": repo.fork, "archived": repo.archived, "disabled": repo.disabled,
            }
            if repo.can_push is not None:
                data["permissions"] = {"push": repo.can_push, "pull": True}
            return httpx.Response(200, json=data)

        if method == "GET" and (g := re.match(r"^/branches/(.+)/protection$", rest)):
            name = unquote(g.group(1))
            if repo.protection_status is not None and repo.protection_status >= 400:
                return httpx.Response(repo.protection_status,
                                      json={"message": f"HTTP {repo.protection_status}"})
            if name == repo.default and repo.default_protected:
                payload = repo.protection_payload or {
                    "allow_force_pushes": {"enabled": False},
                    "allow_deletions": {"enabled": False},
                }
                return httpx.Response(200, json=payload)
            return httpx.Response(404, json={"message": "Branch not protected"})
        if method == "GET" and (g := re.match(r"^/branches/(.+)$", rest)):
            name = unquote(g.group(1))
            if name not in repo.refs:
                return httpx.Response(404, json={"message": "Branch not found"})
            return httpx.Response(200, json={
                "name": name,
                "protected": name == repo.default and repo.default_protected,
                "commit": {"sha": repo.refs[name]},
            })
        if method == "GET" and (g := re.match(r"^/rules/branches/(.+)$", rest)):
            name = unquote(g.group(1))
            return httpx.Response(200, json=repo.branch_rules.get(name, []))
        if method == "GET" and rest == "/rulesets":
            return httpx.Response(200, json=repo.rulesets)

        if method == "GET" and (g := re.match(r"^/git/ref/heads/(.+)$", rest)):
            sha = repo.refs[g.group(1)]
            return httpx.Response(200, json={"object": {"sha": sha}})
        if method == "GET" and (g := re.match(r"^/contents/(.+)$", rest)):
            ref = self._params.get("ref") or repo.default
            files = repo.trees[repo.commits[repo.refs.get(ref, ref)]["tree"]]
            raw = files[unquote(g.group(1))].encode()
            return httpx.Response(200, json={"encoding": "base64",
                                             "content": base64.b64encode(raw).decode()})
        if method == "GET" and (g := re.match(r"^/git/commits/(\w+)$", rest)):
            c = repo.commits[g.group(1)]
            return httpx.Response(200, json={
                "sha": g.group(1),
                "tree": {"sha": c["tree"]},
                "parents": [{"sha": p} for p in c["parents"]],
                "message": c.get("message", ""),
            })
        if method == "GET" and (g := re.match(r"^/git/trees/(\w+)$", rest)):
            tsha = g.group(1)
            if tsha in repo.tree_entries:
                return httpx.Response(200, json={
                    "sha": tsha,
                    "truncated": False,
                    "tree": repo.tree_entries[tsha],
                })
            if tsha not in repo.trees:
                return httpx.Response(404, json={"message": "Not Found"})
            files = repo.trees[tsha]
            dirs: set[str] = set()
            for p in files:
                parent = PurePosixPath(p).parent
                while str(parent) not in ("", "."):
                    dirs.add(str(parent))
                    parent = parent.parent
            entries: list[dict[str, Any]] = [
                {
                    "path": d,
                    "mode": "040000",
                    "type": "tree",
                    "sha": _sha("dir", d),
                }
                for d in sorted(dirs)
            ]
            entries.extend(
                {
                    "path": p,
                    "mode": "100644",
                    "type": "blob",
                    "sha": _sha("blob", txt),
                }
                for p, txt in sorted(files.items())
            )
            return httpx.Response(200, json={
                "sha": tsha,
                "truncated": False,
                "tree": entries,
            })
        if method == "POST" and rest == "/git/blobs":
            content = base64.b64decode(body["content"]).decode()
            sha = _sha("blob", content)
            self.blobs[sha] = content
            return httpx.Response(201, json={"sha": sha})
        if method == "POST" and rest == "/git/trees":
            files = dict(repo.trees[body["base_tree"]])
            for e in body["tree"]:
                if e["sha"] is None:
                    files.pop(e["path"], None)
                else:
                    files[e["path"]] = self.blobs[e["sha"]]
            tree = _sha("tree", json.dumps(files, sort_keys=True))
            repo.trees[tree] = files
            return httpx.Response(201, json={"sha": tree})
        if method == "POST" and rest == "/git/commits":
            sha = _sha("commit", body["tree"], *body["parents"], body["message"])
            repo.commits[sha] = {
                "tree": body["tree"],
                "parents": body["parents"],
                "message": body["message"],
            }
            return httpx.Response(201, json={"sha": sha})
        if method == "POST" and rest == "/git/refs":
            name = body["ref"].removeprefix("refs/heads/")
            if name in repo.refs:
                return httpx.Response(422, json={"message": "Reference already exists"})
            repo.refs[name] = body["sha"]
            return httpx.Response(201, json={"ref": body["ref"]})
        if method == "PATCH" and (g := re.match(r"^/git/refs/heads/(.+)$", rest)):
            name = g.group(1)
            assert body["force"] is False, "writer must never force-update"
            if repo.refs[name] not in repo.commits[body["sha"]]["parents"]:
                return httpx.Response(422, json={"message": "Update is not a fast forward"})
            repo.refs[name] = body["sha"]
            return httpx.Response(200, json={})
        if method == "DELETE" and (g := re.match(r"^/git/refs/heads/(.+)$", rest)):
            repo.refs.pop(g.group(1), None)
            return httpx.Response(204)
        if method == "GET" and rest == "/pulls":
            state = self._params.get("state", "open")
            head_filter = self._params.get("head")
            out = []
            for num, pr in repo.pulls.items():
                if state != "all" and pr["state"] != state:
                    continue
                if head_filter:
                    ref_name = head_filter.split(":", 1)[-1]
                    if pr["head"] != ref_name:
                        continue
                out.append({
                    "number": num,
                    "html_url": f"https://github.com/{full}/pull/{num}",
                    "state": pr["state"],
                    "head": {"ref": pr["head"], "sha": repo.refs.get(pr["head"])},
                    "base": {"ref": pr["base"]},
                })
            return httpx.Response(200, json=out)
        if method == "POST" and rest == "/pulls":
            number = len(repo.pulls) + 1
            repo.pulls[number] = {"head": body["head"], "base": body["base"], "state": "open",
                                  "draft": body.get("draft", False), "merged": False}
            return httpx.Response(201, json={"number": number,
                                             "html_url": f"https://github.com/{full}/pull/{number}"})
        if (g := re.match(r"^/pulls/(\d+)$", rest)) and method == "GET":
            pr = repo.pulls[int(g.group(1))]
            return httpx.Response(200, json={
                "state": pr["state"], "draft": pr["draft"], "user": {"login": self.login},
                "head": {"ref": pr["head"], "sha": repo.refs.get(pr["head"]),
                         "repo": {"full_name": full}},
                "base": {"ref": pr["base"]}, "mergeable": repo.mergeable,
                "merged": pr["merged"],
                "merge_commit_sha": repo.refs.get(pr["base"]) if pr["merged"] else None,
                "mergeable_state": repo.mergeable_state})
        if (g := re.match(r"^/pulls/(\d+)/files$", rest)) and method == "GET":
            pr = repo.pulls[int(g.group(1))]
            old = self.files_at(full, pr["base"])
            new = self.files_at(full, pr["head"])
            out = []
            for p in sorted(set(old) | set(new)):
                if old.get(p) == new.get(p):
                    continue
                lines = list(difflib.unified_diff((old.get(p) or "").splitlines(True),
                                                  (new.get(p) or "").splitlines(True), n=3))
                out.append({"filename": p,
                            "additions": sum(1 for x in lines if x.startswith("+")
                                             and not x.startswith("+++")),
                            "deletions": sum(1 for x in lines if x.startswith("-")
                                             and not x.startswith("---"))})
            return httpx.Response(200, json=out)
        if (g := re.match(r"^/pulls/(\d+)/merge$", rest)) and method == "PUT":
            pr = repo.pulls[int(g.group(1))]
            head = repo.refs[pr["head"]]
            if body["sha"] != head:
                return httpx.Response(409, json={"message": "Head branch was modified"})
            tree = repo.commits[head]["tree"]
            sha = _sha("merge", tree, repo.refs[pr["base"]])
            repo.commits[sha] = {"tree": tree, "parents": [repo.refs[pr["base"]]]}
            repo.refs[pr["base"]] = sha
            pr["state"], pr["merged"] = "closed", True
            return httpx.Response(200, json={"merged": True, "sha": sha})
        if re.match(r"^/commits/\w+/check-runs$", rest):
            return httpx.Response(200, json={"total_count": len(repo.check_runs),
                                             "check_runs": repo.check_runs})
        if re.match(r"^/commits/\w+/status$", rest):
            state = "success" if repo.statuses and all(
                s["state"] == "success" for s in repo.statuses) else "pending"
            return httpx.Response(200, json={"state": state, "statuses": repo.statuses})
        if rest == "/actions/workflows":
            return httpx.Response(200, json={"total_count": repo.workflows, "workflows": []})
        if method == "POST" and re.match(r"^/issues/\d+/comments$", rest):
            repo.comments.append(body["body"])
            return httpx.Response(201, json={})
        return httpx.Response(404, json={"message": f"unhandled {method} {rest}"})
