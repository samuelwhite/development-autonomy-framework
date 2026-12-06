"""Trusted one-file documentation test, executed outside the candidate checkout."""

import sys


def main():
    document = sys.stdin.buffer.read().decode("utf-8")
    heading, separator, details = document.partition("\n## Verification\n")
    if (
        not heading.startswith("# Disposable documentation\n")
        or not separator
        or not details.strip()
    ):
        print("Expected a non-empty Verification section in the disposable documentation")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
