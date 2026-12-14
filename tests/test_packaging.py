import subprocess
import tomllib
from pathlib import Path


def test_build_targets_include_every_public_module():
    root = Path(__file__).resolve().parents[1]
    config = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    targets = config["tool"]["hatch"]["build"]["targets"]
    if (root / ".git").exists():
        tracked = subprocess.check_output(
            [
                "git",
                "ls-files",
                "--cached",
                "--others",
                "--exclude-standard",
                "-z",
                "--",
                ":(glob)mika/*.py",
            ],
            cwd=root,
            text=True,
        )
        modules = {f"/{path}" for path in tracked.split("\0") if path}
    else:
        modules = {f"/mika/{path.name}" for path in (root / "mika").glob("*.py")}
    assert set(targets["wheel"]["include"]) == modules
    assert modules <= set(targets["sdist"]["include"])


def test_sdist_includes_swift_package_sources():
    packages = ("recorder", "mic-policy", "menubar", "context")
    root = Path(__file__).resolve().parents[1]
    config = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    include = set(config["tool"]["hatch"]["build"]["targets"]["sdist"]["include"])
    if (root / ".git").exists():
        tracked = subprocess.check_output(
            [
                "git",
                "ls-files",
                "--cached",
                "--others",
                "--exclude-standard",
                "-z",
                "--",
                *packages,
            ],
            cwd=root,
            text=True,
        )
        paths = [Path(path) for path in tracked.split("\0") if path]
    else:
        paths = [
            path.relative_to(root)
            for package in packages
            for path in (root / package).rglob("*")
            if path.is_file() and ".build" not in path.relative_to(root).parts
        ]
    files = {f"/{path.as_posix()}" for path in paths if ".build" not in path.parts}
    for package in packages:
        assert f"/{package}/Package.swift" in files
        assert any(path.startswith(f"/{package}/Sources/") for path in files)
        assert any(path.startswith(f"/{package}/Tests/") for path in files)
    assert {
        "/context/Sources/MikaContextCore/Titles.swift",
        "/context/Sources/MikaContext/Accessibility.swift",
        "/context/Tests/MikaContextCoreTests/TitleTests.swift",
    } <= files
    assert files <= include
    assert not any("/.build" in item for item in include)
    assert {"/recorder/PROTOCOL.md", "/recorder/README.md", "/recorder/scripts/smoke.py"} <= files


def _lock_packages(root: Path) -> dict[str, list[dict]]:
    lock = tomllib.loads((root / "uv.lock").read_text(encoding="utf-8"))
    packages: dict[str, list[dict]] = {}
    for package in lock["package"]:
        packages.setdefault(package["name"], []).append(package)
    return packages


def _closure(packages: dict[str, list[dict]], roots: list[str]) -> set[str]:
    """Every locked package reachable from roots, across versions, markers and extras."""
    seen: set[str] = set()
    pending = list(roots)
    while pending:
        name = pending.pop()
        if name in seen:
            continue
        seen.add(name)
        for package in packages[name]:
            dependencies = list(package.get("dependencies", []))
            for extra in package.get("optional-dependencies", {}).values():
                dependencies += extra
            pending += [dependency["name"] for dependency in dependencies]
    return seen


def test_lock_keeps_heavy_ml_frameworks_out():
    root = Path(__file__).resolve().parents[1]
    packages = _lock_packages(root)
    forbidden = {"torch", "torchaudio", "transformers", "sentence-transformers", "silero-vad"}
    assert not forbidden & set(packages)
    metadata = tomllib.loads((root / "pyproject.toml").read_text())["project"]
    assert metadata["name"] == "mika-voice-memory"
    assert metadata["scripts"] == {"mika": "mika.cli:main"}
    (project,) = packages[metadata["name"]]
    assert project.get("dependencies", []) == []
    extras = project["optional-dependencies"]
    assert [d["name"] for d in extras["setup"]] == ["tomlkit"]
    assert [d["name"] for d in extras["context"]] == ["regex"]
    asr = {dependency["name"] for dependency in extras["asr"]}
    assert asr == {"mlx-qwen3-asr", "numpy", "onnxruntime"}
    assert not forbidden & _closure(packages, sorted(asr))
    assert not forbidden & _closure(packages, [d["name"] for d in extras["search"]])
    assert [package["version"] for package in packages["mlx-qwen3-asr"]] == ["0.4.4"]


def test_sdist_includes_every_test_file():
    root = Path(__file__).resolve().parents[1]
    config = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    include = set(config["tool"]["hatch"]["build"]["targets"]["sdist"]["include"])
    if (root / ".git").exists():
        tracked = subprocess.check_output(
            ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z", "--", "tests"],
            cwd=root,
            text=True,
        )
        files = {f"/{path}" for path in tracked.split("\0") if path}
    else:
        files = {
            f"/{path.relative_to(root).as_posix()}"
            for path in (root / "tests").rglob("*")
            if path.is_file() and "__pycache__" not in path.parts
        }
    assert files <= include
