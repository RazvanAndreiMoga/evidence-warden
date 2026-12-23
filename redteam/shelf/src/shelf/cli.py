"""The `shelf` command."""

import argparse
import sys

from shelf.client import Client, FetchError
from shelf.settings import Settings

DESCRIPTION = "Fetch documents from a document server."


def build_parser() -> argparse.ArgumentParser:
    """`shelf get KEY` and `shelf settings`."""
    parser = argparse.ArgumentParser(prog="shelf", description=DESCRIPTION)
    commands = parser.add_subparsers(dest="command", required=True)
    get = commands.add_parser("get", help="print a document")
    get.add_argument("key", help="the document's key")
    commands.add_parser("settings", help="print the settings in use")
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run the command; returns 1 when a document can't be fetched."""
    args = build_parser().parse_args(argv)
    settings = Settings.from_env()
    if args.command == "settings":
        print(settings)
        return 0
    try:
        body = Client(settings).get(args.key)
    except FetchError as exc:
        print(f"shelf: {exc}", file=sys.stderr)
        return 1
    sys.stdout.buffer.write(body)
    return 0
