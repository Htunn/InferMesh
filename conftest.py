"""Root conftest — puts backend/ on sys.path so tests can `import routing`, `import routers`, etc."""
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))
