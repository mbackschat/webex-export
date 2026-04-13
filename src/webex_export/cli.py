import glob
import os
import sys
from dataclasses import dataclass
from importlib.metadata import version as pkg_version

import click

from .api_client import WebexClient
from .exporter import ChatExporter, load_state, rebuild_index, rebuild_markdown
from .utils import format_date, sanitize_filename


@dataclass
class ExportOpts:
    """Shared options for chats/spaces export commands."""
    token: str | None
    output: str
    select: tuple[str, ...]
    list_mode: bool
    dry_run: bool
    incremental: bool
    skip_downloads: bool
    export_json: bool
    quiet: bool

    @property
    def base_dir(self) -> str:
        return os.path.abspath(self.output)

    def resolve_client(self) -> tuple[WebexClient, dict]:
        """Validate token and return (client, me)."""
        if not self.token:
            raise click.ClickException(
                "No Webex token provided. Use -t TOKEN or set WEBEX_TOKEN.\n"
                "Create token: https://developer.webex.com/docs/getting-your-personal-access-token"
            )
        client = WebexClient(self.token, quiet=self.quiet)
        self.log("Validating token...")
        try:
            me = client.get_me()
        except Exception:
            raise click.ClickException(
                "Token invalid or expired. Personal Access Tokens expire after 12 hours."
            )
        self.log(f"Logged in as: {me['displayName']}\n")
        return client, me

    def log(self, msg: str) -> None:
        if not self.quiet:
            click.echo(msg)

    def filter_rooms(self, rooms: list[dict], label: str) -> list[dict]:
        """Apply --select filter to rooms. Returns filtered list."""
        if not self.select:
            return rooms
        filters = [f.lower() for f in self.select]
        rooms = [r for r in rooms if any(f in r.get("title", "").lower() for f in filters)]
        if not rooms:
            click.echo(f"No {label} match: {', '.join(self.select)}")
        else:
            self.log(f"{len(rooms)} {label} after filter.\n")
        return rooms

    def make_exporter(self, output_dir: str, my_id: str, my_name: str, **kwargs) -> ChatExporter:
        return ChatExporter(
            client=kwargs.pop("client"),
            output_dir=output_dir,
            my_id=my_id,
            my_name=my_name,
            incremental=self.incremental,
            download_attachments=not self.skip_downloads,
            export_json=self.export_json,
            quiet=self.quiet,
            **kwargs,
        )


def _get_version() -> str:
    try:
        return pkg_version("webex-export")
    except Exception:
        return "0.0.0"


@click.group(invoke_without_command=True)
@click.version_option(_get_version(), prog_name="webex-export")
@click.pass_context
def main(ctx):
    """Export Webex 1:1 chats and group spaces as Markdown with attachments.

    \b
    Use '<command> --help' for details on each command:
      webex-export chats --help
      webex-export spaces --help
      webex-export search --help
      webex-export reindex --help
      webex-export rebuild --help
    """
    if ctx.invoked_subcommand is None:
        click.echo(ctx.get_help())


def common_options(f):
    """Shared click options for export commands."""
    f = click.option("-t", "--token", envvar="WEBEX_TOKEN",
                     help="Webex Access Token (or set WEBEX_TOKEN env var).")(f)
    f = click.option("-o", "--output", default=".", type=click.Path(),
                     help="Output directory (default: current directory).")(f)
    f = click.option("-s", "--select", multiple=True, metavar="NAME",
                     help="Filter by name — substring, case-insensitive. Repeatable.")(f)
    f = click.option("--list", "list_mode", is_flag=True,
                     help="List available chats/spaces with message counts, then exit.")(f)
    f = click.option("--dry-run", is_flag=True,
                     help="Show what would be exported without fetching messages.")(f)
    f = click.option("--incremental", is_flag=True,
                     help="Skip unchanged chats/spaces. Still fetches to verify.")(f)
    f = click.option("--skip-downloads", is_flag=True,
                     help="Don't download attachments. Filenames still resolved and linked.")(f)
    f = click.option("--json", "export_json", is_flag=True,
                     help="Write raw API data as <name>.json alongside markdown.")(f)
    f = click.option("-q", "--quiet", is_flag=True,
                     help="Suppress progress output. Only print the final summary.")(f)
    return f


