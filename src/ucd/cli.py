import os
import sys
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from shutil import get_terminal_size
from tempfile import TemporaryDirectory

import httpx
import typer

from ucd.auth.libby import CredentialStoreError, LibbyAuthenticationError
from ucd.download.cache import cache_root
from ucd.exceptions import ComicDownloaderError, InvalidComicInputError
from ucd.input.cbz import CBZInputAdapter
from ucd.input.libby_overdrive import LibbyOverDriveReadAdapter, catalog_publisher, libby_title_id
from ucd.input.marvel_unlimited import MarvelUnlimitedAdapter
from ucd.metadata import prepare_comic_metadata
from ucd.output.cbz import (
    make_cbz_filename,
    make_cbz_filename_from_metadata,
    write_cbz,
)

app = typer.Typer(no_args_is_help=True)


class _ProgressBar:
    """Keep interactive progress on one line and captured output readable."""

    def __init__(self, width: int = 30) -> None:
        self.width = width
        self._last_completed = -1
        self._phase: str | None = None
        self._title_shown = False
        self._line_open = False
        self._interactive = sys.stdout.isatty()
        self._status_steps = 0
        self._pending_status = False

    # Only print the title a single time. moving the logic into here allows us
    # to print the title safely from any other method.
    def begin(self, label: str) -> None:
        """Print the known title before displaying any preliminary status."""
        if not self._title_shown:
            typer.echo(f"Acquiring {label}")
            self._title_shown = True
            if self._pending_status:
                self._render_status()

    def status(self, message: str) -> None:
        """Advance one dot per setup milestone, keeping details out of the UI."""
        self._status_steps += 1
        self._pending_status = True
        # The adapter may report early checks before catalog lookup supplies
        # a title. Buffer those updates so the title is always printed first.
        if self._title_shown:
            self._render_status()

    def waiting(self, issue_delay: float) -> None:
        if self._interactive:
            prefix = "Waiting ["
            suffix = f"] {issue_delay:g}s"

            available = max(1, get_terminal_size().columns - 1)
            bar_width = min(self.width, available - len(prefix) - len(suffix))
            if bar_width < 3:
                msg = f"Waiting {issue_delay:g}s"
                line = msg[-available:]
            else:
                bar = "-" * bar_width
                line = f"{prefix}{bar}{suffix}"
            self._redraw_line(line)
        else:
            typer.echo(f"Waiting {issue_delay:g} secs between issues")

    def _status_line(self) -> str:
        return "Gathering metadata" + "." * self._status_steps

    def _render_status(self) -> None:
        if self._interactive:
            line = self._status_line()
            available = max(1, get_terminal_size().columns - 1)
            line = line[:available]
            self._redraw_line(line)
            self._pending_status = False

    def finish(self) -> None:
        """Separate a following status or error from an unfinished bar."""
        if self._line_open:
            typer.echo()
            self._line_open = False
        if self._pending_status:
            typer.echo(self._status_line())
            self._pending_status = False

    def reset(self) -> None:
        self.finish()
        self._last_completed = -1
        self._phase = None
        self._title_shown = False
        self._status_steps = 0

    def _line(self, completed: int, total: int, percent: int, phase: str = "Images") -> str:
        if phase == "Images":
            phase = " Images"
        # Reserve the final terminal column: writing there can wrap the next
        # carriage-return update onto another row. Print the title separately
        # so long titles do not compete with the image counter.
        available = max(1, get_terminal_size().columns - 1)
        counter = f"{completed}/{total} {percent:3d}%"
        width = min(self.width, available - len(phase) - len(counter) - 4)
        if width < 3:
            compact = f"{percent}%"
            return counter if len(counter) <= available else compact[:available]

        filled = min(width, int(completed / total * width)) if total else width
        bar = "#" * filled + "-" * (width - filled)
        return f"{phase} [{bar}] {counter}"

    def _redraw_line(self, text: str) -> None:
        typer.echo("\r\x1b[2K" + text, nl=False, color=True)
        self._line_open = True

    def update(self, label: str, completed: int, total: int) -> None:
        self._update(label, completed, total, "Images")

    def mapping(self, label: str, completed: int, total: int) -> None:
        self._update(label, completed, total, "Mapping")

    def _update(self, label: str, completed: int, total: int, phase: str) -> None:
        """This method ensures that the title is only output once."""
        self.begin(label)

        # If we're changing phases (e.g. Mapping -> Image), We need to close
        # out the last progress bar and start a new one. We also need to reset
        # the _last_completed counter so that progress will allow a report on
        # step 0 (it tests if "_last_completed < 0").
        if phase != self._phase:
            self.finish()
            self._last_completed = -1
            self._phase = phase

        # If we've already updated the progress at completed, don't udpate
        # again.
        if completed == self._last_completed:
            return

        # Set the boolean "first" to True only if this is the first time
        # through this progress bar. It's only used when output isn't going to
        # a terminal.
        first = self._last_completed < 0

        # Remembering the count suppresses duplicate reports.
        self._last_completed = completed

        percent = min(100, int(completed / total * 100)) if total else 100

        if self._interactive:
            # Clear the old row as well as returning to its start; shorter
            # counters and terminal resizes must not leave stale characters.
            self._redraw_line(self._line(completed, total, percent, phase))
            if completed >= total:
                self.finish()
        elif first or completed >= total:
            # A file or pipe cannot redraw a row. Keep just the start and end
            # of each phase, rather than logging every acquired image.
            typer.echo(f"{phase}: {completed}/{total} ({percent}%)")


