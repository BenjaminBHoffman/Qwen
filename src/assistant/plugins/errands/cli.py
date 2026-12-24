"""`assistant errands`: sign in to a site once in the errands browser, or run an errand from Terminal."""

from __future__ import annotations

import argparse
from collections.abc import Callable

from ...core.services import start
from ...core.settings import Home


def register(commands: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    text = "Sign in to a site for errands, or run an errand."
    errands = commands.add_parser("errands", help=text, description=text)
    errands.set_defaults(handler=_errands)
    errands.add_argument("action", choices=["login", "run"])
    errands.add_argument("text", help="the site to sign in to, or the errand")
    errands.add_argument("--site", default="")


def _errands(home: Home, args: argparse.Namespace, out: Callable[[str], None], ask: Callable[[str], str]) -> int:
    from .plugin import ErrandsPlugin

    services = start(home, builtin={"errands": ErrandsPlugin})
    plugin = next((p for p in services.plugins if isinstance(p, ErrandsPlugin)), None)
    if plugin is None:
        out("Add errands to plugins: in assistant.yaml first.")
        return 1
    if args.action == "login":
        url = args.text if "://" in args.text else f"https://{args.text}"
        with plugin._open() as page:
            page.goto(url)
            out("Sign in in the browser window, then close it.")
            page.wait_for_event("close", timeout=0)
        return 0
    out(plugin.run(args.text, args.site).say)
    return 0
