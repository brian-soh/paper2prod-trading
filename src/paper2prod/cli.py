"""The ``p2p`` command line. Command groups are added milestone by milestone."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer
import yaml

from paper2prod import __version__
from paper2prod.config import ConfigError, config_dir, load_costs, load_settings

app = typer.Typer(
    name="p2p",
    help="Paper2Prod: research papers to gated backtests, paper trading and live trading.",
    no_args_is_help=True,
    add_completion=False,
)
config_app = typer.Typer(help="Check and show your configuration.", no_args_is_help=True)
app.add_typer(config_app, name="config")


def _version(value: bool) -> None:
    if value:
        typer.echo(f"paper2prod {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    version: Annotated[
        bool,
        typer.Option("--version", callback=_version, is_eager=True, help="Show the version."),
    ] = False,
) -> None:
    """Paper2Prod command line."""


def _paths(example: bool) -> tuple[Path, Path]:
    base = config_dir()
    if example:
        return base / "settings.example.yaml", base / "costs.example.yaml"
    return base / "settings.yaml", base / "costs.yaml"


@config_app.command("check")
def config_check(
    example: Annotated[
        bool, typer.Option("--example", help="Check the shipped *.example.yaml files instead.")
    ] = False,
) -> None:
    """Validate settings.yaml and costs.yaml. Exits non-zero on the first problem."""
    settings_path, costs_path = _paths(example)
    try:
        load_settings(settings_path)
        typer.echo(f"OK  {settings_path}")
        load_costs(costs_path)
        typer.echo(f"OK  {costs_path}")
    except ConfigError as exc:
        typer.echo(f"ERROR  {exc}", err=True)
        raise typer.Exit(code=1) from exc


@config_app.command("show")
def config_show(
    example: Annotated[
        bool, typer.Option("--example", help="Show the shipped *.example.yaml files instead.")
    ] = False,
) -> None:
    """Print the settings as loaded, with defaults filled in."""
    settings_path, _ = _paths(example)
    try:
        settings = load_settings(settings_path)
    except ConfigError as exc:
        typer.echo(f"ERROR  {exc}", err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(yaml.safe_dump(settings.model_dump(mode="json"), sort_keys=False).rstrip())


@app.command("app")
def run_app(
    port: Annotated[int, typer.Option(help="Port on 127.0.0.1 to serve on.")] = 8000,
    open_browser: Annotated[
        bool, typer.Option("--open/--no-open", help="Open the app in your browser.")
    ] = True,
) -> None:
    """Start the research app on this machine only (http://127.0.0.1:PORT)."""
    import threading
    import webbrowser

    import uvicorn

    from paper2prod.web.app import allowed_hosts_for, create_app

    try:
        settings = load_settings()
    except ConfigError as exc:
        typer.echo(f"ERROR  {exc}", err=True)
        raise typer.Exit(code=1) from exc

    application = create_app(settings, allowed_hosts=allowed_hosts_for(port))
    url = f"http://127.0.0.1:{port}/papers"
    typer.echo(f"Paper2Prod research app: {url}  (Ctrl+C to stop)")
    typer.echo(f"Library: {application.state.store.root}")
    if open_browser:
        threading.Timer(1.0, webbrowser.open, args=(url,)).start()
    # Bound to 127.0.0.1 only: the app is never reachable from other machines.
    uvicorn.run(application, host="127.0.0.1", port=port, log_level="warning")


if __name__ == "__main__":
    app()
