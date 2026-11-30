"""Pre-merge check that every file in the repo's posts/ directory is a post that loads.

file_posts.load() only logs a warning and skips a post with bad frontmatter or a bad
file name, so in production such a post silently 404s. This test makes it fail CI instead.
"""

from pathlib import Path

import file_posts

POSTS_DIR = Path(__file__).resolve().parent.parent / "posts"
IGNORED_DIRS = {"images"}


def problems(directory: Path) -> list[str]:
    """One message per file directly in `directory` that would not be served as a post.

    Hidden files (for example .DS_Store) and the images/ subdirectory are ignored.
    """
    found = []
    for path in sorted(directory.iterdir()):
        if path.name.startswith("."):
            continue
        if path.is_dir():
            if path.name not in IGNORED_DIRS:
                found.append(f"{path.name}: unexpected directory (only images/ is allowed)")
            continue
        if not file_posts.FILENAME.match(path.name):
            found.append(f"{path.name}: bad file name (must match {file_posts.FILENAME.pattern})")
            continue
        if file_posts.load(path, draft=False) is None:
            found.append(
                f"{path.name}: does not load (check the frontmatter: title, date as YYYY-MM-DD, excerpt, tags)"
            )
    return found


def test_repo_posts_all_load():
    assert POSTS_DIR.is_dir(), POSTS_DIR
    found = problems(POSTS_DIR)
    assert not found, "posts/ has files that would not be served:\n" + "\n".join(found)


def test_problems_flags_bad_names_and_bad_frontmatter(tmp_path):
    (tmp_path / "images").mkdir()
    (tmp_path / ".DS_Store").write_bytes(b"\0")
    (tmp_path / "good.md").write_text("---\ntitle: Good\ndate: 2026-03-28\n---\nbody\n")
    (tmp_path / "My-Post.md").write_text("---\ntitle: Upper\ndate: 2026-03-28\n---\nbody\n")
    (tmp_path / "post.MD").write_text("---\ntitle: Ext\ndate: 2026-03-28\n---\nbody\n")
    (tmp_path / "notes.txt").write_text("stray\n")
    (tmp_path / "datetime.md").write_text("---\ntitle: When\ndate: 2026-03-28 10:00\n---\nbody\n")
    (tmp_path / "colon.md").write_text("---\ntitle: a: b: c\ndate: 2026-03-28\n---\nbody\n")
    (tmp_path / "empty.md").write_text("---\n---\nbody\n")
    (tmp_path / "nofront.md").write_text("just text\n")
    (tmp_path / "other").mkdir()

    found = problems(tmp_path)

    by_name = {message.split(":", 1)[0]: message for message in found}
    assert set(by_name) == {
        "My-Post.md", "post.MD", "notes.txt", "datetime.md", "colon.md", "empty.md", "nofront.md", "other",
    }
    for name in ("My-Post.md", "post.MD", "notes.txt"):
        assert "bad file name" in by_name[name]
    for name in ("datetime.md", "colon.md", "empty.md", "nofront.md"):
        assert "does not load" in by_name[name]
    assert "unexpected directory" in by_name["other"]


def test_problems_empty_for_valid_directory(tmp_path):
    (tmp_path / "images").mkdir()
    (tmp_path / "a-1.md").write_text("---\ntitle: A\ndate: 2026-03-28\ntags: [x]\n---\nbody\n")
    assert problems(tmp_path) == []
