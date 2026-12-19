"""
Swing-trade agent entry point.

Pipeline:
  1. Pull symbol shortlist from Chartink scanner.
  2. Download OHLCV in parallel.
  3. Score each stock for swing-trade quality.
  4. Print + save the top N candidates.
"""
from __future__ import annotations

import ssl_patch  # noqa: F401  -- disable TLS verify for corp-proxy envs
import json
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

from rich.console import Console
from rich.markup import escape
from rich.table import Table

from chartink_client import fetch_chartink_symbols, fetch_symbols_from_scanner_url
from config import MAX_WORKERS, SCAN_CLAUSE, SCANNER_URL, TOP_N
from diagnostics import exception_summary, log_exception
from swing_scorer import StockScore, analyze

console = Console()
OUTPUT_DIR = Path(__file__).parent / "output"


def run() -> list[StockScore]:
    console.rule("[bold cyan]Swing-Trade Agent")

    # Informational only: show current market regime so the operator has
    # context. Does NOT gate the CLI scan (pro filters live in app.py).
    try:
        import regime
        reg = regime.current_regime()
        colour = {"RISK_ON": "green", "NEUTRAL": "yellow", "RISK_OFF": "red"}.get(reg.state, "white")
        console.print(f"[bold {colour}]Regime: {reg.state}[/]  [dim]({reg.reason})[/]")
    except Exception as exc:
        log_exception("Load market regime", exc)
        console.print(f"[dim]Regime unavailable: {escape(exception_summary(exc))}[/]")

    console.print("[1/3] Fetching scanner shortlist from Chartink...")
    if SCANNER_URL:
        try:
            symbols, clause = fetch_symbols_from_scanner_url(SCANNER_URL)
            console.print(f"    [dim]Resolved clause from {SCANNER_URL}[/]")
        except Exception as e:
            log_path = log_exception("Resolve scanner URL", e)
            console.print(
                f"    [yellow]Scanner URL failed ({escape(exception_summary(e))}); "
                f"falling back to SCAN_CLAUSE[/] [dim]trace: {escape(str(log_path))}[/]"
            )
            symbols = fetch_chartink_symbols(SCAN_CLAUSE)
    else:
        symbols = fetch_chartink_symbols(SCAN_CLAUSE)
    console.print(f"    -> {len(symbols)} stocks returned")
    if not symbols:
        console.print("[yellow]Scanner returned no stocks. Check SCANNER_URL / SCAN_CLAUSE.[/]")
        return []

    console.print(f"[2/3] Analyzing {len(symbols)} stocks (parallel={MAX_WORKERS})...")
    results: list[StockScore] = []
    failures: list[tuple[str, str]] = []
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
        future_to_sym = {ex.submit(analyze, s): s for s in symbols}
        for fut in as_completed(future_to_sym):
            sym = future_to_sym[fut]
            try:
                r = fut.result()
                if r:
                    results.append(r)
            except Exception as exc:
                failures.append((sym, exception_summary(exc)))
                log_exception(f"Analyze {sym}", exc)
                console.print(f"    [red]{escape(sym)}:[/] {escape(exception_summary(exc))}")

    results.sort(key=lambda r: r.score, reverse=True)
    top = results[:TOP_N]

    if failures:
        console.print(f"    [yellow]{len(failures)} symbols failed; full tracebacks saved to output/errors.log[/]")

    console.print(f"[3/3] Top {len(top)} swing candidates from {len(results)} scored stocks:\n")
    _render_table(top)
    _save(top)
    return top


def _render_table(top: list[StockScore]) -> None:
    table = Table(show_lines=True)
    table.add_column("#", style="dim", width=3)
    table.add_column("Symbol", style="bold cyan")
    table.add_column("Score", justify="right", style="bold green")
    table.add_column("Price", justify="right")
    table.add_column("Stop Loss", justify="right", style="red")
    table.add_column("Target", justify="right", style="green")
    table.add_column("R:R", justify="right")
    table.add_column("Reasons")

    for i, s in enumerate(top, 1):
        table.add_row(
            str(i),
            s.symbol,
            f"{s.score}/100",
            f"{s.price:.2f}",
            f"{s.stop_loss:.2f}",
            f"{s.target:.2f}",
            f"1:{s.risk_reward}",
            "\n".join(f"- {r}" for r in s.reasons),
        )
    console.print(table)


def _save(top: list[StockScore]) -> None:
    OUTPUT_DIR.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = OUTPUT_DIR / f"top_{stamp}.json"
    path.write_text(json.dumps([s.to_dict() for s in top], indent=2))
    console.print(f"\n[dim]Saved -> {path}")


if __name__ == "__main__":
    try:
        run()
    except Exception as exc:
        log_path = log_exception("CLI run", exc)
        console.print(f"[bold red]Run failed:[/] {escape(exception_summary(exc))}")
        console.print(f"[dim]Full traceback saved to {escape(str(log_path))}[/]")
        raise