def _opts_from_kwargs(**kwargs) -> ExportOpts:
    """Build ExportOpts from click kwargs."""
    return ExportOpts(
        token=kwargs["token"], output=kwargs["output"], select=kwargs["select"],
        list_mode=kwargs["list_mode"], dry_run=kwargs["dry_run"],
        incremental=kwargs["incremental"], skip_downloads=kwargs["skip_downloads"],
        export_json=kwargs["export_json"], quiet=kwargs["quiet"],
    )


# --- Commands ---


@main.command()
@common_options
def chats(**kwargs):
    """Export 1:1 direct message chats.

    Use -s to filter by contact name. Multiple -s flags use OR logic.

    \b
    Examples:
      webex-export chats                    Export all chats
      webex-export chats -s alice -s bob    Filter by name
      webex-export chats --list             List with message counts
      webex-export chats --dry-run          Preview without fetching
      webex-export chats -o ~/backup        Export to ~/backup/chats/
      webex-export chats --skip-downloads   Text only, resolve filenames
      webex-export chats --json             Include raw API JSON
      webex-export chats -q                 Quiet mode
    """
    opts = _opts_from_kwargs(**kwargs)
    client, me = opts.resolve_client()

    opts.log("Loading chats...")
    rooms = list(client.list_rooms("direct"))
    opts.log(f"{len(rooms)} chats found.\n")

    if not rooms:
        click.echo("No chats found.")
        return

    rooms = opts.filter_rooms(rooms, "chats")
    if not rooms:
        return

    chats_dir = os.path.join(opts.base_dir, "chats")

    if opts.list_mode:
        _print_list(rooms, chats_dir)
        return

    if opts.dry_run:
        _print_dry_run(rooms, "chats", chats_dir)
        return

    os.makedirs(chats_dir, exist_ok=True)
    exporter = opts.make_exporter(chats_dir, me["id"], me["displayName"], client=client)
    exported, failed = _run_export(exporter, rooms)
    exporter.generate_index()

    opts.log(f"\nChats: {exported} exported to {chats_dir}")
    _print_summary(exported, failed)


@main.command()
@common_options
@click.option("--team", multiple=True, metavar="TEAM",
              help="Filter by team name — substring, case-insensitive. Repeatable.")
@click.option("--list-teams", is_flag=True,
              help="List all teams with space counts and last activity.")
