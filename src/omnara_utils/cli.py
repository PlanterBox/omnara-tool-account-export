"""`omnara-export agents|projects`: argument handling, name resolution, manifest and exit code."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

from . import __version__
from .api import DEFAULT_BASE, ApiError, Client, check_base
from .export import Exporter
from .files import make_dirs, write_json

OK, PARTIAL, USAGE, FAILED = 0, 1, 2, 3
# The API hides archived agents and subagents unless asked.
EVERY_AGENT = {"include_archived": "true", "include_subagents": "true"}


class Refused(Exception):
    pass


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(
        prog="omnara-export",
        description="Export Omnara agents and projects to disk. Read-only: only GET requests are sent.",
    )
    top.add_argument("--version", action="version", version=__version__)
    verbs = top.add_subparsers(dest="command", required=True)
    for verb, summary in (("agents", "export agents"), ("projects", "export whole projects")):
        sub = verbs.add_parser(verb, help=summary, description=summary.capitalize() + ".")
        sub.add_argument("--org", help="organization ID or exact name (default: $OMNARA_ORG_ID)")
        sub.add_argument(
            "--project",
            action="append",
            default=[],
            help="project ID or exact name; repeatable (default: every project)",
        )
        if verb == "agents":
            sub.add_argument(
                "--agent", action="append", default=[], help="agent ID or exact name; repeatable"
            )
        sub.add_argument("--include-archived", action="store_true", help="include archived agents")
        sub.add_argument("--out", help="new or empty directory (default: ./omnara-export-<UTC time>)")
    return top


def token() -> str:
    if os.environ.get("OMNARA_TOKEN"):
        return os.environ["OMNARA_TOKEN"]
    try:
        value = json.loads(Path("~/.config/omnara/config.json").expanduser().read_text())["token"]
    except (OSError, ValueError, KeyError, TypeError):
        value = None
    if not value or not isinstance(value, str):
        raise ApiError("no token: set OMNARA_TOKEN or log in so ~/.config/omnara/config.json has one")
    return value


def describe(row: dict) -> str:
    return f"  {row['id']}  {row.get('name')}"


def resolve(kind: str, wanted: str, rows: list[dict]) -> dict:
    """An exact ID, else an exact name that only one row has."""
    for row in rows:
        if row["id"] == wanted:
            return row
    matches = [row for row in rows if row.get("name") == wanted]
    if len(matches) == 1:
        return matches[0]
    problem = f"ambiguous {kind} name" if matches else f"unknown {kind}"
    candidates = "\n".join(describe(row) for row in matches or rows) or "  (none visible)"
    raise Refused(f"{problem} {wanted!r}. Candidates:\n{candidates}")


def unique(rows: list[dict]) -> list[dict]:
    return list({row["id"]: row for row in rows}.values())


def check_out(path: Path) -> None:
    if path.is_symlink() and not path.exists():
        raise Refused(f"--out {path} is a broken symlink")
    if path.exists() and (not path.is_dir() or any(path.iterdir())):
        raise Refused(f"--out {path} exists and is not an empty directory")


def select_agents(wanted: list[str], agents: list[dict], include_archived: bool) -> list[dict]:
    """Which agents to export. An archived agent named by ID needs no flag."""
    visible = [a for a in agents if include_archived or a.get("state") != "archived"]
    if not wanted:
        return visible
    by_id = {a["id"]: a for a in agents}
    chosen = []
    for value in wanted:
        if value in by_id:
            chosen.append(by_id[value])
            continue
        if not any(a.get("name") == value for a in visible) and any(a.get("name") == value for a in agents):
            raise Refused(f"agent {value!r} is archived; add --include-archived")
        chosen.append(resolve("agent", value, visible))
    return unique(chosen)


def export(args: argparse.Namespace, client: Client) -> int:
    out = Path(args.out or f"omnara-export-{datetime.now(UTC):%Y%m%dT%H%M%SZ}").expanduser()
    check_out(out)

    wanted_org = args.org or os.environ.get("OMNARA_ORG_ID")
    if not wanted_org:
        try:
            listing = "\n".join(describe(o) for o in client.json("/orgs")["data"])
        except ApiError as exc:
            listing = f"  (could not list them: {exc})"
        raise Refused(f"pass --org or set OMNARA_ORG_ID. Available organizations:\n{listing}")

    org = resolve("organization", wanted_org, client.json("/orgs")["data"])
    projects = list(client.pages(f"/orgs/{org['id']}/projects"))
    if args.project:
        projects = unique([resolve("project", value, projects) for value in args.project])
    wanted_agents = getattr(args, "agent", [])

    # Agents are listed before anything is written, so that a bad --agent leaves nothing behind.
    listed: dict[str, list[dict]] = {}
    exporter = Exporter(client, org, out)
    for project in projects:
        path = f"/orgs/{org['id']}/projects/{project['id']}/agents"
        if wanted_agents:  # resolving a name needs the whole list
            listed[project["id"]] = list(client.pages(path, EVERY_AGENT))
        else:  # keep what was listed if a later page fails
            where = f"agents of project {project['id']}"
            listed[project["id"]], _ = exporter.rows(where, path, EVERY_AGENT)
    everyone = [agent for agents in listed.values() for agent in agents]
    chosen = {a["id"] for a in select_agents(wanted_agents, everyone, args.include_archived)}

    check_out(out)  # again: listing takes a while
    make_dirs(out)
    out.chmod(0o700)
    manifest = {
        "tool": "omnara-export",
        "version": __version__,
        "complete": False,
        "started_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "api_base": client.base,
        "command": args.command,
        "scope": {
            "org": {"id": org["id"], "name": org.get("name")},
            "projects": [{"id": p["id"], "name": p.get("name")} for p in projects],
            "all_projects": not args.project,
            "agents": wanted_agents,
        },
        "options": {"include_archived": args.include_archived},
    }
    write_json(out / "manifest.json", manifest)

    interrupted = False
    try:
        if args.command == "projects":
            exporter.org_metadata()
        for project in projects:
            agents = [a for a in listed.get(project["id"], []) if a["id"] in chosen]
            if args.command == "projects":
                exporter.project(project, agents)
            elif agents:
                exporter.project_record(project)
                for agent in agents:
                    exporter.agent(project, agent)
    except ApiError as exc:  # only a rejected token gets this far
        exporter.errors.append({"where": "run aborted", "status": exc.status, "message": str(exc)})
    except KeyboardInterrupt:
        interrupted = True
        exporter.errors.append({"where": "run interrupted", "message": "stopped by the user"})

    manifest |= {
        "complete": not exporter.errors,
        "finished_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "counts": dict(sorted(exporter.counts.items())),
        "items": exporter.items,
        "errors": exporter.errors,
    }
    write_json(out / "manifest.json.new", manifest)
    os.replace(out / "manifest.json.new", out / "manifest.json")

    summary = ", ".join(f"{count} {kind}" for kind, count in manifest["counts"].items())
    print(f"{out}: {summary or 'nothing exported'}")
    if not exporter.errors:
        return OK
    print(f"INCOMPLETE: {len(exporter.errors)} error(s), also in manifest.json:", file=sys.stderr)
    for error in exporter.errors:
        print(f"  {error['where']}: {error['message']}", file=sys.stderr)
    return PARTIAL if exporter.items or interrupted else FAILED


def main(argv: list[str] | None = None, *, transport=None, sleep=time.sleep) -> int:
    args = parser().parse_args(argv)
    try:
        try:
            base = check_base(os.environ.get("OMNARA_API") or DEFAULT_BASE)
        except ValueError as exc:
            raise Refused(str(exc)) from None
        client = Client(base, token(), transport=transport, sleep=sleep)
        try:
            return export(args, client)
        finally:
            client.close()
    except Refused as exc:
        print(f"omnara-export: {exc}", file=sys.stderr)
        return USAGE
    except ApiError as exc:
        print(f"omnara-export: {exc}", file=sys.stderr)
        return FAILED
    except (ValueError, KeyError, TypeError) as exc:
        print(f"omnara-export: unexpected API data or setting: {type(exc).__name__}: {exc}", file=sys.stderr)
        return FAILED
    except OSError as exc:
        print(f"omnara-export: cannot write the export: {exc}", file=sys.stderr)
        return FAILED
    except KeyboardInterrupt:
        print("omnara-export: interrupted; the export is incomplete", file=sys.stderr)
        return PARTIAL


if __name__ == "__main__":
    sys.exit(main())
