"""Run with python deploy/test_diet_compose.py --context <docker-context> from a feature checkout."""
import argparse
from io import BytesIO
import os
from pathlib import Path
import subprocess
import tempfile
from uuid import uuid4
import zipfile


ASSETS = (
    "requirements/runtime.txt", "deploy/compose.diet-staging.yaml",
    "deploy/Dockerfile.diet-staging", "deploy/diet_staging_fixture.py",
)


def stage(repo, target):
    # Git objects, never the working copy: no untracked credentials, .env, DBs, or symlinks.
    archive = subprocess.check_output(["git", "-C", repo, "archive", "--format=zip", "HEAD", "--",
                                       "src/*.py", *ASSETS])
    with zipfile.ZipFile(BytesIO(archive)) as files:
        for entry in files.infolist():
            rel = Path(entry.filename)
            if entry.is_dir():
                continue
            if not (entry.filename in ASSETS or
                    len(rel.parts) == 2 and rel.parts[0] == "src" and rel.suffix == ".py"):
                raise RuntimeError("Unexpected build input")
            out = target / rel
            out.parent.mkdir(exist_ok=True, parents=True)
            out.write_bytes(files.read(entry))
    for name in (*ASSETS, "src/diet_tools.py", "src/server.py"):
        if not (target / name).is_file():
            raise RuntimeError("Diet feature files must be committed in the selected checkout")


def run(build_dir, context):
    project = "lkh-diet-fixture-" + uuid4().hex
    env = os.environ.copy()
    # Prevent Compose from discovering operator overrides or local environment files.
    env.update(DIET_STAGING_CONTEXT=str(build_dir), COMPOSE_DISABLE_ENV_FILE="1")
    env.pop("COMPOSE_PROFILES", None)
    base = ["docker", "--context", context, "compose", "--project-name", project,
            "--file", str(build_dir / ASSETS[1])]

    def compose(*args, capture=False, timeout=150):
        result = subprocess.run([*base, *args], env=env, cwd=build_dir, check=True,
                                timeout=timeout, text=True, stdout=subprocess.PIPE if capture else None)
        return result.stdout.strip() if capture else None

    def probe(mode):
        return compose("exec", "-T", "mcp", "python", "/app/fixture.py", mode, capture=True)

    print("Synthetic project", project, flush=True)
    try:
        compose("build", timeout=600)
        compose("up", "-d", "--no-build", "--wait", "--wait-timeout", "75")
        first = compose("ps", "-q", "mcp", capture=True)
        saved = probe("write")
        compose("restart", "mcp")
        compose("up", "-d", "--no-build", "--wait", "--wait-timeout", "75")
        if not first or compose("ps", "-q", "mcp", capture=True) != first or probe("read") != saved:
            raise RuntimeError("MCP record ID did not survive restart")
        print("Same container after restart: matching MCP record ID and 450 kcal", flush=True)
        compose("up", "-d", "--force-recreate", "--no-build", "--wait", "--wait-timeout", "75")
        replacement = compose("ps", "-q", "mcp", capture=True)
        if not replacement or replacement == first or probe("read") != saved:
            raise RuntimeError("MCP record ID did not survive replacement")
        print("Distinct replacement container: matching MCP record ID and 450 kcal", flush=True)
    finally:
        # Only this run's cryptographically random Compose project and its new synthetic volume.
        compose("down", "--volumes", "--rmi", "local", "--timeout", "5")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--context", required=True)
    args = parser.parse_args()
    repo = Path(__file__).resolve().parents[1]
    with tempfile.TemporaryDirectory(prefix="lkh-diet-fixture-") as tmp:
        build_dir = Path(tmp)
        stage(repo, build_dir)
        run(build_dir, args.context)
