"""CLI for capturing and resurfacing personal coding insights."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

import typer
from dotenv import load_dotenv, set_key

load_dotenv()

from rich.console import Console

from .agents.claude_code import SPEND, claude_available
from .agents.headline_writer import write_headlines
from .agents.insight_extractor import extract_insights, prompt_chars
from .config import get_settings
from .db import display_url
from .db_copy import CopyError, copy_database, table_counts
from .feed.channel_registry import ChannelRegistry, reap_stale
from .feed.channels import (
    ConsoleChannel,
    FileChannel,
    MultiStreamTelegramChannel,
    TelegramChannel,
    TelegramError,
)
from .agents.cover_illustrator import draw_cover
from .agents.slide_writer import write_slides
from .feed.covers import CoverStore, generate_covers, import_covers
from .feed.slides import SlideStore, generate_slides
from .feed.headlines import apply_titles, export_for_titling, generate_headlines
from .feed.insights_capture import collect_insights, collect_marked
from .feed.insights_feed import (
    INSIGHT_KIND,
    enqueue_new_insights,
    insight_stream_resolver,
)
from .feed.insights_flush import (
    FlushPaths,
    RunLock,
    mark_ran,
    recently_ran,
    wait_for_quiet_path,
)
from .feed.insights_store import InsightStore
from .feed.insights_sweep import pending_transcripts, sweep_insights, unread_messages
from .feed.outbox import Channel, Outbox
from .feed.pacer import Pacer
from .feed.instagram_posts import InstagramSync
from .feed.practice_cards import is_study_session
from .feed.prep import PrepSync
from .feed.projects import session_projects
from .feed.ratings import extraction_feedback
from .feed.transcripts import all_session_files, session_files
from .feed.questions import QuestionSync
from .feed.videos import VideoSync, cards_from_videos
from .sources.instagram import (
    SCOPES,
    Instagram,
    InstagramError,
    LinkedAccount,
    exchange_token,
    linked_accounts,
)
from .sources.telegram_provision import TelethonProvisioner
from .sources.deep_dive import DeepDiveError
from .sources.youtube import BadSourceLink, YouTube, YouTubeError

app = typer.Typer(
    add_completion=False,
    help="Capture durable insights from coding-agent transcripts and resurface them.",
)
insights_app = typer.Typer(no_args_is_help=True, help="Capture and resurface insights.")
app.add_typer(insights_app, name="insights")
videos_app = typer.Typer(
    no_args_is_help=True, help="Follow YouTube channels as feed stories."
)
app.add_typer(videos_app, name="videos")
instagram_app = typer.Typer(
    no_args_is_help=True, help="Follow Instagram accounts as feed stories."
)
app.add_typer(instagram_app, name="instagram")
db_app = typer.Typer(
    no_args_is_help=True, help="Which database the stores use, and moving data."
)
app.add_typer(db_app, name="db")
prep_app = typer.Typer(
    no_args_is_help=True, help="Interview prep from a resume deep dive, as feed cards."
)
app.add_typer(prep_app, name="prep")
autodeploy_app = typer.Typer(
    no_args_is_help=True,
    help="Deploy on merge: this machine updates itself once CI passes (issue #128).",
)
app.add_typer(autodeploy_app, name="autodeploy")
questions_app = typer.Typer(
    no_args_is_help=True,
    help="Questions asked under feed items, answered by Claude.",
)
app.add_typer(questions_app, name="questions")
messages_app = typer.Typer(
    help="Messages with the people in your job search: Gmail, WhatsApp, LinkedIn.",
    no_args_is_help=True,
)
app.add_typer(messages_app, name="messages")
jobs_app = typer.Typer(
    help="The jobs inbox: find jobs, score them with Claude, approve, apply.",
    no_args_is_help=True,
)
app.add_typer(jobs_app, name="jobs")
resume_app = typer.Typer(
    help="Your resumes: do they read correctly in resume parsers (#226)?",
    no_args_is_help=True,
)
app.add_typer(resume_app, name="resume")
backup_app = typer.Typer(
    help="The Antigravity backup for Claude Code (#274).",
    no_args_is_help=True,
)
app.add_typer(backup_app, name="backup")
console = Console()


def _delivery_channel(store: InsightStore, *, to_telegram: bool, to_file: str | None):
    settings = get_settings()
    if to_telegram:
        if not settings.telegram_bot_token or not settings.telegram_mtproto_enabled:
            console.print(
                "[red]Telegram not configured.[/red] Set the bot token, API ID, "
                "API hash, and bot username; then run `daily-agent telegram-auth`."
            )
            raise typer.Exit(1)
        channel: Channel = MultiStreamTelegramChannel(
            ChannelRegistry(settings.db),
            TelethonProvisioner(
                api_id=settings.telegram_api_id,
                api_hash=settings.telegram_api_hash,
                session=settings.telegram_session,
                bot_username=settings.telegram_bot_username,
            ),
            bot_factory=lambda channel_id: TelegramChannel(
                settings.telegram_bot_token, str(channel_id)
            ),
            resolver=insight_stream_resolver(store),
        )
        return channel, "Telegram (per-type channels)"
    if to_file:
        return FileChannel(to_file), to_file
    return ConsoleChannel(console), "console"


def _drain(
    store: InsightStore,
    *,
    queued: int,
    to_telegram: bool,
    to_file: str | None,
    limit: int | None,
    label: str,
) -> None:
    settings = get_settings()
    outbox = Outbox(settings.db)
    pacer = Pacer(
        settings.insights_feed_max_per_run,
        settings.feed_quiet_start,
        settings.feed_quiet_end,
    )
    allowance = limit if limit is not None else pacer.allowance(datetime.now())
    if allowance == 0:
        console.print(
            f"[yellow]Quiet hours[/yellow] — {label}; queued {queued} bite(s)."
        )
        return

    channel, destination = _delivery_channel(
        store, to_telegram=to_telegram, to_file=to_file
    )
    try:
        result = outbox.drain(channel, limit=allowance, kind=INSIGHT_KIND)
    finally:
        if hasattr(channel, "close"):
            channel.close()
    stats = outbox.stats()
    console.print(
        f"[green]{label}[/green]; queued {queued} bite(s); delivered "
        f"[bold]{result.sent}[/bold] to {destination}"
        + (f", {result.failed} deferred" if result.failed else "")
        + (f", [red]{result.dead} dead[/red]" if result.dead else "")
        + (
            f"; [dim]{stats['pending'] + stats['failed']} remain[/dim]"
            if stats["pending"] + stats["failed"]
            else ""
        )
        + "."
    )


@insights_app.command("collect")
def insights_collect(
    extract: bool = typer.Option(
        True,
        "--extract/--no-extract",
        help="Run LLM extraction in addition to explicit markers.",
    ),
) -> None:
    """Capture new insights from local coding-agent transcripts."""
    settings = get_settings()
    path = Path(settings.transcripts_path)
    if not path.exists():
        console.print(
            f"[yellow]No transcripts found[/yellow] at {path}. Set "
            "DAILY_AGENT_INSIGHTS_TRANSCRIPTS_DIR if they live elsewhere."
        )
        raise typer.Exit(1)
    store = InsightStore(settings.db)
    if extract:
        result = asyncio.run(
            collect_insights(
                store,
                path,
                settings.insights_marker,
                _extractor(settings, session_files(path)),
            )
        )
        console.print(
            f"Captured [bold]{result.new}[/bold] new insight(s) "
            f"({result.marked} marker, {result.extracted} extracted) "
            + (f"and {result.cards} study card(s) " if result.cards else "")
            + f"from {result.scanned} new record(s)."
        )
        return
    new, scanned = collect_marked(store, path, settings.insights_marker)
    console.print(
        f"Captured [bold]{new}[/bold] marker insight(s) from {scanned} records."
    )


@insights_app.command("feed")
def insights_feed(
    to_telegram: bool = typer.Option(False, "--to-telegram"),
    to_file: str = typer.Option(None, "--to-file"),
    limit: int = typer.Option(None, help="Deliver at most N insights."),
) -> None:
    """Queue captured insights and deliver a paced batch."""
    settings = get_settings()
    store = InsightStore(settings.db)
    queued = enqueue_new_insights(store, Outbox(settings.db))
    _drain(
        store,
        queued=queued,
        to_telegram=to_telegram,
        to_file=to_file,
        limit=limit,
        label="Insight feed",
    )


@insights_app.command("flush")
def insights_flush(
    extract: bool = typer.Option(True, "--extract/--no-extract"),
    to_telegram: bool = typer.Option(False, "--to-telegram"),
    to_file: str = typer.Option(None, "--to-file"),
    limit: int = typer.Option(None, help="Deliver at most N insights."),
    quiet_seconds: int = typer.Option(30),
    debounce_seconds: int = typer.Option(20),
    lock_ttl_seconds: int = typer.Option(600),
) -> None:
    """Collect and deliver insights after transcript files become quiet."""
    settings = get_settings()
    path = Path(settings.transcripts_path)
    if not path.exists():
        console.print(f"[yellow]No transcripts found[/yellow] at {path}.")
        raise typer.Exit(1)
    paths = FlushPaths.for_db(settings.db_path)
    lock = RunLock(paths.lock, ttl_seconds=lock_ttl_seconds)
    if not lock.acquire():
        console.print("[yellow]Insight flush already running[/yellow] — skipping.")
        return
    try:
        if recently_ran(paths.stamp, debounce_seconds=debounce_seconds):
            console.print("[yellow]Insight flush debounced[/yellow] — skipping.")
            return
        if not wait_for_quiet_path(path, quiet_seconds=quiet_seconds):
            console.print("[yellow]Transcripts still changing[/yellow] — skipping.")
            return

        store = InsightStore(settings.db)
        if extract:
            captured = asyncio.run(
                collect_insights(
                    store,
                    path,
                    settings.insights_marker,
                    _extractor(settings, session_files(path)),
                    work=settings.work_insights,
                )
            )
            label = (
                f"Insight flush captured {captured.new} new "
                f"({captured.marked} marker, {captured.extracted} extracted) "
                + (f"and {captured.cards} study card(s) " if captured.cards else "")
                + f"from {captured.scanned} records"
            )
        elif settings.work_insights:
            new, scanned = collect_marked(store, path, settings.insights_marker)
            label = (
                f"Insight flush captured {new} marker insight(s) from {scanned} records"
            )
        else:  # the marker lane is all that's left, and it's off (#162)
            label = "Work insights are off: nothing captured"
        queued = enqueue_new_insights(store, Outbox(settings.db))
        _drain(
            store,
            queued=queued,
            to_telegram=to_telegram,
            to_file=to_file,
            limit=limit,
            label=label,
        )
        mark_ran(paths.stamp)
    finally:
        lock.release()


@insights_app.command("sweep")
def insights_sweep(
    settle_minutes: float = typer.Option(
        10.0,
        help="Leave transcripts written to in the last N minutes for the next sweep.",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Show what would be read; don't call the model or move any cursor.",
    ),
    extract: bool = typer.Option(True, "--extract/--no-extract"),
    max_failures: int = typer.Option(
        3, help="Stop after this many transcripts fail in a row (provider outage)."
    ),
    lock_ttl_seconds: int = typer.Option(600),
    max_titles: int = typer.Option(
        100, help="Write at most N headlines for untitled insights (0 = none)."
    ),
    max_covers: int = typer.Option(
        10, help="Draw at most N covers for insights without one (0 = none)."
    ),
    max_slides: int = typer.Option(
        3, help="Write at most N slide stories for picked items (0 = none)."
    ),
) -> None:
    """Capture insights from every project's transcripts, ended sessions or not.

    For sessions that rarely end, such as Claude inside Zed over ACP. New
    insights reach the web feed at once and are queued for Telegram, which
    keeps its own pace (only `flush` delivers). Then headlines and covers are
    written for insights that lack them, and slide stories for the ~1 in 4
    items picked for one, within per-run caps. With work insights off (#162,
    the default) it stores only practice cards from study sessions, and
    writes nothing for the work insights already stored.
    """
    settings = get_settings()
    root = Path(settings.projects_path)
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    if not root.exists():
        console.print(f"{stamp} [yellow]No transcripts found[/yellow] at {root}.")
        raise typer.Exit(1)
    store = InsightStore(settings.db)
    settle_seconds = max(0.0, settle_minutes * 60)

    if dry_run:
        pending = pending_transcripts(store, root, settle_seconds=settle_seconds)
        ready = [item for item in pending if item.settled]
        messages = chars = 0
        for item in ready:
            unread = unread_messages(store, item.path)
            messages += len(unread)
            chars += prompt_chars(unread, work=settings.work_insights)
        console.print(
            f"{stamp} Sweep dry run: {len(ready)} transcript(s) to read, "
            f"{messages} message(s), about {chars // 4:,} input tokens; "
            f"{len(pending) - len(ready)} still being written.",
            soft_wrap=True,
        )
        return

    lock = RunLock(
        FlushPaths.for_db(settings.db_path).lock, ttl_seconds=lock_ttl_seconds
    )
    if not lock.acquire():
        console.print(
            f"{stamp} [yellow]A flush or sweep is already running[/yellow] — skipping."
        )
        return

    async def background() -> tuple:
        swept = await sweep_insights(
            store,
            root,
            settings.insights_marker,
            _extractor(settings, all_session_files(root)) if extract else None,
            settle_seconds=settle_seconds,
            max_consecutive_failures=max_failures,
            on_progress=lock.refresh,
            work=settings.work_insights,
        )
        if swept.stopped_early:  # most likely the same outage; try next sweep
            return swept, None, None, None
        titled = covered = storied = None
        if max_titles > 0:
            titled = await generate_headlines(
                store,
                lambda batch: write_headlines(settings.headline_model, batch),
                limit=max_titles,
                on_progress=lock.refresh,
            )
        # Only work insights get covers (covers.cover_slug), so with them off
        # (#162) there is nothing to draw.
        if max_covers > 0 and settings.work_insights:

            async def draw(record: dict, feedback: list[str] | None) -> str:
                lock.refresh()
                return await draw_cover(settings.cover_model, record, feedback)

            covered = await generate_covers(
                store,
                CoverStore(settings.db),
                draw,
                source=f"model:{settings.cover_model}",
                limit=max_covers,
                concurrency=2,
            )
        if max_slides > 0:

            async def write(record: dict, feedback: list[str] | None) -> list:
                lock.refresh()
                return await write_slides(settings.slide_model, record, feedback)

            storied = await generate_slides(
                store,
                SlideStore(settings.db),
                write,
                source=f"model:{settings.slide_model}",
                limit=max_slides,
                on_progress=lock.refresh,
                work=settings.work_insights,
            )
        return swept, titled, covered, storied

    try:
        result, titled, covered, storied = asyncio.run(background())
        queued = enqueue_new_insights(store, Outbox(settings.db))
    finally:
        lock.release()

    got = result.captured
    console.print(
        f"{stamp} Sweep read {result.read} transcript(s): captured "
        f"[bold]{got.new}[/bold] new ({got.marked} marker, {got.extracted} "
        f"extracted)"
        + (f" and {got.cards} study card(s)" if got.cards else "")
        + f"; queued {queued} for Telegram; {result.waiting} still being "
        "written"
        + (f"; [red]{len(result.failed)} failed[/red]" if result.failed else "")
        + ".",
        soft_wrap=True,
    )
    for path, reason in result.failed.items():
        console.print(f"  {path}: {reason}", soft_wrap=True, markup=False)
    if titled is not None and (titled.written or titled.failed):
        console.print(
            f"  Headlines: wrote {titled.written}"
            + (f"; {len(titled.failed)} batch(es) failed" if titled.failed else "")
            + ".",
            soft_wrap=True,
        )
        for reason in titled.failed:
            console.print(f"    {reason}", soft_wrap=True, markup=False)
    if covered is not None and (covered.written or covered.failed):
        console.print(
            f"  Covers: drew {covered.written}"
            + (f"; {len(covered.failed)} failed" if covered.failed else "")
            + ".",
            soft_wrap=True,
        )
        for key, problems in covered.failed.items():
            console.print(
                f"    {key}: {'; '.join(problems)}", soft_wrap=True, markup=False
            )
    if storied is not None and (storied.written or storied.failed):
        console.print(
            f"  Slide stories: wrote {storied.written}"
            + (f"; {len(storied.failed)} failed" if storied.failed else "")
            + ".",
            soft_wrap=True,
        )
        for key, problems in storied.failed.items():
            console.print(
                f"    {key}: {'; '.join(problems)[:300]}", soft_wrap=True, markup=False
            )
    if SPEND.calls:
        console.print(
            f"  Claude Code: {SPEND.calls} call(s), about ${SPEND.cost_usd:.2f} "
            "at API rates.",
            soft_wrap=True,
        )
    if SPEND.antigravity_calls:
        console.print(f"  Antigravity backup: {SPEND.antigravity_calls} call(s).")
    if result.stopped_early:
        console.print(
            "[red]Stopped after repeated failures[/red]; the rest wait for the "
            "next sweep.",
            soft_wrap=True,
        )
        raise typer.Exit(1)


@insights_app.command("titles-generate")
def insights_titles_generate(
    limit: int = typer.Option(None, help="Write at most N headlines."),
    model: str = typer.Option(
        None, help="Claude Code model (default: headline_model)."
    ),
) -> None:
    """Write feed headlines for untitled insights with Claude Code."""
    settings = get_settings()
    chosen = model or settings.headline_model
    run = asyncio.run(
        generate_headlines(
            InsightStore(settings.db),
            lambda batch: write_headlines(chosen, batch),
            limit=limit,
        )
    )
    console.print(
        f"Wrote [bold]{run.written}[/bold] headline(s) with {chosen}"
        + (
            f"; [yellow]{len(run.failed)} batch(es) failed[/yellow]"
            if run.failed
            else ""
        )
        + "."
    )
    for reason in run.failed:
        console.print(f"  [dim]{reason}[/dim]", markup=False)


@insights_app.command("titles-export")
def insights_titles_export(
    out: Path = typer.Option(None, "--out", help="Write JSON here (default: stdout)."),
    include_titled: bool = typer.Option(
        False, "--all", help="Include insights that already have a headline."
    ),
) -> None:
    """Export insights needing a web-feed headline as JSON ({key, text, type, tags})."""
    records = export_for_titling(
        InsightStore(get_settings().db), include_titled=include_titled
    )
    payload = json.dumps(records, indent=1, ensure_ascii=False)
    if out is None:
        typer.echo(payload)
        return
    out.write_text(payload + "\n")
    console.print(f"Exported [bold]{len(records)}[/bold] insight(s) to {out}.")


@insights_app.command("titles-import")
def insights_titles_import(
    path: Path = typer.Argument(..., help='JSON object: {"insight:key": "Headline"}.'),
    overwrite: bool = typer.Option(False, help="Replace existing headlines."),
) -> None:
    """Store headlines written for the web feed (e.g. by a batch of subagents)."""
    try:
        titles = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        console.print(f"[red]Can't read {path}:[/red] {exc}")
        raise typer.Exit(1)
    if not isinstance(titles, dict):
        console.print('[red]Expected a JSON object: {"insight:key": "Headline"}.[/red]')
        raise typer.Exit(1)
    result = apply_titles(InsightStore(get_settings().db), titles, overwrite=overwrite)
    console.print(
        f"Stored [bold]{result.applied}[/bold] headline(s)"
        + (f"; kept {result.kept_existing} existing" if result.kept_existing else "")
        + (
            f"; [yellow]{len(result.unknown)} unknown key(s)[/yellow]"
            if result.unknown
            else ""
        )
        + (f"; [yellow]{len(result.empty)} empty[/yellow]" if result.empty else "")
        + "."
    )
    for key in result.unknown[:10] + result.empty[:10]:
        console.print(f"  [dim]skipped {key}[/dim]")


@insights_app.command("covers-import")
def insights_covers_import(
    source: Path = typer.Argument(..., help="Directory of <insight-slug>.svg files."),
    label: str = typer.Option("import", help="Who drew them (stored per cover)."),
) -> None:
    """Validate illustrated covers and store them in the database."""
    settings = get_settings()
    known = {i.key for i in InsightStore(settings.db).all()}
    result = import_covers(source, CoverStore(settings.db), known, source=label)
    console.print(
        f"Imported [bold]{result.imported}[/bold] cover(s) into the database"
        + (
            f"; [yellow]{len(result.rejected)} rejected[/yellow]"
            if result.rejected
            else ""
        )
        + (f"; {len(result.unknown)} for unknown insights" if result.unknown else "")
        + "."
    )
    for name, problems in list(result.rejected.items())[:20]:
        console.print(f"  [dim]{name}: {'; '.join(problems)}[/dim]")


@insights_app.command("covers-generate")
def insights_covers_generate(
    limit: int = typer.Option(None, help="Draw at most N covers."),
    concurrency: int = typer.Option(2, help="Drawings in flight at once."),
    model: str = typer.Option(None, help="Model to draw with (default: cover_model)."),
    overwrite: bool = typer.Option(False, help="Redraw insights that have a cover."),
) -> None:
    """Draw illustrated covers with the model for insights that lack one."""
    settings = get_settings()
    chosen = model or settings.cover_model

    async def draw(record: dict, feedback: list[str] | None) -> str:
        return await draw_cover(chosen, record, feedback)

    result = asyncio.run(
        generate_covers(
            InsightStore(settings.db),
            CoverStore(settings.db),
            draw,
            source=f"model:{chosen}",
            limit=limit,
            concurrency=concurrency,
            overwrite=overwrite,
        )
    )
    console.print(
        f"Drew [bold]{result.written}[/bold] cover(s) with {chosen}"
        + (f"; [yellow]{len(result.failed)} failed[/yellow]" if result.failed else "")
        + "."
    )
    for key, problems in list(result.failed.items())[:20]:
        console.print(f"  [dim]{key}: {'; '.join(problems)}[/dim]")


@insights_app.command("slides-generate")
def insights_slides_generate(
    limit: int = typer.Option(None, help="Write at most N slide stories."),
    concurrency: int = typer.Option(2, help="Stories in flight at once."),
    model: str = typer.Option(None, help="Model to write with (default: slide_model)."),
) -> None:
    """Write slide stories (#158) for the ~1 in 4 items picked for one."""
    settings = get_settings()
    chosen = model or settings.slide_model

    async def write(record: dict, feedback: list[str] | None) -> list:
        return await write_slides(chosen, record, feedback)

    result = asyncio.run(
        generate_slides(
            InsightStore(settings.db),
            SlideStore(settings.db),
            write,
            source=f"model:{chosen}",
            limit=limit,
            concurrency=concurrency,
        )
    )
    console.print(
        f"Wrote [bold]{result.written}[/bold] slide story(ies) with {chosen}"
        + (f"; [yellow]{len(result.failed)} failed[/yellow]" if result.failed else "")
        + "."
    )
    for key, problems in list(result.failed.items())[:20]:
        console.print(f"  [dim]{key}: {'; '.join(problems)[:300]}[/dim]")


@backup_app.command("check")
def backup_check() -> None:
    """Send one tiny call through Claude Code and one through Antigravity, and
    show Antigravity's quota. Exits 1 if the backup doesn't answer."""
    from functools import partial

    from .agents.antigravity import (
        agy_available,
        agy_binary,
        agy_model,
        probe,
        run_agy,
        usage_text,
    )
    from .agents.claude_code import (
        backup_mode,
        call_claude,
        claude_binary,
        claude_installed,
        is_claude_code,
    )

    settings = get_settings()
    claude_model = (
        settings.ask_model
        if is_claude_code(settings.ask_model)
        else "claude-code:claude-opus-5-5"
    )
    has_claude, has_agy = claude_installed(), agy_available()

    async def check():
        async def nothing():
            return None

        return await asyncio.gather(
            probe("Claude Code", partial(call_claude, model=claude_model))
            if has_claude
            else nothing(),
            probe("Antigravity", run_agy) if has_agy else nothing(),
            usage_text() if has_agy else nothing(),
        )

    console.print(
        f"Backup mode: {backup_mode()} (DAILY_AGENT_ANTIGRAVITY); "
        f"Antigravity model: {agy_model()}",
        soft_wrap=True,
        markup=False,
    )
    claude, agy, usage = asyncio.run(check())
    for name, found, path in (
        ("Claude Code", claude, claude_binary()),
        ("Antigravity", agy, agy_binary()),
    ):
        if found is None:
            console.print(f"  {name}: not installed ({path})", markup=False)
        else:
            mark = "ok" if found.ok else "FAILED"
            console.print(
                f"  {name}: {mark}, {found.detail} ({found.seconds:.1f}s)",
                soft_wrap=True,
                markup=False,
            )
    for line in (usage or "").strip().splitlines():
        console.print(f"  quota: {line.replace(chr(9), '  ')}", markup=False)
    if agy is None or not agy.ok:
        console.print(
            "The backup isn't ready: install agy, sign in once with `agy`, then "
            "run this again.",
            style="red",
        )
        raise typer.Exit(1)


@insights_app.command("status")
def insights_status() -> None:
    """Show captured-insight and delivery-queue counts."""
    settings = get_settings()
    store = InsightStore(settings.db)
    outbox = Outbox(settings.db)
    statuses: dict[str, int] = {}
    for insight in store.all():
        statuses[insight.status] = statuses.get(insight.status, 0) + 1
    console.print(f"Insights: {statuses or {'empty': 0}}")
    console.print(f"Outbox: {outbox.stats()}")


@app.command(name="web")
def web(
    host: str = typer.Option(None, help="Interface to bind (default: web_host)."),
    port: int = typer.Option(None, help="Port to listen on (default: web_port)."),
) -> None:
    """Serve the insight feed as a scrollable web page."""
    import uvicorn

    from .web.app import create_app

    settings = get_settings()
    bind = host or settings.web_host
    listen = port or settings.web_port
    if bind not in ("127.0.0.1", "localhost", "::1"):
        console.print(
            f"[yellow]Listening on {bind}[/yellow] — the feed has no login; only "
            "bind to a private network you trust (e.g. Tailscale)."
        )
    extra = [h.strip() for h in settings.web_allowed_hosts.split(",") if h.strip()]
    allowed = list(dict.fromkeys(["127.0.0.1", "localhost", bind, *extra]))
    console.print(f"Insight feed at [bold]http://{bind}:{listen}/[/bold]")
    # Daily DSA problems and pattern drills (#138): written on the Mac only.
    if settings.web_prep_dsa_sync and claude_available():
        _start_dsa_loop(settings)
    # Stories and explainers are written with `claude -p`. A host without it
    # (the always-on feed server, #111) must not claim queued work from the
    # shared database only to fail it.
    writes = claude_available()
    if not writes and (
        settings.web_video_sync or settings.web_prep_sync or settings.web_ask_sync
    ):
        console.print(
            "No claude CLI here: not writing stories, explainers or answers in "
            "the background (the Mac does that).",
            markup=False,
        )
    # Daily system design cards (#134): a loop around the feed app writes them
    # (web/app.py needs nothing for it). Same gate as the other writers.
    if settings.web_prep_design_sync and writes:
        create_app = _with_design_loop(create_app, settings)
    uvicorn.run(
        create_app(
            settings.db,
            page_size=settings.web_page_size,
            prep_mix=settings.prep_mix,
            allowed_hosts=allowed,
            # Interview-prep focus (#162).
            work_insights=settings.work_insights,
            home=settings.web_home,
            follow_up_after_days=settings.follow_up_after_days,
            stale_application_days=settings.stale_application_days,
            # Interview prep drill and progress page (#136).
            drill=_prep_drill(settings),
            local_tz=settings.timezone,
            interview_date=settings.interview_date,
            videos=_video_sync(settings),
            instagram=_instagram_sync(settings),
            video_loop=settings.web_video_sync and writes,
            prep=_prep_sync(settings),
            prep_loop=settings.web_prep_sync and writes,
            questions=_question_sync(settings),
            question_loop=settings.web_ask_sync and writes,
            question_poll_seconds=settings.web_ask_poll_seconds,
            # The job pipeline, in loops beside the Ask loop (#259).
            job_loops=_job_loops(settings),
            job_loop=settings.web_ask_sync and writes,
        ),
        host=bind,
        port=listen,
        log_level="warning",
    )


def _prep_drill(settings):
    """The Telegram prep drill (#136): only where Telegram is set up, so the
    Mac sends it and a server without the bot's secrets doesn't."""
    from .feed.prep_drill import PrepDrill
    from .feed.prep_progress import local_zone

    notify = _telegram_notifier(settings)
    if notify is None or not settings.prep_drill_telegram:
        return None
    return PrepDrill(
        settings.db,
        notify,
        zone=local_zone(settings.timezone),
        feed_url=settings.feed_url,
        drill_hour=settings.prep_drill_hour,
        answer_hour=settings.prep_answer_hour,
        quiet_start=settings.feed_quiet_start,
        quiet_end=settings.feed_quiet_end,
        wait_days=settings.follow_up_after_days,
    )


def _extractor(settings, transcript_files):
    """The extraction lane, told the reader's ratings (issue #126), each
    session's project, and whether it ran in a study folder (issue #139).
    Ratings are read once per run; if they can't be read, extraction goes
    ahead without them. With work insights off (#162) it only looks for
    study, and ratings (which steer insights) aren't read."""
    work = settings.work_insights
    try:
        feedback = extraction_feedback(settings.db) if work else ""
    except Exception as exc:  # noqa: BLE001 - feedback is a hint, never a blocker
        console.print(f"Ratings unavailable: {exc}", style="yellow", markup=False)
        feedback = ""
    projects = session_projects(str(f) for f in transcript_files)

    def extract(messages):
        project = projects.get(messages[0].session_id, "") if messages else ""
        return extract_insights(
            settings.model,
            messages,
            feedback=feedback,
            project=project,
            study=is_study_session(messages, settings.prep_study_paths),
            work=work,
        )

    return extract


def _video_sync(settings, model: str | None = None) -> VideoSync:
    from .agents.video_writer import write_story

    chosen = model or settings.video_model
    return VideoSync(
        settings.db,
        YouTube(),
        lambda video, transcript: write_story(chosen, video, transcript),
        check_every=timedelta(hours=settings.video_check_hours),
        backfill=settings.video_backfill,
    )


@videos_app.command("add")
def videos_add(
    link: str = typer.Argument(..., help="A YouTube channel or playlist link."),
) -> None:
    """Follow a channel: its latest 5 videos, new uploads, and one older a day."""
    sync = _video_sync(get_settings())
    try:
        source = asyncio.run(sync.follow(link))
    except (BadSourceLink, YouTubeError) as exc:
        console.print(str(exc), style="red", markup=False)
        raise typer.Exit(1)
    console.print(
        f"Following {source.title or source.id} ({source.id}). Stories are "
        "written by the feed server, or by `daily-agent videos sync`.",
        markup=False,
    )


@videos_app.command("list")
def videos_list() -> None:
    """Followed channels and their story counts."""
    statuses = _video_sync(get_settings()).store.statuses()
    if not statuses:
        console.print("Not following any channels.")
    for status in statuses:
        console.print(
            f"{status.id}  {status.title}  stories={status.stories} "
            f"queued={status.queued} failed={len(status.failed)}",
            markup=False,
        )
        if status.check_error:
            console.print(f"  last check failed: {status.check_error}", markup=False)


@videos_app.command("remove")
def videos_remove(
    source_id: str = typer.Argument(..., help="Source id from `videos list`."),
) -> None:
    """Stop following a channel (its stories stay in the feed)."""
    if not _video_sync(get_settings()).unfollow(source_id):
        console.print(f"Not following {source_id}.", style="red", markup=False)
        raise typer.Exit(1)
    console.print(f"Stopped following {source_id}.", markup=False)


@videos_app.command("sync")
def videos_sync(
    limit: int = typer.Option(None, help="Write at most N stories (default 5)."),
    model: str = typer.Option(None, help="Claude Code model (default: video_model)."),
) -> None:
    """Check followed channels now and write stories for queued videos."""
    settings = get_settings()
    report = asyncio.run(_video_sync(settings, model).run_once(limit=limit))
    console.print(
        f"Checked {report.checked} source(s), queued {report.queued} video(s)"
        + (f" ({report.older} older)" if report.older else "")
        + f", wrote {report.written} story(ies)"
        + (f", {report.waiting} waiting for captions" if report.waiting else "")
        + (f", {report.remaining} still queued" if report.remaining else "")
        + (f"; cost ${SPEND.cost_usd:.2f}" if SPEND.calls else "")
        + "."
    )
    for error in report.errors:
        console.print(f"  [dim]{error}[/dim]", markup=False)


# --- Practice cards from videos and study sessions (#139) ------------------- #


@prep_app.command("cards-from-videos")
def prep_cards_from_videos(
    limit: int = typer.Option(None, help="Write cards for at most N videos."),
    channel: list[str] = typer.Option(
        None, help="Only this channel (part of its name, or its id). Repeatable."
    ),
    model: str = typer.Option(None, help="Claude Code model (default: video_model)."),
) -> None:
    """Write practice cards for video stories written before videos had cards.

    Reads each story as stored (no captions are fetched), newest first. Videos
    already done, with or without cards, are skipped.
    """
    from .agents.video_writer import write_cards

    if not claude_available():
        console.print(
            "No claude CLI here: the cards are written by Claude Code, so run "
            "this on the Mac.",
            style="red",
            markup=False,
        )
        raise typer.Exit(1)
    settings = get_settings()
    chosen = model or settings.video_model
    report = asyncio.run(
        cards_from_videos(
            settings.db,
            lambda video, headline, text: write_cards(chosen, video, headline, text),
            limit=limit,
            channels=channel or (),
        )
    )
    console.print(
        f"Wrote cards for {report.videos} video(s): {report.cards} card(s) added"
        + (f"; {report.remaining} video(s) still to do" if report.remaining else "")
        + (f"; cost ${SPEND.cost_usd:.2f}" if SPEND.calls else "")
        + ".",
        markup=False,
        soft_wrap=True,
    )
    for error in report.errors:
        console.print(f"  {error}", style="dim", markup=False, soft_wrap=True)
    if report.stopped_early:
        console.print("Stopped after repeated failures.", style="red")
        raise typer.Exit(1)


def _instagram_sync(settings, model: str | None = None) -> InstagramSync | None:
    """``None`` until `instagram connect` has saved a token."""
    if not settings.instagram_enabled:
        return None
    from .agents.post_writer import write_post_story

    chosen = model or settings.instagram_model
    return InstagramSync(
        settings.db,
        Instagram(settings.instagram_token, settings.instagram_user_id),
        lambda post, name, images: write_post_story(chosen, post, name, images),
        check_every=timedelta(hours=settings.instagram_check_hours),
    )


def _require_instagram() -> InstagramSync:
    sync = _instagram_sync(get_settings())
    if sync is None:
        console.print(
            "[red]Instagram isn't connected. Run `daily-agent instagram connect` "
            "first.[/red]"
        )
        raise typer.Exit(1)
    return sync


_CONNECT_GUIDE = f"""\
Connect your Instagram professional (Business or Creator) account, once.
You need (see docs/instagram-setup.md for the clicks):
  1. Your Instagram account switched to Business or Creator and linked to a
     Facebook Page.
  2. A Meta app (developers.facebook.com, type Business) with its App ID and
     App secret (App settings > Basic).
  3. A User token from the Graph API Explorer for that app with these
     permissions: {", ".join(SCOPES)}.
Nothing you paste is printed. The token saved to .env is the Page's token,
which doesn't expire.
"""


async def _linked(app_id: str, app_secret: str, short: str) -> list[LinkedAccount]:
    long_lived = await exchange_token(app_id, app_secret, short)
    return await linked_accounts(long_lived)


def _save_env(path: Path, values: dict[str, str]) -> None:
    """Write ``values`` into the .env file, keeping (or making private) its mode."""
    existed = path.exists()
    mode = path.stat().st_mode & 0o777 if existed else 0o600
    if not existed:
        path.touch(mode=0o600)
    for key, value in values.items():
        set_key(str(path), key, value)
    os.chmod(path, mode)


@instagram_app.command("connect")
def instagram_connect(
    env_file: Path = typer.Option(Path(".env"), help="The .env file to save to."),
) -> None:
    """Connect your Instagram professional account (one-time setup)."""
    console.print(_CONNECT_GUIDE, markup=False)
    app_id = typer.prompt("Meta App ID").strip()
    app_secret = typer.prompt("Meta App secret", hide_input=True).strip()
    short = typer.prompt("Graph API Explorer token", hide_input=True).strip()
    try:
        accounts = asyncio.run(_linked(app_id, app_secret, short))
    except (InstagramError, BadSourceLink) as exc:
        console.print(f"[red]{exc}[/red]", markup=False)
        raise typer.Exit(1)
    if not accounts:
        console.print(
            "No Facebook Page with a linked Instagram professional account was "
            "found for that token. Check that the Page is linked to your Instagram "
            "account and that the token has all the permissions listed above.",
            markup=False,
        )
        raise typer.Exit(1)
    chosen = accounts[0]
    if len(accounts) > 1:
        for n, account in enumerate(accounts, 1):
            console.print(
                f"  {n}. @{account.ig_username} (Page: {account.page_name})",
                markup=False,
            )
        pick = typer.prompt("Which account", type=int, default=1)
        if not 1 <= pick <= len(accounts):
            console.print("[red]No such account.[/red]")
            raise typer.Exit(1)
        chosen = accounts[pick - 1]
    try:
        asyncio.run(
            Instagram(chosen.page_token, chosen.ig_user_id).account(chosen.ig_username)
        )
    except (InstagramError, BadSourceLink) as exc:
        console.print(
            f"[red]The account was found, but reading it failed: {exc}[/red]",
            markup=False,
        )
        raise typer.Exit(1)
    _save_env(
        env_file,
        {
            "DAILY_AGENT_INSTAGRAM_TOKEN": chosen.page_token,
            "DAILY_AGENT_INSTAGRAM_USER_ID": chosen.ig_user_id,
        },
    )
    console.print(
        f"Connected @{chosen.ig_username} (Page: {chosen.page_name}). Saved "
        f"DAILY_AGENT_INSTAGRAM_TOKEN and DAILY_AGENT_INSTAGRAM_USER_ID to "
        f"{env_file}. Restart the feed server to follow accounts from Sources.",
        markup=False,
    )


@instagram_app.command("add")
def instagram_add(
    link: str = typer.Argument(..., help="An Instagram profile link."),
) -> None:
    """Follow an account: queue its latest 5 posts and every new one."""
    sync = _require_instagram()
    try:
        source = asyncio.run(sync.follow(link))
    except (BadSourceLink, InstagramError) as exc:
        console.print(str(exc), style="red", markup=False)
        raise typer.Exit(1)
    console.print(
        f"Following {source.title or source.id} ({source.id}). Stories are "
        "written by the feed server, or by `daily-agent instagram sync`.",
        markup=False,
    )


@instagram_app.command("list")
def instagram_list() -> None:
    """Followed accounts and their story counts."""
    from .feed.instagram_posts import InstagramStore

    settings = get_settings()
    if not settings.instagram_enabled:
        console.print("Instagram isn't connected (`daily-agent instagram connect`).")
    statuses = InstagramStore(settings.db).statuses()
    if not statuses:
        console.print("Not following any Instagram accounts.")
    for status in statuses:
        console.print(
            f"{status.id}  {status.title}  stories={status.stories} "
            f"queued={status.queued} failed={len(status.failed)}",
            markup=False,
        )
        if status.check_error:
            console.print(f"  last check failed: {status.check_error}", markup=False)


@instagram_app.command("remove")
def instagram_remove(
    source_id: str = typer.Argument(..., help="Source id from `instagram list`."),
) -> None:
    """Stop following an account (its stories stay in the feed)."""
    from .feed.instagram_posts import InstagramStore

    store = InstagramStore(get_settings().db)
    if not store.unfollow(source_id, now=datetime.now().astimezone()):
        console.print(f"Not following {source_id}.", style="red", markup=False)
        raise typer.Exit(1)
    console.print(f"Stopped following {source_id}.", markup=False)


@instagram_app.command("sync")
def instagram_sync(
    limit: int = typer.Option(None, help="Write at most N stories (default 5)."),
    model: str = typer.Option(
        None, help="Claude Code model (default: instagram_model)."
    ),
) -> None:
    """Check followed accounts now and write stories for queued posts."""
    sync = _instagram_sync(get_settings(), model) or _require_instagram()
    report = asyncio.run(sync.run_once(limit=limit))
    console.print(
        f"Checked {report.checked} account(s), queued {report.queued} post(s), "
        f"wrote {report.written} story(ies)"
        + (f", {report.remaining} still queued" if report.remaining else "")
        + (f"; cost ${SPEND.cost_usd:.2f}" if SPEND.calls else "")
        + "."
    )
    for error in report.errors:
        console.print(f"  [dim]{error}[/dim]", markup=False)


def _prep_sync(settings, model: str | None = None) -> PrepSync:
    from .agents.concept_writer import write_explainer

    chosen = model or settings.prep_model
    return PrepSync(settings.db, lambda request: write_explainer(chosen, request))


@prep_app.command("import")
def prep_import(
    folder: Path = typer.Argument(..., help="The deep-dive folder (with README.md)."),
    all_points: bool = typer.Option(
        False, "--all", help="Also import non-job points (skills, general)."
    ),
) -> None:
    """Add the folder's interview Q&A as flashcards and queue its concepts.

    Run it again after editing the notes: changed answers are updated, removed
    questions dropped, and changed concepts rewritten.
    """
    try:
        report = _prep_sync(get_settings()).import_folder(
            folder, jobs_only=not all_points
        )
    except DeepDiveError as exc:
        console.print(str(exc), style="red", markup=False)
        raise typer.Exit(1)
    console.print(
        f"{report.points} resume point(s): {report.cards_added} flashcard(s) added, "
        f"{report.cards_updated} updated, {report.cards_removed} removed "
        f"({report.unanswered} question(s) have no answer yet). "
        f"{report.concepts_queued} concept explainer(s) queued"
        + (f", {report.concepts_removed} removed" if report.concepts_removed else "")
        + ". The feed server writes them in the background, or run "
        "`daily-agent prep write`.",
        markup=False,
    )


def _tag_list(tags: str) -> list[str]:
    return [t.strip() for t in (tags or "").split(",") if t.strip()]


@prep_app.command("import-pack")
def prep_import_pack(
    folder: Path = typer.Argument(
        ..., help="The pack folder (README.md index, problems/, answers/)."
    ),
    label: str = typer.Option(
        None, help='Source shown on the cards (default: "<Company> DSA pack").'
    ),
    source: str = typer.Option(
        None, help="Source id; a re-import replaces its cards (default: dsa-<folder>)."
    ),
    tags: str = typer.Option("", help="Extra comma-separated tags on every card."),
) -> None:
    """Add a DSA practice pack: one card per problem, its answer in steps.

    Run it again after editing the pack: changed cards update in place (keeping
    what you've seen and graded) and removed problems are dropped.
    """
    from .feed.prep_tracks import DSA, PrepItems
    from .sources.practice_pack import PackError, pack_source, read_pack

    source_id = source or pack_source(folder)
    try:
        pack = read_pack(folder, source_id, tags=_tag_list(tags))
    except PackError as exc:
        console.print(str(exc), style="red", markup=False)
        raise typer.Exit(1)
    name = label or pack.label
    report = PrepItems(get_settings().db).put(
        source_id, name, pack.items, track=DSA, replace=True
    )
    console.print(
        f"{name} ({source_id}): {len(pack.items)} problem(s), {pack.must_do} "
        f"must-do. {report.added} added, {report.updated} updated, "
        f"{report.removed} removed.",
        markup=False,
    )
    for warning in pack.warnings:
        console.print(f"  {warning}", style="yellow", markup=False)


@prep_app.command("import-notes")
def prep_import_notes(
    file: Path = typer.Argument(
        ..., help="A talk-track markdown file (# title, one ## section per step)."
    ),
    track: str = typer.Option("design", help="design, dsa or resume."),
    label: str = typer.Option(
        None, help='Source shown on the card (default: "Interview notes").'
    ),
    source: str = typer.Option(
        None, help="Source id; a re-import replaces its card (default: notes-<file>)."
    ),
    tags: str = typer.Option("", help="Comma-separated tags (the topic is added)."),
    question: str = typer.Option(
        None, help="The interview question it answers (default: from the title)."
    ),
) -> None:
    """Add a talk-track notes file as one card: the question, then each section."""
    from .feed.prep_tracks import TRACKS, PrepItems
    from .sources.practice_pack import NOTES_LABEL, PackError, notes_source, read_notes

    source_id = source or notes_source(file)
    try:
        notes = read_notes(
            file, source_id, track=track, question=question, tags=_tag_list(tags)
        )
    except PackError as exc:
        console.print(str(exc), style="red", markup=False)
        raise typer.Exit(1)
    name = label or NOTES_LABEL
    report = PrepItems(get_settings().db).put(
        source_id, name, [notes.item], track=track, replace=True
    )
    console.print(
        f"{notes.item.title} ({source_id}, {TRACKS[track]}): "
        f'"{notes.question}" + {len(notes.steps)} step(s). '
        f"{report.added} added, {report.updated} updated, {report.removed} removed.",
        markup=False,
    )


@prep_app.command("status")
def prep_status() -> None:
    """Flashcards in the feed and how far the explainers have got."""
    progress = _prep_sync(get_settings()).store.progress()
    console.print(
        f"{progress.cards} flashcard(s); explainers: {progress.explainers} written, "
        f"{progress.queued + progress.writing} to write, "
        f"{len(progress.failed)} failed.",
        markup=False,
    )
    for concept, error in progress.failed:
        console.print(f"  failed: {concept}: {error}", markup=False)


@prep_app.command("write")
def prep_write(
    limit: int = typer.Option(None, help="Write at most N explainers (default 5)."),
    model: str = typer.Option(None, help="Claude Code model (default: prep_model)."),
) -> None:
    """Write queued concept explainers now."""
    settings = get_settings()
    report = asyncio.run(_prep_sync(settings, model).run_once(limit=limit))
    console.print(
        f"Wrote {report.written} explainer(s)"
        + (f", {report.remaining} still queued" if report.remaining else "")
        + (f"; cost ${SPEND.cost_usd:.2f}" if SPEND.calls else "")
        + "."
    )
    for error in report.errors:
        console.print(f"  [dim]{error}[/dim]", markup=False)


# --- daily system design cards (#134) ---------------------------------------- #
design_app = typer.Typer(
    no_args_is_help=True,
    help="A daily system design card: a case study and a building block.",
)
prep_app.add_typer(design_app, name="design")


def _with_design_loop(create_app, settings):
    """``create_app``, but the app it makes also writes the daily design cards
    in the background while it runs."""
    from .feed.design_daily import WithBackground

    sync = _design_sync(settings)

    def create(*args, **kwargs):
        return WithBackground(create_app(*args, **kwargs), sync)

    return create


def _design_sync(settings, model: str | None = None):
    from .agents.design_writer import write_card
    from .feed.design_daily import DesignSync

    chosen = model or settings.prep_model
    return DesignSync(
        settings.db,
        lambda topic: write_card(chosen, topic),
        cases_per_day=settings.prep_design_per_day,
        blocks_per_day=settings.prep_blocks_per_day,
    )


@design_app.command("status")
def prep_design_status(
    all_topics: bool = typer.Option(
        False, "--all", help="List every topic and its state."
    ),
) -> None:
    """How many topics are written, today's picks, and what comes next."""
    sync = _design_sync(get_settings())
    progress = sync.progress()
    console.print(
        f"System design: {progress.written} of {progress.topics} topic(s) written, "
        f"{progress.queued} queued, {len(progress.failed)} failed. "
        f"Today: {progress.today['case']} of {sync.per_day['case']} case "
        f"study(ies), {progress.today['block']} of {sync.per_day['block']} "
        "building block(s).",
        markup=False,
    )
    if progress.weak:
        console.print(f"Weak spots first: {', '.join(progress.weak)}", markup=False)
    if progress.next_up:
        console.print("Next up:", markup=False)
    for topic in progress.next_up:
        console.print(f"  {topic.slug:<22} {topic.title}", markup=False)
    for slug, error in progress.failed:
        console.print(f"  failed: {slug}: {error}", markup=False)
    if all_topics:
        for topic in sync.topics:
            state = progress.states.get(topic.slug, "-")
            console.print(
                f"  {state:<8} {topic.kind:<6} {topic.slug:<22} {topic.title}",
                markup=False,
            )


@design_app.command("write")
def prep_design_write(
    limit: int = typer.Option(
        None,
        help="Write up to N cards now: today's first, then the next topics "
        "ahead of the daily pace.",
    ),
    topic: str = typer.Option(
        None, help="Write this topic (a slug from `status --all`), even if written."
    ),
    model: str = typer.Option(None, help="Claude Code model (default: prep_model)."),
) -> None:
    """Write today's system design cards now (or more, or one topic)."""
    sync = _design_sync(get_settings(), model)
    if topic:
        try:
            report = asyncio.run(sync.write_topic(topic))
        except KeyError:
            console.print(
                f"No topic {topic!r}; see `daily-agent prep design status --all`.",
                style="red",
                markup=False,
            )
            raise typer.Exit(1)
    else:
        report = asyncio.run(sync.run_once(limit=limit, ahead=limit is not None))
    console.print(
        f"Wrote {report.written} card(s)"
        + (f", {report.remaining} still queued" if report.remaining else "")
        + (f"; cost ${SPEND.cost_usd:.2f}" if SPEND.calls else "")
        + "."
    )
    for error in report.errors:
        console.print(f"  [dim]{error}[/dim]", markup=False)


# --- Daily DSA problems and "which pattern?" drills (#138) ----------------- #
prep_dsa_app = typer.Typer(
    no_args_is_help=True,
    help='A new DSA problem and "which pattern?" drills every day.',
)
prep_app.add_typer(prep_dsa_app, name="dsa")


def _dsa_sync(settings, model: str | None = None):
    from .agents.dsa_writer import write_drills, write_problem, write_test_set
    from .feed.dsa_daily import DsaSync

    chosen = model or settings.prep_model
    return DsaSync(
        settings.db,
        lambda request: write_problem(chosen, request),
        lambda request: write_drills(chosen, request),
        per_day=settings.prep_dsa_per_day,
        drills_per_day=settings.prep_drills_per_day,
        write_test_set=lambda request: write_test_set(chosen, request),
        test_sets_per_run=settings.prep_code_tests_per_run,
    )


def _start_dsa_loop(settings) -> None:
    from .feed.dsa_daily import run_in_background

    run_in_background(_dsa_sync(settings))


@prep_dsa_app.command("status")
def prep_dsa_status() -> None:
    """Problems and drills written, today's progress, and what comes next."""
    from .sources.practice_pack import DSA_PATTERNS

    status = _dsa_sync(get_settings()).status()
    today = (
        ", ".join(f"{job.kind} {job.state}" for job in status.today) or "nothing yet"
    )
    console.print(
        f"{status.problems} daily problem(s) and {status.drills} drill(s) in the "
        f"feed. Today ({status.day}): {today}.",
        markup=False,
    )
    console.print(
        f"Next problem: {DSA_PATTERNS[status.next_pattern]} ({status.next_reason})."
        + (f" Weak: {', '.join(status.weak)}." if status.weak else ""),
        markup=False,
    )
    if status.uncovered:
        console.print(
            f"No problem yet on: {', '.join(status.uncovered)}.", markup=False
        )
    for job in status.failed:
        console.print(f"  failed: {job.id}: {job.error}", markup=False)
    sync = _dsa_sync(get_settings())
    ready, problems = sync.practice.counts()
    console.print(
        f"Code it: {ready} of {problems} DSA problem(s) have tests to run.",
        markup=False,
    )
    for key, error in sync.practice.failed():
        console.print(f"  no tests: {key}: {error}", markup=False)


@prep_dsa_app.command("tests")
def prep_dsa_tests(
    limit: int = typer.Option(
        None, help="Write at most N test sets (default: every card without one)."
    ),
    retry: bool = typer.Option(False, help="Also retry cards that failed before."),
    model: str = typer.Option(None, help="Claude Code model (default: prep_model)."),
) -> None:
    """Write test sets for DSA cards that have none (the Blinkit pack, older
    daily problems), so they can be coded in the card's editor (#164)."""
    sync = _dsa_sync(get_settings(), model)
    report = asyncio.run(sync.backfill(limit=limit, retry_failed=retry))
    console.print(
        f"Wrote {report.test_sets} test set(s)"
        + (f", {report.failed} failed" if report.failed else "")
        + (f"; cost ${SPEND.cost_usd:.2f}" if SPEND.calls else "")
        + ".",
        markup=False,
    )
    for error in report.errors:
        console.print(f"  {error}", markup=False)


@prep_dsa_app.command("write")
def prep_dsa_write(
    limit: int = typer.Option(
        None, help="Write N more problems now (default: today's, if not written)."
    ),
    pattern: str = typer.Option(
        None, help="Pattern slug for the extra problems (e.g. heap)."
    ),
    drills: int = typer.Option(None, help="Write N more drills now."),
    model: str = typer.Option(None, help="Claude Code model (default: prep_model)."),
) -> None:
    """Write today's DSA problem and drills now, or extra ones.

    With no options: what the background loop does, today's cards if they
    aren't written yet. With --limit, --pattern or --drills: just those, now.
    """
    from .sources.practice_pack import DSA_PATTERNS

    if pattern and pattern not in DSA_PATTERNS:
        console.print(
            f"Unknown pattern {pattern!r}. Patterns: {', '.join(DSA_PATTERNS)}.",
            style="red",
            markup=False,
        )
        raise typer.Exit(1)
    sync = _dsa_sync(get_settings(), model)
    if limit is None and pattern is None and drills is None:
        report = asyncio.run(sync.run_once())
    else:
        problems = limit if limit is not None else (1 if pattern else 0)
        report = asyncio.run(
            sync.write_now(problems=problems, pattern=pattern or "", drills=drills or 0)
        )
    console.print(
        f"Wrote {report.problems} problem(s) and {report.drills} drill(s)"
        + (f", {report.remaining} job(s) still queued" if report.remaining else "")
        + (f"; cost ${SPEND.cost_usd:.2f}" if SPEND.calls else "")
        + "."
    )
    for error in report.errors:
        console.print(f"  [dim]{error}[/dim]", markup=False)


def _telegram_notifier(settings):
    """Sends one message to the bot chat (``None`` without Telegram)."""
    if not settings.telegram_enabled:
        return None

    def send(text: str) -> None:
        channel = TelegramChannel(
            settings.telegram_bot_token, settings.telegram_chat_id
        )
        try:
            channel.send_text(text)
        finally:
            channel.close()

    return send


def _question_sync(settings, model: str | None = None) -> QuestionSync:
    """Answers to Ask questions, plus mock-interview turns (issue #133), the
    assistant, company research and messages. The job pipeline has loops of
    its own (``_job_loops``, #259)."""
    from .agents.mock_interviewer import interview_turn
    from .agents.question_answerer import answer_question
    from .feed.mock_interviews import InterviewSync

    chosen = model or settings.ask_model
    notify = _telegram_notifier(settings)
    return QuestionSync(
        settings.db,
        lambda request: answer_question(chosen, request),
        notify=notify,
        feed_url=settings.feed_url,
        interviews=InterviewSync(
            settings.db,
            lambda request: interview_turn(chosen, request),
            notify=notify,
            feed_url=settings.feed_url,
            questions=settings.interview_questions,
        ),
        assistant=_assistant_sync(settings, chosen),
        messages=_message_sync(settings),
        research=_research_sync(settings, chosen),
    )


def _job_loops(settings, model: str | None = None):
    """The job pipeline on the Mac (#259), in loops beside the Ask loop: find
    and score; resumes (decide, plan, build, save); applying (ATS, Naukri,
    Instahyre, and application mail); quick (Apply in my Chrome starts and
    "Save to my resumes folder")."""
    from .feed.job_loops import ApplyWork, JobLoops, QuickWork, ResumeWork

    chosen = model or settings.ask_model
    drafts = _draft_sync(settings, chosen)
    return JobLoops(
        jobs=_job_sync(settings, chosen),
        resumes=ResumeWork(
            resume_prep=_resume_prep(settings, chosen),
            tailor=_tailor_sync(settings, chosen),
            drafts=drafts,
        ),
        applying=ApplyWork(
            apply=_apply_sync(settings, chosen),
            portal_apply=_portal_apply(settings, chosen),
            job_mail=_job_mail_sync(settings, chosen),
        ),
        quick=QuickWork(chrome_apply=_chrome_apply(settings, chosen), drafts=drafts),
    )


def _chrome_apply(settings, model: str):
    """Apply in my Chrome (#243): Claude in the reader's own Chrome, on the
    Mac only (the server has no Chrome or screen)."""
    import sys
    from datetime import datetime as _dt

    from .feed.chrome_apply import ChromeApply, submit_policy
    from .feed.job_applications import SUBMIT as APPLY_SUBMIT
    from .feed.job_applications import application_target
    from .feed.job_apply import apply_mode
    from .feed.prep_progress import local_zone
    from .sources.chrome_driver import ClaudeInChrome

    if not settings.chrome_apply or sys.platform != "darwin":
        return None
    zone = local_zone(settings.timezone)
    # When the Greenhouse / Lever / Ashby lane (#197) submits by itself, the
    # jobs it takes are never queued here too (one application per job).
    skip = None
    if apply_mode(settings.auto_apply) == APPLY_SUBMIT:
        skip = lambda posting: application_target(posting) is not None  # noqa: E731
    return ChromeApply(
        settings.db,
        ClaudeInChrome(model),
        today=lambda: _dt.now(zone).date(),
        workdir=Path.home() / ".local" / "state" / "daily-agent" / "chrome-apply",
        notify=_telegram_notifier(settings),
        feed_url=settings.feed_url,
        auto=settings.chrome_apply_auto,
        per_day=settings.chrome_apply_per_day,
        submit=submit_policy(settings.chrome_apply_submit),
        skip=skip,
    )


def _draft_sync(settings, model: str):
    """Tailored resumes written and saved as PDFs (#220), in the resume loop on
    the Mac, and copied to the resumes folder there (#228). Chrome loads only
    when a resume is saved."""
    from datetime import datetime as _dt

    from .agents.resume_writer import write_resume, write_tex_body
    from .feed.prep_progress import local_zone
    from .feed.resume_drafts import DraftSync
    from .sources.latex_resume import LatexKit
    from .sources.resume_pdf import html_to_pdf

    zone = local_zone(settings.timezone)
    latex = LatexKit(settings.resume_latex_dir) if settings.resume_latex_dir else None
    return DraftSync(
        settings.db,
        lambda request: write_resume(model, request),
        html_to_pdf,
        today=lambda: _dt.now(zone).date(),
        latex=latex,
        write_tex=lambda request: write_tex_body(model, request),
        export_dir=settings.resume_export_dir,
    )


def _resume_prep(settings, model: str):
    """Approved jobs' resumes settled on the Mac (#233): a resume planned and
    built from the experience bank (#268), finalised by itself once it reads
    correctly (#258, DAILY_AGENT_AUTO_FINALISE). None when
    DAILY_AGENT_AUTO_TAILOR is off. Its Claude calls are the tailor's and the
    writer's; ``model`` is unused here."""
    if not settings.auto_tailor:
        return None
    from .feed.resume_prep import ResumePrep
    from .sources.resume_pdf import html_to_pdf

    return ResumePrep(
        settings.db,
        auto_finalise=settings.auto_finalise,  # #258
        to_pdf=html_to_pdf,  # an HTML draft is printed for the parse check
    )


def _tailor_sync(settings, model: str):
    """Resume tailoring plans per job (#216), made from the experience bank
    (#268) in the resume loop on the Mac."""
    from datetime import datetime as _dt

    from .agents.resume_tailor import tailor_resume
    from .feed.prep_progress import local_zone
    from .feed.resume_tailoring import TailorSync

    zone = local_zone(settings.timezone)
    return TailorSync(
        settings.db,
        lambda request: tailor_resume(model, request),
        today=lambda: _dt.now(zone).date(),
        min_score=settings.job_min_score,
        per_run=settings.tailor_per_run,
        auto=False,  # approved jobs' plans come from the resume prep (#233)
    )


def _job_mail_sync(settings, model: str):
    """Applications updated from email (#196): only where Gmail is connected
    (the Mac); None elsewhere."""
    if not settings.gmail_refresh_token:
        return None
    from .agents.application_mail import classify_mail
    from .feed.job_mail import JobMailSync
    from .feed.prep_progress import local_zone
    from .sources.gmail import Gmail

    return JobMailSync(
        settings.db,
        Gmail(
            settings.gmail_client_id,
            settings.gmail_client_secret,
            settings.gmail_refresh_token,
        ),
        lambda request: classify_mail(model, request),
        zone=local_zone(settings.timezone),
        notify=_telegram_notifier(settings),
        feed_url=settings.feed_url,
    )


def _research_sync(settings, model: str):
    """Company research from the web (#187), done in the Ask loop on the Mac."""
    from datetime import datetime as _dt

    from .agents.company_researcher import research_company
    from .feed.company_research import ResearchSync
    from .feed.prep_progress import local_zone

    zone = local_zone(settings.timezone)
    return ResearchSync(
        settings.db,
        lambda request: research_company(model, request),
        today=lambda: _dt.now(zone).date(),
    )


def _job_sync(settings, model: str):
    """The jobs inbox (#192): find jobs and score them, in the jobs loop on the
    Mac. Sources plug in here (LinkedIn alerts, job boards: later issues)."""
    from datetime import datetime as _dt

    from .agents.job_matcher import match_job
    from .feed.job_sync import JobSync
    from .feed.prep_progress import local_zone
    from .sources.ats_boards import board_sources

    zone = local_zone(settings.timezone)
    sources = []
    # LinkedIn job emails (#195): only where Gmail is connected (the Mac), so
    # LinkedIn's guest pages are read from the home IP, never the server.
    if settings.gmail_refresh_token:
        sources.append(_linkedin_alerts(settings))
    # LinkedIn's public job search (#257), logged out: also from the home IP
    # only, so only where claude runs (the Mac), never the server.
    if settings.linkedin_search and claude_available():
        sources.append(_linkedin_search(settings))
    sources.extend(_portal_sources(settings))
    return JobSync(
        settings.db,
        sources=[
            *sources,
            *board_sources(settings.db, hours=settings.job_board_hours),
        ],
        score=lambda request: match_job(model, request),
        today=lambda: _dt.now(zone).date(),
        min_score=settings.job_min_score,
        auto_approve=settings.job_auto_approve_score,  # #258
        parallel=settings.job_score_parallel,
    )


def _apply_sync(settings, model: str, *, headless: bool | None = None):
    """Applications for approved Greenhouse / Lever / Ashby jobs (#197),
    prepared and sent on the Mac in the applying loop. Playwright loads only when
    a form is opened, so the feed server never imports it."""
    from datetime import datetime as _dt

    from .agents.application_writer import write_answers
    from .feed.job_apply import ApplySync
    from .feed.prep_progress import local_zone
    from .sources.ats_apply import PlaywrightForm

    zone = local_zone(settings.timezone)
    hidden = settings.apply_headless if headless is None else headless
    return ApplySync(
        settings.db,
        lambda: PlaywrightForm(headless=hidden),
        lambda request: write_answers(model, request),
        today=lambda: _dt.now(zone).date(),
        mode=settings.auto_apply,
        review=settings.apply_review,
        per_day=settings.auto_apply_per_day,
        zone=zone,
        notify=_telegram_notifier(settings),
        feed_url=settings.feed_url,
    )


def _portal_sources(settings, *, headless: bool = True):
    """Naukri and Instahyre (#236), read from the session `jobs login` saved:
    only where that session exists (the Mac), never on the server."""
    from .sources.job_portals import PROFILE_DIR, chrome, portal_sources

    if not settings.job_portals or not PROFILE_DIR.is_dir():
        return []
    return portal_sources(
        settings.db,
        hours=settings.job_portal_hours,
        reads=settings.job_portal_reads,
        searches=settings.naukri_searches,
        browser=chrome(headless=headless),
    )


def _instahyre_apply(settings, *, headless: bool = True):
    """Instahyre jobs applied to on Instahyre (#238), from the session `jobs
    login` saved: only where it exists (the Mac), never on the server."""
    from .feed.prep_progress import local_zone
    from .sources.job_portals import PROFILE_DIR, chrome
    from .sources.portal_apply import InstahyreApply

    if (
        not (settings.job_portals and settings.instahyre_apply)
        or not PROFILE_DIR.is_dir()
    ):
        return None
    return InstahyreApply(
        settings.db,
        browser=chrome(headless=headless),
        min_score=settings.job_min_score,
        per_day=settings.instahyre_apply_per_day,
        zone=local_zone(settings.timezone),
    )


def _naukri_apply(settings, model: str, *, headless: bool = True):
    """Naukri jobs applied to on Naukri (#240), the recruiter's questions
    answered by Claude (``model``): only where the `jobs login` session
    exists (the Mac), never on the server."""
    from .agents.application_writer import write_answers
    from .feed.prep_progress import local_zone
    from .sources.job_portals import PROFILE_DIR, chrome
    from .sources.portal_apply import NaukriApply

    if not (settings.job_portals and settings.naukri_apply) or not PROFILE_DIR.is_dir():
        return None
    return NaukriApply(
        settings.db,
        write=lambda request: write_answers(model, request),
        browser=chrome(headless=headless),
        min_score=settings.job_min_score,
        per_day=settings.naukri_apply_per_day,
        zone=local_zone(settings.timezone),
    )


def _portal_apply(settings, model: str) -> list:
    """The sites the Mac applies on, in the applying loop (#238, #240)."""
    sites = (_instahyre_apply(settings), _naukri_apply(settings, model))
    return [site for site in sites if site is not None]


def _linkedin_alerts(settings):
    """LinkedIn's job emails, read through the connected Gmail (#195)."""
    from .feed.job_postings import JobPostings
    from .sources.gmail import Gmail
    from .sources.linkedin_alerts import LinkedInAlerts

    return LinkedInAlerts(
        Gmail(
            settings.gmail_client_id,
            settings.gmail_client_secret,
            settings.gmail_refresh_token,
        ),
        JobPostings(settings.db),
    )


def _linkedin_search(settings):
    """LinkedIn's public job search, logged out, for the job profile (#257)."""
    from .sources.linkedin_search import LinkedInSearch

    return LinkedInSearch(
        settings.db,
        every=timedelta(hours=settings.linkedin_search_hours),
        per_check=settings.linkedin_search_queries,
        pages=settings.linkedin_search_pages,
        max_new=settings.linkedin_search_new,
    )


def _message_sync(settings):
    """Message channels connected on this machine (#174); None if none are."""
    from .feed.messages import MessageSync

    connectors = []
    if settings.gmail_refresh_token:
        from .sources.gmail import Gmail

        connectors.append(
            Gmail(
                settings.gmail_client_id,
                settings.gmail_client_secret,
                settings.gmail_refresh_token,
            )
        )
    if settings.whatsapp_token:
        from .sources.whatsapp import WhatsApp

        connectors.append(WhatsApp(settings.whatsapp_token, url=settings.whatsapp_url))
    if not connectors:
        return None
    from datetime import datetime as _dt

    from .feed.follow_ups import reconcile
    from .feed.job_search import JobSearch
    from .feed.prep_progress import local_zone

    zone = local_zone(settings.timezone)
    from .agents.contact_extractor import extract_contacts
    from .agents.outreach_finder import find_outreach
    from .feed.contact_import import ChatRequests

    sync = MessageSync(settings.db, connectors)
    sync.requests = ChatRequests(
        settings.db,
        extract=lambda request: extract_contacts(settings.ask_model, request),
        find=lambda request: find_outreach(settings.ask_model, request),
        today=lambda: _dt.now(zone).date(),
        clock=lambda: _dt.now(zone),
    )
    jobs = JobSearch(settings.db)
    # What was sent and received updates contacts and follow-ups (#179).
    sync.after = lambda: reconcile(
        jobs, sync.store, zone=zone, today=_dt.now(zone).date()
    )
    return sync


_GMAIL_GUIDE = """\
Connect Gmail (one-time, on this Mac):

1. Open https://console.cloud.google.com/ and create (or pick) a project.
2. APIs & Services → Library → enable the "Gmail API".
3. APIs & Services → OAuth consent screen: External, add yourself as a test
   user, then "Publish app" (In production) so the sign-in doesn't expire
   after 7 days. Google warns the app isn't verified; it's your own app.
4. Credentials → Create credentials → OAuth client ID → "Desktop app".
   Copy its Client ID and Client secret here.

The app may read and send mail (gmail.readonly + gmail.send). It only reads
mail with the people you add in the app, and LinkedIn's job alert emails (to
find jobs for the Jobs page; your LinkedIn account isn't used). It only sends
what you send.
"""


@messages_app.command("connect")
def messages_connect(
    channel: str = typer.Argument(..., help="gmail or whatsapp"),
    env_file: Path = typer.Option(Path(".env"), help="The .env file to save to."),
) -> None:
    """Connect a message channel (one-time setup)."""
    if channel == "whatsapp":
        _connect_whatsapp(env_file)
        return
    if channel != "gmail":
        console.print("Connect gmail or whatsapp.", style="red")
        raise typer.Exit(1)
    import http.server
    import secrets as _secrets
    import threading
    import webbrowser
    from urllib.parse import parse_qs, urlsplit

    from .sources.gmail import consent_url, exchange_code, pkce_pair

    console.print(_GMAIL_GUIDE, markup=False)
    client_id = typer.prompt("Client ID").strip()
    client_secret = typer.prompt("Client secret", hide_input=True).strip()
    verifier, challenge = pkce_pair()
    state = _secrets.token_urlsafe(16)
    got: dict[str, str] = {}

    class Catch(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - http.server's name
            query = parse_qs(urlsplit(self.path).query)
            got.update({k: v[0] for k, v in query.items()})
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(
                b"Done. You can close this tab and go back to the terminal."
            )

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Catch)
    redirect = f"http://127.0.0.1:{server.server_port}"
    thread = threading.Thread(target=server.handle_request, daemon=True)
    thread.start()
    url = consent_url(client_id, redirect, challenge, state)
    console.print(
        f"Opening Google's sign-in page. If it doesn't open:\n{url}", markup=False
    )
    webbrowser.open(url)
    thread.join(timeout=300)
    server.server_close()
    if got.get("state") != state or "code" not in got:
        console.print(
            f"Sign-in didn't finish ({got.get('error', 'no reply')}).",
            style="red",
            markup=False,
        )
        raise typer.Exit(1)
    token = exchange_code(
        client_id, client_secret, got["code"], redirect_uri=redirect, verifier=verifier
    )
    _save_env(
        env_file,
        {
            "DAILY_AGENT_GMAIL_CLIENT_ID": client_id,
            "DAILY_AGENT_GMAIL_CLIENT_SECRET": client_secret,
            "DAILY_AGENT_GMAIL_REFRESH_TOKEN": token,
        },
    )
    console.print(
        f"Gmail connected; saved to {env_file}. Restart the feed server "
        "(launchctl kickstart -k gui/$UID/com.daily-agent.web) to start syncing.",
        markup=False,
    )


def _connect_whatsapp(env_file: Path) -> None:
    """Install the WhatsApp daemon, scan its QR code, keep it running (#174)."""
    import os
    import secrets as _secrets
    import shutil
    import subprocess

    root = Path(__file__).resolve().parents[2]
    folder = root / "whatsapp"
    if shutil.which("node") is None or shutil.which("npm") is None:
        console.print("WhatsApp needs Node.js (node and npm on PATH).", style="red")
        raise typer.Exit(1)
    console.print(
        "WhatsApp connects as a linked device of your phone (like WhatsApp Web).\n"
        "It reads only chats with the numbers you add in the app, and only sends "
        "what you send. It's not an official API: keep it to normal, personal use.\n",
        markup=False,
    )
    console.print("Installing the WhatsApp daemon's packages (a minute)…", markup=False)
    subprocess.run(
        ["npm", "install", "--omit=dev", "--no-audit", "--no-fund"],
        cwd=folder,
        check=True,
    )
    token = get_settings().whatsapp_token or _secrets.token_urlsafe(32)
    _save_env(env_file, {"DAILY_AGENT_WHATSAPP_TOKEN": token})
    console.print("Scan the QR code with your phone:", markup=False)
    subprocess.run(
        ["node", "server.js", "--login"],
        cwd=folder,
        env={**os.environ, "DAILY_AGENT_WHATSAPP_TOKEN": token},
        check=True,
    )
    subprocess.run([str(root / "scripts" / "install-whatsapp-launchd.sh")], check=True)
    console.print(
        "WhatsApp connected. Restart the feed server "
        "(launchctl kickstart -k gui/$UID/com.daily-agent.web) to start syncing.",
        markup=False,
    )


@messages_app.command("sync")
def messages_sync() -> None:
    """Send queued messages and fetch new ones now."""
    settings = get_settings()
    sync = _message_sync(settings)
    if sync is None:
        console.print("No message channel is connected here.", markup=False)
        raise typer.Exit(1)
    sync.every = timedelta(0)
    report = asyncio.run(sync.run_once())
    console.print(
        f"{report.written} new or sent message(s)"
        + (f", {report.failed} failed" if report.failed else "")
        + ".",
        markup=False,
    )
    for error in report.errors:
        console.print(f"  {error}", markup=False)


@messages_app.command("status")
def messages_status() -> None:
    """Which channels are connected, and when they last synced."""
    from .feed.messages import CHANNELS, MessageStore

    store = MessageStore(get_settings().db)
    for channel, name in CHANNELS.items():
        state = store.sync_state(channel)
        if state is None:
            console.print(f"{name}: not connected", markup=False)
        else:
            console.print(
                f"{name}: {state.account or '?'} · last sync {state.synced_at or 'never'}"
                + (f" · error: {state.error}" if state.error else ""),
                markup=False,
            )


def _assistant_sync(settings, model: str):
    """The in-app assistant (#173), answered in the Ask loop on the Mac."""
    from datetime import datetime

    from .agents.assistant_agent import run_agent
    from .feed.assistant import AssistantSync
    from .feed.prep_progress import local_zone

    zone = local_zone(settings.timezone)
    return AssistantSync(
        settings.db,
        lambda request: run_agent(model, request),
        today=lambda: datetime.now(zone).date(),
    )


@questions_app.command("list")
def questions_list(
    limit: int = typer.Option(20, help="Show the N most recent questions."),
) -> None:
    """Recent questions and whether Claude has answered them."""
    questions = _question_sync(get_settings()).store.recent(limit)
    if not questions:
        console.print("No questions asked yet.")
    for q in questions:
        state = "answered" if q.answered else q.state
        if q.retrying:
            state = f"retrying ({q.error})"
        elif q.failed:
            state = f"failed ({q.error})"
        console.print(
            f"{q.asked_at:%Y-%m-%d %H:%M}  {state:<9}  {q.key}  "
            f"{' '.join(q.question.split())[:80]}",
            markup=False,
        )


@questions_app.command("answer")
def questions_answer(
    limit: int = typer.Option(None, help="Answer at most N questions (default 3)."),
    model: str = typer.Option(None, help="Claude Code model (default: ask_model)."),
) -> None:
    """Answer waiting questions and mock-interview turns now (and send their
    Telegram messages)."""
    settings = get_settings()
    report = asyncio.run(_question_sync(settings, model).run_once(limit=limit))
    console.print(
        f"Answered {report.written} question(s)"
        + (f", {report.remaining} still waiting" if report.remaining else "")
        + (f"; cost ${SPEND.cost_usd:.2f}" if SPEND.calls else "")
        + "."
    )
    if not settings.telegram_enabled:
        console.print("Telegram isn't configured, so no message was sent.")
    for error in report.errors:
        console.print(f"  [dim]{error}[/dim]", markup=False)


@resume_app.command("check")
def resume_check_cmd(
    files: list[Path] = typer.Argument(
        None, help="PDFs to check; none: every resume stored in the app."
    ),
) -> None:
    """Read resumes the way ATS and job sites do and list what they'd get
    wrong: junk characters, words run together or split across lines,
    contact details only as links. Exits 1 if a problem would garble the
    text."""
    from .feed import resume_check
    from .feed.resume import Resumes

    checked: list[tuple[str, list]] = []
    if files:
        for path in files:
            checked.append((str(path), resume_check.check(path.read_bytes())))
    else:
        resumes = Resumes(get_settings().db)
        for r in resumes.all():
            checked.append((r.label, list(resumes.check(r.id))))
        if not checked:
            console.print("No resumes uploaded yet.")
    bad = False
    for label, problems in checked:
        if not problems:
            console.print(f"[green]✓[/green] {label}: reads cleanly", soft_wrap=True)
            continue
        bad = bad or any(p.blocking for p in problems)
        console.print(f"[red]✗[/red] {label}", soft_wrap=True)
        for p in problems:
            console.print(f"    - {p.message}", highlight=False, soft_wrap=True)
    raise typer.Exit(1 if bad else 0)


@jobs_app.command("run")
def jobs_run(
    limit: int = typer.Option(None, help="Score at most N jobs (default 3)."),
    model: str = typer.Option(None, help="Claude Code model (default: ask_model)."),
    force: bool = typer.Option(False, help="Check every source, even if not due."),
) -> None:
    """Find jobs from the sources that are due, then score new ones now."""
    settings = get_settings()
    sync = _job_sync(settings, model or settings.ask_model)

    async def run():
        found = await sync.find(force=force)
        scored = await sync.score_new(limit=limit or sync.per_run)
        return found, scored

    found, scored = asyncio.run(run())
    console.print(
        f"Checked {found.checked} source(s), found {found.queued} new job(s); "
        f"scored {scored.written}"
        + (f", {scored.failed} failed" if scored.failed else "")
        + (f", {scored.remaining} still waiting" if scored.remaining else "")
        + (f"; cost ${SPEND.cost_usd:.2f}" if SPEND.calls else "")
        + "."
    )
    if sync.profiles.get().is_empty and sync.resumes.current() is None:
        console.print(
            "No job profile or resume yet, so nothing was scored: set them up "
            "at /jobs/profile and /resume."
        )
    for error in found.errors + scored.errors:
        console.print(f"  [dim]{error}[/dim]", markup=False)


@jobs_app.command("apply")
def jobs_apply(
    posting_id: str = typer.Argument(..., help="The job's id (see jobs list)."),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Prepare and fill the form now, take a screenshot; never submits.",
    ),
    screenshot: Path = typer.Option(
        None, help="Where to save the dry run's screenshot (default: ./apply-<id>.jpg)."
    ),
    show: bool = typer.Option(False, "--show", help="Show the browser window."),
    model: str = typer.Option(None, help="Claude Code model (default: ask_model)."),
) -> None:
    """Apply for a Greenhouse / Lever / Ashby job (#197): prepare its
    application for review in the app, or with --dry-run fill the form end to
    end and save a screenshot. Nothing is ever submitted from here."""
    from .feed.job_applications import SOURCES, ApplicationError

    settings = get_settings()
    sync = _apply_sync(
        settings, model or settings.ask_model, headless=False if show else None
    )
    try:
        if dry_run:
            app = asyncio.run(sync.dry_run(posting_id))
        else:
            app = asyncio.run(sync.prepare_now(posting_id))
    except KeyError:
        console.print(f"No job {posting_id} (see: daily-agent jobs list).")
        raise typer.Exit(1)
    except ApplicationError as exc:
        console.print(str(exc), style="red", markup=False)
        raise typer.Exit(2)
    for f in app.fields:
        mark = "!" if f.blocking else ("*" if f.required else " ")
        value = f.value.replace("\n", " / ")
        value = value if len(value) <= 90 else value[:89] + "…"
        origin = SOURCES.get(f.source, "")
        console.print(
            f"{mark} {f.label[:60]}: {value or '—'}"
            + (f"  [{origin}]" if origin else "")
            + (f"  ({f.note})" if f.note else ""),
            markup=False,
            soft_wrap=True,
        )
    console.print(
        f"{app.state_label}: {app.result or app.error or app.url}", markup=False
    )
    if dry_run:
        shot = sync.applications.screenshot(app.id)
        if shot:
            path = screenshot or Path(f"apply-{posting_id}.jpg")
            path.write_bytes(shot)
            console.print(f"Screenshot: {path}", markup=False)
    else:
        console.print(f"Review it in the app: /jobs/{posting_id}/apply", markup=False)
    if SPEND.calls:
        console.print(f"Claude cost ${SPEND.cost_usd:.2f}.")


