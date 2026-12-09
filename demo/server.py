"""Compatibility entry point for notebooks using the original demo launcher."""
from pathlib import Path
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from bridge.web.server import serve
    serve()
