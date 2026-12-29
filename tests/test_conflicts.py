from pathlib import Path
from typing import List, Sequence

from git import GitCommandError, Repo
from pytest import LogCaptureFixture, MonkeyPatch, mark, raises
from typer.testing import CliRunner

from databooks.cli import app
from databooks.conflicts import path2conflicts
from databooks.data_models.cell import CellMetadata, RawCell
from databooks.data_models.notebook import JupyterNotebook, NotebookMetadata
from databooks.git_utils import get_conflict_blobs
from tests.test_data_models.test_notebook import TestJupyterNotebook
from tests.test_git_utils import ConflictFile, init_repo_diff


def test_path2diff(tmp_path: Path) -> None:
    """Return a DiffFile based on a path and git conflicts."""
    notebook_main = TestJupyterNotebook().jupyter_notebook
    notebook_other = TestJupyterNotebook().jupyter_notebook

    notebook_main.metadata = NotebookMetadata(
        kernelspec=dict(
            display_name="different_kernel_display_name", name="kernel_name"
        ),
        field_to_remove=["Field to remove"],
        another_field_to_remove="another field",
    )
    extra_cell = RawCell(
        metadata=CellMetadata(random_meta=["meta"]),
        source="extra",
    )
    notebook_other.cells = notebook_other.cells + [extra_cell]

    nb_filepath = Path("test_notebook.ipynb")

    git_repo = init_repo_diff(
        tmp_path=tmp_path,
        filename=nb_filepath,
        contents_main=notebook_main.json(),
        contents_other=notebook_other.json(),
        commit_message_main="Commit message from main",
        commit_message_other="Commit message from other",
    )
    with raises(GitCommandError):
        git_repo.git.merge("other")  # merge fails and raises error due to conflict

    assert isinstance(git_repo.working_dir, (Path, str))

    conflict_files = path2conflicts(nb_paths=[nb_filepath], repo=git_repo)

    assert len(conflict_files) == 1

    conflict_file = conflict_files[0]
    assert isinstance(conflict_file, ConflictFile)
    assert conflict_file.filename == (git_repo.working_dir / nb_filepath)
    assert conflict_file.first_contents == notebook_main.json().encode()
    assert conflict_file.last_contents == notebook_other.json().encode()

    # We use git logs for ids, which start with a hash that won't match
    assert conflict_file.first_log.endswith("Commit message from main")
    assert conflict_file.last_log.endswith("Commit message from other")


def init_repo_conflicts(
    path: Path, conflicts: List[str], deleted: Sequence[str] = ()
) -> Repo:
    """Create a git repo with conflicting files, some deleted in the current branch."""
    repo = Repo.init(path, initial_branch="main")

    def commit(message: str) -> None:
        notebook = TestJupyterNotebook().jupyter_notebook
        notebook.cells = notebook.cells + [
            RawCell(metadata=CellMetadata(), source=message)
        ]
        for name in (*conflicts, *deleted):
            (path / name).parent.mkdir(parents=True, exist_ok=True)
            (path / name).write_text(notebook.json())
        if message == "main" and deleted:
            repo.git.rm("-f", *deleted)
        repo.git.add(".")
        repo.git.commit("-m", message)

    commit("base")
    repo.git.checkout("-b", "other")
    commit("other")
    repo.git.checkout("main")
    commit("main")
    with raises(GitCommandError):
        repo.git.merge("other")  # merge fails and raises error due to conflict
    return repo


@mark.parametrize(
    "cwd, args",
    [
        (".", ["a/nb.ipynb"]),
        (".", ["a"]),
        ("a", ["nb.ipynb"]),
        (".", [".", "--ignore", "b/*", "--ignore", "c/*"]),
    ],
)
def test_fix__same_name(
    tmp_path: Path, monkeypatch: MonkeyPatch, cwd: str, args: List[str]
) -> None:
    """Only fix the selected notebook when others have the same file name."""
    others = [tmp_path / "b" / "nb.ipynb", tmp_path / "c" / "nb.ipynb"]
    init_repo_conflicts(tmp_path, ["a/nb.ipynb", "b/nb.ipynb", "c/nb.ipynb"])
    before = [path.read_text() for path in others]
    monkeypatch.chdir(tmp_path / cwd)

    result = CliRunner().invoke(app, ["fix", *args])

    assert result.exit_code == 0
    assert JupyterNotebook.parse_file(tmp_path / "a" / "nb.ipynb").cells
    assert [path.read_text() for path in others] == before


def test_fix__unrelated_deleted_file(tmp_path: Path, caplog: LogCaptureFixture) -> None:
    """Conflicts in files that were not selected should not matter."""
    init_repo_conflicts(tmp_path, ["nb.ipynb"], deleted=["notes.txt"])

    result = CliRunner().invoke(app, ["fix", str(tmp_path)])

    assert result.exit_code == 0
    assert JupyterNotebook.parse_file(tmp_path / "nb.ipynb").cells
    assert "notes.txt" not in caplog.text


def test_fix__deleted_notebook(tmp_path: Path, caplog: LogCaptureFixture) -> None:
    """Skip notebooks that were deleted on one side, and fix the other ones."""
    repo = init_repo_conflicts(tmp_path, ["nb.ipynb"], deleted=["deleted.ipynb"])
    before = (tmp_path / "deleted.ipynb").read_text()

    result = CliRunner().invoke(app, ["fix", str(tmp_path)])

    assert result.exit_code == 0
    assert JupyterNotebook.parse_file(tmp_path / "nb.ipynb").cells
    assert (tmp_path / "deleted.ipynb").read_text() == before
    assert "deleted.ipynb: it does not exist on both sides" in caplog.text
    assert [conflict.filename.name for conflict in get_conflict_blobs(repo)] == [
        "nb.ipynb"
    ]


@mark.parametrize("use_cwd", [True, False])
@mark.parametrize(
    "path, expected",
    [
        ("a/*.ipynb", ["a/nb.ipynb", "a/nb[1].ipynb"]),
        ("**/nb.ipynb", ["a/nb.ipynb", "b/nb.ipynb"]),
        ("a/nb[1].ipynb", ["a/nb[1].ipynb"]),
        ("c/*.ipynb", []),
    ],
)
def test_path2conflicts__glob(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    path: str,
    expected: List[str],
    use_cwd: bool,
) -> None:
    """Expand glob expressions from the current directory or the passed repo."""
    repo = init_repo_conflicts(tmp_path, ["a/nb.ipynb", "a/nb[1].ipynb", "b/nb.ipynb"])
    if use_cwd:
        (tmp_path / "c").mkdir()
        monkeypatch.chdir(tmp_path)

    conflicts = path2conflicts([Path(path)], repo=None if use_cwd else repo)

    assert sorted(conflict.filename for conflict in conflicts) == [
        tmp_path / name for name in expected
    ]
