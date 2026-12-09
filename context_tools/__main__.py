"""CLI: python -m context_tools {select|checkpoint|diff|rollback|resume} ..."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from context_tools import (build_resume_cards, create_checkpoint,  # noqa: E402
                           diff_checkpoint, opening_brief_text,
                           render_selection_markdown, rollback,
                           select_context)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="context_tools")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("select"); s.add_argument("root")
    s.add_argument("--query", default=""); s.add_argument("--budget", type=int, default=8000)
    s.add_argument("--pin", action="append", default=[])
    c = sub.add_parser("checkpoint"); c.add_argument("root")
    c.add_argument("paths", nargs="+"); c.add_argument("--label", default="")
    d = sub.add_parser("diff"); d.add_argument("root"); d.add_argument("checkpoint")
    r = sub.add_parser("rollback"); r.add_argument("root"); r.add_argument("checkpoint")
    r.add_argument("paths", nargs="*")
    v = sub.add_parser("resume")
    v.add_argument("--queue"); v.add_argument("--memory")
    args = ap.parse_args(argv)
    if args.cmd == "select":
        print(render_selection_markdown(select_context(
            args.root, args.query, args.budget, args.pin)), end="")
    elif args.cmd == "checkpoint":
        print(json.dumps(create_checkpoint(args.root, args.paths, args.label), indent=2))
    elif args.cmd == "diff":
        print(diff_checkpoint(args.root, args.checkpoint), end="")
    elif args.cmd == "rollback":
        print(json.dumps(rollback(args.root, args.checkpoint,
                                  args.paths or None), indent=2))
    elif args.cmd == "resume":
        print(opening_brief_text(build_resume_cards(args.queue, args.memory)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
