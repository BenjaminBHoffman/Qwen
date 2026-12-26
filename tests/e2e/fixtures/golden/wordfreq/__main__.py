"""The command line: python -m wordfreq [FILE] [--top N] [--min-length L] [--json]."""

from __future__ import annotations

import argparse
import json
import sys

from . import top_words


def _at_least_one(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{value!r} isn't a whole number") from None
    if number < 1:
        raise argparse.ArgumentTypeError(f"{number} is less than 1")
    return number


def main(argv: list[str] | None = None) -> int:
    """Print the most frequent words of FILE (or standard input); 2 when the file can't be read."""
    parser = argparse.ArgumentParser(prog="wordfreq", description="The most frequent words in a text.")
    parser.add_argument("file", nargs="?", default="-", help="the text to read; - or nothing for standard input")
    parser.add_argument("--top", type=_at_least_one, default=10, help="how many words to show (10)")
    parser.add_argument("--min-length", type=_at_least_one, default=1, help="the shortest word to count (1)")
    parser.add_argument("--json", action="store_true", help="print a JSON array instead of lines")
    args = parser.parse_args(argv)
    try:
        if args.file == "-":
            data = sys.stdin.buffer.read()
        else:
            with open(args.file, "rb") as handle:
                data = handle.read()
    except OSError as exc:
        print(f"wordfreq: can't read {args.file}: {exc.strerror}", file=sys.stderr)
        return 2
    words = top_words(data.decode("utf-8", errors="replace"), args.top, args.min_length)
    if args.json:
        print(json.dumps([{"word": word, "count": count} for word, count in words], ensure_ascii=False))
    else:
        for word, count in words:
            print(f"{word}\t{count}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
