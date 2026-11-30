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
# Values whose shape alone gives them away. Every pattern starts at a fixed prefix and every
# repetition is bounded or delimited, so a scan stays linear in the line length.
TOKEN = (
    r"(?-i:BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY)"
    r"|(?<![\w-])sk-[\w-]{16,}"
    r"|\b[sr]k_(?:live|test)_[A-Za-z0-9]{10,}"
    r"|\bgh[pousr]_[A-Za-z0-9]{20,}|\bgithub_pat_\w{20,}"
    r"|\b(?-i:(?:AKIA|ASIA)[0-9A-Z]{16})\b"
    r"|\bxox[abprs]-[A-Za-z0-9-]{10,}"
    r"|\bhf_[A-Za-z0-9]{30,}"
    r"|\bnpm_[A-Za-z0-9]{36}"
    r"|\bglpat-[\w-]{20}"
    r"|\beyJ[\w-]{10,300}+\.eyJ"
    r"|\b(?-i:AIza)[\w-]{35}"
)
# Key names that end in a secret word, matched anywhere (any case, so apiKey, SECRET_KEY and
# AWS_SECRET_ACCESS_KEY match; tokenizer and max_tokens do not, as the separator must follow).
KEY = (
    r"(?:(?:api|secret|private|access|auth|client|signing|encryption|master|stripe)[_-]?key"
    r"|secret|token|passw(?:or)?d|pwd|credentials?)"
)
# Spaces are allowed in the value only after these.
SPACED_KEY = r"(?:secret|passw(?:or)?d)"
# An optional closing quote, then := or => or : or = (not ==).
SEP = r"[\"']?\s*(?::=|=>|[:=](?!=))\s*"
NOT_PLACEHOLDER = r"(?![$<{%])"  # ${VAR}, <your key>, {{ var }}, %VAR%
QUOTED = rf"[\"'`]{NOT_PLACEHOLDER}[^\"'`\s]{{12,512}}[\"'`]"
QUOTED_SPACED = rf"[\"'`]{NOT_PLACEHOLDER}(?=[^\"'`]{{0,512}}\S\s+\S)[^\"'`\n]{{12,512}}[\"'`]"
# Unquoted: a whole word of token characters (possessive, so no backtracking); is_secret() decides
# whether it looks like code.
BARE = r"(?P<bare>[\w/+=.-]{16,512}+)(?![\w/+=.(\[-])"
TOKEN_RE = re.compile(TOKEN, re.I)
KEY_VALUE = re.compile(rf"{SPACED_KEY}{SEP}{QUOTED_SPACED}|{KEY}{SEP}(?:{QUOTED}|{BARE})", re.I)
DOTTED_NAME = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+")  # self.settings.token_v2


def is_secret(line: str) -> bool:
    if TOKEN_RE.search(line):
        return True
    for match in KEY_VALUE.finditer(line):
        value = match["bare"]
        if value is None:
            return True
        code_like = (
            value.startswith(("/", "./", "~/"))  # a path
            or DOTTED_NAME.fullmatch(value)  # attribute access
            or (value.isidentifier() and "_" in value)  # a snake_case variable
        )
        if not code_like and re.search(r"[A-Za-z]", value) and re.search(r"\d", value):
            return True
    return False


def git(repo: Path, *args: str) -> bytes:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True).stdout


def scan(root: Path) -> list[str]:
    """Print personal-info matches as warnings; return secret matches."""
    secrets = []
    for path in sorted(p for p in root.rglob("*") if p.is_file() and not p.is_symlink()):
        data = path.read_bytes()
        if b"\0" in data:
            continue  # NUL means binary; text files (UTF-8, Latin-1, ...) do not contain it
        # Non-UTF-8 text (Latin-1 and the like) is still scanned; ASCII key names survive the replacement.
        lines = data.decode("utf-8", errors="replace").splitlines()
        for number, line in enumerate(lines, 1):
            where = f"{path.relative_to(root)}:{number}"
            if is_secret(line):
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