@jobs_app.command("list")
def jobs_list(
    state: str = typer.Option(
        "scored",
        help="new, scored, approved (Resume), ready, applied, skipped, failed or expired.",
    ),
    limit: int = typer.Option(20, help="Show at most N jobs."),
) -> None:
    """Jobs in the inbox in one state (matches: best first)."""
    from .feed.job_postings import NEW, SCORED, STATES, JobPostings

    if state not in STATES:
        console.print(
            f"[red]Unknown state {state!r}[/red]; one of {', '.join(STATES)}."
        )
        raise typer.Exit(2)
    postings = JobPostings(get_settings().db).by_state(
        state, best_first=state in (NEW, SCORED), limit=limit
    )
    if not postings:
        console.print(f"No {state} jobs.")
    for p in postings:
        score = f"{p.score:>3}" if p.score is not None else "  -"
        place = f" · {p.location}" if p.location else ""
        console.print(
            f"{score}  {p.found_at:%Y-%m-%d}  {p.company} — {p.title}{place}  "
            f"[{p.source_label}]  {p.id}",
            markup=False,
        )
        if p.verdict:
            console.print(f"       {p.verdict}", markup=False)
        if p.skip_reason:
            console.print(f"       skipped: {p.skip_reason}", markup=False)


@jobs_app.command("watch")
def jobs_watch(
    url: str = typer.Argument(
        ..., help="The company's Greenhouse, Lever or Ashby link."
    ),
    company: str = typer.Option(
        "", help="The company's name (default: from the link)."
    ),
) -> None:
    """Watch a company's careers board for new jobs (#194)."""
    from .feed.job_boards import BoardError, JobBoards

    try:
        board = JobBoards(get_settings().db).add(url, company)
    except BoardError as exc:
        console.print(str(exc), style="red", markup=False)
        raise typer.Exit(2)
    console.print(
        f"Watching {board.company}'s {board.ats_label} board ({board.careers_url}). "
        "It's read on the Mac's next jobs pass (or now: daily-agent jobs run).",
        markup=False,
    )


