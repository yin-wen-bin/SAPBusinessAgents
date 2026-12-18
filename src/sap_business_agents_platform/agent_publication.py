from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any, Iterator


from .config import PublicationInfrastructureError, validate_publication_root


def refresh_publication_indexes(root: Path) -> None:
    script = root / "scripts/documentation.py"
    if script.is_file():
        result = subprocess.run([sys.executable, "-B", str(script), "--write"], cwd=root,
                                capture_output=True, timeout=120, check=False,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if result.returncode:
            raise PublicationInfrastructureError("Publication documentation could not be refreshed.",
                                                 code="agent_documentation_refresh_failed")


class AgentPublicationWorkspace:
    """Prepare a single publication commit without switching the main checkout."""

    def __init__(self, repository_root: Path, data_root: Path, *, development: Path | None = None) -> None:
        self.repository_root = repository_root.resolve()
        self.data_root = data_root.resolve()
        self.worktree_root = (self.data_root / "publication-worktrees").resolve()
        self.development = development

    def assert_clean_main(self, *, expected_sha: str | None = None) -> str:
        if self.development is not None:
            validate_publication_root(self.development, self.repository_root)
        branch = self._git(["branch", "--show-current"]).strip()
        if branch != "main":
            raise PublicationInfrastructureError(
                "Agent publication requires the official checkout to remain on main.",
                code="git_main_required",
            )
        if self._git(["status", "--porcelain=v1", "--untracked-files=all"]).strip():
            raise PublicationInfrastructureError(
                "Agent publication requires a clean Git worktree.",
                code="git_worktree_dirty",
            )
        sha = self._git(["rev-parse", "HEAD"]).strip()
        if expected_sha and sha != expected_sha:
            raise PublicationInfrastructureError(
                "The main branch changed while publication was being prepared.",
                code="git_publication_base_changed",
            )
        return sha

    def create(self, operation_id: str, branch: str, base_sha: str) -> Path:
        self.worktree_root.mkdir(parents=True, exist_ok=True)
        path = (self.worktree_root / operation_id).resolve()
        if self.worktree_root not in path.parents:
            raise PublicationInfrastructureError(
                "Publication worktree escaped its configured root.",
                code="git_publication_worktree_invalid",
            )
        if path.exists():
            raise PublicationInfrastructureError(
                "Publication worktree already exists.",
                code="git_publication_worktree_exists",
            )
        result = subprocess.run(
            ["git", "-c", "core.longpaths=true", "worktree", "add", "-b", branch, str(path), base_sha],
            cwd=self.repository_root,
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            code = ("git_publication_path_too_long" if "filename too long" in result.stderr.lower()
                    else "git_publication_worktree_failed")
            raise PublicationInfrastructureError(
                "The isolated publication worktree could not be created.",
                code=code,
            )
        return path

    def commit(self, worktree: Path, message: str, allowed_agent_path: Path) -> str:
        changed = self._git_at(worktree, ["git", "status", "--porcelain=v1", "--no-renames", "--untracked-files=all", "-z"]).split("\0")[:-1]
        if not changed:
            raise PublicationInfrastructureError(
                "Agent publication produced no repository change.",
                code="agent_management_no_change",
            )
        allowed_agent = allowed_agent_path.as_posix().rstrip("/") + "/"
        invalid: list[str] = []
        for line in changed:
            relative = line[3:]
            if relative.startswith(allowed_agent):
                continue
            # Only indexes, never another Agent's or workflow's package documentation.
            parts = relative.split("/")
            if relative == "README.md" or (parts[0] in {"agents", "workflows"} and parts[-1] == "README.md" and len(parts) in {2, 3}):
                # Only the target's generated catalog rows are in scope, not all prose in README.
                before = subprocess.run(["git", "show", "HEAD:" + relative], cwd=worktree, capture_output=True)
                index_file = worktree / relative
                marker = re.compile(r"\]\((?:[^()]*?/)?" + re.escape(allowed_agent_path.name) + r"/README\.md\)")
                def other_rows(data):
                    return [row for row in data.decode("utf-8").splitlines() if not (row.startswith("| ") and marker.search(row))]
                if before.returncode or not index_file.is_file() or other_rows(before.stdout) != other_rows(index_file.read_bytes()):
                    invalid.append(relative)
                continue
            invalid.append(relative)
        if invalid:
            raise PublicationInfrastructureError(
                "Publication preparation changed files outside the approved Agent and documentation scope.",
                code="git_publication_scope_invalid",
            )
        # Scope validation above has already rejected unrelated files. Staging
        # the whole isolated worktree also works in small test repositories
        # where optional documentation roots are absent.
        self._run_at(worktree, ["git", "add", "-A", "--", "."])
        staged = self._git_at(worktree, ["git", "diff", "--cached", "--name-only", "--no-renames", "-z"]).split("\0")[:-1]
        if set(staged) != {line[3:] for line in changed}:
            raise PublicationInfrastructureError("Publication files changed during staging.", code="git_publication_scope_invalid")
        self._run_at(worktree, ["git", "commit", "-m", message])
        committed = self._git_at(worktree, ["git", "diff-tree", "-r", "--no-commit-id", "--no-renames", "--name-only", "-z", "HEAD"]).split("\0")[:-1]
        if set(committed) != set(staged):
            raise PublicationInfrastructureError("The actual commit differs from its checked scope.", code="git_publication_scope_invalid")
        return self._git_at(worktree, ["git", "rev-parse", "HEAD"]).strip()

    def fast_forward(self, candidate_sha: str, base_sha: str) -> str:
        self.assert_clean_main(expected_sha=base_sha)
        if self._git(["rev-list", "--parents", "-n", "1", candidate_sha]).split() != [candidate_sha, base_sha]:
            raise PublicationInfrastructureError("Candidate is not one commit on the prepared base.", code="git_publication_base_changed")
        self._run(["merge", "--ff-only", candidate_sha])
        merged = self._git(["rev-parse", "HEAD"]).strip()
        if merged != candidate_sha:
            raise PublicationInfrastructureError(
                "The main branch did not reach the prepared publication commit.",
                code="git_publication_merge_unconfirmed",
            )
        if self._git(["branch", "--show-current"]).strip() != "main":
            raise PublicationInfrastructureError(
                "The official checkout left main during publication.",
                code="git_main_required",
            )
        return merged

    def change(self, relative, action, version, edit, recheck, *, writer=nullcontext):
        """Perform a catalog management edit without ever switching the official or developer checkout."""
        relative = Path(relative)
        if len(relative.parts) != 3 or relative.parts[0] not in {"agents", "workflows"} or ".." in relative.parts:
            raise PublicationInfrastructureError("Invalid package path.", code="git_publication_scope_invalid")
        base = self.assert_clean_main()
        op = uuid.uuid4().hex
        branch = self.branch_name(relative.name, version, op).replace("-publish-", "-" + action + "-")
        work = self.create(op, branch, base)
        try:
            directory = work / relative
            if directory.resolve() != directory or not directory.is_dir():
                raise PublicationInfrastructureError("Invalid package directory.", code="git_publication_scope_invalid")
            edit(work, directory)
            commit = self.commit(work, action + " " + relative.name, relative)
            with deployment_file_lock(self.data_root), writer():
                recheck()
                self.fast_forward(commit, base)
            return branch, commit
        finally:
            self.cleanup(work)

    def is_merged(self, candidate_sha: str) -> bool:
        if self.development is not None:
            validate_publication_root(self.development, self.repository_root)
        result = subprocess.run(
            ["git", "merge-base", "--is-ancestor", candidate_sha, "main"],
            cwd=self.repository_root,
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode not in (0, 1):
            raise PublicationInfrastructureError("Cannot confirm the publication commit.", code="git_publication_merge_unconfirmed")
        return result.returncode == 0

    def cleanup(self, worktree: Path | None) -> None:
        if worktree is None or not worktree.exists():
            return
        resolved = worktree.resolve()
        if resolved.parent != self.worktree_root or worktree.is_symlink():
            return
        modules = resolved / "site" / "node_modules"
        if modules.exists() and self._is_link_like(modules):
            try:
                modules.rmdir()
            except OSError:
                pass
        result = subprocess.run(
            ["git", "-c", "core.longpaths=true", "worktree", "remove", "--force", str(resolved)],
            cwd=self.repository_root,
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode:
            import logging
            logging.getLogger(__name__).warning("Temporary publication worktree cleanup not confirmed: %s", resolved.name)

    def branch_name(self, agent_id: str, version: str, operation_id: str) -> str:
        safe = "".join(char if char.isalnum() or char in "._-" else "-" for char in version)
        return f"codex/agent-{agent_id}-publish-v{safe}-{operation_id[-8:]}"

    def _git(self, args: list[str]) -> str:
        return self._git_at(self.repository_root, ["git", *args])

    @staticmethod
    def _git_at(cwd: Path, command: list[str]) -> str:
        result = subprocess.run([command[0], "-c", "core.longpaths=true", *command[1:]], cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="strict", check=False)
        if result.returncode != 0:
            raise PublicationInfrastructureError(
                "A Git publication command failed.", code="git_publication_failed"
            )
        return result.stdout

    def _run(self, args: list[str]) -> None:
        self._run_at(self.repository_root, ["git", *args])

    @staticmethod
    def _run_at(cwd: Path, command: list[str]) -> None:
        result = subprocess.run([command[0], "-c", "core.longpaths=true", *command[1:]], cwd=cwd, capture_output=True, text=True, check=False)
        if result.returncode != 0:
            raise PublicationInfrastructureError(
                "A Git publication command failed.", code="git_publication_failed"
            )

    @staticmethod
    def _is_link_like(path: Path) -> bool:
        attributes = getattr(os.stat(path, follow_symlinks=False), "st_file_attributes", 0)
        return path.is_symlink() or bool(attributes & 0x400)


@contextmanager
def deployment_file_lock(data_root: Path, *, timeout_seconds: float = 60) -> Iterator[None]:
    """Coordinate Git publication with manual startup across processes."""

    lock_path = data_root.resolve() / "deployment.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_path.open("a+b")
    handle.seek(0, os.SEEK_END)
    if handle.tell() == 0:
        handle.write(b"0")
        handle.flush()
    deadline = time.monotonic() + timeout_seconds
    locked = False
    try:
        while not locked:
            try:
                if os.name == "nt":
                    import msvcrt

                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
            except (OSError, BlockingIOError):
                if time.monotonic() >= deadline:
                    raise PublicationInfrastructureError(
                        "Another startup or deployment operation is still active.",
                        code="deployment_operation_active",
                    )
                time.sleep(0.25)
        handle.seek(0)
        handle.truncate()
        handle.write(json.dumps({"pid": os.getpid(), "acquired_at": time.time()}).encode())
        handle.flush()
        handle.seek(0)
        yield
    finally:
        if locked:
            try:
                if os.name == "nt":
                    import msvcrt

                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        handle.close()
