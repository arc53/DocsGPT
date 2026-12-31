"""Show or correct the vector store that unmarked sources are assumed to use.

The first start after upgrading to 1.4.0 saves ``VECTOR_STORE`` once, as the
store that holds every source without a store on record. If a process with the
wrong ``VECTOR_STORE`` started first, those sources are paused although their
index never moved. This command corrects the saved name. It changes no source.

Usage::

    docsgpt vector-store-baseline                      # show the saved store
    docsgpt vector-store-baseline --set qdrant         # correct it, after a confirmation
    docsgpt vector-store-baseline --set qdrant --yes   # correct it without asking

Inside the Docker image, where the ``docsgpt`` console script is not
installed, run ``python -m docsgpt vector-store-baseline ...``.

Exit codes:
    0: success, or nothing to change
    1: not confirmed
    2: bad usage (argparse) or database error
"""

from __future__ import annotations

import argparse
import logging
import sys
from typing import Optional, Sequence

from docsgpt.core.settings import settings
from docsgpt.storage.db import source_store
from docsgpt.storage.db.repositories.app_metadata import AppMetadataRepository
from docsgpt.storage.db.session import db_readonly, db_session
from docsgpt.vectorstore.vector_creator import VectorCreator

logger = logging.getLogger("vector_store_baseline")


def _show() -> tuple[Optional[str], int]:
    """Print the saved store, ``VECTOR_STORE`` and the sources that depend on them.

    Returns:
        The saved store (None before the first start) and the number of unmarked sources.
    """
    with db_readonly() as conn:
        saved = AppMetadataRepository(conn).get(source_store.BASELINE_KEY)
        unmarked = source_store.count_unmarked(conn)
    print(f"Saved baseline:   {saved or 'none yet; the first API or worker start saves VECTOR_STORE'}")
    print(f"VECTOR_STORE:     {settings.VECTOR_STORE}")
    print(f"Unmarked sources: {unmarked} (no store on record, wikis left out)")
    return saved, unmarked


def _paused(store: Optional[str], unmarked: int) -> int:
    """How many unmarked sources count as mismatched, and so are paused, with ``store`` as the baseline."""
    return unmarked if store and store != settings.VECTOR_STORE else 0


def _set(store: str, assume_yes: bool) -> int:
    """Save ``store`` as the baseline once the operator has seen what it pauses or resumes.

    Args:
        store: A known store's name.
        assume_yes: Skip the question.

    Returns:
        0 when saved or already saved, 1 when not confirmed.
    """
    saved, unmarked = _show()
    if saved == store:
        print(f"The baseline is already {store}. Nothing changed.")
        return 0
    before, after = _paused(saved, unmarked), _paused(store, unmarked)
    print(
        f"\nSetting it to {store} affects {unmarked} unmarked source(s): {before} count as mismatched and paused "
        f"now, {after} after the change. No source is rewritten and no index moves."
    )
    if not assume_yes:
        if not sys.stdin.isatty():
            print("--set needs --yes when there is no terminal to confirm on. Nothing changed.", file=sys.stderr)
            return 1
        from docsgpt.deploy.commands import Prompter

        if not Prompter().confirm(f"Were these sources indexed in {store}, and should it be saved?", default=False):
            print("Nothing changed.")
            return 1
    with db_session() as conn:
        AppMetadataRepository(conn).set(source_store.BASELINE_KEY, store)
    print(f"Saved {store}. Restart the API and every worker now: each keeps the old value until it restarts.")
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Parse the arguments and show or set the baseline.

    Args:
        argv: The arguments after the command name; ``sys.argv[1:]`` when omitted.

    Returns:
        The process exit code: 0 success, 1 not confirmed, 2 database error. Bad usage exits 2 through argparse.
    """
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    parser = argparse.ArgumentParser(
        prog="docsgpt vector-store-baseline",
        description=(
            "Show or correct the vector store that sources with no store on record are assumed to use. "
            "DocsGPT saves VECTOR_STORE as this value on its first start after upgrading to 1.4.0."
        ),
    )
    parser.add_argument(
        "--set", dest="store", metavar="STORE", type=str.lower, choices=sorted(VectorCreator.vectorstores),
        help=f"Save this store instead: {', '.join(sorted(VectorCreator.vectorstores))}.",
    )
    parser.add_argument("-y", "--yes", action="store_true", help="Do not ask for confirmation.")
    args = parser.parse_args(argv)
    try:
        if args.store:
            return _set(args.store, args.yes)
        _show()
        return 0
    except Exception:
        logger.error("Database operation failed", exc_info=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