@jobs_app.command("unwatch")
def jobs_unwatch(
    board: str = typer.Argument(..., help="The board's link or id (see jobs boards)."),
) -> None:
    """Stop watching a careers board (the jobs it found stay)."""
    from .feed.job_boards import BoardError, JobBoards, parse_board_link

    boards = JobBoards(get_settings().db)
    found = boards.get(board)
    if found is None:
        try:
            found = boards.find(parse_board_link(board))
        except BoardError:
            found = None
    if found is None:
        console.print(f"Not watching {board}.", markup=False)
        raise typer.Exit(1)
    boards.remove(found.id)
    console.print(f"Stopped watching {found.company}'s {found.ats_label} board.")


@jobs_app.command("boards")
def jobs_boards() -> None:
    """The careers boards being watched, and how each one's last check went."""
    from .feed.job_boards import JobBoards

    boards = JobBoards(get_settings().db).boards()
    if not boards:
        console.print("No boards watched yet: daily-agent jobs watch <link>.")
    for b in boards:
        if b.last_checked_at is None:
            state = "not checked yet"
        else:
            state = f"checked {b.last_checked_at:%Y-%m-%d %H:%M} UTC: " + (
                f"error: {b.last_error}"
                if b.last_error
                else f"{b.open_count} open, {b.match_count} fit, {b.last_new} new"
            )
        console.print(
            f"{b.id}  {b.company} [{b.ats_label}]  {b.careers_url}\n       {state}",
            markup=False,
        )


