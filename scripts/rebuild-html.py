"""CLI wrapper: rebuild posts.html from stored entities (no Telegram calls).

Logic lives in tgreader/render_html.py so the worker can call it directly.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tgreader.render_html import main

if __name__ == "__main__":
    raise SystemExit(main())
