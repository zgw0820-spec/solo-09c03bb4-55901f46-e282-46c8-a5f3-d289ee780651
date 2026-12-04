import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_DIR = os.path.join(ROOT, "app")
SWITCH_DIR = os.path.join(ROOT, "switch")
for path in (APP_DIR, ROOT, SWITCH_DIR):
    if path not in sys.path:
        sys.path.insert(0, path)