@jobs_app.command("sources")
def jobs_sources() -> None:
    """Each job source: its last check, what it found, and any error."""
    from .feed.job_postings import JobPostings, source_label
    from .feed.prep_progress import local_zone

    settings = get_settings()
    zone = local_zone(settings.timezone)
    store = JobPostings(settings.db)
    totals = store.counts_by_source()
    states = {s.name: s for s in store.source_states()}
    for name in sorted(set(states) | set(totals)):
        state = states.get(name)
        if state is None or state.last_checked_at is None:
            checked = "never checked"
        else:
            checked = (
                f"last checked {state.last_checked_at.astimezone(zone):%Y-%m-%d %H:%M}"
                f", found {state.last_found} new"
            )
        console.print(
            f"{source_label(name)}: {checked}; {totals.get(name, 0)} job(s) in all",
            markup=False,
            soft_wrap=True,
        )
        if state is not None and state.last_error:
            console.print(f"  error: {state.last_error}", markup=False)
    if not (states or totals):
        console.print("No job sources have been checked yet.")
    if not settings.gmail_refresh_token:
        console.print(
            "LinkedIn job alerts: Gmail isn't connected on this machine "
            "(daily-agent messages connect gmail).",
            markup=False,
        )
    if not _portal_sources(settings):
        console.print(
            "Naukri / Instahyre: no saved session on this machine "
            "(daily-agent jobs login).",
            markup=False,
        )


