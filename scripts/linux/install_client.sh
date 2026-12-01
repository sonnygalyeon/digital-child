#!/bin/sh
# Install only the standard-library client, without uv, pip, Qt or the server.
set -eu

task_root=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)
python3 - "$task_root/src/digital_child/interfaces/remote.py" <<'PY'
import os
import shlex
import shutil
import sys
from pathlib import Path

if sys.version_info < (3, 10):
    raise SystemExit("Нужен Python 3.10 или новее.")
target = Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local/share")))
target = target / "digital-child" / "remote.py"
launcher = Path.home() / ".local/bin/digital-child-remote"
target.parent.mkdir(parents=True, exist_ok=True)
launcher.parent.mkdir(parents=True, exist_ok=True)
shutil.copyfile(sys.argv[1], target)
launcher.write_text(
    "#!/bin/sh\nexec " + shlex.quote(sys.executable) + " "
    + shlex.quote(str(target)) + ' "$@"\n',
    encoding="utf-8",
)
launcher.chmod(0o755)
print("Клиент установлен:", launcher)
print("Настройка:", shlex.quote(str(launcher)), "--configure")
print("Если команда не найдена, добавьте ~/.local/bin в PATH.")
PY
