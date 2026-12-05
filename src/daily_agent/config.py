"""Configuration for the personal insight capture and resurfacing agent."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="DAILY_AGENT_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Insight extraction. `claude-code:<alias>` runs the local Claude Code CLI
    # (`claude -p`); other strings are pydantic-ai models (e.g. google:...).
    model: str = "claude-code:claude-opus-5-5"
    # Feed headlines (Claude Code only) and cover illustrations.
    headline_model: str = "claude-code:claude-opus-5-5"
    cover_model: str = "claude-code:claude-opus-5-5"
    # Slide stories in feed cards (#158): captions + illustrations, by Claude.
    slide_model: str = "claude-code:claude-opus-5-5"
    # Stories from followed YouTube channels (Claude Code only), and how often
    # each followed channel is checked for new uploads.
    video_model: str = "claude-code:claude-opus-5-5"
    video_check_hours: float = 3.0
    # On a day a followed channel brings no new video, queue its next older one
    # (the 6th, then the 7th, ...; issue #124).
    video_backfill: bool = True
    # Practice cards from videos and study sessions (#139): Claude Code
    # sessions run in these folders (names or paths, comma-separated) are
    # interview study, as are sessions the extractor recognises as study.
    prep_study_paths: str = "interview-prep"
    # Instagram (issue #107), set by `daily-agent instagram connect`: a Facebook
    # Page token (doesn't expire) and the id of your own Instagram professional
    # account, which Business Discovery reads other accounts through.
    instagram_token: str = ""
    instagram_user_id: str = ""
    # Gmail as a message channel (#174): `daily-agent messages connect gmail`.
    gmail_client_id: str = ""
    gmail_client_secret: str = ""
    gmail_refresh_token: str = ""
    # WhatsApp through the local daemon (#174): `messages connect whatsapp`.
    whatsapp_token: str = ""
    whatsapp_url: str = "http://127.0.0.1:8790"
    instagram_model: str = "claude-code:claude-opus-5-5"
    instagram_check_hours: float = 3.0
    # Concept explainers for interview prep (`daily-agent prep import`).
    prep_model: str = "claude-code:claude-opus-5-5"
    # Daily system design cards (#134), also written with prep_model: case
    # studies and building blocks queued per local day, written in the
    # background by `daily-agent web` (else: `daily-agent prep design write`).
    prep_design_per_day: int = 1
    prep_blocks_per_day: int = 1
    web_prep_design_sync: bool = True
    # Answers to questions asked under a feed item (issue #119), and the mock
    # interviewer on prep cards (issue #133).
    ask_model: str = "claude-code:claude-opus-5-5"
    # Questions a mock interview asks before Claude grades it (1-10).
    interview_questions: int = 4
    # The feed's address on the phone, for links in Telegram messages, e.g.
    # http://daily-agent.<tailnet>.ts.net (a name with a dot, so Telegram
    # makes it a link).
    feed_url: str = ""
    db_path: str = "daily_agent.db"
    # Shared database (issue #111), e.g. postgresql://user:pass@daily-agent/db.
    # When set, every store uses it instead of the SQLite file at db_path; lock
    # and stamp files still live next to db_path because they are per-machine.
    database_url: str = ""

    # Work insights from coding sessions (issue #162). Off: capture stores
    # none (the sweep still reads every session for interview study, #139),
    # the feed hides the ones already stored, and no headlines, covers or
    # slides are written for them. On: as before, nothing was deleted.
    work_insights: bool = False
    insights_marker: str = "insight:"
    insights_transcripts_dir: str = ""
    # Root the timed sweep reads (every <project>/<session>.jsonl under it).
    insights_projects_dir: str = ""
    insights_feed_max_per_run: int = 2
    feed_quiet_start: int = 22
    feed_quiet_end: int = 8
    # Interview prep drill and progress page (#136). The bot sends one DSA and
    # one design card at prep_drill_hour and their answers at prep_answer_hour,
    # in this time zone (quiet hours apply), from whichever `daily-agent web`
    # has Telegram. /progress counts down to interview_date (YYYY-MM-DD).
    timezone: str = "Asia/Kolkata"
    prep_drill_telegram: bool = True
    prep_drill_hour: int = 9
    prep_answer_hour: int = 20
    interview_date: str = ""

    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    telegram_api_id: str = ""
    telegram_api_hash: str = ""
    telegram_session: str = "telegram.session"
    telegram_bot_username: str = ""
    channel_reap_idle_days: int = 30

    # Web feed (`daily-agent web`). Loopback-only by default; set the host to a
    # private interface (e.g. a Tailscale IP) to read it from another device.
    web_host: str = "127.0.0.1"
    web_port: int = 8765
    web_page_size: int = 20
    # The tab `/` opens (and the installed app starts on): interview, for-you,
    # latest, saved or hidden (issue #162).
    web_home: str = "interview"
    # Prep mode (issue #132): while its switch on For you is on, this share of
    # each For you edition is interview prep (0.5: every other card).
    prep_mix: float = 0.5
    # Extra Host names the feed answers to (comma-separated), e.g. a Tailscale
    # MagicDNS name. Loopback names and web_host are always allowed.
    web_allowed_hosts: str = ""
    # Write stories for followed YouTube channels and Instagram accounts in the
    # background while the feed server runs. Off: run `daily-agent videos sync`
    # and `daily-agent instagram sync` instead.
    web_video_sync: bool = True
    # Write queued interview-prep explainers in the background (else:
    # `daily-agent prep write`).
    web_prep_sync: bool = True
    # Answer questions asked in the feed in the background (else: `daily-agent
    # questions answer`), checking for new ones this often. They are usually
    # asked on the feed server, so the Mac has to look for them.
    web_ask_sync: bool = True
    web_ask_poll_seconds: float = 15.0
    # "No reply in N days" from the message channels (#179).
    follow_up_after_days: int = 4
    # An application still in Applied with nothing logged for this many days
    # is "silent": marked on the board and listed on Today (#193). 0 = off.
    stale_application_days: int = 14
    # Jobs inbox (#192): jobs Claude scores below this (0-100) are skipped;
    # they stay visible under Skipped.
    job_min_score: int = 60
    # Hands-off lane (#258): a match scored at least this is approved by
    # itself (never a Naukri / Instahyre on-site job or a skipped company).
    # 0 = off.
    job_auto_approve_score: int = 70
    # How many jobs Claude scores at once on the Mac (#259).
    job_score_parallel: int = 2
    # LinkedIn's public job search (#257), logged out (no account, no
    # cookies), on the Mac only, every linkedin_search_hours. Each check runs
    # linkedin_search_queries of the role x city searches (in turn), reads up
    # to linkedin_search_pages pages of 10 each, and reads at most
    # linkedin_search_new new jobs in full (each one is a Claude score).
    linkedin_search: bool = True
    linkedin_search_hours: float = 2.5
    linkedin_search_queries: int = 4
    linkedin_search_pages: int = 2
    linkedin_search_new: int = 40
    # Watched careers boards (Greenhouse, Lever, Ashby; #194) are read this
    # often, on the Mac. A newly added board is read on the next pass.
    job_board_hours: float = 4.0
    # Naukri and Instahyre (#236): the jobs they recommend, read on the Mac
    # from the session saved by `daily-agent jobs login`, every this many
    # hours, reading at most job_portal_reads full posts per site per check.
    # Off without a saved session (the server never has one).
    job_portals: bool = True
    job_portal_hours: float = 2.0
    job_portal_reads: int = 25
    # Naukri keyword searches per check (#256), besides its recommended jobs:
    # the job profile's roles (and backend / AI keywords that fit them) in its
    # cities and remote, at its years of experience, posted in the last 3
    # days. They take turns, a few per check. 0 turns them off.
    naukri_searches: int = 4
    # Instahyre jobs (#238): Instahyre sends the resume on your profile there,
    # so the Mac applies to each one scored at least job_min_score itself, on
    # Instahyre (Apply now, in the jobs browser), at most this many a day.
    # They never wait in Matches / Resume / Ready. Off: they wait, unlisted.
    instahyre_apply: bool = True
    instahyre_apply_per_day: int = 15
    # Naukri jobs applied to on Naukri (#240), the same way: Naukri's Apply
    # sends the resume on your Naukri profile. Claude answers the recruiter's
    # questions Naukri asks from your job profile (and its answers bank) and
    # resume; a required one only you can answer hands the job back to you.
    # A Naukri job that sends you to the company's site goes through Matches /
    # Resume / Ready like any other. Off: the Naukri-applied ones wait, unlisted.
    naukri_apply: bool = True
    naukri_apply_per_day: int = 15
    # Approved jobs' resumes (#233): on the Mac, Claude picks the best of all
    # your resumes for each approved job and sends it as is, or plans and
    # builds a tailored one for you to review and finalise. Off: by hand on
    # the job. (Plans for matches you haven't approved are made only when
    # asked: "Tailor resume to this JD".)
    auto_tailor: bool = True
    # Hands-off lane (#258): once the tailored resume is built and reads
    # correctly in resume parsers, finalise it by itself (My resumes, the
    # resumes folder, Ready to apply); if tailoring fails, send Claude's pick
    # as is. Off: you pick original or tailored, as before.
    auto_finalise: bool = True
    # The folder you build your resume from in LaTeX (.tex variants, .sty,
    # images), on the Mac. When set, tailored resumes (#220) are written in
    # it and compiled with tectonic, so they look exactly like yours (#224).
    resume_latex_dir: str = ""
    # "Save to my resumes folder" on a tailored resume (#228) writes it here on
    # the Mac, as "<N> - <Role> (<Company>)/<First_Last>_Resume.pdf". Empty: off.
    resume_export_dir: str = "~/Downloads/resumes"
    tailor_per_run: int = 2
    # Apply for approved Greenhouse / Lever / Ashby jobs from the Mac (#197):
    # off (also false), dry_run (fill the form and screenshot it, never
    # submit) or submit. At most auto_apply_per_day are submitted per local
    # day. With apply_review on, each prepared application waits on
    # /jobs/<id>/apply for your Send. The browser is the installed Chrome.
    auto_apply: str = "dry_run"
    auto_apply_per_day: int = 10
    apply_review: bool = True
    apply_headless: bool = True
    # Apply in my Chrome (#243): Claude fills applications in the reader's
    # visible, logged-in Chrome (DAILY_AGENT_APPLY_CHROME_URL, default
    # http://127.0.0.1:9333; DAILY_AGENT_APPLY_CHROME_PROFILE starts it if it's
    # not up). Only on a Mac.
    chrome_apply: bool = True
    # Hands-off lane (#258): queue Apply in my Chrome by itself for ready jobs,
    # best score first, one at a time, at most chrome_apply_per_day a local
    # day; a job is never queued twice. chrome_apply_submit: auto_if_sure
    # (Claude presses the final Submit itself only when no required answer
    # was a guess; else it stops for your "Submit it", listing its guesses)
    # or confirm (always wait for "Submit it").
    chrome_apply_auto: bool = True
    chrome_apply_per_day: int = 30
    chrome_apply_submit: str = "auto_if_sure"
    # Daily DSA problems and "which pattern?" drills (#138): how many per local
    # day, written by prep_model in the background (else: `prep dsa write`).
    prep_dsa_per_day: int = 1
    prep_drills_per_day: int = 3
    web_prep_dsa_sync: bool = True
    # Older DSA cards given a test set (so they can be coded) per background
    # pass; 0 turns it off, `prep dsa tests` still works (#164).
    prep_code_tests_per_run: int = 1

    @property
    def db(self) -> str:
        """What the stores open: the shared database URL, else the SQLite file."""
        return self.database_url or self.db_path

    @property
    def instagram_enabled(self) -> bool:
        return bool(self.instagram_token and self.instagram_user_id)

    @property
    def telegram_enabled(self) -> bool:
        return bool(self.telegram_bot_token and self.telegram_chat_id)

    @property
    def telegram_mtproto_enabled(self) -> bool:
        return bool(
            self.telegram_api_id
            and self.telegram_api_hash
            and self.telegram_bot_username
        )

    @property
    def transcripts_path(self) -> str:
        if self.insights_transcripts_dir:
            return self.insights_transcripts_dir
        mangled = str(Path.cwd().resolve()).replace("/", "-")
        return str(Path.home() / ".claude" / "projects" / mangled)

    @property
    def projects_path(self) -> str:
        if self.insights_projects_dir:
            return str(Path(self.insights_projects_dir).expanduser())
        return str(Path.home() / ".claude" / "projects")


@lru_cache
def get_settings() -> Settings:
    return Settings()