@jobs_app.command("alerts")
def jobs_alerts(
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Show what would be added; store nothing."
    ),
    days: int = typer.Option(7, help="With --dry-run: look back N days."),
    enrich: int = typer.Option(
        3, help="With --dry-run: read the LinkedIn job page of up to N jobs (0: none)."
    ),
) -> None:
    """LinkedIn job alerts from Gmail (#195): check them now, or preview what
    they'd add with --dry-run."""
    from datetime import timezone as _tz

    from .feed.job_postings import APPLY_KINDS

    settings = get_settings()
    if not settings.gmail_refresh_token:
        console.print(
            "Gmail isn't connected here: run `daily-agent messages connect gmail` "
            "first.",
            markup=False,
        )
        raise typer.Exit(1)
    if not dry_run:
        sync = _job_sync(settings, settings.ask_model)
        sync.sources = [s for s in sync.sources if s.name == "linkedin"]
        report = asyncio.run(sync.find(force=True))
        console.print(
            f"Found {report.queued} new job(s): {sync.sources[0].last_run.summary()}."
            " Claude scores them on the next pass (or run `daily-agent jobs run`).",
            markup=False,
            soft_wrap=True,
        )
        for error in report.errors:
            console.print(f"  [dim]{error}[/dim]", markup=False)
        return
    source = _linkedin_alerts(settings)
    source.enrich_limit = max(0, enrich)
    since = datetime.now(_tz.utc) - timedelta(days=max(1, days))
    try:
        found = asyncio.run(source.find(since=since))
    except Exception as exc:  # noqa: BLE001 - shown, nothing stored
        console.print(f"Couldn't read the alerts: {exc}", style="red", markup=False)
        raise typer.Exit(1)
    run = source.last_run
    console.print(
        f"{len(run.emails)} LinkedIn job email(s) in the last {days} day(s):",
        markup=False,
    )
    for subject in run.emails:
        console.print(f"  {subject}", markup=False, soft_wrap=True)
    console.print(f"Would add {len(found)} job(s):", markup=False)
    for new in found:
        place = f" · {new.location}" if new.location else ""
        how = APPLY_KINDS.get(new.apply_kind) or "apply: unknown"
        console.print(
            f"  {new.company} — {new.title}{place}  [{how}]",
            markup=False,
            soft_wrap=True,
        )
        details = [new.url]
        if new.apply_url:
            details.append(f"apply at {new.apply_url}")
        if new.description:
            details.append(f"{len(new.description):,} characters of description")
        if new.posted_at:
            details.append(f"posted {new.posted_at:%Y-%m-%d}")
        console.print("      " + "; ".join(details), markup=False, soft_wrap=True)
    console.print(f"{run.summary()}.", markup=False, soft_wrap=True)
    console.print("Dry run: nothing was stored.")