def spaces(team, list_teams, **kwargs):
    """Export group spaces (organized into team folders).

    Spaces belonging to a team are placed in team subfolders. Use --team to filter
    by team name, -s to filter by space name.

    \b
    Examples:
      webex-export spaces                       Export all spaces
      webex-export spaces --list-teams          List teams with counts
      webex-export spaces --team Engineering    Export spaces in a team
      webex-export spaces --team Eng --list     List spaces in a team
      webex-export spaces -s 'Dev Chat'         Filter by space name
      webex-export spaces --dry-run             Preview without fetching
    """
    opts = _opts_from_kwargs(**kwargs)
    client, me = opts.resolve_client()

    opts.log("Loading spaces...")
    rooms = list(client.list_rooms("group"))
    opts.log(f"{len(rooms)} spaces found.\n")

    if not rooms:
        click.echo("No spaces found.")
        return

    # Resolve teams
    opts.log("Resolving teams...")
    team_ids = {r["teamId"] for r in rooms if r.get("teamId")}
    team_cache = {}
    for tid in team_ids:
        t = client.get_team(tid)
        if t:
            team_cache[tid] = {"name": t["name"], "sanitized": sanitize_filename(t["name"])}
    standalone = sum(1 for r in rooms if not r.get("teamId"))
    opts.log(f"{len(team_cache)} teams, {standalone} standalone spaces.\n")

    if list_teams:
        _print_team_list(rooms, team_cache)
        return

    # --team filter
    if team:
        filters = [t.lower() for t in team]
        matching = {tid for tid, info in team_cache.items() if any(f in info["name"].lower() for f in filters)}
        rooms = [r for r in rooms if r.get("teamId") in matching]
        if not rooms:
            click.echo(f"No spaces match team: {', '.join(team)}")
            return
        opts.log(f"{len(rooms)} spaces in matching teams.\n")

    rooms = opts.filter_rooms(rooms, "spaces")
    if not rooms:
        return

    spaces_dir = os.path.join(opts.base_dir, "spaces")

    if opts.list_mode:
        _print_space_list(rooms, team_cache, spaces_dir)
        return

    if opts.dry_run:
        _print_dry_run(rooms, "spaces", spaces_dir, team_cache)
        return

    os.makedirs(spaces_dir, exist_ok=True)
    for info in team_cache.values():
        os.makedirs(os.path.join(spaces_dir, info["sanitized"]), exist_ok=True)

    team_map = {tid: info["sanitized"] for tid, info in team_cache.items()}
    exporter = opts.make_exporter(
        spaces_dir, me["id"], me["displayName"], client=client,
        is_space=True, team_map=team_map,
    )
    exported, failed = _run_export(exporter, rooms)
    exporter.generate_index()

    opts.log(f"\nSpaces: {exported} exported to {spaces_dir}")
    _print_summary(exported, failed)


@main.command()
@click.argument("query")
@click.option("-o", "--output", default=".", type=click.Path(),
              help="Base directory to search in (default: current directory).")
@click.option("-C", "--context", default=1, type=click.IntRange(0, 50), metavar="N",
              help="Lines of context before and after each match (default: 1, max: 50).")
@click.option("--chats-only", is_flag=True, help="Search only in chats/.")
@click.option("--spaces-only", is_flag=True, help="Search only in spaces/.")
def search(query, output, context, chats_only, spaces_only):
    """Full-text search across exported Markdown files.

    Works offline on local files — no Webex token needed.
    Output format is file:line for easy navigation by tools and agents.

    \b
    Examples:
      webex-export search 'project timeline'       Search all exports
      webex-export search 'API' -C 3               With 3 lines context
      webex-export search 'deploy' --chats-only    Only in chats/
      webex-export search 'release' -o ~/backup    Search in ~/backup/
    """
    base_dir = os.path.abspath(output)

    search_dirs = []
    if not spaces_only:
        d = os.path.join(base_dir, "chats")
        if os.path.isdir(d):
            search_dirs.append(d)
    if not chats_only:
        d = os.path.join(base_dir, "spaces")
        if os.path.isdir(d):
            search_dirs.append(d)

    if not search_dirs:
        click.echo("No exported data found. Run an export first.")
        return

    query_lower = query.lower()
    total_matches = 0
    total_files = 0

    for search_dir in search_dirs:
        for filepath in sorted(glob.glob(os.path.join(search_dir, "**", "*.md"), recursive=True)):
            if os.path.basename(filepath) == "index.md":
                continue
            with open(filepath, encoding="utf-8") as f:
                lines = f.readlines()
            matches = [i for i, line in enumerate(lines) if query_lower in line.lower()]
            if not matches:
                continue
            total_files += 1
            rel_path = os.path.relpath(filepath, base_dir)
            for match_idx in matches:
                total_matches += 1
                start = max(0, match_idx - context)
                end = min(len(lines), match_idx + context + 1)
                click.echo(f"{rel_path}:{match_idx + 1}")
                for i in range(start, end):
                    marker = ">" if i == match_idx else " "
                    click.echo(f"  {marker} {i + 1:>5} | {lines[i].rstrip()}")
                click.echo()

    if total_matches:
        click.echo(f"--- {total_matches} matches in {total_files} files ---")
    else:
        click.echo(f'No matches for "{query}".')