def wait_for_delay(delay: float, waiter: Callable[[float], None] = time.sleep) -> None:
    """Wait the specified number of seconds, then return"""
    waiter(delay)
    return


@app.callback()
def main() -> None:
    """Universal Comic Da Kine."""


@app.command("init")
def initialize(
    service: str = typer.Option(..., "--service"),
    library_card: str | None = typer.Option(None, "--library-card"),
    ils_name: str | None = typer.Option(
        None, "--ils-name", help="Select a library authentication form when needed."
    ),
) -> None:
    """Verify and save a library connection using the system credential store."""
    if service != "libby-overdrive":
        typer.echo(f"Error: setup is not yet supported for service {service}.", err=True)
        raise typer.Exit(code=1)

    import httpx

    from ucd.auth.libby import (
        ConnectionStore,
        Credentials,
        LibbyClient,
        config_path,
        system_secret_store,
    )

    try:
        store = ConnectionStore(config_path(), system_secret_store())
        existing = store.connections()
        previous = next((c for c in existing if c.name == library_card), None)
        typer.echo(
            'Your library key is the slug in your Libby URL, e.g. "your-library" in\n'
            "libbyapp.com/library/your-library (also shown in your library’s share links)."
        )
        key = typer.prompt(
            "Library key",
            default=previous.library.key if previous else None,
        )
        with httpx.Client(timeout=30, follow_redirects=False) as http_client:
            client = LibbyClient(http_client, progress=typer.echo)
            library = client.resolve_library(key)
            if ils_name is not None:
                library = replace(library, ils_name=ils_name)
            elif previous and previous.library.website_id == library.website_id:
                library = replace(library, ils_name=previous.library.ils_name)
            typer.echo(f"Library: {library.name} (websiteId {library.website_id})")
            name = library_card or key.strip().lower()
            if library_card is None and any(c.name == name for c in existing):
                name = typer.prompt("That card name is already saved; choose a distinct card name")
                if any(c.name == name for c in existing):
                    raise ValueError("Name is already saved; use --library-card to update it.")
            card_number = typer.prompt("Library card number", hide_input=True)
            pin = typer.prompt(
                "Card PIN/passcode (blank if none)",
                default="",
                hide_input=True,
                show_default=False,
            )
            credentials = Credentials(card_number, pin)
            # Do not reuse an old session when verifying replacement credentials.
            session = client.authenticate(library, credentials)
            store.save(name, library, Credentials(card_number, pin, session))
        typer.echo(f"Verified and saved library card {name}.")
    except (ComicDownloaderError, OSError, ValueError) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from None


