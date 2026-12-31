"""
Validation helpers:
  - path allow/deny filtering
  - YAML syntax checking
  - basic secret scanning
  - static validation without running Home Assistant
"""
import fnmatch
import logging
import os
import re
from typing import List, Tuple

logger = logging.getLogger("ha_github_sync.validator")

try:
    import yaml as _yaml

    HAS_YAML = True

    class _HaSafeLoader(_yaml.SafeLoader):
        """SafeLoader variant that accepts Home Assistant custom tags."""

    def _construct_ha_tag(
        loader: _HaSafeLoader, _tag_suffix: str, node: _yaml.Node
    ) -> object:
        if isinstance(node, _yaml.ScalarNode):
            return loader.construct_scalar(node)
        if isinstance(node, _yaml.SequenceNode):
            return loader.construct_sequence(node)
        if isinstance(node, _yaml.MappingNode):
            return loader.construct_mapping(node)
        return None

    _HaSafeLoader.add_multi_constructor("!", _construct_ha_tag)
except ImportError:
    HAS_YAML = False
    logger.warning("PyYAML unavailable. Required YAML checks will fail.")

# -------------------------------------------------------------------
# Paths that are ALWAYS excluded regardless of user configuration.
# These protect secrets, runtime state, and privacy-sensitive files.
# -------------------------------------------------------------------
ALWAYS_DENY = [
    "secrets.yaml",
    "secrets.yml",
    ".storage",
    ".storage/**",
    "*.log",
    "*.db",
    "*.db-shm",
    "*.db-wal",
    "home-assistant_v2.db",
    ".cloud",
    ".cloud/**",
    "deps",
    "deps/**",
    "tts",
    "tts/**",
    ".HA_VERSION",
    "known_devices.yaml",  # contains MAC addresses – privacy-sensitive
]

# Patterns that suggest an unredacted secret value in a YAML file.
# The negative lookahead `(?!.*!secret)` allows the HA `!secret` tag.
_SECRET_RE = re.compile(
    r"(?ix)"
    r"(?:password|token|api_key|secret|private_key)\s*:\s*[\"']?(?!.*!secret)[\w\-\.@#$%^&*]{8,}"
    r"|ghp_[A-Za-z0-9]{36}"
    r"|github_pat_[A-Za-z0-9_]{36}"
    r"|glpat-[A-Za-z0-9\-_]{20}"
)


class Validator:
    def __init__(
        self,
        config_dir: str,
        allow_paths: List[str],
        deny_paths: List[str],
    ):
        self.config_dir = config_dir
        self.allow_paths = allow_paths
        # Merge user-supplied deny list with the hard-coded always-deny list
        seen: set[str] = set()
        merged = []
        for p in list(deny_paths) + list(ALWAYS_DENY):
            if p not in seen:
                seen.add(p)
                merged.append(p)
        self.deny_paths = merged

    # ------------------------------------------------------------------
    # Path filtering
    # ------------------------------------------------------------------

    def is_path_allowed(self, rel_path: str) -> bool:
        """Return True when *rel_path* is permitted under current rules."""
        if any(part in ("", ".", "..", ".git") for part in rel_path.split("/")):
            return False
        if any(part in (".storage", ".cloud", "secrets.yaml", "secrets.yml",
                        "known_devices.yaml") for part in rel_path.split("/")):
            return False
        # Deny wins over allow
        if self._matches_any(rel_path, self.deny_paths):
            return False

        # If no allow-list is configured, everything (not denied) is allowed
        if not self.allow_paths:
            return True

        return self._matches_any(rel_path, self.allow_paths)

    @staticmethod
    def _matches_any(rel_path: str, patterns: List[str]) -> bool:
        for pattern in patterns:
            norm = pattern.rstrip("/")
            # Exact or glob match on the full relative path
            if fnmatch.fnmatch(rel_path, norm):
                return True
            # Recursive directory match  (e.g. "packages" matches "packages/lights.yaml")
            if fnmatch.fnmatch(rel_path, norm + "/**"):
                return True
            if rel_path.startswith(norm + "/"):
                return True
            # Match basename only for wildcard patterns like "*.log"
            if "*" in norm and fnmatch.fnmatch(os.path.basename(rel_path), norm):
                return True
        return False

    # ------------------------------------------------------------------
    # YAML syntax
    # ------------------------------------------------------------------

    def check_yaml_syntax(self, file_path: str) -> Tuple[bool, str]:
        """Return (is_valid, message)."""
        if not HAS_YAML:
            return False, "PyYAML missing"
        try:
            with open(file_path, "r", encoding="utf-8") as fh:
                _yaml.load(fh.read(), Loader=_HaSafeLoader)
            return True, "ok"
        except _yaml.YAMLError:
            return False, "unparseable YAML"
        except OSError as exc:
            return False, f"read error: {exc}"

    # ------------------------------------------------------------------
    # Secret scanning
    # ------------------------------------------------------------------

    def scan_for_secrets(self, file_path: str) -> List[str]:
        """Return a list of warning strings for any suspected secrets found."""
        warnings: List[str] = []
        try:
            with open(file_path, "r", encoding="utf-8", errors="replace") as fh:
                for lineno, line in enumerate(fh, 1):
                    if _SECRET_RE.search(line):
                        warnings.append(
                            f"Possible unredacted secret at "
                            f"{os.path.basename(file_path)}:{lineno} – "
                            "use !secret or move to secrets.yaml"
                        )
        except OSError as exc:
            warnings.append(f"Could not scan {file_path}: {exc}")
        return warnings

    # ------------------------------------------------------------------
    # Only inspect files in the proposed change, including pending exports.
    # Never include source text in error messages.
    def check_file(self, path: str, validate_yaml: bool) -> None:
        if path.endswith((".yaml", ".yml")):
            if validate_yaml:
                ok, msg = self.check_yaml_syntax(path)
                if not ok:
                    raise ValueError(f"YAML validation failed for {os.path.basename(path)}: {msg}")
            findings = self.scan_for_secrets(path)
            if findings:
                raise ValueError(findings[0])
        else:
            with open(path, "rb") as stream:
                for line in stream:
                    if re.search(rb"ghp_[A-Za-z0-9]{36}|github_pat_[A-Za-z0-9_]{36}", line):
                        raise ValueError(f"Possible GitHub credential in {os.path.basename(path)}")
