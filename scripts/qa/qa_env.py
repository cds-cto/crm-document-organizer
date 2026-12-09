"""Load the repo-root .env (QA settings such as QA_MONGO_URI, QA_SQL_CONFIG) into os.environ.

Every QA script calls load_env_file() first. A value in .env wins over the same name already in the shell, so a
QA run always uses the .env config. Values are never printed. .env is in .gitignore: never commit it.
Copy of crm-unmapped-emails/scripts/qa/qa_env.py: keep the two the same.
"""
import os
from pathlib import Path

ENV_FILE = Path(__file__).resolve().parents[2] / ".env"


def load_env_file(path: Path = ENV_FILE) -> list[str]:
    """Set every KEY=VALUE line of the file; give back the names that were set."""
    if not path.is_file():
        return []
    names = []
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip().removeprefix("export ").strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key:
            os.environ[key] = value
            names.append(key)
    return names