@app.command("list-loans")
def list_loans(
    service: str = typer.Option(..., "--service"),
    library_card: str | None = typer.Option(None, "--library-card"),
) -> None:
    """List active checkouts on saved library cards without borrowing or downloading."""
    if service != "libby-overdrive":
        typer.echo("Error: loan listing supports only libby-overdrive.", err=True)
        raise typer.Exit(code=1)

    import re

    import httpx

    from ucd.auth.libby import (
        ConnectionStore,
        LibbyClient,
        config_path,
        system_secret_store,
    )

    try:
        store = ConnectionStore(config_path(), system_secret_store())
        typer.echo("Checking saved library connections and active loans…")
        with httpx.Client(timeout=30, follow_redirects=False) as http_client:
            loans = store.active_loans(
                LibbyClient(http_client, progress=typer.echo),
                name=library_card,
            )
        if not loans:
            typer.echo("No active checkouts found.")
        for connection, loan in loans:

            def text(value: object) -> str:
                return re.sub(r"[\x00-\x1f\x7f]", " ", str(value))

            kind = loan.get("type")
            format_record = loan.get("overDriveFormat")
            format_id = (
                format_record.get("id", "unknown") if isinstance(format_record, dict) else "unknown"
            )
            kind_id = kind.get("id", "unknown") if isinstance(kind, dict) else "unknown"
            typer.echo(
                f"{text(connection.name)}: {text(loan.get('id', 'unknown'))} "
                f"[{text(kind_id)} / {text(format_id)}] {text(loan.get('title', 'Untitled'))}"
            )
        typer.echo(f"Active loans: {len(loans)}")
    except (ComicDownloaderError, OSError, ValueError) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from None


def inspect_loan(
    title_id: str = typer.Argument(...),
    service: str = typer.Option(..., "--service"),
    library_card: str | None = typer.Option(None, "--library-card"),
) -> None:
    """Verify an active loan and inspect reading structure without downloading images."""
    if service != "libby-overdrive":
        typer.echo("Error: loan inspection supports only libby-overdrive.", err=True)
        raise typer.Exit(code=1)

    import httpx

    from ucd.auth.libby import (
        ConnectionStore,
        Credentials,
        LibbyClient,
        Session,
        config_path,
        system_secret_store,
    )
    from ucd.input.libby_overdrive_read import OverDriveReadClient

    try:
        store = ConnectionStore(config_path(), system_secret_store())
        typer.echo("Checking saved library connections and active loans…")
        with httpx.Client(timeout=30, follow_redirects=False) as api_client:
            client = LibbyClient(api_client, progress=typer.echo)
            connection, session, _ = store.select_loan(client, title_id, name=library_card)
            typer.echo(f"Active checkout found on {connection.name}.")
            catalog = client.catalog_media(connection.library, session, title_id)
            typer.echo("Opening OverDrive Read loan…")

            def save_renewed(updated_session: Session) -> None:
                credentials = store.credentials(connection)
                store.save(
                    connection.name,
                    connection.library,
                    Credentials(
                        credentials.card_number,
                        credentials.pin,
                        updated_session,
                    ),
                )

            passport = client.open_loan(
                connection.library,
                session,
                title_id,
                session_renewed=save_renewed,
            )
        typer.echo("Establishing reader connection and decoding openbook…")
        # Separate cookie jar: no API credentials are forwarded to the reader.
        with httpx.Client(timeout=30, follow_redirects=False) as read_client:
            rendition = OverDriveReadClient(read_client).fetch_openbook(
                passport, publisher=catalog_publisher(catalog)
            )
            summary = rendition.summary()
        typer.echo(f"Spine components: {summary['spine_components']}")
        typer.echo(f"Cover components: {summary['cover_components']}")
        typer.echo(f"Narrative components: {summary['narrative_components']}")
        typer.echo(f"Nonlinear components: {summary['nonlinear_components']}")
        typer.echo(f"Reading direction: {summary['reading_direction']}")
        typer.echo("Loan inspection complete. No image files were downloaded.")
    except (ComicDownloaderError, OSError, ValueError) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from None