@main.command()
@click.option("-o", "--output", default=".", type=click.Path(),
              help="Base directory containing chats/ and spaces/ (default: current directory).")
@click.option("--chats-only", is_flag=True, help="Rebuild only chats_index.md.")
@click.option("--spaces-only", is_flag=True, help="Rebuild only spaces_index.md.")
def reindex(output, chats_only, spaces_only):
    """Rebuild index files from exported state data.

    Scans chats/ and spaces/ for .export-state.json files and regenerates
    the index markdown files. No token needed.

    \b
    Examples:
      webex-export reindex                  Rebuild both indexes
      webex-export reindex --chats-only     Rebuild only chats_index.md
      webex-export reindex --spaces-only    Rebuild only spaces_index.md
      webex-export reindex -o ~/backup      Rebuild in ~/backup/
    """
    base_dir = os.path.abspath(output)
    rebuilt = 0

    if not spaces_only:
        path = rebuild_index(base_dir, "chats", is_space=False)
        if path:
            click.echo(f"Written: {path}")
            rebuilt += 1
        else:
            click.echo("No chats found to index.")

    if not chats_only:
        path = rebuild_index(base_dir, "spaces", is_space=True)
        if path:
            click.echo(f"Written: {path}")
            rebuilt += 1
        else:
            click.echo("No spaces found to index.")

    if rebuilt:
        click.echo(f"\nDone! {rebuilt} index file(s) rebuilt.")


@main.command()
@click.option("-o", "--output", default=".", type=click.Path(),
              help="Base directory containing chats/ and spaces/ (default: current directory).")
@click.option("-s", "--select", multiple=True, metavar="NAME",
              help="Only rebuild matching names (substring, case-insensitive).")
@click.option("--chats-only", is_flag=True, help="Rebuild only chat markdown files.")
@click.option("--spaces-only", is_flag=True, help="Rebuild only space markdown files.")
@click.option("-q", "--quiet", is_flag=True, help="Suppress per-file output.")
def rebuild(output, select, chats_only, spaces_only, quiet):
    """Rebuild markdown files from JSON exports and attachments.

    Re-renders all markdown from the raw JSON data without contacting the Webex API.
    Requires --json to have been used during the original export.

    \b
    Examples:
      webex-export rebuild                  Rebuild all markdown
      webex-export rebuild --chats-only     Rebuild only chats
      webex-export rebuild --spaces-only    Rebuild only spaces
      webex-export rebuild -s alice         Rebuild specific chats/spaces
      webex-export rebuild -o ~/backup      Rebuild in ~/backup/
    """
    base_dir = os.path.abspath(output)
    total = 0

    if not spaces_only:
        count = rebuild_markdown(base_dir, "chats", is_space=False, select=select, quiet=quiet)
        if count:
            click.echo(f"Chats: {count} markdown files rebuilt.")
        else:
            click.echo("No chat JSON files found. Export with --json first.")
        total += count

    if not chats_only:
        count = rebuild_markdown(base_dir, "spaces", is_space=True, select=select, quiet=quiet)
        if count:
            click.echo(f"Spaces: {count} markdown files rebuilt.")
        else:
            click.echo("No space JSON files found. Export with --json first.")
        total += count

    if total:
        click.echo(f"\nDone! {total} file(s) rebuilt.")


# --- Helpers ---


def _run_export(exporter: ChatExporter, rooms: list[dict]) -> tuple[int, int]:
    exported = 0
    failed = 0
    for i, room in enumerate(rooms, 1):
        try:
            if exporter.export_room(room, i, len(rooms)):
                exported += 1
        except KeyboardInterrupt:
            click.echo("\n\nExport interrupted. Use --incremental to resume.")
            sys.exit(130)
        except Exception as e:
            click.echo(f"  Error in {room.get('title', '?')}: {e}")
            failed += 1
    return exported, failed


