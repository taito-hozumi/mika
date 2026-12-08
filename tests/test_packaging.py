import subprocess
import tomllib
from pathlib import Path


def test_build_targets_include_every_public_module():
    root = Path(__file__).resolve().parents[1]
    config = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    targets = config["tool"]["hatch"]["build"]["targets"]
    if (root / ".git").exists():
        tracked = subprocess.check_output(
            ["git", "ls-files", "-z", "--", ":(glob)mika/*.py"], cwd=root, text=True
        )
        modules = {f"/{path}" for path in tracked.split("\0") if path}
    else:
        modules = {f"/mika/{path.name}" for path in (root / "mika").glob("*.py")}
    assert set(targets["wheel"]["include"]) == modules
    assert modules <= set(targets["sdist"]["include"])