def register_development_commands(target: typer.Typer) -> None:
    """Developer commands are explicitly enabled when the process starts."""
    if os.environ.get("UCD_DEV_COMMANDS") == "1":
        target.command("inspect-loan")(inspect_loan)


register_development_commands(app)


##############################################################################
#
# This is the command coordinator for the "ucd download" command.
# It is passed the parsed arguments from the command line, and decides
# which input adapter to use. It will download the requested title(s),
# generate a CBZ for each, store each CBZ into the output_dir, with an
# automatically generated filename.
#
# All Libby authentication and credential-store failures cause immediate
# exit, regardless of the --continue-on-error option.
#
# Returns None on normal completion. Command exit statuses are:
#
# Command exit status    Meaning
# ---------------------------------
#     0           Success, all issues downloaded (or skipped) as requested.
#     1           Encountered an error somewhere, and immediately stopped,
#                 unless --continue-on-error was specified, in which case it
#                 tried to continue to download as much as it could.
#     2           Either invalid CLI use, or an invalid CLI parameter.
#
@app.command()
def download(
    sources: list[str] = typer.Argument(..., metavar="SOURCE..."),
    output_dir: Path = typer.Option(
        Path("."),
        "--output-dir",
        "-o",
        envvar="UCD_OUTPUT_DIR",
        file_okay=False,
        help="Directory for generated comic files.",
    ),
    cookie_file: Path = typer.Option(
        Path("cookies.txt"),
        "--cookies",
        "-c",
    ),
    overwrite: bool = typer.Option(
        False,
        "--overwrite",
    ),
    include_catalog_id: bool = typer.Option(
        False,
        "--include-catalog-id",
        help="Append the Marvel catalog ID to every Marvel output filename.",
    ),
    refresh: bool = typer.Option(
        False,
        "--refresh",
        help="Fetch fresh image bytes even when locally cached; use --overwrite for existing CBZs.",
    ),
    service: str | None = typer.Option(
        None, "--service", help="Input service; bare IDs default to Marvel."
    ),
    library_card: str | None = typer.Option(None, "--library-card"),
    cover_index: int | None = typer.Option(
        None,
        "--cover-index",
        min=0,
        help="Override the cover's zero-based spine index for one Libby title.",
    ),
    cache_dir: Path | None = typer.Option(None, "--cache-dir", envvar="UCD_CACHE_DIR"),
    issue_delay: float = typer.Option(
        1.0,
        "--issue-delay",
        min=0,
        help="Seconds delay between each issue in multi-issue download; 0 disables",
    ),
    workers: int = typer.Option(
        1,
        "--workers",
        "-w",
        min=1,
        help="Concurrent image fetches and Marvel cache writes. Use 1 for sequential processing.",
    ),
    output_format: str = typer.Option("cbz", "--output-format"),
    continue_on_error: bool = typer.Option(False, "--continue-on-error"),
    quit_on_error: bool = typer.Option(False, "--quit-on-error", hidden=True),
) -> None:
    """Download checked-out Libby titles or Marvel issues as CBZ files."""
    if service not in {None, "marvel-unlimited", "libby-overdrive"}:
        raise typer.BadParameter("Supported services: marvel-unlimited, libby-overdrive.")
    if output_format != "cbz":
        raise typer.BadParameter("Only CBZ output is currently supported.")
    if continue_on_error and quit_on_error:
        raise typer.BadParameter("Choose either --continue-on-error or --quit-on-error.")

    if cover_index is not None:
        # A visual confirmation concerns one rendition. Do not silently apply
        # that choice to every title in a batch or to a different adapter.
        if len(sources) != 1:
            raise typer.BadParameter("--cover-index requires exactly one Libby title.")
        override_service = service or (
            "libby-overdrive"
            if sources[0].startswith("https://share.libbyapp.com/title/")
            else "marvel-unlimited"
        )
        if override_service != "libby-overdrive":
            raise typer.BadParameter("--cover-index requires a Libby source.")

    output_dir.mkdir(parents=True, exist_ok=True)
    adapters: dict[str, MarvelUnlimitedAdapter | LibbyOverDriveReadAdapter] = {}
    progress = _ProgressBar()
    failures = 0

    def download_filename(title: str, series: str | None, issue_number: str | None) -> str:
        # Libby catalog titles can be identical across unrelated editions.
        # Use the same filename for the preflight check and completed export.
        if selected == "libby-overdrive":
            filename = make_cbz_filename_from_metadata(title, None, None)
            return f"{filename.removesuffix('.cbz')} [Libby {libby_title_id(source)}].cbz"
        filename = make_cbz_filename_from_metadata(title, series, issue_number)
        # Always disambiguate Marvel issue zero; optionally do so for all issues.
        if isinstance(adapter, MarvelUnlimitedAdapter) and (
            include_catalog_id or issue_number == "0"
        ):
            catalog_id = adapter.get_catalog_id(source)
            return f"{filename.removesuffix('.cbz')} [Marvel {catalog_id}].cbz"
        return filename

    def check_destination(
        title: str,
        series: str | None,
        issue_number: str | None,
    ) -> None:
        destination = output_dir / download_filename(title, series, issue_number)
        if destination.exists() and not overwrite:
            raise FileExistsError(destination)

    # Loop over all requested issues and download them
    try:
        for index, source in enumerate(sources):
            progress.reset()

            if index > 0 and issue_delay > 0:
                progress.waiting(issue_delay)
                try:
                    wait_for_delay(issue_delay)
                finally:
                    progress.finish()

            try:
                selected = service or (
                    "libby-overdrive"
                    if source.startswith("https://share.libbyapp.com/title/")
                    else "marvel-unlimited"
                )
                if library_card and selected != "libby-overdrive":
                    raise InvalidComicInputError("--library-card requires a Libby source.")
                if selected not in adapters:
                    if selected == "libby-overdrive":
                        adapters[selected] = LibbyOverDriveReadAdapter(
                            library_card=library_card,
                            cache_dir=cache_dir,
                            refresh=refresh,
                            mapping_progress=progress.mapping,
                            status=progress.status,
                            title_ready=progress.begin,
                            cover_index=cover_index,
                            workers=workers,
                        )
                    else:
                        adapters[selected] = MarvelUnlimitedAdapter(
                            cookie_file=cookie_file,
                            refresh=refresh,
                            cache_dir=cache_dir / selected if cache_dir is not None else None,
                            workers=workers,
                        )
                adapter = adapters[selected]
                publication = adapter.get_publication(
                    source,
                    progress=progress.update,
                    metadata_ready=check_destination,
                )
                publication = prepare_comic_metadata(publication)
                filename = download_filename(
                    publication.title, publication.series, publication.issue_number
                )
                destination = output_dir / filename
                # Publish only a complete archive, including failures during writing.
                with TemporaryDirectory(dir=output_dir) as scratch:
                    temporary = Path(scratch) / "output.cbz"
                    write_cbz(publication, temporary)
                    if overwrite:
                        temporary.replace(destination)
                    else:
                        os.link(temporary, destination)
                # Unknown logical numbering does not prevent a complete CBZ.
                # Keep the notice with the successful write; detailed image
                # measurements belong in the pagination module's debug log.
                notice = (
                    "(Warning: logical pagination unknown) "
                    if publication.logical_page_count is None
                    else ""
                )
                typer.echo(f"{notice}Wrote {destination}")
            except FileExistsError as exc:
                progress.finish()
                typer.echo(f"Skipped existing output: {exc}")
            except (LibbyAuthenticationError, CredentialStoreError) as exc:
                progress.finish()
                typer.echo(f"Error: {exc}", err=True)
                raise typer.Exit(code=1) from None
            except (ComicDownloaderError, OSError, ValueError, httpx.HTTPError) as exc:
                progress.finish()
                failures += 1
                # HTTPX exception text can contain signed URLs. Keep those
                # private while retaining the status or transport failure type
                # needed to distinguish expired cookies from network failures.
                if isinstance(exc, httpx.HTTPStatusError):
                    status = exc.response.status_code
                    message = f"Service request failed (HTTP {status})."
                    if selected == "marvel-unlimited" and status in (401, 403):
                        message += " Refresh Marvel cookies and pass --cookies PATH."
                elif isinstance(exc, httpx.HTTPError):
                    message = f"Service connection failed ({type(exc).__name__})."
                else:
                    message = str(exc)
                typer.echo(f"Error: {message}", err=True)
                if not continue_on_error:
                    raise typer.Exit(code=1) from None

        if failures:
            raise typer.Exit(code=1)
    finally:
        progress.finish()
        for adapter in adapters.values():
            adapter.cleanup()