def _portal_names(site: str) -> tuple[str, ...]:
    from .sources.job_portals import PORTALS

    chosen = PORTALS if site == "all" else (site.strip().lower(),)
    if any(name not in PORTALS for name in chosen):
        console.print("--site is naukri, instahyre or all.", markup=False)
        raise typer.Exit(2)
    return chosen


async def _enter_pressed() -> None:
    """Returns once Enter is pressed here (never, without a terminal). A daemon
    thread reads it, so a window closed first doesn't leave the command
    waiting on the keyboard."""
    import threading

    loop = asyncio.get_running_loop()
    done = loop.create_future()

    def read() -> None:
        try:
            input()
        except EOFError:
            return  # no terminal: closing the window is the only way
        loop.call_soon_threadsafe(lambda: done.done() or done.set_result(None))

    threading.Thread(target=read, daemon=True).start()
    await done


def _check_portals(settings, names: tuple[str, ...], *, headless: bool = True) -> int:
    """Check the chosen job sites now and store what they add; print how each
    went. Returns how many sites failed."""
    from .feed.job_postings import source_label

    sync = _job_sync(settings, settings.ask_model)
    sync.sources = [
        s for s in _portal_sources(settings, headless=headless) if s.name in names
    ]
    report = asyncio.run(sync.find(force=True))
    failed = {error.split(":", 1)[0] for error in report.errors}
    for source in sync.sources:
        label = source_label(source.name)
        if source.name in failed:
            continue
        console.print(
            f"{label}: {source.last_run.summary()}.", markup=False, soft_wrap=True
        )
    for error in report.errors:
        console.print(f"  {error}", style="red", markup=False, soft_wrap=True)
    console.print(
        f"Added {report.queued} new job(s); Claude scores them on the next pass "
        "(or run `daily-agent jobs run`).",
        markup=False,
    )
    return len(failed)


