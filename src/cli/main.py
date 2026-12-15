#!/usr/bin/env python3
# src/cli/main.py
"""CLI entry point for flashquery - AI-powered PostgreSQL query optimizer.

This layer stays thin on purpose: it gathers input, calls the pipeline,
prints the report, and turns errors into readable messages. All the real
work lives in src/core/pipeline.py so it can be tested without a terminal.
"""

import sys

import click
import psycopg

from src.analyzer.reporter import format_report
from src.core.config import config
from src.core.pipeline import run_analysis, save_run_log, validate_candidate


def _fail(message: str, hint: str = "") -> None:
    """Print an error (and optional hint) to stderr, then exit with code 1."""
    click.secho(f"Error: {message}", fg="red", err=True)
    if hint:
        click.echo(hint, err=True)
    sys.exit(1)


@click.command(
    help="flashquery: AI-powered PostgreSQL query optimizer - flash fast, query smart."
)
@click.option(
    "--query", "-q",
    type=str,
    help="SQL query string to analyze."
)
@click.option(
    "--file", "-f",
    type=click.Path(exists=True, readable=True, dir_okay=False),
    help="Path to a SQL file containing the target query."
)
@click.option(
    "--use-llm",
    is_flag=True,
    default=False,
    help="Engage LLM reasoning for complex query rewrites (coming in Milestone 3)."
)
@click.option(
    "--pr",
    is_flag=True,
    default=False,
    help="Open a GitHub PR with the validated index migration (coming in Milestone 4)."
)
@click.option(
    "--no-validate",
    is_flag=True,
    default=False,
    help="Skip testing the suggested fix in the sandbox (diagnosis only, faster)."
)
@click.option(
    "--sync-sandbox",
    is_flag=True,
    default=False,
    help="Re-copy the lab into the sandbox before validating (use after changing the lab)."
)
@click.option(
    "--verbose", "-v",
    is_flag=True,
    default=False,
    help="Print plan nodes, table facts and the raw execution plan JSON."
)
def main(query: str, file: str, use_llm: bool, pr: bool, no_validate: bool,
         sync_sandbox: bool, verbose: bool):
    """
    Main CLI entry point for flashquery.

    Resolves SQL input from one of three sources:
    1. Direct --query string
    2. --file path to .sql file
    3. stdin (piped input)
    """

    # STEP 1: RESOLVE SQL INPUT
    target_sql = None

    if query:
        target_sql = query.strip()
    elif file:
        try:
            with open(file, "r", encoding="utf-8") as f:
                target_sql = f.read().strip()
        except Exception as e:
            _fail(f"could not read file: {e}")
    elif not sys.stdin.isatty():
        # Input was piped in: e.g. cat query.sql | flashquery
        target_sql = sys.stdin.read().strip()

    # STEP 2: VALIDATE INPUT
    if not target_sql:
        _fail(
            "no SQL query provided.",
            "\nProvide a query via -q, -f, or stdin:\n"
            '  flashquery -q "SELECT * FROM orders WHERE customer_id = 42000"\n'
            "  flashquery -f ./queries/slow.sql\n"
            "  cat query.sql | flashquery",
        )

    # STEP 3: VALIDATE OPTIONS AND CONFIGURATION (fail early, before touching the database)
    if no_validate and sync_sandbox:
        _fail("--sync-sandbox has no effect with --no-validate; use one or the other.")
    try:
        config.validate()
    except ValueError as e:
        _fail(str(e), "Check your .env file (see .env.example).")

    # Flags for features that don't exist yet: say so instead of silently ignoring them
    if use_llm:
        click.secho("Note: --use-llm is not implemented yet (Milestone 3); using rules only.", fg="yellow")
    if pr:
        click.secho("Note: --pr is not implemented yet (Milestone 4); no PR will be opened.", fg="yellow")

    click.secho("\nflashquery: analyzing query...", fg="cyan", bold=True)

    # STEP 4: RUN THE PIPELINE
    try:
        result = run_analysis(target_sql)
    except ValueError as e:
        # Our own safety checks (empty SQL, multiple statements)
        _fail(str(e))
    except psycopg.OperationalError as e:
        _fail(
            f"database problem: {str(e).strip().splitlines()[0]}",
            f"Is PostgreSQL running at {config.db_host}:{config.db_port}? "
            "Start the lab with: docker compose up -d",
        )
    except psycopg.Error as e:
        # PostgreSQL rejected the query itself (syntax error, unknown table, ...)
        _fail(f"PostgreSQL rejected the query: {str(e).strip().splitlines()[0]}")

    # STEP 5: VALIDATE THE FIX IN THE SANDBOX (Milestone 2)
    # Never fatal: if the sandbox is down, the diagnosis is still shown and
    # the report says why the fix wasn't validated.
    if no_validate:
        result.validation_skipped = "validation was turned off (--no-validate)"
    elif result.candidate is not None:
        click.secho(
            "flashquery: testing the fix in the sandbox (before -> apply -> after -> undo)...",
            fg="cyan",
        )
        validate_candidate(result, force_sync=sync_sandbox)
    else:
        validate_candidate(result)   # records "nothing to validate"

    # STEP 6: SHOW THE REPORT
    click.echo(format_report(result, verbose=verbose))

    # STEP 7: SAVE THE RUN LOG (a failure here must not hide the result)
    try:
        log_path = save_run_log(result, config.log_dir)
        click.echo(f"Run log: {log_path}")
    except OSError as e:
        click.secho(f"Warning: could not save run log: {e}", fg="yellow", err=True)

    sys.exit(0)


if __name__ == "__main__":
    main()
