"""Platform choices shared by the pipeline entry points."""

import shlex
import sys


IS_WINDOWS = sys.platform == "win32"
IS_LINUX = sys.platform.startswith("linux")
DEFAULT_CHROME_PROXY = "http://127.0.0.1:7897" if IS_WINDOWS else "http://127.0.0.1:7890"


def resume_command(run_dir):
    """Use the running interpreter, including its virtual environment."""
    if IS_WINDOWS:
        executable = sys.executable.replace("'", "''")
        directory = str(run_dir).replace("'", "''")
        return f"& '{executable}' -X utf8 -m runner --resume '{directory}'"
    return shlex.join([sys.executable, "-m", "runner", "--resume", str(run_dir)])
