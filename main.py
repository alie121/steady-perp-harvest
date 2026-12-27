"""Sandbox entrypoint: copy PREDICTED.json to /output, byte for byte.

The make.fun sandbox runs this offline twice and expects identical output.
Nothing else is scored from the sandbox; the live bot is python/bot.py.
"""

import os
import shutil


def main() -> None:
    here = os.path.dirname(os.path.abspath(__file__))
    source = "/bot/PREDICTED.json"
    if not os.path.exists(source):
        source = os.path.join(here, "PREDICTED.json")
    os.makedirs("/output", exist_ok=True)
    shutil.copyfile(source, "/output/PREDICTED.json")


if __name__ == "__main__":
    main()
