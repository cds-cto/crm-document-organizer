"""
Shared pytest setup: put src on sys.path and point CONFIG_INI_PATH at an empty ini before `services`
is imported, so no test ever loads the real config.ini.
"""

import atexit
import os
import shutil
import sys
import tempfile

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC_DIR = os.path.join(ROOT_DIR, "src")
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

# **** The loader picks CONFIG_INI_PATH first; an existing empty file means nothing else is read
_EMPTY_CONFIG_DIR = tempfile.mkdtemp(prefix="organizer-tests-")
_EMPTY_CONFIG_PATH = os.path.join(_EMPTY_CONFIG_DIR, "empty.ini")
open(_EMPTY_CONFIG_PATH, "w").close()
os.environ["CONFIG_INI_PATH"] = _EMPTY_CONFIG_PATH
atexit.register(shutil.rmtree, _EMPTY_CONFIG_DIR, ignore_errors=True)

# **** Settings can also come from the environment; drop any that would point a test at a real service
for _name in ("SSICRM_MAIN_URL", "SSICRM_USER", "SSICRM_PASS", "CDS_URL", "CDS_USER", "CDS_PASS"):
    os.environ.pop(_name, None)
