"""The tracked documentation's cross-references.

Comments link to `docs/ARCHITECTURE.md` anchors instead of repeating its long-form
context (CLAUDE.md rule 2), so renaming a heading orphans every pointer to it, and
nothing else in the build reads them. Same for the README's command table, the only
place a user learns a command exists.

The test image copies none of these files, so the module skips itself there; the venv
tier (CI's Test Suite job, the pre-push hook) runs it.
"""

import re
from pathlib import Path
from typing import Final

import pytest

_ROOT: Final = Path(__file__).resolve().parent.parent
_ARCHITECTURE: Final = _ROOT / "docs" / "ARCHITECTURE.md"

pytestmark = pytest.mark.skipif(
    not _ARCHITECTURE.exists(), reason="no docs/ in the test image"
)

# Every tracked file kind that cites an anchor: code, the rule and skill files, and
# the build files' comments.
_CITING_GLOBS: Final = (
    "src/**/*.py",
    "tests/**/*.py",
    "scripts/*.py",
    ".claude/rules/*.md",
    ".claude/skills/**/*.md",
    ".claude/skills/**/*.py",
    ".github/workflows/*.yml",
    "*.md",
    "*.sh",
    "justfile",
    "Dockerfile",
    "docker-compose.yml",
)

_HEADING: Final = re.compile(r"^#{1,6}\s+(.*)$", re.MULTILINE)
_CITATION: Final = re.compile(r"ARCHITECTURE\.md#([\w-]+)")
# A link into ARCHITECTURE.md from itself: the table of contents and the in-body
# cross-references.
_SELF_LINK: Final = re.compile(r"\]\(#([\w-]+)\)")

# The first code span of a command-table row: `| `-remove <url>` / ... |` is -remove.
_README_COMMAND: Final = re.compile(r"^\|\s*`-([a-z]+)", re.MULTILINE)
_COG_COMMAND: Final = re.compile(r"@commands\.command\(\s*name=\"([a-z]+)\"")


def _slug(heading: str) -> str:
    """GitHub's heading-to-anchor rule. Underscores and a leading hyphen survive, and
    each space becomes its own hyphen, so `Pause / Resume` is `pause--resume`."""
    return re.sub(r"\s", "-", re.sub(r"[^\w\s-]", "", heading.strip().lower()))


def _headings() -> list[str]:
    """ARCHITECTURE.md's heading slugs, outside fenced code blocks."""
    text = re.sub(r"^```.*?^```", "", _ARCHITECTURE.read_text(), flags=re.S | re.M)
    return [_slug(m.group(1)) for m in _HEADING.finditer(text)]


def _citing_files() -> list[Path]:
    return sorted({p for glob in _CITING_GLOBS for p in _ROOT.glob(glob)})


class TestArchitectureAnchors:
    def test_every_cited_anchor_resolves(self) -> None:
        anchors = set(_headings())
        orphaned = {
            f"{path.relative_to(_ROOT)} -> #{m.group(1)}"
            for path in _citing_files()
            for m in _CITATION.finditer(path.read_text())
            if m.group(1) not in anchors
        }
        assert not orphaned, (
            "docs/ARCHITECTURE.md heading renamed or removed, orphaning a pointer:\n  "
            + "\n  ".join(sorted(orphaned))
        )

    def test_every_self_link_resolves(self) -> None:
        orphaned = {
            m.group(1) for m in _SELF_LINK.finditer(_ARCHITECTURE.read_text())
        } - set(_headings())
        assert not orphaned, (
            "ARCHITECTURE.md links to its own missing headings: "
            + ", ".join(f"#{a}" for a in sorted(orphaned))
        )

    def test_no_two_headings_share_an_anchor(self) -> None:
        """GitHub suffixes a repeated heading's anchor with `-1`, which `_slug` does
        not compute, so a pointer to the second one could not be checked."""
        slugs = _headings()
        assert len(slugs) == len(set(slugs)), sorted(
            {s for s in slugs if slugs.count(s) > 1}
        )

    def test_the_citations_are_found(self) -> None:
        """A pattern that matched nothing would pass every check above."""
        found = sum(len(_CITATION.findall(p.read_text())) for p in _citing_files())
        assert found >= 100, f"only {found} anchor citations found"


class TestReadmeCommandTable:
    def _documented_and_declared(self) -> tuple[set[str], set[str]]:
        documented = set(_README_COMMAND.findall((_ROOT / "README.md").read_text()))
        declared = set(
            _COG_COMMAND.findall((_ROOT / "src" / "musicbot.py").read_text())
        )
        assert declared, "no @commands.command(name=...) found"
        # -help is discord.py's HelpCommand, not a cog command.
        return documented, declared | {"help"}

    def test_every_command_is_documented(self) -> None:
        documented, declared = self._documented_and_declared()
        assert not declared - documented, "missing from README's command table"

    def test_the_table_names_no_command_that_does_not_exist(self) -> None:
        documented, declared = self._documented_and_declared()
        assert not documented - declared, "README documents a removed command"
