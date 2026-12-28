"""Smoke-test a built DistributedAgents wheel without importing the source checkout."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path
from zipfile import ZipFile

from setuptools.command.build_py import build_py
from setuptools.command.install_lib import install_lib

ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "dist"
LEGACY_GUIDE = "ag2_research/session.md"


class BuildPy(build_py):
    def get_source_files(self):
        # Source distributions must also contain the command named in pyproject.toml.
        return [*super().get_source_files(), "scripts/smoke_wheel.py"]


class WheelInstallLib(install_lib):
    def run(self):
        super().run()
        # Setuptools copies the whole build tree, even with --skip-build.
        # Remove the retired resource only from the wheel's staging directory.
        wheel = self.distribution.get_command_obj("bdist_wheel", create=False)
        if self.dry_run or not getattr(wheel, "bdist_dir", None):
            return
        stage = Path(wheel.bdist_dir).absolute()
        if Path(self.install_dir).absolute() != stage:
            return
        stale = stage / LEGACY_GUIDE
        if stale.exists():
            if stale.resolve() != stale or stage == ROOT / "src":
                raise ValueError(f"unsafe wheel staging path: {stale}")
            stale.unlink()


def _run(command: list[str], *, cwd: Path, env: dict[str, str]) -> None:
    subprocess.run(command, cwd=cwd, env=env, check=True)


def main() -> int:
    wheels = sorted(DIST.glob("distributed_agents-*.whl"))
    if len(wheels) != 1:
        raise SystemExit(
            f"expected exactly one DistributedAgents wheel in {DIST}, found {len(wheels)}"
        )

    with ZipFile(wheels[0]) as wheel:
        if LEGACY_GUIDE in wheel.namelist():
            raise SystemExit(f"obsolete guide in wheel: {LEGACY_GUIDE}")

    with tempfile.TemporaryDirectory(prefix="distributed_agents-wheel-smoke-") as tmp:
        tmp_path = Path(tmp)
        venv = tmp_path / "venv"
        _run(
            [sys.executable, "-m", "venv", "--system-site-packages", str(venv)],
            cwd=tmp_path,
            env=os.environ.copy(),
        )
        python = venv / "bin" / "python"
        env = os.environ.copy()
        env.pop("PYTHONPATH", None)
        _run(
            [
                str(python),
                "-m",
                "pip",
                "install",
                "--no-deps",
                "--force-reinstall",
                str(wheels[0]),
            ],
            cwd=tmp_path,
            env=env,
        )
        smoke = "\n".join(
            [
                "from importlib.resources import files",
                "from pathlib import Path",
                "import distributed_agents, dotenv, jsonschema",
                "from ag2_research.policy import profile",
                "assert files('ag2_research').joinpath('coordinator.md').is_file()",
                "assert not files('ag2_research').joinpath('session.md').exists()",
                "assert profile()['parallel_limit'] == 16",
                "package_path = Path(distributed_agents.__file__).resolve()",
                "assert package_path.is_relative_to(Path.cwd() / 'venv')",
                "assert distributed_agents.__version__ == '0.0.0'",
                "assert sorted(",
                "    item.name",
                "    for item in files('distributed_agents').joinpath('build/prompts').iterdir()",
                ") == ['base_scientist_contract.md', 'findings_report.md']",
                "query_prompts = [",
                "    'adaptive_query_contract.md',",
                "    'adaptive_query_scientific_policy.md',",
                "    'direct_query_contract.md',",
                "]",
                "assert sorted(",
                "    item.name",
                "    for item in files('distributed_agents').joinpath('query/prompts').iterdir()",
                ") == query_prompts",
                "assert files('distributed_agents').joinpath(",
                "    'skills/runtime/exhaustive-corpus-sweep-skill/SKILL.md'",
                ").is_file()",
                "print(f'distributed_agents {distributed_agents.__version__} from {package_path}')",
            ]
        )
        _run([str(python), "-c", smoke], cwd=tmp_path, env=env)
        _run([str(python), "-m", "distributed_agents", "--version"], cwd=tmp_path, env=env)
        _run([str(python), "-m", "distributed_agents", "--help"], cwd=tmp_path, env=env)
        _run([str(python), "-m", "distributed_agents", "ag2", "--help"], cwd=tmp_path, env=env)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