@jobs_app.command("login")
def jobs_login(
    site: str = typer.Option("all", help="naukri, instahyre or all."),
    check: bool = typer.Option(
        True, help="Check the sites for jobs once you're logged in."
    ),
) -> None:
    """Log in to Naukri and Instahyre once, in the jobs browser on this Mac
    (#236). Its session is what `jobs portals` and the jobs loop read jobs with;
    run this again whenever a site signs you out."""
    from .sources.job_portals import PROFILE_DIR, open_for_login

    settings = get_settings()
    names = _portal_names(site)
    console.print(
        "A Chrome window opens on the login page"
        + ("s" if len(names) > 1 else "")
        + ". Log in, then close the window (or press Enter here).",
        markup=False,
    )
    asyncio.run(open_for_login(names, wait_for_enter=_enter_pressed))
    console.print(f"Session saved in {PROFILE_DIR}.", markup=False)
    if check and settings.job_portals:
        console.print("Checking the sites for jobs…", markup=False)
        if _check_portals(settings, names):
            raise typer.Exit(1)


@jobs_app.command("portals")
def jobs_portals(
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Show what would be added; store nothing."
    ),
    site: str = typer.Option("all", help="naukri, instahyre or all."),
    reads: int = typer.Option(
        None,
        help="Read at most N full posts per site (default: 3 with --dry-run, "
        "else job_portal_reads).",
    ),
    show: bool = typer.Option(False, "--show", help="Show the browser window."),
) -> None:
    """Naukri and Instahyre jobs from your logged-in session (#236): check them
    now, or preview what they'd add with --dry-run."""
    from .feed.job_postings import APPLY_KINDS, source_label
    from .sources.job_portals import PortalStopped

    settings = get_settings()
    names = _portal_names(site)
    sources = [
        s for s in _portal_sources(settings, headless=not show) if s.name in names
    ]
    if not sources:
        console.print(
            "No saved Naukri / Instahyre session here (or DAILY_AGENT_JOB_PORTALS "
            "is off): run `daily-agent jobs login` first.",
            markup=False,
        )
        raise typer.Exit(1)
    if not dry_run:
        if reads is not None:
            settings.job_portal_reads = max(0, reads)
        if _check_portals(settings, names, headless=not show):
            raise typer.Exit(1)
        return
    failed = 0
    for source in sources:
        source.reads = 3 if reads is None else max(0, reads)
        label = source_label(source.name)
        try:
            found = asyncio.run(source.find(since=None))
        except PortalStopped as exc:
            console.print(f"{label}: {exc}", style="red", markup=False, soft_wrap=True)
            failed += 1
            continue
        except Exception as exc:  # noqa: BLE001 - shown, nothing stored
            console.print(f"{label}: couldn't check: {exc}", style="red", markup=False)
            failed += 1
            continue
        console.print(
            f"{label}: {source.last_run.summary()}. Would add {len(found)}:",
            markup=False,
            soft_wrap=True,
        )
        for new in found:
            place = f" · {new.location}" if new.location else ""
            how = APPLY_KINDS.get(new.apply_kind) or f"apply on {label}"
            console.print(
                f"  {new.company} — {new.title}{place}  [{how}]",
                markup=False,
                soft_wrap=True,
            )
            details = [new.url, f"{len(new.description):,} characters of description"]
            if new.posted_at:
                details.append(f"posted {new.posted_at:%Y-%m-%d}")
            console.print("      " + "; ".join(details), markup=False, soft_wrap=True)
    console.print("Dry run: nothing was stored.")
    if failed:
        raise typer.Exit(1)


