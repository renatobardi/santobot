"""The ``santobot`` command."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import signal
import sys
from collections.abc import Iterator, Sequence
from pathlib import Path

from santobot import __version__, client
from santobot.doctor import exit_code, render, run_doctor
from santobot.paths import santobot_home
from santobot.web.server import PortUnavailable, Running, serve


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "doctor":
        report = asyncio.run(run_doctor(live=args.live, probe_policy=args.probe_policy))
        print(render(report, color=sys.stdout.isatty() and not args.no_color))
        return exit_code(report)
    if args.command != "serve":
        return client.execute(args)
    with _termination_as_ctrl_c(), contextlib.suppress(KeyboardInterrupt):
        home = args.home or santobot_home()
        try:
            asyncio.run(
                serve(
                    home,
                    port=args.port,
                    open_browser=args.open,
                    scripts=args.scripts,
                    ready=_announce,
                )
            )
        except PortUnavailable as exc:
            print(exc, file=sys.stderr)
            return 1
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
    serve_.add_argument(
        "--port",
        type=_port,
        default=0,
        metavar="N",
        help="porta em 127.0.0.1, de 1024 a 65535 (padrão: 0, que sorteia uma a cada vez)",
    )
    serve_.add_argument("--open", action="store_true", help="abre o link no navegador")
    serve_.add_argument(
        "--scripts",
        action="store_true",
        help="aceita pedidos de scripts desta máquina (santobot run e afins)",
    )

    doctor = commands.add_parser("doctor", help="verifica o que o SantoBot precisa nesta máquina")
    doctor.add_argument(
        "--live", action="store_true", help="roda também as provas que gastam cota do modelo"
    )
    doctor.add_argument(
        "--probe-policy", action="store_true", help="mostra as categorias efetivas de permissão"
    )
    doctor.add_argument("--no-color", action="store_true", help="não usa cores")
    _client_commands(commands)
    return parser


def _port(text: str) -> int:
    with contextlib.suppress(ValueError):
        port = int(text)
        if port == 0 or 1024 <= port <= 65535:
            return port
    raise argparse.ArgumentTypeError(f"porta inválida: {text!r} (0 ou de 1024 a 65535)")


def _client_commands(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """The ones that ask a running ``serve`` for something."""
    output = argparse.ArgumentParser(add_help=False)
    output.add_argument("--json", action="store_true", help="saída para programas")

    def add(
        group: argparse._SubParsersAction[argparse.ArgumentParser],
        name: str,
        call: object,
        text: str,
    ) -> argparse.ArgumentParser:
        parser = group.add_parser(name, help=text, parents=[output])
        parser.set_defaults(call=call)
        return parser

    add(commands, "agents", client.agents, "lista os agentes e o estado de cada um")
    run = add(commands, "run", client.run, "envia um pedido a um agente")
    run.add_argument("agent", metavar="agente", help="id ou nome")
    run.add_argument("request", metavar="pedido", help="o texto, ou - para ler da entrada padrão")
    run.add_argument(
        "--wait", action="store_true", help="espera o fim e imprime o resultado (≠ 0 se falhar)"
    )
    status = add(commands, "status", client.status, "estado de um pedido")
    status.add_argument("task", metavar="pedido", type=int, help="número do pedido")

    routine = commands.add_parser("routine", help="lista e dispara rotinas")
    actions = routine.add_subparsers(dest="action", required=True, metavar="ação")
    listing = add(actions, "list", client.list_routines, "lista as rotinas")
    listing.add_argument("agent", metavar="agente", nargs="?", help="só as deste agente")
    firing = add(actions, "run", client.run_routine, "dispara uma rotina agora")
    firing.add_argument("routine", metavar="id", type=int, help="número da rotina")

    add(commands, "approvals", client.approvals, "lista o que espera aprovação (só leitura)")
    asking = add(commands, "ask-screen", client.ask_screen, "abre o painel para perguntar da tela")
    asking.add_argument("agent", metavar="agente", help="id ou nome")


def _announce(running: Running) -> None:
    print(f"SantoBot em {running.url}", flush=True)
    print("O link vale uma única vez. Ctrl-C encerra o SantoBot.", flush=True)
    if running.scripts:
        print(
            "Atenção: scripts desta máquina podem enviar pedidos em seu nome, e um agente em modo "
            "Total (perigoso) também.",
            flush=True,
        )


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
