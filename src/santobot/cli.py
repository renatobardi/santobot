"""The ``santobot`` command."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import signal
import sys
from collections.abc import Iterator, Sequence
from pathlib import Path

from santobot import __version__
from santobot.doctor import exit_code, render, run_doctor
from santobot.paths import santobot_home
from santobot.web.server import Running, serve


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "doctor":
        report = asyncio.run(run_doctor(live=args.live, probe_policy=args.probe_policy))
        print(render(report, color=sys.stdout.isatty() and not args.no_color))
        return exit_code(report)
    with _termination_as_ctrl_c(), contextlib.suppress(KeyboardInterrupt):
        asyncio.run(serve(args.home or santobot_home(), open_browser=args.open, ready=_announce))
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="santobot", description="Workspace local de agentes sobre o Devin CLI."
    )
    parser.add_argument(
        "--version", action="version", version=f"santobot {__version__}", help="mostra a versão"
    )
    commands = parser.add_subparsers(dest="command", required=True, metavar="comando")

    serve_ = commands.add_parser("serve", help="inicia o SantoBot nesta máquina")
    serve_.add_argument(
        "--home", type=Path, metavar="PASTA", help="onde ficam os dados (padrão: ~/.santobot)"
    )
    serve_.add_argument("--open", action="store_true", help="abre o link no navegador")

    doctor = commands.add_parser("doctor", help="verifica o que o SantoBot precisa nesta máquina")
    doctor.add_argument(
        "--live", action="store_true", help="roda também as provas que gastam cota do modelo"
    )
    doctor.add_argument(
        "--probe-policy", action="store_true", help="mostra as categorias efetivas de permissão"
    )
    doctor.add_argument("--no-color", action="store_true", help="não usa cores")
    return parser


def _announce(running: Running) -> None:
    print(f"SantoBot em {running.url}", flush=True)
    print("O link vale uma única vez. Ctrl-C encerra o SantoBot.", flush=True)


@contextlib.contextmanager
def _termination_as_ctrl_c() -> Iterator[None]:
    """`kill` and a closed terminal also have to stop the agents before the process ends."""
    previous = {}
    if signal.getsignal(signal.SIGINT) is signal.SIG_IGN:  # started with `&` by a script
        previous[signal.SIGINT] = signal.signal(signal.SIGINT, signal.default_int_handler)
    for name in ("SIGTERM", "SIGHUP"):  # Windows has no SIGHUP
        number = getattr(signal, name, None)
        if number is not None and signal.getsignal(number) is not signal.SIG_IGN:  # nohup
            previous[number] = signal.signal(number, lambda *_: signal.raise_signal(signal.SIGINT))
    try:
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)