@jobs_app.command("instahyre-apply")
def jobs_instahyre_apply(
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Only check each job's page for Apply now."
    ),
    limit: int = typer.Option(3, help="Try at most N jobs."),
    show: bool = typer.Option(False, "--show", help="Show the browser window."),
) -> None:
    """Apply to waiting Instahyre jobs on Instahyre now (#238); the applying loop
    does this by itself. --dry-run clicks nothing."""
    settings = get_settings()
    _apply_on_site(
        _instahyre_apply(settings, headless=not show),
        "DAILY_AGENT_INSTAHYRE_APPLY",
        limit=limit,
        dry_run=dry_run,
    )


@jobs_app.command("naukri-apply")
def jobs_naukri_apply(
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Only check each job's page for Apply."
    ),
    limit: int = typer.Option(3, help="Try at most N jobs."),
    show: bool = typer.Option(False, "--show", help="Show the browser window."),
    model: str = typer.Option(None, help="Claude Code model (default: ask_model)."),
) -> None:
    """Apply to waiting Naukri jobs on Naukri now (#240), Claude answering the
    recruiter's questions; the applying loop does this by itself. --dry-run clicks
    nothing."""
    settings = get_settings()
    _apply_on_site(
        _naukri_apply(settings, model or settings.ask_model, headless=not show),
        "DAILY_AGENT_NAUKRI_APPLY",
        limit=limit,
        dry_run=dry_run,
    )


def _apply_on_site(applier, switch: str, *, limit: int, dry_run: bool) -> None:
    """``jobs instahyre-apply`` / ``jobs naukri-apply``: one pass, shown."""
    if applier is None:
        console.print(
            "Off here: no saved job-site session (`daily-agent jobs login`), or "
            f"{switch} / DAILY_AGENT_JOB_PORTALS is false.",
            markup=False,
        )
        raise typer.Exit(1)
    waiting = applier.waiting()
    console.print(
        f"{len(waiting)} {applier.label} job(s) waiting; {applier.applied_today()} "
        f"applied today (limit {applier.per_day}).",
        markup=False,
    )
    report = asyncio.run(applier.run_once(limit=max(1, limit), dry_run=dry_run))
    for tried in applier.tried:
        p, a = tried.posting, tried.attempt
        console.print(
            f"  {a.outcome}: {p.company} — {p.title}"
            + (f" ({a.why})" if a.why else ""),
            markup=False,
            soft_wrap=True,
        )
    for error in report.errors:
        console.print(f"  {error}", style="red", markup=False, soft_wrap=True)
    if dry_run:
        console.print("Dry run: nothing was clicked or changed.")
    if report.errors:
        raise typer.Exit(1)


@jobs_app.command("mail")
def jobs_mail(
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Show what each email would change; change nothing."
    ),
    days: int = typer.Option(30, help="With --dry-run: look back N days."),
    limit: int = typer.Option(
        20, help="Read at most N emails with Claude (each one is a call)."
    ),
    model: str = typer.Option(None, help="Claude Code model (default: ask_model)."),
) -> None:
    """Applications updated from email (#196): scan Gmail and act now, or
    preview it on the real inbox with --dry-run."""
    settings = get_settings()
    sync = _job_mail_sync(settings, model or settings.ask_model)
    if sync is None:
        console.print(
            "Gmail isn't connected here: run `daily-agent messages connect gmail` "
            "first.",
            markup=False,
        )
        raise typer.Exit(1)
    if dry_run:
        try:
            found = asyncio.run(sync.preview(days=days, limit=max(0, limit)))
        except Exception as exc:  # noqa: BLE001 - shown, nothing stored
            console.print(f"Couldn't read the mail: {exc}", style="red", markup=False)
            raise typer.Exit(1)
        _print_mail_preview(found, sync, days)
        return
    report = asyncio.run(sync.run_once(limit=max(1, limit), force=True))
    console.print(
        f"Found {report.queued} new application email(s); {report.written} changed "
        "your applications"
        + (f", {report.failed} couldn't be read" if report.failed else "")
        + (f", {report.remaining} still waiting" if report.remaining else "")
        + (f"; cost ${SPEND.cost_usd:.2f}" if SPEND.calls else "")
        + ".",
        markup=False,
    )
    counts = sync.store.counts()
    if counts:
        console.print(
            "So far: " + ", ".join(f"{n} {what}" for what, n in sorted(counts.items())),
            markup=False,
        )
    for error in report.errors:
        console.print(f"  [dim]{error}[/dim]", markup=False)


def _print_mail_preview(found, sync, days: int) -> None:
    def line(text: str, indent: int = 0) -> None:
        console.print(" " * indent + text, markup=False, soft_wrap=True)

    line(f"{len(found)} application email(s) in the last {days} day(s), oldest first:")
    for p in found:
        mail = p.mail
        when = mail.at.astimezone(sync.zone).strftime("%Y-%m-%d %H:%M")
        line(f"{when}  {mail.sender}  “{mail.subject}”")
        if p.handled is not None:
            h = p.handled
            what = h.result or h.state
            done = "; ".join(h.actions) or h.error
            line(f"already handled: {what}" + (f" ({done})" if done else ""), 6)
        elif p.skipped:
            line(f"skipped: {p.skipped}", 6)
        elif p.later:
            line("not read: past --limit", 6)
        elif p.error:
            line(f"couldn't read it: {p.error}", 6)
        else:
            v, plan = p.verdict, p.plan
            line(f"→ {v.kind_label} ({v.confidence}): {v.summary}", 6)
            if plan.acts:
                line(f"would update {plan.name}: " + "; ".join(plan.describe()), 6)
            else:
                about = f" ({plan.name})" if plan.name else ""
                line(f"would only note it{about}: {plan.reason}", 6)
    line(
        "Dry run: nothing was changed"
        + (f"; cost ${SPEND.cost_usd:.2f}" if SPEND.calls else "")
        + "."
    )


@app.command(name="telegram-check")
def telegram_check() -> None:
    """Send a test message to the configured Telegram chat."""
    settings = get_settings()
    if not settings.telegram_enabled:
        console.print("[red]Telegram bot token or chat ID is missing.[/red]")
        raise typer.Exit(1)
    channel = TelegramChannel(settings.telegram_bot_token, settings.telegram_chat_id)
    try:
        channel.send_text("daily-agent insight delivery is connected.")
    except TelegramError as exc:
        console.print(f"[red]Telegram error:[/red] {exc}")
        raise typer.Exit(1)
    finally:
        channel.close()
    console.print("[green]Telegram connected.[/green]")


@app.command(name="telegram-auth")
def telegram_auth() -> None:
    """Authorize the MTProto session used to create insight channels."""
    settings = get_settings()
    if not settings.telegram_api_id or not settings.telegram_api_hash:
        console.print("[red]Telegram API ID or API hash is missing.[/red]")
        raise typer.Exit(1)
    from telethon.sync import TelegramClient

    client = TelegramClient(
        settings.telegram_session,
        int(settings.telegram_api_id),
        settings.telegram_api_hash,
    )
    client.start()
    me = client.get_me()
    client.disconnect()
    console.print(
        f"[green]Authorized[/green] as {me.first_name} (@{me.username or me.id})."
    )


@app.command(name="telegram-reap")
def telegram_reap(
    idle_days: int = typer.Option(
        None, help="Delete insight channels unused for at least N days."
    ),
) -> None:
    """Delete stale auto-created insight channels."""
    settings = get_settings()
    if not settings.telegram_mtproto_enabled:
        console.print("[red]Telegram MTProto is not configured.[/red]")
        raise typer.Exit(1)
    days = idle_days if idle_days is not None else settings.channel_reap_idle_days
    reaped = reap_stale(
        ChannelRegistry(settings.db),
        TelethonProvisioner(
            api_id=settings.telegram_api_id,
            api_hash=settings.telegram_api_hash,
            session=settings.telegram_session,
            bot_username=settings.telegram_bot_username,
        ),
        days,
    )
    if reaped:
        console.print(
            f"[green]Reaped[/green] {len(reaped)} channel(s): {', '.join(reaped)}."
        )
    else:
        console.print(f"No channels idle for {days}+ days.")


@db_app.command("info")
def db_info() -> None:
    """Show which database the stores use and how many rows each table has."""
    settings = get_settings()
    console.print(f"Database: {display_url(settings.db)}")
    for name, count in table_counts(settings.db).items():
        console.print(f"  {name}: {'-' if count is None else count}")


@db_app.command("copy")
def db_copy(
    source: str = typer.Argument(..., help="Database to copy from: a SQLite path."),
    to: str = typer.Option(
        "",
        "--to",
        help="Database URL to copy into (default: DAILY_AGENT_DATABASE_URL).",
    ),
    replace: bool = typer.Option(
        False, "--replace", help="Empty the target's store tables first."
    ),
) -> None:
    """Copy every store table into another database, e.g. SQLite into Postgres.

    Copy a snapshot of the live file, not the file the sweep is writing to:
    `cp daily_agent.db /tmp/` first.
    """
    target = to or get_settings().database_url
    if not target:
        console.print(
            "[red]No target: pass --to or set DAILY_AGENT_DATABASE_URL.[/red]"
        )
        raise typer.Exit(1)
    try:
        report = copy_database(source, target, replace=replace)
    except CopyError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1) from exc
    console.print(f"Copied into {display_url(target)}:")
    for name, count in report.copied.items():
        console.print(f"  {name}: {count}")
    if report.missing_in_source:
        console.print(
            f"Not in the source (left empty): {', '.join(report.missing_in_source)}"
        )
    if report.left_behind:
        console.print(f"Not store tables (not copied): {', '.join(report.left_behind)}")


# --- deploy on merge (issue #128) ------------------------------------------------ #

AUTODEPLOY_STATE = Path.home() / ".local" / "state" / "daily-agent"


def _autodeploy(settings, role: str):
    import shutil

    import httpx

    from .autodeploy import AutoDeploy

    uv = shutil.which("uv") or str(Path.home() / ".local" / "bin" / "uv")
    return AutoDeploy(
        role,
        Path(__file__).resolve().parents[2],  # the checkout this code runs from
        state_dir=AUTODEPLOY_STATE,
        http=httpx.Client(timeout=20.0, follow_redirects=True),
        notify=_telegram_notifier(settings),
        server_url=settings.feed_url,
        database_url=settings.database_url,
        uv=uv,
    )


ROLE_OPTION = typer.Option(..., "--role", help="server (the feed server) or mac.")


@autodeploy_app.command("run")
def autodeploy_run(role: str = ROLE_OPTION) -> None:
    """One pass: deploy main here if it's new and both CI checks passed."""
    from .autodeploy import QUIET, DeployError

    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        outcome = _autodeploy(get_settings(), role).once()
    except (DeployError, ValueError) as exc:
        console.print(f"{stamp} error: {exc}", markup=False)
        raise typer.Exit(1)
    if outcome not in QUIET:
        console.print(f"{stamp} {outcome}", markup=False)


@autodeploy_app.command("pause")
def autodeploy_pause() -> None:
    """Stop deploying on merge on this machine until `autodeploy resume`."""
    AUTODEPLOY_STATE.mkdir(parents=True, exist_ok=True)
    (AUTODEPLOY_STATE / "autodeploy.paused").touch()
    console.print("Deploy on merge is paused on this machine.")


@autodeploy_app.command("resume")
def autodeploy_resume() -> None:
    """Deploy on merge again (the next pass catches up with main)."""
    (AUTODEPLOY_STATE / "autodeploy.paused").unlink(missing_ok=True)
    console.print("Deploy on merge is on.")


@autodeploy_app.command("status")
def autodeploy_status() -> None:
    """Paused or not, the commit running here, and commits never to deploy."""
    from .autodeploy import State

    paused = (AUTODEPLOY_STATE / "autodeploy.paused").exists()
    here = subprocess.run(
        ["git", "log", "-1", "--format=%h %s"],
        cwd=Path(__file__).resolve().parents[2],
        capture_output=True,
        text=True,
    ).stdout.strip()
    console.print(f"Deploy on merge: {'paused' if paused else 'on'}", markup=False)
    console.print(f"  running: {here or 'unknown'}", markup=False)
    state = State.load(AUTODEPLOY_STATE / "autodeploy.json")
    for sha, why in state.bad.items():
        console.print(f"  never deploying {sha[:7]}: {why}", markup=False)
    backups = sorted((AUTODEPLOY_STATE / "backups").glob("daily_agent-*.sql.gz"))
    if backups:
        console.print(
            f"  latest backup: {backups[-1]} ({len(backups)} kept)", markup=False
        )
