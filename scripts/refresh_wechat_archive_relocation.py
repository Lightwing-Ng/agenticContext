"""Verify byte-identical WeChat archive relocation and optionally publish its proof.

Code version: v1.1.0-codex.0

Default to a read-only check. Publication requires a new workstation directory
for the rollback proof and next verification baseline. Archive databases are
opened read-only and never copied, replaced, or repaired by this command.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.wechat_archive import wechat_archive_path
from app.core.wechat_archive_remount import VERSION, prepare, publish


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", action="version", version=VERSION)
    parser.add_argument("--local-store", type=Path, required=True)
    parser.add_argument("--prior-verification", type=Path, help="required for a legacy receipt")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", dest="publish", action="store_false", help="verify without writing (default)")
    mode.add_argument("--publish", action="store_true", help="publish the verified archive proof")
    parser.set_defaults(publish=False)
    parser.add_argument("--workstation", type=Path)
    args = parser.parse_args(argv)
    if args.publish != (args.workstation is not None):
        parser.error("--publish requires --workstation, and --workstation requires --publish")
    history = wechat_archive_path(args.local_store.resolve())
    try:
        report = (publish(history, args.prior_verification, args.workstation) if args.publish
                  else prepare(history, args.prior_verification).report)
    except (OSError, ValueError, TypeError, sqlite3.Error, RecursionError) as error:
        print(json.dumps({"state": "failed", "error": str(error)}), file=sys.stderr)
        return 1
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