cache_app = typer.Typer(help="Locate the original image cache.")
app.add_typer(cache_app, name="cache")


@cache_app.command("where")
def cache_where(
    cache_dir: Path | None = typer.Option(None, "--cache-dir", envvar="UCD_CACHE_DIR"),
) -> None:
    """Print the shared cache root without opening credentials or fetching data."""
    typer.echo(str(cache_dir if cache_dir is not None else cache_root()))


@app.command()
def convert(
    sources: list[Path] = typer.Argument(..., metavar="SOURCE..."),
    output_dir: Path = typer.Option(
        ..., "--output-dir", "-o", file_okay=False, help="Directory for converted CBZ files."
    ),
    overwrite: bool = typer.Option(False, "--overwrite"),
    quit_on_error: bool = typer.Option(False, "--quit-on-error"),
) -> None:
    """Preserve local CBZs and add missing ZIP-comment metadata through
    Publication.
    """
    adapter = CBZInputAdapter()
    progress = _ProgressBar()
    failures = 0
    output_dir.mkdir(parents=True, exist_ok=True)

    def check_destination(title: str, series: str | None, issue_number: str | None) -> None:
        destination = output_dir / make_cbz_filename_from_metadata(title, series, issue_number)
        for source in sources:
            if destination.resolve() == source.resolve() or (
                destination.exists() and source.exists() and destination.samefile(source)
            ):
                raise InvalidComicInputError(
                    "Output would replace an input archive; choose another directory"
                )
        if destination.exists() and not overwrite:
            raise FileExistsError(destination)

    for source in sources:
        progress.reset()
        try:
            publication = adapter.get_publication(
                str(source), progress=progress.update, metadata_ready=check_destination
            )
            destination = output_dir / make_cbz_filename(publication)
            # Publish only a complete archive; failure must not leave partial
            # output.
            with TemporaryDirectory(dir=output_dir) as scratch:
                temporary = Path(scratch) / "output.cbz"
                write_cbz(publication, temporary)
                check_destination(publication.title, publication.series, publication.issue_number)
                if overwrite:
                    temporary.replace(destination)
                else:
                    os.link(temporary, destination)
            typer.echo(f"Wrote {destination}")
        except (ComicDownloaderError, OSError, ValueError) as exc:
            progress.finish()
            failures += 1
            typer.echo(f"Error: {exc}", err=True)
            if quit_on_error:
                raise typer.Exit(code=1) from exc
    if failures:
        raise typer.Exit(code=1)
