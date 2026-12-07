"""Inspect a paused workflow, and release it after an operator reconciles the sheet."""

import argparse

from config import BASE_DIR
from .journal import Journal
from .workflow import database_path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release-after-repair", metavar="REPLY_MESSAGE_ID", help="run with Bot stopped")
    args = parser.parse_args()
    path = database_path(BASE_DIR)
    if not path.is_file():
        print("No whitelist journal exists.")
        return 1
    journal = Journal(path)
    if args.release_after_repair:
        try:
            with journal.exclusive_writer():
                if not journal.release(args.release_after_repair):
                    print("No paused operation matches that reply ID.")
                    return 1
        except RuntimeError:
            print("Stop the Bot before releasing a paused operation.")
            return 1
        print("Released. This operation will not be replayed.")
    held = journal.held()
    for operation in held:
        print(dict(operation))
    if not held:
        print("No paused whitelist operation.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
