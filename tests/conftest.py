import os
import sys
from tempfile import TemporaryDirectory
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# ai.client captures this path at import time. Set it before test collection;
# child processes exercising cold starts must inherit the same isolated path.
_test_settings = TemporaryDirectory(prefix="fanren-pytest-")
os.environ["FANREN_SECRETS"] = str(Path(_test_settings.name) / "ai.json")
