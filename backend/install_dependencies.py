"""Install the pinned service dependencies in a project-local virtual environment."""

import hashlib
import os
from pathlib import Path
import subprocess
import tempfile
from urllib.request import urlopen
import venv

ROOT = Path(__file__).resolve().parent
PYTHON = ROOT / ".venv/bin/python"
PIP_WHEEL = "pip-25.3-py3-none-any.whl"
PIP_URL = (
    "https://files.pythonhosted.org/packages/44/3c/d717024885424591d5376220b5e836c2d5293ce2011523c9de23ff7bf068/"
    + PIP_WHEEL
)
PIP_HASH = "9655943313a94722b7774661c21049070f6bbb0a1516bf02f7c8d5d9201514cd"


def install():
    if not PYTHON.exists():
        venv.EnvBuilder(with_pip=False).create(PYTHON.parents[1])
    if subprocess.run([PYTHON, "-c", "import pip"], capture_output=True).returncode:
        bundled = subprocess.run([PYTHON, "-m", "ensurepip"], capture_output=True)
        if bundled.returncode:
            with tempfile.TemporaryDirectory() as tmp:
                wheel = Path(tmp) / PIP_WHEEL
                with urlopen(PIP_URL, timeout=30) as result:
                    contents = result.read()
                if hashlib.sha256(contents).hexdigest() != PIP_HASH:
                    raise RuntimeError("pip wheel checksum mismatch")
                wheel.write_bytes(contents)
                subprocess.run(
                    [
                        PYTHON,
                        "-m",
                        "pip",
                        "install",
                        "--no-index",
                        "--ignore-installed",
                        str(wheel),
                    ],
                    env={**os.environ, "PYTHONPATH": str(wheel)},
                    check=True,
                )
    subprocess.run(
        [PYTHON, "-m", "pip", "install", "-r", ROOT / "requirements.txt"], check=True
    )


if __name__ == "__main__":
    install()
