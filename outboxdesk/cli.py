"""Command line entry points for each subsystem and receipt verification."""
import argparse
import json
from pathlib import Path
import sys

from . import handoff, incident, outbox, projection
from .store import Desk, Rejected

MODULES = (outbox, projection, handoff)


def load(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    for module in MODULES:
        branch = commands.add_parser(module.NAME)
        branch.add_argument("operation", choices=["inspect", *module.COMMANDS])
        branch.add_argument("--id")
        branch.add_argument("--input", type=Path)
    commands.add_parser("init")
    commands.add_parser("demo")
    commands.add_parser("audit")
    run = commands.add_parser("run")
    run.add_argument("input", type=Path)
    incident_branch = commands.add_parser(incident.NAME)
    incident_branch.add_argument("operation", choices=list(incident.COMMANDS))
    incident_branch.add_argument("--id")
    incident_branch.add_argument("--input", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == incident.NAME:
            desk = incident.IncidentDesk(args.db)
            handler = incident.COMMANDS[args.operation]
            if args.operation == "inspect":
                result = handler(desk)
            else:
                if not args.input:
                    parser.error("incident operations require --input")
                result = handler(desk, load(args.input))
        else:
            desk = Desk(args.db, MODULES)
            if args.command == "init":
                result = {"initialized": True}
            elif args.command == "audit":
                result = desk.audit()
            elif args.command in {"demo", "run"}:
                path = args.input if args.command == "run" else Path(__file__).with_name("demo.json")
                batch = load(path)
                if not isinstance(batch, list):
                    raise Rejected("expected command array")
                result = [{"id": command["id"], **desk.submit(command)} for command in batch]
            elif args.operation == "inspect":
                result = desk.inspect(args.command)
            else:
                if not args.id or not args.input:
                    parser.error("mutations require --id and --input")
                result = desk.submit({"id": args.id, "op": f"{args.command}.{args.operation}",
                                      "args": load(args.input)})
    except (ValueError, OSError, KeyError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=True, indent=2, sort_keys=True))
    return int(isinstance(result, dict) and result.get("status") == "rejected")