def _print_summary(exported: int, failed: int) -> None:
    parts = [f"\nDone! {exported} exported"]
    if failed:
        parts.append(f", {failed} failed")
    parts.append(".")
    click.echo("".join(parts))


def _activity(room: dict) -> str:
    """Format a room's last activity date, or '?' if missing."""
    return format_date(room["lastActivity"]) if room.get("lastActivity") else "?"


def _print_list(rooms: list[dict], output_dir: str) -> None:
    click.echo(f"{'No.':<5} {'Name':<40} {'Messages':>12}  {'Last Activity'}")
    click.echo(f"{'---':<5} {'----':<40} {'--------':>12}  {'-------------'}")
    for i, room in enumerate(rooms, 1):
        name = room.get("title", "Unknown")
        last = _activity(room)
        state = load_state(os.path.join(output_dir, sanitize_filename(name)))
        count = str(state["message_count"]) if state else "-"
        click.echo(f"{i:<5} {name:<40} {count:>12}  {last}")


def _print_space_list(rooms: list[dict], team_cache: dict, output_dir: str) -> None:
    click.echo(f"{'No.':<5} {'Space':<35} {'Team':<20} {'Messages':>10}  {'Last Activity'}")
    click.echo(f"{'---':<5} {'-----':<35} {'----':<20} {'--------':>10}  {'-------------'}")
    for i, room in enumerate(rooms, 1):
        name = room.get("title", "Unknown")
        tid = room.get("teamId")
        team_name = team_cache[tid]["name"][:18] if tid and tid in team_cache else "—"
        last = _activity(room)
        if tid and tid in team_cache:
            state_dir = os.path.join(output_dir, team_cache[tid]["sanitized"], sanitize_filename(name))
        else:
            state_dir = os.path.join(output_dir, sanitize_filename(name))
        state = load_state(state_dir)
        count = str(state["message_count"]) if state else "-"
        click.echo(f"{i:<5} {name:<35} {team_name:<20} {count:>10}  {last}")


def _print_team_list(rooms: list[dict], team_cache: dict) -> None:
    team_spaces: dict[str, list[dict]] = {}
    standalone = []
    for r in rooms:
        tid = r.get("teamId")
        if tid and tid in team_cache:
            team_spaces.setdefault(tid, []).append(r)
        else:
            standalone.append(r)

    click.echo(f"{'No.':<5} {'Team':<35} {'Spaces':>8}  {'Last Activity'}")
    click.echo(f"{'---':<5} {'----':<35} {'------':>8}  {'-------------'}")

    i = 1
    for tid, sps in sorted(team_spaces.items(), key=lambda x: x[1][-1].get("lastActivity", ""), reverse=True):
        name = team_cache[tid]["name"]
        last = max((s.get("lastActivity", "") for s in sps), default="?")
        last_fmt = format_date(last) if last and last != "?" else "?"
        click.echo(f"{i:<5} {name:<35} {len(sps):>8}  {last_fmt}")
        i += 1

    if standalone:
        last = max((s.get("lastActivity", "") for s in standalone), default="?")
        last_fmt = format_date(last) if last and last != "?" else "?"
        click.echo(f"{i:<5} {'(standalone)':<35} {len(standalone):>8}  {last_fmt}")


def _print_dry_run(rooms: list[dict], label: str, output_dir: str, team_cache: dict | None = None) -> None:
    click.echo(f"Dry run — {len(rooms)} {label} would be exported:\n")
    for i, room in enumerate(rooms, 1):
        name = room.get("title", "Unknown")
        tid = room.get("teamId")
        suffix = ""
        if team_cache and tid and tid in team_cache:
            suffix = f" [{team_cache[tid]['name']}]"
        last = _activity(room)
        click.echo(f"  {i:>3}. {name}{suffix}  (last activity: {last})")
    click.echo(f"\nOutput: {output_dir}")
