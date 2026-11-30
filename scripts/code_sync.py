"""Snapshot the committed files of a git repo into code/<name>/ for the site's code browser.

Usage: python scripts/code_sync.py <repo> [--name <name>]
"""

import argparse
import io
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

CODE_DIR = Path(os.environ.get("CODE_DIR", Path(__file__).resolve().parent.parent / "code"))
MAX_BYTES = 1024 * 1024
NAME = re.compile(r"[a-z0-9-]+")
PERSONAL = re.compile(
    r"github\.com/hwang2409|hwang2409|henryuni|henry wang|git@|[\w.+-]+@[\w-]+\.[a-z]{2,}\b", re.I
)
# Values whose shape alone gives them away.
TOKEN = (
    r"(?-i:BEGIN [A-Z0-9 ]*PRIVATE KEY)"
    r"|\bsk-[\w-]{16,}"
    r"|\bgh[pousr]_[A-Za-z0-9]{20,}|\bgithub_pat_\w{20,}"
    r"|\b(?-i:(?:AKIA|ASIA)[0-9A-Z]{16})\b"
    r"|\bxox[abprs]-[A-Za-z0-9-]{10,}"
)
# A key whose name ends in a secret word (any case, so apiKey and AWS_SECRET_ACCESS_KEY match),
# an optional closing quote, then := or : or = (not ==).
KEY = r"[\w.-]*?(?:api[_-]?key|secret|token|passw(?:or)?d|pwd|access[_-]?key|private[_-]?key|credentials?)[\"']?\s*(?::=|=>|[:=](?!=))\s*"
# Quoted: 12+ characters without spaces that are not a ${...}/<...>/%...% placeholder.
QUOTED = r"[\"'`](?![$<{%])[^\"'`\s]{12,}[\"'`]"
# Unquoted: 16+ token characters with a letter and a digit, ending the word, so code like
# `token = request.get_token()` or `password: str` does not match.
BARE = r"(?=[\w/+=.-]*[A-Za-z])(?=[\w/+=.-]*\d)[\w/+=.-]{16,}(?![\w/+=.(\[-])"
SECRET = re.compile(rf"{TOKEN}|\b{KEY}(?:{QUOTED}|{BARE})", re.I)


def git(repo: Path, *args: str) -> bytes:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True).stdout


def scan(root: Path) -> list[str]:
    """Print personal-info matches as warnings; return secret matches."""
    secrets = []
    for path in sorted(p for p in root.rglob("*") if p.is_file() and not p.is_symlink()):
        data = path.read_bytes()
        if b"\0" in data:
            continue  # binary
        # Non-UTF-8 text (Latin-1 and the like) is still scanned; ASCII key names survive the replacement.
        lines = data.decode("utf-8", errors="replace").splitlines()
        for number, line in enumerate(lines, 1):
            where = f"{path.relative_to(root)}:{number}"
            if SECRET.search(line):
                secrets.append(where)  # never print the line: it holds the secret
            elif PERSONAL.search(line):
                print(f"warning: personal info: {where}: {line.strip()[:160]}")
    return secrets


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("repo")
    parser.add_argument("--name")
    args = parser.parse_args()
    repo = Path(args.repo).expanduser().resolve()
    name = args.name or repo.name
    if not NAME.fullmatch(name):
        print(f"error: name {name!r} must match [a-z0-9-]+", file=sys.stderr)
        return 2

    archive = git(repo, "archive", "--format=tar", "HEAD")
    if dirty := git(repo, "status", "--porcelain").decode():
        print("warning: uncommitted changes are not included:\n" + dirty.rstrip())

    CODE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(dir=CODE_DIR, prefix=".sync-"))
    dest = CODE_DIR / name
    try:
        with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
            for member in tar:
                if member.isfile() and member.size > MAX_BYTES:
                    print(f"skipped: {member.name} ({member.size / MAX_BYTES:.1f} MB)")
                    continue
                try:
                    tar.extract(member, tmp, filter="data")
                except (tarfile.LinkOutsideDestinationError, tarfile.AbsoluteLinkError):
                    print(f"error: {member.name} links outside the snapshot", file=sys.stderr)
                    return 1
                except tarfile.FilterError as e:
                    print(f"error: {member.name}: {e}", file=sys.stderr)
                    return 1
        if secrets := scan(tmp):
            print("error: secret-looking lines, snapshot not written:", *secrets, sep="\n", file=sys.stderr)
            return 1
        # Replace the whole directory so files deleted upstream disappear.
        if dest.exists():
            shutil.rmtree(dest)
        tmp.rename(dest)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    count = sum(1 for p in dest.rglob("*") if p.is_file())
    print(f"wrote {count} files to {dest}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
