"""Entrypoint cho Hugging Face Spaces (Gradio SDK, port 7860, 2 vCPU + 16GB RAM Free)."""

import os
import sys
from pathlib import Path

Path("./data").mkdir(parents=True, exist_ok=True)


def main() -> None:
    port = os.getenv("PORT", "7860")
    sys.argv = ["src.web_ui", "--host", "0.0.0.0", "--port", str(port)]
    from src.web_ui import main as web_ui_main

    web_ui_main()


if __name__ == "__main__":
    main()
