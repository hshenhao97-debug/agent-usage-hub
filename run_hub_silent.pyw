import os
import sys
from pathlib import Path

APP_DIR = str(Path(__file__).resolve().parent)
os.chdir(APP_DIR)
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from backend.app import main

if __name__ == "__main__":
    main()
