"""Git operations wrapper using subprocess calls to the system git binary."""
import logging
import os
import re
import shutil
import subprocess
import tempfile
from contextlib import contextmanager
from collections.abc import Iterator
from typing import Optional
from urllib.parse import urlsplit

logger = logging.getLogger("ha_github_sync.git")


class GitError(Exception):
    """Raised when a git command fails."""


class GitOps:
    """Wraps git operations for the local working-copy repository."""

    def __init__(
        self,
        repo_dir: str,
        repo_url: str,
        token: str,
        branch: str,
        author_name: str,
        author_email: str,
    ):
        self.repo_dir = repo_dir
        self.branch = branch
        self.author_name = author_name
        self.author_email = author_email

        if "://" not in repo_url:
            repo_url = "https://" + repo_url
        parsed = urlsplit(repo_url)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
                or parsed.query or parsed.fragment or not parsed.path.strip("/")
                or any(c.isspace() for c in repo_url)):
            raise GitError("Use a credential-free HTTPS repository URL")
        if not branch or branch.startswith("-"):
            raise GitError("Invalid branch name")
        self.url = repo_url
        self._token = token

    def _auth(self) -> dict[str, str]:
        # Git reads these settings from this process only. Limit the helper to
        # the configured URL and disable inherited persistent credential stores.
        return {
            "GIT_CONFIG_COUNT": "2",
            "GIT_CONFIG_KEY_0": "credential.helper",
            "GIT_CONFIG_VALUE_0": "",
            "GIT_CONFIG_KEY_1": f"credential.{self.url}.helper",
            "GIT_CONFIG_VALUE_1": (
                '!f() { if test "$1" = get; then '
                'printf "%s\\n" "username=x-access-token" "password=$HA_SYNC_TOKEN"; fi; }; f'
            ),
            "HA_SYNC_TOKEN": self._token,
        }

    def _redact(self, message: str) -> str:
        message = re.sub(r"https?://[^/\s]*@", "https://[redacted]@", message)
        return message.replace(self._token, "[redacted]") if self._token else message

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _env(self, extra: Optional[dict[str, str]] = None) -> dict[str, str]:
        env = os.environ.copy()
        env["GIT_AUTHOR_NAME"] = self.author_name
        env["GIT_AUTHOR_EMAIL"] = self.author_email
        env["GIT_COMMITTER_NAME"] = self.author_name
        env["GIT_COMMITTER_EMAIL"] = self.author_email
        # Disable interactive prompts
        env["GIT_TERMINAL_PROMPT"] = "0"
        if extra:
            env.update(extra)
        return env

    def _run(
        self,
        args: list[str],
        cwd: Optional[str] = None,
        check: bool = True,
        env_extra: Optional[dict[str, str]] = None,
        stdin: Optional[str] = None,
    ) -> subprocess.CompletedProcess[str]:
        try:
            result = subprocess.run(
                ["git"] + args,
                cwd=cwd or self.repo_dir,
                env=self._env(env_extra),
                capture_output=True,
                input=stdin,
                text=True,
                timeout=120,
            )
        except subprocess.TimeoutExpired as exc:
            raise GitError(f"git {args[0]} timed out") from exc
        except FileNotFoundError:
            raise GitError("git executable not found – ensure git is installed in the container")

        if check and result.returncode != 0:
            stderr = self._redact(result.stderr.strip())
            if "403" in stderr or "Write access to repository not granted" in stderr:
                stderr += (
                    "\nHint: your GitHub token may lack 'repo' write scope, or may not "
                    "have access to this repository. Generate a token at "
                    "https://github.com/settings/tokens with 'repo' (classic) or "
                    "'Contents: Read and write' (fine-grained)."
                )
            raise GitError(f"git {args[0]} failed (exit {result.returncode}): {stderr}")

        return result

    # ------------------------------------------------------------------
    # Repository initialisation
    # ------------------------------------------------------------------

    def init_or_clone(self) -> bool:
        """
        Ensure the local working-copy repository exists.

        If the repo dir already contains a .git directory the remote URL is
        updated to remove any embedded credentials. Otherwise the remote is cloned;
        only an empty remote is initialized without a clone.

        Returns True when the repo was newly created/cloned.
        """
        parent = os.path.dirname(self.repo_dir)
        os.makedirs(parent, exist_ok=True)
        self._run(["check-ref-format", "--branch", self.branch], cwd=parent)
        if os.path.isdir(os.path.join(self.repo_dir, ".git")):
            # Replace the legacy URL, including any separate push URL.
            self._run(["config", "--replace-all", "remote.origin.url", self.url])
            result = self._run(["config", "--unset-all", "remote.origin.pushurl"], check=False)
            if result.returncode not in (0, 5):
                raise GitError("Could not clear the previous push URL")
            return False

        refs = self._run(["ls-remote", "--heads", self.url], cwd=parent,
                         env_extra=self._auth()).stdout
        if refs:
            self._run(["clone", "--branch", self.branch, "--single-branch",
                       self.url, self.repo_dir], cwd=parent, env_extra=self._auth())
        else:
            self._run(["init", "-b", self.branch, self.repo_dir], cwd=parent)
            self._run(["remote", "add", "origin", self.url])
        return True

    def checkout_branch(self) -> None:
        """Do not silently create an unrelated history on a branch typo."""
        if self._run(["symbolic-ref", "--short", "HEAD"]).stdout.strip() == self.branch:
            return
        self.fetch()
        self._run(["checkout", self.branch])

    def revision(self, ref: str) -> Optional[str]:
        result = self._run(["rev-parse", "--verify", "--quiet", ref], check=False)
        if result.returncode not in (0, 1):
            raise GitError("Could not read Git revision")
        return result.stdout.strip() or None

    @property
    def upstream(self) -> str:
        return f"refs/remotes/origin/{self.branch}"

    def distance(self) -> tuple[int, int]:
        """Return unpublished and unconsumed commit counts, respectively."""
        if not self.revision(self.upstream):
            return (int(bool(self.current_commit())), 0)
        if not self.current_commit():
            return (0, 1)
        counts = self._run(["rev-list", "--left-right", "--count",
                            f"HEAD...{self.upstream}"]).stdout.split()
        return int(counts[0]), int(counts[1])

    def current_commit(self) -> Optional[str]:
        return self.revision("HEAD")

    def paths(self, ref: str) -> set[str]:
        output = self._run(["ls-tree", "-rz", ref]).stdout
        paths = set()
        for item in output.split("\0"):
            if item:
                info, path = item.split("\t", 1)
                if not info.startswith(("100644 ", "100755 ")):
                    raise GitError(f"Unsupported link or submodule: {path}")
                paths.add(path)
        return paths

    def changed_paths(self, base: str, target: str) -> list[str]:
        result = self._run(["diff", "--name-only", "-z", "--no-renames", base, target])
        return [name for name in result.stdout.split("\0") if name]

    def export_tree(self, ref: str, target: str) -> None:
        """Materialize a candidate with a disposable index, leaving HEAD untouched."""
        env = {"GIT_INDEX_FILE": os.path.join(target, ".candidate-index")}
        self._run(["read-tree", ref], env_extra=env)
        self._run(["checkout-index", "--all", f"--prefix={target}/"], env_extra=env)
        os.unlink(env["GIT_INDEX_FILE"])

    def ignored(self, names: list[str]) -> set[str]:
        if not names:
            return set()
        result = self._run(["check-ignore", "-z", "--stdin"], check=False,
                           stdin="\0".join(names) + "\0")
        if result.returncode not in (0, 1):
            raise GitError("Could not check ignored files")
        return set(result.stdout.split("\0"))

    def stage(self, paths: list[str]) -> None:
        self._run(["--literal-pathspecs", "add", "--pathspec-from-file=-", "--pathspec-file-nul"],
                  stdin="\0".join(paths) + "\0")

    def discard_failed_export(self, base: Optional[str], paths: list[str]) -> None:
        """Undo only writes made in a previously clean private checkout."""
        if self.current_commit() != base:
            return
        original = self.paths(base) if base else set()
        if base:
            self._run(["restore", "--source=HEAD", "--staged", "--worktree", "--", "."])
        else:
            self._run(["read-tree", "--empty"])
        for name in paths:
            if name not in original:
                path = os.path.join(self.repo_dir, name)
                if os.path.isfile(path):
                    os.unlink(path)

    def commit(self, message: str) -> str:
        """Commit all staged changes and return the new commit hash."""
        self._run(["commit", "-m", message])
        return self._run(["rev-parse", "HEAD"]).stdout.strip()

    def push(self, dry_run: bool = False) -> None:
        args = ["push", "origin", self.branch]
        if dry_run:
            args.append("--dry-run")
        self._run(args, env_extra=self._auth())
        verb = "Dry-run push" if dry_run else "Pushed"
        logger.info("%s to %s (branch: %s)", verb, self.url, self.branch)

    def fetch(self) -> None:
        # Never reinterpret a remote deletion or rewind as a failed local push.
        before = self.revision(self.upstream)
        if before:
            self._run(["fetch", "--refmap=", "origin", f"refs/heads/{self.branch}"],
                      env_extra=self._auth())
            current = self.revision("FETCH_HEAD")
            if not current or self._run(
                ["merge-base", "--is-ancestor", before, current], check=False
            ).returncode:
                raise GitError("Remote history changed. Review required before sync.")
            self._run(["update-ref", self.upstream, current])
        else:
            self._run(["fetch", "origin"], env_extra=self._auth())

    def fast_forward_merge(self) -> None:
        """Merge the remote branch into the local branch using fast-forward only."""
        self._run(["merge", "--ff-only", self.upstream])

    def backup_branch(self, backup_name: str) -> None:
        """Create or update a local backup branch pointing at the current HEAD."""
        self._run(["branch", "-f", backup_name, "HEAD"])

    def clean(self) -> bool:
        return not self._run(["--no-optional-locks", "status", "--porcelain",
                              "--untracked-files=normal"]).stdout

    @contextmanager
    def preview(self, enabled: bool) -> Iterator[None]:
        """Fetch and validate previews in a separate checkout, including Git metadata."""
        if not enabled:
            yield
            return
        original = self.repo_dir
        with tempfile.TemporaryDirectory() as temp:
            preview = os.path.join(temp, "repo")
            if os.path.isdir(original):
                shutil.copytree(original, preview, symlinks=True)
            self.repo_dir = preview
            try:
                yield
            finally:
                self.repo_dir = original

    def set_gitignore(self, patterns: list[str]) -> None:
        """Write a .gitignore containing the given deny patterns."""
        gitignore_path = os.path.join(self.repo_dir, ".gitignore")
        # Only write if the file does not already exist (respect user customisation)
        if os.path.exists(gitignore_path):
            return
        lines = [
            "# Managed by HA GitHub Sync – edit to customise exclusions",
            "# Re-creating this file on first run only; manual edits are preserved.",
            "",
        ] + list(patterns)
        with open(gitignore_path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
