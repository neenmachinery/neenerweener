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
# Preserve main's Unicode matching. Try only the first BEGIN in each run of
# letters/spaces: if it cannot reach PRIVATE KEY, a later BEGIN cannot either.
LEGACY = re.compile(
    r"\bsk-[\w-]{16}|(?<![A-Z ])(?>[A-Z ]*?BEGIN )[A-Z ]*PRIVATE KEY"
    r"|(api_key|secret|token|password)\s*[:=]\s*[\"'][^\"']{12}", re.I
)
# Match ASCII signatures directly in raw bytes, including in binary files.
TOKEN = re.compile(
    rb"BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY"
    rb"|\b(?:[sr]k_(?:live|test)_|whsec_)[A-Za-z0-9]{10,}"
    rb"|\bgh[pousr]_[A-Za-z0-9]{20,}|\bgithub_pat_\w{20,}"
    rb"|\b(?-i:(?:AKIA|ASIA)[0-9A-Z]{16})\b"
    rb"|\bxox[a-z]-[A-Za-z0-9-]{10,}"
    rb"|\bhf_[A-Za-z0-9]{30,}"
    rb"|\bnpm_[A-Za-z0-9]{36}"
    rb"|\bglpat-[\w-]{20}"
    rb"|\beyJ[\w-]{10,300}+\.eyJ"
    rb"|\b(?-i:AIza)[\w-]{35}"
    rb"|://[^\s\x00:/@?#<>\"']++:[^\s\x00/@?#<>\"']++@[^\s\x00/@?#<>\"']",
    re.I,
)
# Key names that end in a secret word, matched anywhere (any case, so apiKey, SECRET_KEY and
# AWS_SECRET_ACCESS_KEY match; tokenizer and max_tokens do not, as the separator must follow).
KEY = (
    r"(?:(?:api|secret|private|access|auth|client|signing|encryption|master|stripe)[_-]?key"
    r"|secret|token|passw(?:or)?d|pwd|credentials?)"
)
# An optional closing quote, then := or => or : or = (not ==).
SEP = r"[\"']?\s*(?::=|=>|[:=](?!=))\s*"
QUOTED = r"[\"'`][^\"'`]{12,512}[\"'`]"
BARE = r"(?P<bare>[\w/+=.-]{16,512}+)(?![\w/+=.(\[-])"
KEY_VALUE = re.compile(rf"{KEY}{SEP}(?:{QUOTED}|{BARE})".encode("ascii"), re.I)
DOTTED_NAME = re.compile(rb"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+")  # self.settings.token_v2
IDENTIFIER = re.compile(rb"[A-Za-z_]\w*")


def is_secret(line: bytes) -> bool:
    if TOKEN.search(line) or LEGACY.search(line.decode("utf-8", errors="replace")):
        return True
    for match in KEY_VALUE.finditer(line):
        value = match["bare"]
        if value is None:
            return True
        code_like = (
            value.startswith((b"/", b"./", b"~/"))  # a path
            or DOTTED_NAME.fullmatch(value)  # attribute access
            or (b"_" in value and IDENTIFIER.fullmatch(value))  # a snake_case variable
        )
        if not code_like and re.search(rb"[A-Za-z]", value):
            return True
    return False


def is_sensitive_name(name: str) -> bool:
    name = name.casefold()
    return (
        name == ".env"
        or (name.startswith(".env.") and name not in {".env.example", ".env.sample", ".env.template"})
        or name in {"id_rsa", "id_dsa", "id_ecdsa", "id_ed25519"}
        or name.endswith((".pem", ".key", ".p12", ".pfx", ".keystore", ".jks"))
    )


def git(repo: Path, *args: str) -> bytes:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True).stdout


def scan(root: Path) -> list[str]:
    """Print personal-info matches as warnings; return secret matches."""
    secrets = []
    for path in sorted(p for p in root.rglob("*") if p.is_file() and not p.is_symlink()):
        for number, line in enumerate(path.read_bytes().splitlines(), 1):
            where = f"{path.relative_to(root)}:{number}"
            if is_secret(line):
                secrets.append(where)  # never print the line: it holds the secret
            elif PERSONAL.search(line.decode("utf-8", errors="replace")):
                print(f"warning: personal info: {where}")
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
                if is_sensitive_name(Path(member.name).name):
                    print(f"error: sensitive filename, snapshot not written:\n{member.name}", file=sys.stderr)
                    return 1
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
