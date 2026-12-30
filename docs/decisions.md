# Decisions

## 2026-12-30 — A job post with no text is never applied to by itself (#308)

LinkedIn often refuses the logged-out job page, so a job from an alert email can
have no description. Claude then scores it on the title alone, and the
maintainer saw many irrelevant jobs approved that way. Now a post with no text
is never approved automatically, whatever its score. It waits under Matches for
the maintainer, or is skipped when it scores below 50, the matcher's "not a fit"
band, which a title and a city are enough to show.

On the same day the maintainer raised both cutoffs to 75 on their install and
set the job profile to accept posts asking for up to 4 years. The defaults (60
and 70) didn't change.

## 2026-12-28 — Application confirmations and rejections go to Trash (#304)

The maintainer asked for these too. A confirmation or rejection email moves to
Gmail's Trash when Claude was sure what it is and the board has it. All other
application mail stays: invites, offers, tests, replies, codes, and anything
unclear. So do starred emails, a rejection from a company that isn't on the
board (the email is the only record of it), and a confirmation that changed
nothing for a company already closed, since it may be a new application.
Undoing the change an email made brings the email back to the inbox.

`job_mail.trash` records what was done, so each email is looked at once. The
first pass covers the last 30 days. `DAILY_AGENT_TRASH_APPLICATION_MAIL=false`
turns it off.

## 2026-12-28 — The board shows only companies you're interviewing with (#306)

With automatic applying, the board had 139 companies in Applied and most will
never reply, so the maintainer asked for a board of real interviews only. A
company is on it once it's in Screening, Interviewing or Offer, or has a round
set up (an online test or AI screening counts, and shows under Screening).
Closed companies show only if they had got that far.

Applied and Wishlist companies are still stored: they stop the app applying
twice, and email about them (an invite, a rejection) needs them. The board only
counts them; the "All companies" view lists them, with the funnel by source.

Today's list of applications with no reply is off for the same reason:
`DAILY_AGENT_STALE_APPLICATION_DAYS` now defaults to 0 (14 brings it back).

## 2026-12-28 — Finished LinkedIn job alerts go to Trash (#302)

The maintainer asked for job-alert emails to clear themselves up. After each
check of the alerts (every 30 minutes), an email from the last 30 days moves to
Gmail's Trash once every job in it is applied to, skipped or expired. It stays
while any job in it is waiting, needs the reader, couldn't be applied to or
isn't in the inbox, and if it's starred or no job was read from it. Trash keeps
mail for 30 days, so a mistake can be undone; nothing is deleted for good.

This needs `gmail.modify`, so Gmail must be connected once more. Until then the
app reads mail as before and moves nothing. `DAILY_AGENT_TRASH_FINISHED_ALERTS=false`
turns it off.

## 2026-12-22 — Every model task runs on Opus 5.6

The maintainer asked to move daily-agent from Opus 5.5 to Opus 5.6. Every
model setting now defaults to `claude-code:claude-opus-5-6`. On the Artificial
Analysis Coding Agent Index (v2.1, read 2026-12-22), Opus 5.6 at medium effort
scored 57.6 at $1.64 a task, against 46.8 at $1.88 for Opus 5.5 at medium.
That index measures coding, not daily-agent's writing tasks, so output quality
still needs watching. The full name stays pinned, as in the 2026-11-14 entry,
and Fable stays unused. To go back, set the `DAILY_AGENT_*_MODEL` settings.

## 2026-12-11 — Jobs come only from LinkedIn (#286)

Followed company boards (Greenhouse / Lever / Ashby, #194) and Naukri (#236)
brought many jobs, and the applications sent to them almost never got a
reply. The maintainer decided to apply only to jobs from LinkedIn:

- **Sources left:** LinkedIn's job-alert emails, read through Gmail (#195),
  and LinkedIn's public search, logged out (#257). Pasting a job link by hand
  still works for any site (Workday, Greenhouse, Lever, Ashby, any page).
- **Removed:** the "Watch a company's careers page" box on `/jobs` and its
  routes, `jobs watch` / `unwatch` / `boards`, the `job_boards` store and the
  board sources; the Naukri source (`sources/job_portals.py`), its browser
  lock, `jobs login` / `jobs portals` and its sign-in notes on `/jobs`; the
  settings `DAILY_AGENT_JOB_BOARD_HOURS`, `_JOB_PORTALS`,
  `_JOB_PORTAL_HOURS`, `_JOB_PORTAL_READS` and `_NAUKRI_SEARCHES`; the
  "applied to on the site itself" guard (#283), which had nothing left to
  guard; and expiring jobs taken down from a board.
- **Kept:** `sources/ats_boards.py`, trimmed to reading one Greenhouse /
  Lever / Ashby job for a pasted link; the Greenhouse / Lever / Ashby form
  filler (#197), which now only gets jobs pasted from those sites (LinkedIn
  jobs go through Apply in my Chrome); the source labels of the old jobs,
  which stay as history.
- **Live data:** the open jobs (new, scored, approved, ready, failed) from
  Naukri and the boards were skipped; applied ones stay. The `job_boards`
  table stays until a later PR drops it.

## 2026-12-10 — No more per-job resume tailoring or applying on Naukri / Instahyre (#283)

The maintainer judged the tailoring pipeline not worth the time and Claude
usage it cost, and applying through Naukri's and Instahyre's own Apply not
worth doing. They decided:

- **Four fixed resumes, one per language: Python, Node.js, Go, Java.** They
  are the same resume except the Skills section's "Languages & Frameworks"
  line, which lists only that language (and language-neutral REST /
  GraphQL). Work experience is unchanged and still says what the work was
  built in. The live app keeps only these four; Python is the default.
- **The resume is picked by the post's language, without Claude**
  (`feed/resume.pick_resume`): language mentions counted in the post, the
  title counting 3x, frameworks and JavaScript / TypeScript counting less.
  The default goes when the post names none of the four; a tie goes to the
  default.
- **Approving goes straight to Ready to apply** (by hand, automatically at
  `DAILY_AGENT_JOB_AUTO_APPROVE_SCORE`, or by pasting a link). The Resume tab
  is only for "Change the resume", where a dropdown picks another of the
  four.
- **The matcher reads the default resume and the experience bank** instead
  of every resume (the four differ only in one line), which cuts its prompt.
- **Removed:** tailoring plans (#216), the builder and drafts (#220, #224),
  "Save to my resumes folder" (#228), the resume prep and hands-off finalise
  (#233, #258), the resume loop (#259), `DAILY_AGENT_AUTO_TAILOR`,
  `_AUTO_FINALISE`, `_RESUME_LATEX_DIR`, `_RESUME_EXPORT_DIR`. The tables
  `resume_tailoring`, `resume_drafts`, `resume_prep` and the column
  `resumes.made_for` stay for now: no drops in the same PR as the code.
- **Removed:** applying on Instahyre (#238) and Naukri (#240) and their
  settings and commands, and the Instahyre source (its jobs could only be
  applied to on Instahyre). The Naukri source stays for jobs that send
  applicants to the company's site; a Naukri job applied to on Naukri itself
  is skipped at scoring, with no Claude call.

## 2026-12-07 — One login for every Workday site (#281)

The reader asked for Workday applications to always use their profile email
and one password they chose, and to create the account with them where none
exists. That password is kept only in the Mac's login Keychain (service
`daily-agent-apply`, account `workday`), never in the repo, the DB or on the
server. When it's set, every Workday host (`*.myworkdayjobs.com`,
`*.myworkdaysite.com`, `*.myworkday.com`) gets it in place of the per-site
password from #246. A site that already had an older random password keeps
that Keychain entry, in case the reset never happens; Claude is given the
shared one and resets the account to it ("Forgot password"). Other ATSs still
get a password per site.

## 2026-12-07 — Projects as a one-line list; no summary on top (#278)

The owner reviewed a real build after #276. Projects in the job layout
(title + link + date, a "Personal project" line, then bullets) looked
cluttered, and they didn't want the summary on top. They decided:

- **Projects are a simple list.** One `\item` per project, as in their own
  `general/main_general.tex`:
  `\textbf{\textcolor{blue}{\href{<repo>}{<name>}}} – <one line>`. There are
  no dates, labels or tech lines. The HTML layout lists them as plain lines,
  "<name> – <line>".
- **2-3 projects, one line each.** The plan writes each line as a short
  description that follows the name ("Hybrid vector + keyword search over 1M
  passages …"). #276's stack-neutral rule is unchanged.
- **No summary.** The headline is printed only when the template has a
  headline line, as before #276. This supersedes #276's summary.

## 2026-12-07 — Projects always in, stack-neutral off the JD's language; a summary on top (#276)

Tailored resumes changed too little. On the Amazon Pay SDE II build, the
plan dropped every project, and its headline never reached the page because
the LaTeX template has no headline line. Java showed up in one Skills line
and one Edra bullet. The owner decided:

- **Projects are always in** (`agents/resume_tailor.py`). The plan keeps at
  least 2 bank projects, the ones closest to the JD, with 1-2 bullets each,
  rewritten in the JD's terms. That's 2-4 of the ~12-14 bullets.
- **Stack-neutral when the language differs.** If a project's language is
  one the JD asks for, its lines may name its real stack. Otherwise they
  name no language, framework, library, database, cloud or tool, only the
  work: what it does, the design, the techniques, the scale and the
  results. Those lines are grounded: nothing false is said, the stack is
  just left out. A project never carries the JD's tech.
- **The JD's languages and frameworks go in Skills.** They lead the first
  Skills line, "Languages & Frameworks: …", as a stretch (#250). Employer
  bullets keep the #250 rules unchanged.
- **The headline is a summary on top** (`agents/resume_writer.py`). It's 1-2
  lines. In the owner's LaTeX it's a plain paragraph after `\makecvtitle`
  when the template has no headline line. A project's header tech text
  (`[Tech: …]`) is filled only when its approved lines name its language;
  otherwise it stays empty, e.g. `[][Personal project]`.

Rejected: writing that a project was built in the JD's language when it
wasn't. The projects are public repos linked from the resume header, and
#216's line holds: never claim work that wasn't done. The owner chose
stack-neutral lines instead.

Plans made before this change keep their lines; a job gets the new rules
when it's planned again.

## 2026-12-07 — Tailored resumes come from the experience bank alone (#268)

Tailoring used to treat the picked resume, every other resume and the bank
as the reader's record. That included ~20 resumes tailored for other jobs
(`made_for`), so a stretch written for one job came back as a "fact" for
the next. The owner decided the **experience bank** is the one place for
approved work, and every tailored resume is built from it alone.

- **The plan selects and writes** (`agents/resume_tailor.py`). Given the
  job, the whole bank (no 12k cut; `MAX_BANK` 30k → 60k) and the profile,
  Claude picks the bank items that fit, leaves out the rest and writes every
  line of a new one-page resume in order: the headline, the bullets per role
  and project, the Skills lines. No resume text is sent. The honesty rules
  are unchanged: `basis` grounded / stretch with `built_on` (the bank item)
  and `defend`, `estimated` figures, never an invented employer, title,
  date, degree or certification, the JD's tech in as a stretch (#250), gaps
  stay gaps.
- **Schema.** Claude returns `lines` (section, text, basis, built_on,
  defend, why, estimated; up to 30), and each is stored as the old `Edit`
  shape: `kind="add"`, `before=""`, in its section. Stored plans, the
  approval page and `approved_from_*` keep working; the reader still unticks
  and edits lines before Build. `Plan.bank` holds a fingerprint of the bank
  text the plan was made from (stamped by `TailorSync`); a plan without one
  is from before this change. No table changes: `resume_tailoring.resume_id`
  / `plan_resume_id` and `resume_drafts.base_resume_id` stay, written as "".
- **The writer composes from the bank** (`agents/resume_writer.py`).
  Content lines come only from the approved lines, the headline and the gap
  lines; identity facts (name, employers, titles, dates, places, education)
  from the bank, with the job profile's contact details winning. Every role
  in the bank is listed so the history has no holes; its bullets are only
  the approved lines. In LaTeX, the reader's `.tex` file picked with
  `latex.pick` on their **default** resume is the format template only: the
  prompt forbids taking any content from its body. The one-page rule and
  the compile-retry loop are unchanged. Approved changes from before
  (`from_bank` missing: edits against a base resume) fail a first build at
  once with "make a new plan"; revising an existing version still works.
- **The prep** (`feed/resume_prep.py`) no longer asks Claude to pick a
  resume; `agents/resume_choice.py` is gone. A job goes plan → build →
  (auto_finalise) check → save. The "original" sent as is when tailoring
  fails is the reader's default resume among their own uploads
  (`Resumes.original`: their last "Make default", else their newest), never
  a `made_for` one, even on rows that hold an old pick. Re-planning keys on
  the bank fingerprint (stored in the existing `resume_set` column), only
  for jobs the prep still owns (the reader hasn't revised, finalised or
  discarded the draft), at most `per_run` a pass; until its turn, a job
  planned from an older bank is neither built nor finalised. A prep build
  that finds the draft mid-build now waits instead of handing the job to the
  reader.
- **Old plans.** Jobs still in the Resume stage that the prep owns were
  planned from no bank, so the first pass after the bank is filled remakes
  them the same way (throttled), and rebuilds their drafts. Jobs the reader
  took over, and finalised or saved resumes, are left alone. On the page an
  old plan can't be built; it says to make a new plan. With `TailorSync`'s
  `auto` on (off in production), old plans of matches with no draft are
  remade a few a pass, as #222's were.
- **An empty bank: nothing runs.** `TailorSync`, `ResumePrep` and
  `DraftSync`'s builds make no Claude call; asks and jobs wait (not failed).
  Saves and folder copies still run. The tailoring page says "Add your work
  to the experience bank on /resume first", and job cards say tailoring
  waits for it.
- **UI.** The tailoring page no longer offers a base resume to tailor; its
  dropdown only sends a resume as is. Wording says the resume is built from
  the experience bank. The /resume bank box is "the one place for your
  approved work", with the 60,000-character limit.

Deploy: the bank was empty when this was written; the owner fills it
(~25-35k characters) before merging. Were it empty at deploy, tailoring
would pause rather than fail. Out of scope: the matcher still reads
every resume and its own cut of the bank; `chrome_apply` answers and the
resume upload/check are unchanged.

## 2026-12-05 — The hands-off tailored lane: approve, finalise, queue and submit by itself (#258)

Goal: 30+ applications a day, each company-site one with a resume tailored to
the JD, without ~4 taps per job. The reader decided (2026-12-05) that every
step after scoring may happen by itself, each behind a setting:

- **Auto-approve** (`DAILY_AGENT_JOB_AUTO_APPROVE_SCORE`, default 70; 0 =
  off). After scoring, `JobSync` approves each match scored at least that
  (`JobPostings.auto_approve`), stamped `auto_approved` and marked "approved
  automatically" on /jobs. Never a Naukri / Instahyre on-site job (their own
  lane), never a company on the skip list, and never a job approved this way
  before (skipped and un-skipped by the reader: theirs). Matches already
  waiting when it's turned on are approved too.
- **Auto-finalise** (`DAILY_AGENT_AUTO_FINALISE`, default on). Once the
  resume prep's tailored draft is built and passes the parse check
  (`resume_check`, blocking problems only; an HTML draft is printed first),
  the prep queues the same save as the reader's Finalise (My resumes, the
  resumes folder, the job's resume, Ready to apply). If choosing, planning,
  building, the check or the save fails, Claude's pick goes as is instead
  (`mark_ready`), so no job stalls; the card says which and why. The
  reader's own actions still win (`READER`): revising or discarding the
  draft, sending as is, or "Change the resume" after it went. With it on,
  resumes tailored to a job no longer make waiting jobs be decided again
  (one is made per job; each would re-ask Claude about every waiting job).
- **Auto-queue Apply in my Chrome** (`DAILY_AGENT_CHROME_APPLY_AUTO`,
  default on; `DAILY_AGENT_CHROME_APPLY_PER_DAY`, default 30). Ready
  company-site jobs get a run queued by the Mac, best score first, one at a
  time (only while no run is going or waiting to start), at most N per local
  day (`chrome_apply.auto_day`). A job that ever had a run is never queued
  again: a failed, needs-you or stopped run stays for the reader. When the
  Greenhouse / Lever / Ashby lane (#197) is set to `submit`, its jobs are
  left to it.
- **Submit policy** (`DAILY_AGENT_CHROME_APPLY_SUBMIT`: `auto_if_sure`,
  default, or `confirm`). With `auto_if_sure` the run has the go-ahead up
  front, but only if Claude is sure: every required answer came from the job
  profile, the answers bank, the resume, the experience bank or what this
  job's application already said (an open-ended answer written from that
  material counts). If it had to guess or invent any required answer it
  stops at "ready to submit" and lists the guesses (`guesses`, new in the
  outcome schema), shown on the job and in the Telegram ping. A job with a
  guess on record never submits by itself again (the guess would come back
  as an "earlier answer"). CAPTCHA, OTP and SMS still stop with needs you.
  Each submission made by itself sends one Telegram line: company, role,
  resume, link to the job. `confirm` keeps the old behaviour (always wait
  for "Submit it").

**Safety line.** An application goes out in the reader's name and can't be
undone, so auto-submit is gated on "nothing guessed" (as Claude reports it,
with the guesses shown whenever it stops), there's a daily cap, unknown
submit-policy values fall back to `confirm`, and every step can be turned
off on its own. Every manual button on /jobs keeps working.

## 2026-12-05 — Naukri keyword searches; more reads per check; on-site caps 15 (#256)

From Dec 3 to 5 only about 25 new jobs a day came in, nearly all from Naukri's
Recommended list. Instahyre ran dry. The reader wants 30+ applications a day
(backend + AI engineering, ~3 years), so Naukri has to bring more.

- **Searches, besides the Recommended list.** Each Naukri check also runs a
  few keyword searches (`DAILY_AGENT_NAUKRI_SEARCHES`, 4; 0 turns them off).
  - **Keywords.** The job profile's roles, then backend / AI keywords
    (backend, Golang, Java backend, Node, Python, AI, LLM, generative AI).
    A keyword is used only if its title would fit the roles, since the
    pre-filter drops the jobs otherwise. A role too broad to search on its
    own ("Developer") is left out. Roles that mean the same ("Software
    Engineer", "SDE2") are searched once.
  - **Places.** Each keyword runs in each profile city, then remote
    (`wfhType=2`) when remote is fine. One city per search: given several,
    Naukri's page kept the first city and dropped the other filters.
  - **Filters.** `experience=<profile years>` and `jobAge=3` (posted in the
    last 3 days).
  - **Turns.** The searches take turns by the clock (one slot per check
    interval), so each check runs the next few and the whole list comes
    round in about a day. A forced check (`jobs login`) repeats its slot's
    searches. That's harmless: jobs already in the inbox are dropped.
- **How it's read.** Naukri's search API answers 406 "recaptcha required" to
  plain requests, so the search page is opened in the logged-in jobs browser
  and the answer the page fetches (`/jobapi/v3/search`) is kept. Its
  `jobDetails[]` has the same shape as the recom-jobs answer. Results share
  the `naukri` source. They go through the same pre-filter, duplicate check
  and capped full-post reads.
  - A search page that times out is skipped.
  - A login page or block page stops the check, as everywhere else (a day's
    wait).
- **More per check.** `job_portal_reads` 8 → 25, `job_portal_hours` 3 → 2.
  A Naukri check now loads up to ~35 pages every 2 h, against ~13 every 3 h
  before: the Recommended page, its tabs, 4 search pages and up to 25 job
  pages, each 3–6 s apart.
  - That is about 4× the traffic. The accepted risk from #236 grows with it:
    still the reader's own session and home IP, still a human-like pace.
  - The stop rule is the safeguard. If Naukri starts refusing, lower
    `DAILY_AGENT_NAUKRI_SEARCHES` or the reads.
- **On-site apply caps** 10 → 15 a day for both Naukri and Instahyre (the
  reader's decision, 2026-12-05). The on-site apply lane stays the volume
  lane, with one master resume. Company-site jobs still get tailored resumes.

## 2026-12-04 — A pasted job link is read by the server and approved (#242)

"+ Add a job" on /jobs needs only the link. The server (in the request, async
httpx, 15 s timeout, browser User-Agent) reads the job: Workday's public CXS
JSON (`/wday/cxs/<tenant>/<site>/job/...`), Greenhouse / Lever / Ashby APIs,
a page's JobPosting JSON-LD, else the page's title and visible text when that
is a sensible size (`feed/job_fetch.py`). Typed values win over read ones. A
Workday `hiringOrganization` that is an internal legal-entity code is ignored
for the tenant's name. Pasted means wanted: the job is approved at once (no
score gate) so the Mac's resume prep starts on it; a duplicate is left as it
is. The fetch refuses loopback, private and link-local addresses, redirects
included, since the server fetches a URL the reader typed.

## 2026-12-04 — Naukri jobs too: the Mac applies on Naukri, unless the job goes to the company's site (#240)

Naukri's own **Apply** also sends the resume on the reader's Naukri profile,
so, at the reader's request, Naukri jobs get the Instahyre treatment (#238).
The exception: a job whose button is "Apply on company site" (an
`applyRedirectUrl`). There a tailored resume can be sent, so it goes through
Matches → Resume → Ready to apply like any other job.

- **Which jobs** are per job, not per source: `Posting.applies_on_site` is a
  job from Instahyre or Naukri with no apply link. A Naukri job read only from
  the list looks like an on-Naukri one until the Mac opens it. If it then
  turns out to go to the company's site, its link is saved and it shows in the
  catalogue (same state).
- **How.** The job's page is opened in the jobs browser (#236) and its
  details read (`/jobapi/v4/job/<id>`).
  - `applyDate` → already applied; `?expJD=true` → closed; an apply link →
    the company's site.
  - Otherwise the Mac clicks **Apply** (`#apply-button`), which sends `POST
    …/apply-workflow/v1/apply`. Afterwards the job's page must show
    `applyDate`.
- **Naukri's questions.** Often the apply answer carries the recruiter's
  questions (`questionnaire`) and opens a chat; Naukri only applies after
  they're answered.
  - Question types seen: Text Box, List Menu / Radio Button (one choice),
    Check Box (several).
  - Claude answers all of them first, with the #197 form writer
    (`application_writer`), from the job profile, its answers bank and the
    resume.
  - If a **required** question needs the reader (or is a type the Mac can't
    answer), nothing is typed. The job is handed back ("Couldn't apply:
    Naukri asks “…”"), with **Try again** once they've added the answer to
    the answers bank.
  - Otherwise each question the chat asks is answered like the reader would:
    typed into its text box, or its choice's label ticked, then Save (`…/botapi/v5/respond`).
    Questions Naukri already has answers for are skipped by the chat itself;
    optional ones Claude can't answer get "Skip this question". After the
    last answer the chat itself sends the application.
  - The page's own scripts make every request: Naukri's calls carry a
    session token the page builds, so the Mac doesn't call them directly.
- **Seen live while building it.**
  - Optshift's chat was answered by hand-driven probes while working out
    the flow: two optional questions; Naukri had a third prefilled. The new
    code then found Optshift applied.
  - The new code applied to DNEG and Nusummit. Whether Naukri asked them
    questions wasn't logged then; applied jobs now say how many were
    answered.
  - The new code handed Cognizant back: Claude wouldn't guess its required
    "years as Full Stack Developer".
- **Limits.** As Instahyre's, per site: 3 a pass, 10 a local day
  (`DAILY_AGENT_NAUKRI_APPLY_PER_DAY`; Naukri's own quota is 50).
  `DAILY_AGENT_NAUKRI_APPLY=false` turns it off. Naukri follows the company
  when applying (its default), as it does for the reader.
- `sources/instahyre_apply.py` became `sources/portal_apply.py`
  (`PortalApply`, with `InstahyreApply` and `NaukriApply`). `daily-agent jobs
  naukri-apply [--dry-run]` runs one pass.

## 2026-12-04 — The Mac applies to Instahyre jobs on Instahyre; they skip the catalogue (#238)

Instahyre sends the resume on the reader's Instahyre profile, so a job's
resume can't be picked or tailored. Reviewing Instahyre jobs in Matches →
Resume → Ready to apply bought nothing. At the reader's request, the Mac
applies to them itself.

- **Which jobs.** Instahyre jobs Claude scores at least `job_min_score` are
  still scored, so bad fits aren't applied to. Ones the reader approved
  anyway are included too.
- **How.** The Mac opens the job's page in the logged-in jobs browser (#236)
  and clicks **Apply now** (`submitChoice(opp, true)`), the reader's own
  button and request (`candidate_matching/apply/`).
  - Instahyre keeps the button disabled until the job loads. A click on it
    then lands on the link around it, so the Mac waits until the button is
    enabled.
  - Instahyre's status for the reader (`opp_interview_status`: 0 pending,
    1 applied, 2 declined) is checked before the click, so nothing is
    applied twice or after a "Not interested". It's checked again after, to
    confirm.
- **Outcomes.**
  - Applied, or already applied there → Applied, with a Companies row.
  - Declined or closed → Skipped.
  - No button, or refused → "Couldn't apply" under Ready to apply, with why.
  - Signed out → the Instahyre source's stop (#236), so /jobs says to log in
    again and nothing is tried until then.
- **Limits.** 3 a pass, 10 a local day (`DAILY_AGENT_INSTAHYRE_APPLY_PER_DAY`),
  5–10 s apart. `DAILY_AGENT_INSTAHYRE_APPLY=false` turns it off.
- **Unlisted until applied.** /jobs doesn't show Instahyre jobs in Matches,
  Resume or Ready while the Mac has them; a line counts them. Resume prep
  (#233) and tailoring (#216) skip them (`job_postings.SITE_APPLIED`).
- This replaces #197's rule that nothing is submitted without a per-job
  approval, for Instahyre only, by the reader's choice. ATS applications
  keep the approval and review gate.

## 2026-12-04 — Naukri and Instahyre jobs come from the reader's logged-in session (#236)

LinkedIn job emails brought about two jobs a month, so /jobs stayed nearly
empty. The reader asked to read Naukri and Instahyre from their own logged-in
session every 2–3 hours instead of from alert emails.

- **A separate Chrome profile on the Mac only**
  (`~/.local/state/daily-agent/jobs-browser`, not the reader's everyday
  Chrome). `daily-agent jobs login` opens it visibly once. The reader logs in
  and closes it. Only that profile's cookies are kept; no password is stored.
  The sources are wired only where that profile exists, so the server never
  runs them.
- **Each site's own JSON, read through its own pages.** Plain HTTP fails:
  Naukri's search API answers 406 "recaptcha required". Headless Chrome is
  refused too, by Naukri's Akamai and Instahyre's Cloudflare, because its
  user agent says `HeadlessChrome`. The installed Chrome with its ordinary
  user agent works.
  - Naukri lists come from the Recommended jobs tabs (`recom-jobs` per
    `clusterId`, requested inside the page). A job's full post needs a token
    that Naukri's own page makes, so the reader opens the job's page.
  - Instahyre lists come from the reader's matched jobs. Full posts come
    from `employer_public_jobs/<id>`.
- **Paced and capped.** Every check runs on the existing pre-filter, then
  reads at most 8 new full posts per site, 3–6 s apart, every 3 h. This is
  about what a person checking the site would do. Jobs over the cap wait
  for the next check.
- **Read-only.** The reader never applies, saves or follows anything. Applying
  on these sites, if it's ever wanted, needs the per-job approval gate first.
- **It stops at the first sign of trouble.** A sign-out (login page, 401) or
  a refusal (Access Denied, Cloudflare's check, CAPTCHA, 403/406/429) ends
  the check at once, with no retries.
  - /jobs then shows "Signed out of Naukri…", and the next check waits a day.
  - `jobs login` checks straight away once the reader is back in.
- The accepted risk: both sites' terms forbid automated access. Reading at
  this pace from the reader's own session and home IP keeps the risk low but
  not zero. The stop rule is how a warning gets heeded.

## 2026-12-04 — The Mac settles each approved job's resume (#233)

Tailoring by hand meant ticking edits, building, waiting and checking for
every job. And a resume made for one job was never considered for the
others, which might need no tailoring at all. Now `ResumePrep`, in the Ask
loop on the Mac, takes each job in Resume:

- **Decide** (`agents/resume_choice.py`, one small Claude call). Pick the best
  of *all* the resumes for the JD, including ones tailored for other jobs, and
  choose **as is** or **tailor**. Skills missing from the whole record are gaps,
  not a reason to tailor.
- **As is:** the job goes straight to Ready to apply, with Claude's reason.
- **Tailor:** the pick becomes the job's resume. Its plan is made (or reused)
  and built with **every edit Claude recommends**, stretches included. Gaps
  are left out because they aren't true yet. The reader reviews the built
  resume, revises if needed, and finalises.
- **New resumes:** each decision remembers which resumes existed. When the set
  changes, jobs still waiting are decided again. The same pick keeps its
  draft; a new pick gets a new plan and build; "as is" moves the job on and
  drops the unused draft.
- **The reader comes first.** A job they've acted on is never touched again:
  sent as is by hand, a draft built or revised by hand, finalised, or moved
  back with "Change the resume".
- **Plans are no longer made for every match** at or above the minimum score;
  that's now only on asking. Claude's time goes to jobs the reader approved.
  `DAILY_AGENT_AUTO_TAILOR=false` turns the whole thing off.

## 2026-12-04 — Jobs go Matches → Resume → Ready to apply → Applied (#232)

The reader approved jobs, then tailored, built, saved and applied by hand,
and nothing showed which jobs had a final resume. Now an approved job is in
**Resume** (state `approved`) until its resume is final, then **Ready to
apply** (new state `ready`), where only applying is left.

- A resume becomes final in one of two ways. **Send it as is** sends the
  picked resume, or the one chosen on the job's resume page. **Finalise**
  saves a tailored draft to My resumes and the resumes folder, and makes it
  the job's resume.
- Finalising a match approves it. A job already applied to or skipped keeps
  its state and just gets the resume.
- **Change the resume** moves a ready job back to Resume and cancels any open
  auto-apply attempt.
- Auto-apply (#197) now starts from Ready to apply, so the resume it
  attaches is the final one. A hand-back (`failed`) is listed under Ready to
  apply, and "Try again" makes it ready again.
- `/jobs?tab=approved` still works (it opens Resume).
- Part 2 (#233) has the Mac settle each Resume job's resume itself.

## 2026-12-03 — Resume previews are images drawn on the server (#230)

The tailoring page previews page 1 of the resume chosen in its dropdown
(Claude's pick by default, with Claude's reason), so the reader can judge the
pick before tailoring from it. Phone browsers (the reader's Pixel) don't show a
PDF inside a page, so `/resume/<id>.png` draws page 1 with PDFium
(`pypdfium2`: self-contained wheels, permissive licence, no system packages), on
the feed server itself. It's encoded as PNG with `zlib` (no Pillow), behind a
lock because PDFium isn't thread-safe, and the last 16 are cached in memory.

## 2026-12-03 — PRs merge themselves once CI passes

The repo now allows auto-merge. Branch protection still requires `tests` and
`tests (postgres)` on an up-to-date branch, so `gh pr merge --auto --squash`
merges only after both pass. The maintainer has asked the agent to queue the
merge that way and not to sit through CI and the deploy, which added about 10
minutes to every feature. If a PR falls behind `main`, `gh pr update-branch`
lets it merge.

## 2026-12-03 — A tailored resume can be saved to the resumes folder on the Mac (#228)

The reader keeps the resumes they apply with in `~/Downloads/resumes`, one
numbered folder per resume (`1 - SWE (BrowserStack)/Himanshu_Mishra_Resume.pdf`),
and attaches them from there on Instahyre, Naukri and company sites. A tailored
resume only lived in the app, so it had to be downloaded, renamed and filed by
hand.

- **Save to my resumes folder** on `/jobs/<id>/tailor` queues a copy. The page
  is served by the server, but the folder is on the Mac, so the Mac's Ask loop
  writes it (like build and save), into `DAILY_AGENT_RESUME_EXPORT_DIR`
  (default `~/Downloads/resumes`; empty turns it off).
- The folder is `<N> - <name>`, N one more than the highest numbered folder
  there. The name defaults to `Role (Company)` (brackets in the title become
  commas) and can be changed first. The file is `<First_Last>_Resume.pdf` from
  the job profile's full name, the name recruiters see.
- Saving again (after a revision) overwrites the same folder and keeps its
  number, renaming it if the name changed. If the reader deleted the folder, it
  gets the next number.
- The copy is the exact PDF the app has: the compiled LaTeX, or the saved
  resume's file. It's tracked beside the draft's build/save states, in its own
  `export_*` columns on `resume_drafts`, so it never blocks a revision. A failed
  copy isn't retried: the error is shown and the reader can click again.

## 2026-12-03 — Resume PDFs that parsers can read (#226)

Recruiters' systems (an ATS, Instahyre, Naukri) read a resume's text, not
its look. We found four ways the reader's resumes read wrong:

- An older XeLaTeX build had every digit unmapped, so the dates, numbers
  and email came out as `ŵųŵŸ` / `(cid:373)`.
- XeTeX writes no space characters, so pypdf and the simple tools built on
  it run every word together.
- Hyphenation split keywords (`ex-/tended`).
- LinkedIn and GitHub were only link annotations, never text.

The decisions:

- **Every resume is checked the way parsers read it** (`feed/resume_check`),
  with pypdf (simple) and pdfminer.six (layout-aware). The problems are
  stored with the resume and shown on the Resume page;
  `daily-agent resume check` checks files or every stored resume.
- **A tailored LaTeX build must read cleanly.** Its words and links are
  checked against the source. A failure goes back to Claude like a second
  page, and the build fails rather than saving a PDF parsers can't read.
  Contact-detail problems are advice only: they live in the preamble, which
  Claude doesn't edit.
- **Claude reads pdfminer's text** when pypdf runs the words together.
- **The reader's style file (`scimisc-cv.sty`) sets:**
  - no hyphenation;
  - under XeTeX, `\XeTeXinterwordspaceshaping=2`, which writes real space
    characters.
- **That mode has a XeTeX bug.** It drops colours and links inside a run of
  words, and a `~` earlier on the line makes it drop the next colour or
  link. The style file guards against both:
  - coloured and linked text gets its own identical-looking font instance
    (`LetterSpace=0.0`);
  - `~` is a space character inside the run.
- After any change to the style file, check the output with a parser.
  `\XeTeXgenerateactualtext` made things worse.
- **URLs are written out** in the header (`linkedin.com/in/…`,
  `github.com/…`), and the job headings use a text `@`, not an image.

This replaces the note under #224 that ATS parsers read xdvipdfmx PDFs
fine. The good parsers do, but the simple ones don't, so the PDF now
carries real spaces.

## 2026-12-03 — Tailored resumes are written in the reader's own LaTeX (#224)

When `DAILY_AGENT_RESUME_LATEX_DIR` is set on the Mac, a tailored resume is
written in the reader's own LaTeX instead of the HTML template (#220).

- The variant (`main.tex`, `main_edra.tex`, …) whose words best match the
  resume being tailored is used.
- Claude rewrites only the body. The preamble, macros and style file are
  kept byte for byte.
- The body is checked before compiling, because the JD Claude read is
  untrusted: no `\input`, `\write`, `\def`, `\usepackage` and the like,
  and only images the original uses.
- The Mac compiles it with `tectonic` in a scratch copy of the folder, so
  the reader's folder is never written to. A LaTeX error or a second page
  goes back to Claude, at most twice.
- The preview is a PNG of page 1 (macOS `sips`), because Chrome on Android
  won't show a PDF inline.
- The saved resume's text comes from the LaTeX, not the PDF: pypdf reads
  xdvipdfmx PDFs without spaces between words. Real ATS parsers read them
  fine (checked with PDFKit).

Plans no longer contain `[N]` placeholders (#222). Claude writes realistic
figures and lists the ones it estimated.

## 2026-12-03 — Tailored resumes are built in the app, in our own template (#220)

On a job's tailoring page the reader ticks the edits they want, edits any
line (to fill in the real numbers) and ticks the gaps they've closed. Claude
then writes the whole resume as structured data: the base resume plus only
those changes. The reader previews it, revises it with free-text notes, and
saves it. Saving prints the page to PDF in the Mac's Chrome and adds it to
My resumes as this job's resume (`resumes.made_for`).

The resume uses the app's own one-column, ATS-friendly template, not the
reader's original design: rebuilding an arbitrary PDF's layout isn't
reliable. The font is Helvetica/Arial, because Chrome's PDFs of Helvetica
Neue bold extract word by word, which resume parsers misread.

The matcher sends base resumes ahead of tailored ones (up to 8), so saved
tailored resumes don't crowd the base ones out.

## 2026-12-03 — Tailoring plans are made automatically for every good match (#216)

Finding a job quickly is the priority, so Claude doesn't wait to be asked.
Each match at or above the minimum score from the last 21 days gets a plan
for fitting its resume to the JD. Plans run 2 per Ask pass, best score first,
and anything the reader asks for goes first (`auto_tailor`, `tailor_per_run`).

The plan is a list of edits; the reader edits their own resume file, so the
layout stays theirs. A tailored PDF can come later.

The prompt pushes positioning as far as it honestly goes. Each edit is tagged
*grounded* (in the record) or *stretch* (real work framed at its strongest).
A stretch must name the real item it rests on, and the parser drops one that
doesn't. JD asks with nothing behind them become *gaps*, each with a quick
way to make it true. Stretches and gaps feed prep once an application is
shortlisted (#217).

## 2026-12-03 — Several resumes, an experience bank, and a resume picked per job (#215)

A resume gets shortlisted by matching the JD, and no single resume fits every
role, so the reader keeps several named resumes. One is the **default**: the
last one they chose, else the newest upload. Outreach and the assistant use
the default. The **experience bank** is one free-text note of everything
they've worked on, and Claude reads it as part of their record.

The matcher sees every resume (up to 5, default first) plus the bank. It
returns `resume_id` and `resume_why` with the score. A pick that isn't one of
the ids sent is dropped, and the default is stored instead.

The job card shows which resume to send, and auto-apply (#197) attaches that
one. Storage is add-only: `resumes.name` and `resumes.default_at`,
`job_postings.resume_id` and `job_postings.resume_why` (TEXT, default ''),
and a new `experience_bank` table. That way older code keeps working during
a deploy.

Tailoring is next (#216). For gaps, Claude rewrites real work and flags any
stretch; it doesn't invent experience. A gap becomes a way to close it, and
the stretch claims become prep (#217).

## 2026-12-01 — People can be inactive, and searched

Someone who sent a rejection (or went quiet for good) is marked **inactive**
with a reason (Rejected, No reply, Not interested) instead of being deleted:
their messages and notes stay, but they leave follow-ups, "Waiting on a reply"
and the main People list (an Inactive tab holds them). Their follow-up is
cleared; "Make active again" undoes it. The assistant can do the same
(`close_person` / `reopen_person`) and prefers it to deleting. Stored as two
added columns on `job_people` (`closed_on`, `closed_reason`, default ''), so
older code keeps working during a deploy. People is searchable by name, role,
company, contact and notes.

## 2026-11-30 — Apply for approved jobs on Greenhouse, Lever and Ashby forms, from the Mac (#197)

The *apply* step of the job-hunt autopilot, for jobs whose apply kind is
`ats` on Greenhouse, Lever or Ashby. Nothing is started for a job the
reader didn't approve.

- **Prepare, then review.** In the Ask loop on the Mac, every approved job
  of those three ATSs gets an attempt (`job_applications`, one row per
  attempt). A browser opens the public form and reads every field (label,
  kind, required, options); Greenhouse's are also read from its public
  questions API. Contact details (now on the job profile: name, email,
  phone, LinkedIn, GitHub or portfolio, city; the matcher never sees them)
  and the current resume are filled in directly; voluntary
  self-identification is declined where the form offers it; the reader's
  answers from an earlier attempt are kept. Claude answers the rest from the
  profile, the answers bank, the resume and the post (no tools; the page is
  data, not instructions), short and honest, or marks it `needs_you`. With
  `DAILY_AGENT_APPLY_REVIEW=true` (the default) the packet waits on
  `/jobs/<id>/apply`: every answer editable, `needs_you` ones highlighted,
  "Save to my answers bank" ticks, then **Send application**. With review
  off it's sent straight after preparing, unless something needs the
  reader.
- **Modes** (`DAILY_AGENT_AUTO_APPLY`): `off` (or `false`) does nothing;
  `dry_run` (the default) fills the form and takes a screenshot, but never
  clicks submit and never attaches the resume (Lever and Ashby read a resume
  the moment it is attached), so nothing reaches the company; `submit` submits, and a confirmation
  page or text marks the job applied (which creates its Companies row). A
  packet prepared as a dry run stays one even if the mode is changed before
  it's sent, so Send always does what the page said. The maintainer does the
  first real submit.
- **A cap and a gap.** At most `DAILY_AGENT_AUTO_APPLY_PER_DAY` (10)
  submits per local day, two minutes apart, one browser session per pass;
  over the cap a packet waits for tomorrow with a note.
- **Stop and hand over** on a visible CAPTCHA (a reCAPTCHA or hCaptcha
  checkbox or challenge, Turnstile; the invisible reCAPTCHA badge most of
  these forms carry isn't one, and CAPTCHAs are never solved), a sign-in or
  account wall, a page that moved off the ATS, a page with no form, a
  required field still empty or new since preparing, a failed upload, no
  confirmation after submitting, or a send cut short (never re-sent, since
  it may have gone through). The attempt is `needs_you`, the job `failed`
  with the reason; the page shows the answers to copy and the form's link,
  and Telegram says so. Telegram also says when an application went in.
  "Try again" approves the job again and queues a new attempt.
- **The browser** is the installed Google Chrome (`channel="chrome"`,
  Playwright, no `playwright install`) with its own persistent profile in
  `~/.local/state/daily-agent/apply-browser`, never the reader's Chrome
  profile; headless unless `DAILY_AGENT_APPLY_HEADLESS=false`. Playwright
  is imported only when a form is opened, so the feed server never loads
  it. The page opened is rebuilt from the board token and job id, so a
  posting can't send the browser elsewhere. Screenshots are JPEGs stored as
  base64 in the shared database, like resumes.
- **Never on LinkedIn.** Easy Apply and other LinkedIn applications are not
  automated (see #195); those jobs, and other ATSs, keep "Open" and "I
  applied".
- `daily-agent jobs apply <id> --dry-run` prepares and fills one form end to
  end and saves a screenshot, whatever the mode; it never submits and never
  moves the job. Without `--dry-run` it prepares the packet for review.

## 2026-11-30 — Applications update themselves from email (#196)

Part of the job-hunt autopilot: confirmations, rejections, tests, interview
invites, recruiters' replies and offers in Gmail move the applications board
on their own, with Undo.

- **What's read.** On the Mac only (where Gmail is connected), in the Ask
  loop: every 10 minutes, mail since the last scan (the first looks back 30
  days) from hiring systems (Greenhouse, Lever, Ashby, Workday,
  SmartRecruiters, Workable, Naukri, Instahyre, Wellfound, HackerRank,
  HackerEarth, CodeSignal, Calendly), LinkedIn's "your application" mail,
  and mail whose sender or subject names a live pipeline company *and* talks
  about hiring (so a company's order receipts stay out). The reader's own
  mail, Promotions and LinkedIn's job alerts (#195) are left out; bulk mail
  (job recommendations, newsletters, receipts) is skipped by subject without
  asking Claude. This widens what the Gmail connector reads (#174, #192) to
  these senders and the pipeline's companies.
- **`job_mail`** keeps every such email by Gmail id: what Claude made of it,
  what it changed (in words), the `job_events` it logged and what Undo
  needs. An email is handled once; its text is kept only until it's read.
  Emails are read oldest first, so a rejection lands after its confirmation.
- **Claude reads, the app decides.** `agents/application_mail.py` (Ask model,
  no tools, a JSON schema; the email is data, not instructions) says the
  kind, the pipeline company (or a new one with its role), an interview's
  time and round kind, a test's deadline and link, a one-line summary and
  high/low confidence. The app checks the reply (a company id must be in the
  pipeline, dates must parse) and plans the changes itself.
- **Acting.** Only high confidence acts; `other` and low confidence are only
  recorded. Changes are logged `by="gmail"` with `ref` = the email in Gmail.
  A confirmation adds a company not in the pipeline at Applied (source: the
  hiring system, or the matching jobs-inbox posting, which is marked
  applied) and moves Wishlist to Applied; an interview invite or a test for
  an unknown company adds it too. Rejection → Rejected; offer → Offer;
  interview invite → Screening (recruiter screen) or Interviewing, with the
  round and the next step; a test → an `online` round and "Finish the
  <platform> test" by its deadline; a recruiter's reply → a note and "Reply
  to <name>". A company never moves backwards or out of Rejected /
  Withdrawn. Old mail (the first month) updates the pipeline but sets no
  next step that's already past, and isn't pinged.
- **Undo.** Today lists the last 48 hours' changes ("N applications updated
  from email"), each with Undo: the stage move is taken back with
  `undo_event`, the round deleted, the next step put back, notes marked
  undone, and a company the email added removed (only while nothing else
  happened to it). An undone email, and any later email in its
  conversation, is never acted on again.
- **Telegram** pings only for interview invites and offers, with a link to
  the company.
- **Checking it.** `daily-agent jobs mail --dry-run [--days 30] [--limit
  20]` prints what each email would change, planning each against the
  pipeline the earlier ones would leave, and changes nothing;
  `daily-agent jobs mail` runs one pass now.

## 2026-11-30 — Find jobs on companies' own careers boards (#194)

The first job source for the #192 inbox: the reader pastes a company's
Greenhouse, Lever or Ashby jobs link, and new roles there show up within
hours, with no login and no account risk.

- **Boards** live in `job_boards` (company, ATS, token, page, and how the
  last check went: open, fit the profile, new to the inbox, or the error).
  Only the token is kept from a pasted link; the page and API links are
  rebuilt from it, so a link can't make the Mac fetch an arbitrary URL.
  Greenhouse and Ashby tokens are kept lower case (both APIs ignore case);
  Lever's are kept as typed (its API doesn't).
- **One `JobSource` per ATS** (`greenhouse`, `lever`, `ashby`, also each
  posting's source), reading each ATS's public JSON API one board at a
  time, with a timeout and a generic `User-Agent` ("daily-agent job
  watcher"). They run every `DAILY_AGENT_JOB_BOARD_HOURS` (default 4) in the
  Ask loop on the Mac; a newly added board makes its ATS due at once. A
  failing board is recorded on its row and never stops the others; the
  source fails only when every board did.
- **A cheap pre-filter before the inbox** (`feed/job_filter.py`), so Claude
  isn't asked to score hundreds of jobs per company: the title must fit a
  profile role by loose word matching (levels and bracketed notes left out
  of the role; developer/engineer, SDE, back-end/backend and plurals
  folded), the location must name a profile city or be remote while remote
  is fine, and titles with an avoid word are dropped. A remote job tied to
  another country ("Remote, USA") doesn't count as remote: the reader is in
  India, so only remote that names nothing else, India or APAC does. An
  empty or vague location passes. At most the newest 30 fitting jobs per
  board are kept per check, so even an empty profile can't flood the inbox.
- **Expiry.** A board lists every open job, so its jobs no longer listed are
  marked `expired` (`JobPostings.expire`), but only while new, scored or
  approved; applied, skipped and failed jobs keep their state. A job listed
  again comes back (scored if it was scored). Expired jobs show under
  Skipped with the reason, without Un-skip.
- Added and removed on `/jobs` (the Watching panel) or with `daily-agent
  jobs watch <link> [--company NAME]`, `jobs unwatch`, `jobs boards`.
  Removing a board keeps the jobs it found.

## 2026-11-30 — LinkedIn jobs: alert emails + logged-out guest pages, from the Mac only (#195)

LinkedIn jobs come into the jobs inbox without touching the LinkedIn account:
it is never signed in to, driven, or scraped while logged in.

- **The emails.** LinkedIn already emails the jobs it recommends. The
  `linkedin` source (`sources/linkedin_alerts.py`) searches the connected
  Gmail every 30 minutes for mail from `jobalerts-noreply@`,
  `jobs-listings@` and `jobs-noreply@linkedin.com` (application updates left
  out by subject), from the last good check (the first check looks back 7
  days). Each email's HTML is parsed with the standard library's
  `html.parser`: job ids from the `/jobs/view/<id>` links, the title from the
  link text, the company and location from the next lines of the card; the
  plain-text part fills gaps. The same job id across emails is one posting.
- **The full post, logged out, from the home IP only.** For new jobs, the Mac
  reads LinkedIn's guest page (`/jobs-guest/jobs/api/jobPosting/<id>`): no
  cookies, one request every 2-3 s, at most 25 a run. A 429 or 999, or the
  sign-in wall, stops it for the run; those jobs keep the email's info and
  are scored on it. Jobs already stored are never fetched again. The page's
  `apply-link-onsite` means Easy Apply, `apply-link-offsite` the company's
  site (its link, unwrapped from LinkedIn's redirect, is kept as the apply
  link). `/jobs/view/<id>` isn't used (it answers with a JavaScript
  challenge).
- **Never on the server.** The source is wired only where Gmail is connected
  (the Mac), and it runs in the Ask loop, which runs only where `claude` is;
  cloud IPs get 999s anyway.
- **Checking it.** `daily-agent jobs alerts --dry-run` prints what the emails
  would add, without storing anything; `daily-agent jobs sources` shows each
  source's last check. `/jobs` shows a setup hint (connect Gmail, then turn
  on daily LinkedIn job alerts) until the first LinkedIn job arrives.

## 2026-11-30 — Applications board: an activity log per application (#193)

Part of the job-hunt autopilot: every application in one place, with its
stage and next step.

- **`job_events` is the log.** One row per thing that happened to an
  application: `kind` (`created`, `stage`, `note`, `round`, …), `from_stage`
  → `to_stage`, `detail`, `at` (UTC), `by` (`you`, `assistant`, `gmail`,
  `auto`), an optional `ref` (the email behind it), and `undone_at`.
  `save_company` and `set_stage` write it and take `by=` (default `you`);
  the assistant's changes are logged as its own. Companies stored before the
  log have no events, so the board falls back to `updated_at` and
  `created_at` for them.
- **Undo marks, it doesn't delete.** An undone move stays in the log with
  `undone_at` set, struck through on the timeline, and is ignored by "last
  activity", the silent rule and the funnel. #196 needs this: an email whose
  move was undone must not be re-applied on the next scan, and its `ref`
  stays visible. `undo_event` takes back a logged move (only the latest one,
  while the company is still where it put it). The assistant's Undo still
  restores its snapshot (which now carries the company's log); if the move
  it reverses is the latest, that move is marked undone, else a move back is
  logged.
- **Silent applications:** still in Applied, and nothing logged for
  `DAILY_AGENT_STALE_APPLICATION_DAYS` (14; 0 = off) since applying. The
  clock starts on the applied date (else the day it moved into Applied,
  else the day it was added). Adding a company or moving it into Applied
  doesn't restart it; any other event does. Days count in the reader's time
  zone. "Draft a follow-up" (on Today) asks the assistant through the same
  path as "Draft a nudge" (#179) and logs a note, so the application comes
  back only after another stretch of silence.
- **Funnel per source:** "Referral (Ankit)" counts as Referral, and a blank
  source is Other. Each application counts at the furthest stage its log
  shows. A reply means it moved past Applied, so a rejection straight from
  Applied isn't one.
- **Board, not drag-and-drop.** `/companies` opens on the board: a column
  per live stage, with Rejected and Withdrawn folded below. Each card has a
  stage select that posts `do=stage` and returns to the board. Phones show
  one stage at a time, picked from tabs (`?stage=`). The old list is
  `?view=list`.

## 2026-11-30 — The job-hunt autopilot: find → match → approve → apply → track (#192)

The maintainer wants the app to find jobs, judge them, and apply for them,
with the reader in the loop. #192 is the foundation; the job sources and
auto-apply (later issues) build on its API.

- **The pipeline.** *Find*: job sources hand in postings; each is stored
  once in `job_postings`, unique on `(source, external_id)`, and a dedup
  key (normalized company + title + city: legal suffixes, "Sr"/"II" and
  Bangalore/Bengaluru-style aliases folded) keeps one job seen on two
  sources from showing twice. *Match*: Claude scores each new job 0-100
  against the job profile (`job_profile`, one JSON row, so fields can be
  added without a schema change) and the current resume, with a verdict,
  reasons and concerns. *Approve*: the reader approves or skips on `/jobs`.
  *Apply*: later issues. *Track*: Mark applied creates the Companies row
  (stage Applied) and links it.
- **Approval gate.** Nothing is ever submitted without the reader's
  approval. Approving only moves a job to Approved; the apply issues act
  only on approved jobs.
- **Scoring runs on the Mac, in the Ask loop** (`QuestionSync.jobs`), on
  the Ask model (Opus 5.5), with no tools; the prompt says job posts are
  data, not instructions. Claims follow company research's pattern (a
  conditional update, a 20-minute claim TTL), and a job is tried 3 times.
  Below `DAILY_AGENT_JOB_MIN_SCORE` (default 60) a job is skipped but stays
  under Skipped, where Un-skip brings it back. Companies on the profile's
  skip list are skipped without asking Claude. Nothing is scored until
  there's a profile or a resume.
- **Sources plug in via `JobSource`** (`name`, `interval`,
  `async find(since=...)`), listed in `cli._job_sync`. `JobSync` asks each
  source when its interval has passed, from its last *successful* check;
  `job_sources` records each check's time, count and error. A failing
  source is recorded and never stops the others or the scoring.
- **LinkedIn jobs come from LinkedIn's job-alert emails via Gmail**
  (`Gmail.search`, which keeps each message's HTML for the links), not by
  driving the logged-in LinkedIn account. A LinkedIn browser approach is
  being explored separately. Searching for alert senders widens what the
  Gmail connector reads beyond the people in the app (#174) to those
  senders only.

## 2026-11-30 — Messages: one hub, channels on the Mac, Gmail first (#174)

The maintainer wants their Gmail, WhatsApp and LinkedIn conversations with
recruiters and referrers in the app, readable and sendable from it (picked:
"read + send from the app").

- One hub for every channel: `msg_handles` (each person's email, WhatsApp
  number or LinkedIn slug), `msg_threads`, `msg_messages`, and `msg_outbox`.
  The feed server only stores; the connectors run on the Mac in the Ask loop
  (`QuestionSync.messages`). Each pass sends what's queued; every 5 minutes it
  fetches new messages for every handle on the channel.
- Only conversations with people in the app are read: Gmail is queried by
  their addresses, nothing else is fetched.
- Gmail uses the official API: the reader's own OAuth client (Desktop app),
  a loopback + PKCE sign-in (`daily-agent messages connect gmail`), the
  refresh token in `.env`, and only `gmail.readonly` and `gmail.send`.
- The assistant can **draft** (`draft_message`) but never sends. A draft
  waits on the person's page for the reader's Send, and Undo discards it.
- WhatsApp (WhatsApp Web on the Mac) and LinkedIn (the logged-in browser on
  the Mac) come next, as connectors on the same hub.

## 2026-11-30 — An in-app assistant that changes the job search, with Undo (#173)

The maintainer asked for an AI agent in the app that can do anything: add a
contact or company, update a stage. They chose "act, then show what changed"
over "propose, then confirm".

- Messages queue in `agent_turns` on the shared DB. The Mac answers them in the
  Ask loop (`QuestionSync.assistant`), with `claude -p` on the Ask model and no
  tools. Claude gets the whole job search as JSON and the last 8 turns, and
  returns a reply plus actions (a flat schema: op, target_id, company_id,
  fields as name/value pairs).
- The app applies the actions through `JobSearch` and writes each change's
  label itself, so a change Claude only claims is never listed. A failed
  action shows as "Couldn't do: …" in the reply.
- Every change keeps a snapshot of the record from before it; Undo removes
  what was created and restores what was changed or deleted, including a
  company's rounds.
- Messaging (Gmail, WhatsApp, LinkedIn) comes next (#174). The assistant will
  draft messages there, and the reader sends them.

## 2026-11-30 — The product is interview prep and the job search (#167, #168, #169)

TranZact is in the past; the app becomes an interview-prep and job-search
workspace. The maintainer picked, from proposed options:

- **Companies** track the pipeline (Wishlist → Applied → Screening →
  Interviewing → Offer, or Rejected / Withdrawn) with every interview round
  (kind, date and time, outcome, notes), the source or referral, the next step
  with its date, and a prep tag that links the company to its Interview cards.
  Tables `job_companies`, `job_rounds`, `job_people` (#167).
- **People** (recruiters, referrers, interviewers) link to a company and carry
  a follow-up date and note; Done records the contact, +3 days snoozes.
  Due follow-ups show in a Today panel and in the 9am Telegram ping (#169).
- **Desktop layout:** a sidebar of sections, a wide main column and a Today
  panel; bottom tabs on the phone (#168).
- **The old feed** (For you, Latest, YouTube and Instagram stories) stays as
  a secondary Reading section; work insights stay hidden, not deleted.
- Times are the reader's local wall clock as typed (`YYYY-MM-DD[THH:MM]`),
  compared as strings against today in `DAILY_AGENT_TIMEZONE`.

## 2026-11-30 — Code it: DSA problem cards run your own solution (#164)

DSA problem cards get a "Code it" editor: write Python, run it against the
card's tests, see each test's input, expected value, what came back and what
it printed.

- **Where it runs:** on the feed server, in the same isolated child Python that
  checks the writers' solutions (`feed/dsa_check.py`), at most two runs at a
  time, 10 s each. It's the maintainer's own code over the tailnet, same-origin
  only; the audit hook is a guard against accidents, not a sandbox.
- **Tests:** a new `prep_code_tests` table, keyed by card. The daily DSA writer
  now keeps the tests its solution passed. Older cards (the Blinkit pack,
  earlier dailies) get a test set from Claude, kept only when a reference
  solution Claude writes with it passes; a failure goes back once, then the
  card is marked and left alone (`prep dsa tests --retry` tries again). The
  Mac's DSA loop does one per pass (`DAILY_AGENT_PREP_CODE_TESTS_PER_RUN`, 0 =
  off); `daily-agent prep dsa tests` does them all now.
- **Attempts:** `prep_code_attempts` keeps the latest code and result per card,
  so the editor reopens where you left off on any device. An unsent draft also
  stays in the browser until a run saves it.
- **Editor:** a plain textarea with editor keys (Tab/Shift+Tab, auto-indent,
  Backspace removes an indent, Cmd/Ctrl+Enter runs). No CodeMirror: no build
  step or CDN, and it works the same on the phone.

## 2026-11-25 — Interview prep first: work insights off, the app opens on Interview

The maintainer reads the feed almost only for interview prep. Work insights from
coding sessions went unread: 757 stored, none saved, 3 rated 👎, and the only 3
`insight:` marker notes were accidental matches inside pasted summaries. Their
Telegram posts had already stopped earlier the same day. Issue #162 makes prep
the default.

- **One switch, `DAILY_AGENT_WORK_INSIGHTS`, default off.** While it's off:
  - Capture stores no `insight:` items from either lane.
  - The feed leaves them out of every list, count, chip, banner and "Read next".
    A direct link still opens one.
  - The sweep writes no headlines, covers or slides for them.
  - Nothing is deleted, so turning it on restores everything.
  - The prefix check is `insights_store.is_work_insight`. Videos, posts and prep
    cards all have their own prefixes.
- **Still read every session, but only for study.** Study happens in any folder,
  not just `interview-prep`, so the sweep keeps reading all transcripts. It
  sends a shorter, study-only system prompt and no ratings. The code also drops
  any candidates, whatever the model returns. Reading only the study folder would
  cost less, but it was rejected because it misses study done elsewhere.
- **Home tab: `DAILY_AGENT_WEB_HOME`, default `interview`.** `/` and the installed
  app's start URL open the Interview deck, and For you moves to `?view=for-you`.
  `create_app` keeps For you as its own default, so the HTTP tests describe the
  tabs, not the deployment.
- **Unchanged:** all four YouTube channels stay followed (two aren't prep). Prep
  mode stays on. Telegram carries only the prep pings.

## 2026-11-25 — About 1 in 4 feed items is a slide story

Cards can be news-style carousels (#157, #158): 3-5 slides, each a bold
caption over its own Claude-drawn illustration, swiped in the card; a tap opens
the full story. Instagram carousels show their own images that way. Session
insights, YouTube videos and concept explainers are told as a story (hook ->
how -> why -> takeaway). System design practice cards only set the problem up
and end on the question, so the slides never give the answer away.
Flashcards, DSA problems and drills never get slides.

- **Which items:** a stable hash of the key picks about 1 in 4 eligible items
  with at least 200 characters of text, so the feed stays a mix and the cost
  is bounded.
- **Who writes them:** `slide_model` (Opus 5.5 through `claude -p`), one
  structured call per story, a few per sweep (`--max-slides`, default 3),
  newest first; `insights slides-generate` backfills.
- **Safety:** every slide's SVG passes the cover validator (portrait viewBox
  `0 0 800 1000`) before it's stored in `insight_slides`, and is served with
  the covers' locked-down headers through `<img>`.

## 2026-11-25 — The phone app is an installable web app, not a native app

The feed is installed from Chrome on Android as a web app (#154) instead of a
native APK. A native app needs a new build installed for every UI change; the
web app is the server's own pages, so deploy-on-merge reaches the phone with no
reinstall. Capture, `claude -p` and the database stay on the Mac and server;
only the reading UI is on the phone. Installing needs HTTPS, which comes from
`tailscale serve --https=443` (tailnet-only, Tailscale-issued certificate). The
service worker is network-first for pages and cache-first for versioned
assets, and its cache name is the asset hash, so a deploy drops stale files.
Web push for the prep pings is #155.

## 2026-11-25 — Daily DSA problems are run before they're shown; drills have one fixed format

The DSA track gets a new problem and a few "which pattern?" drills every day
(#138), written by `prep_model` through `claude -p` (no tools, JSON schemas
with the limits in them).

- **Aimed by grades.** A problem goes to the weakest pattern (`weak_tags` over
  `dsa` and `drill` cards; source tags such as `blinkit`, `must-do`, `daily`
  and `drill` never count as weak). With nothing weak, it goes to the pattern
  with the fewest `dsa` cards, and vocabulary order breaks ties. A second
  problem on the same day takes another pattern. About two thirds of a drill
  batch goes to patterns missed in the last 14 days, then weak ones. The rest
  go to the least-drilled patterns, so the whole `DSA_PATTERNS` vocabulary
  comes up over time.
- **Correct or nothing.** A model-written solution that's wrong teaches the
  wrong thing, so the reply carries 4-8 test cases and the optimal solution
  must pass them before the card is stored. A failure goes back to Claude once
  with the failing tests; a second failure rejects the problem, and the job
  is retried with the usual backoff. Titles already in the feed are sent back
  the same way.
- **The check runs out of process.** `feed/dsa_check.py` runs the solution in
  `sys.executable -I -S -B` with an empty temp directory, an empty
  environment, a timeout, CPU and memory limits, and an audit hook that
  refuses sockets, subprocesses, file writes and reads outside the standard
  library. It keeps a careless solution from doing harm; it is not a sandbox
  for hostile code. That's acceptable because the code comes from our own
  tool-less call on a prompt we control. The comparison happens in the parent,
  on JSON values.
- **One drill format, shared with the Interview tab (#137).** The prompt is
  2-4 scenario lines, a question line ending in `?`, then exactly four lines
  `A) `..`D) ` naming patterns. `### Answer` starts with the correct option as
  listed, then why; `### Why not the others` has one line per wrong option.
  The correct option's letter is random. `check_drill_card` validates every
  card before it's stored, and a drill that fails is dropped.
- **Problem cards reveal like pack cards**, with the practice pack's step
  names (Pattern, Key idea, Brute force, Optimal solution, Walkthrough, Edge
  cases & follow-ups), so the UI treats both sources the same way.
- **Paced by day, on the Mac.** Jobs live in `prep_dsa_jobs` on `StoryQueue`
  (claim, backoff, give up). The first pass of a local day queues that day's
  jobs and skips any still pending from earlier days, so a Mac that slept for
  a week writes one day's worth. The loop runs on its own daemon thread,
  started by `daily-agent web` only where the claude CLI exists and
  `DAILY_AGENT_WEB_PREP_DSA_SYNC` is on. It lives outside the web app's
  lifespan so the feature doesn't touch `web/app.py`.

## 2026-11-25 — The Interview tab reads prep cards step by step and grades them

#137 is the UI on top of the prep tracks and grades from #130.

- **Tracks are chips, tags are links.** All · Resume · DSA · System design
  (`track=`); a track with no cards has no chip. Resume points sit under
  Resume. `tag=<slug>` narrows any deck to one tag and shows as a chip with ✕,
  so other pages (the progress page's weak spots) can link straight to a
  practice deck. The rotation from #118 is unchanged.
- **Steps are nested `<details>`.** Each `### ` step's button sits inside the
  step before it, so revealing one shows the next, and the grade box sits
  inside the last. It works without JS; JS only adds "Show all" in place and
  keeps an open step from folding up.
- **Drills grade themselves.** A well-formed drill (four `A) `..`D) ` lines,
  `### Answer` first, starting with the right letter) shows its options as
  buttons; a tap opens the answer and grades right = Got it, wrong = Missed.
  Anything else falls back to plain steps. A drill's tags name its answer, so
  they are never shown.
- **Prep cards grade instead of 👍 / 👎.** Got it / Shaky / Missed go through
  `GradeStore.grade`, which reschedules the card. Other items keep 👍 / 👎,
  which steer the extractor; prep cards don't come from the extractor.
- **The markdown renderer stays escape-first.** It gains fenced code
  (monospace, never wrapped, scrolls sideways; light Python highlighting),
  tables (scroll sideways), lists and headings. Only tags it generates are
  emitted, so model-written text still can't inject markup.
## 2026-11-25 — Prep mode: interview prep in For you

The maintainer is preparing for mid-level interviews and wanted the feed to
help. For you was almost all coding insights (162 of the last 179 stories)
and prep lived only in the Interview tab (#116, #118). Prep mode (#132) is a
switch at the top of For you.

- **The switch.** Stored server-side in a new key/value table,
  `feed_preferences`, so the phone and the Mac agree (one reader, no
  cookie). Default **on**, since more prep is what was asked for now. It is a
  plain form post that reloads For you with a new edition, so it works
  without JS. It sits fixed at the start of the chip row while the type chips
  scroll beside it.
- **The blend** (`for_you.blend_edition`).
  - An edition keeps the number of slots it would have without prep: one per
    work story that is unseen or due. It never has fewer than 30
    (`PREP_MIN_SLOTS`) while there's prep to show, so being caught up on work
    still leaves a practice run.
  - `DAILY_AGENT_PREP_MIX` (default 0.5) of the slots go to prep. Prep is
    spread evenly, work first (W P W P at 0.5, W W P at 1/3), not in a block.
    When one side runs out, the other fills its slots.
  - Prep is ordered by `build_edition`, the same rotation as the Interview
    deck: unseen first, seen cards only when due.
  - Work stories are trimmed to the best: higher score first; at equal score,
    unseen ones from the last 3 days, then older unseen ones, then due
    revisits. The kept ones are then ordered as For you always orders them.
    Trimmed ones are still unseen, so a later mix brings them.
  - Hidden and 👎 items never appear: 👎 already hides (#126).
- **Unchanged.**
  - With the switch off, `new_edition` takes exactly the old path. A test
    checks this against `build_edition` over the non-prep items.
  - A type chip shows only that type.
  - The Interview tab, Latest, the unseen count and the "new insights" pill
    still ignore prep.
- **The end of an edition.** With prep mixed in it says "That's the end of
  this mix", not "You're all caught up", because trimmed stories may be
  waiting. The next revisit there includes prep. Code refers to `PREP_TYPES`,
  never a literal list, so new prep types (#130) join the blend without
  further changes.
## 2026-11-25 — Practice cards from YouTube videos and from study sessions

Two learning sources gave the maintainer nothing to practise from: YouTube
videos became articles only, and study sessions with Claude Code were mined for
coding insights as if they were work (#139). Both now add cards to the DSA and
System design tracks through `PrepItems.put` (`feed/practice_cards.py`).

- **No extra model calls.** The call that writes a video's story also returns
  0–5 `interview_cards`, an empty list unless the video teaches interview
  prep, DSA or system design. The insight extractor's existing schema gained
  two optional fields, `study_session` and `prep_cards`, so it recognises
  study and writes its cards in the same call. Only the backfill makes a call
  of its own, and only for stories written before cards existed.
- **One card shape.** A card is a question with tap-to-reveal steps: `###
  Answer`, then `### Why it matters` when there is something to add. DSA
  cards are `drill`s and design cards are `design`s. A study session that
  worked through a whole design also yields a walkthrough card, whose steps
  follow the session's order (Requirements, Core entities, API, ...) and
  stand in for the answer. Cards must be correct even when the source or the
  reader's mock answer wasn't. Every card is cleaned before it's stored:
  unknown tracks, short questions and cards with nothing to reveal are
  dropped, and a stray `### ` line becomes bold so it can't start a step.
- **Tags that add up.** DSA tags are kept only if they're in `DSA_PATTERNS`
  (`sources/practice_pack.py`), after the usual spellings are mapped to the
  canonical slug ("hash-map" becomes `arrays-hashing`). That way grades add
  up per pattern. Design tags are open slugs; the prompt gives examples, and
  tags that only name a track ("system-design") are dropped.
- **Video cards.** Their source is `yt-<channel id>`, labelled "▶ <channel>",
  and their keys are `prep:yt-<channel>:<video id>-<n>`. The video id keeps
  its case, because YouTube ids can differ only in case. Writing a video
  again replaces its cards in place and removes the positions it no longer
  has, so it never duplicates them. A new `video_cards` table records every
  video whose cards were written, including those with none, so the backfill
  skips it. The table is added; nothing is renamed or dropped.
- **Backfill from the stored story.** `prep cards-from-videos` reads each
  story as stored, newest first, and fetches no captions. A video that fails
  stays to do, and three failures in a row end the run. It needs the claude
  CLI, so it refuses to run on the feed server.
- **Study sessions.** A batch is study when its session ran in a study
  folder or when the extractor says so. Study folders come from
  `DAILY_AGENT_PREP_STUDY_PATHS`, default `interview-prep`. A name matches a
  whole folder on the path, so `interview-prep-tools` doesn't count; a path
  (`~/prep`) matches what's under it. A study folder forces study whatever
  the model says, and the prompt is told. A study batch stores up to 8 cards
  under the `study` source ("From your study sessions") and drops the
  extracted insights. The marker lane still captures `insight:` notes. Study
  cards are keyed by their normalised question, so a question studied twice
  is one card, updated in place.
- **Work sessions are unchanged.** Cards the model returns for a work batch
  are ignored, and ratings feedback (#127) reaches the extractor as before.
  Transcript messages now carry the session's `cwd` so the folder can be
  checked.
## 2026-11-25 — The mock interviewer lives in the Ask box, one turn per row

Reading prep cards is passive, and the maintainer wanted practice closer to a
real round (#133). "Interview me" on a prep card starts a short mock interview
with Claude as a mid-level interviewer.

- **Built on Ask, stored apart.** Each turn is a row in a new
  `feed_interview_turns` table, so `feed_questions` and old code during a
  deploy are untouched. Turns share an interview id and a turn number. A
  unique `(interview, n)` means two taps on "send" can't both become the next
  turn. The table is a `StoryQueue` (claims and 1h/2h/4h retries), and the
  Mac's existing Ask loop (`QuestionSync`) works through it after the
  questions. That keeps it behind the same `claude_available()` gate and
  needs no second loop.
- **One `claude -p` call per turn, no tools.** Each call gets the card and
  the transcript so far, with one of three tasks (open, next, verdict), each
  with its own JSON schema. The verdict comes back as structured fields
  (summary, strong, missing, beyond, outline, grade) and is stored as the
  feed's small markdown subset. The suggested grade uses the self-grading
  codes from #131. It is shown, not recorded: the reader still grades the
  card themselves.
- **Mid-level bar.** "Missing" lists only what a mid-level candidate is
  expected to cover. Senior or staff points go under "Optional: beyond
  mid-level" and don't count. Resume cards are the only source of facts
  about the maintainer's work. The model asks for a missing fact instead of
  inventing it.
- **Quiet Telegram.** No message per turn. One goes out for the verdict, or
  when a question took longer than 2 minutes (the reader has probably left).
- **Length.** `interview_questions` (default 4, kept within 1 to 10) is the
  number of questions before the verdict. "End & grade" stops sooner and
  grades only what was answered. Each interview stores its own count.
- **Start over never hangs.** A retried turn can wait hours (a usage limit),
  so "Start over" drops a turn still queued for the Mac. It waits only while
  Claude is writing a turn or a verdict is pending. A conditional update means
  a claim that won the race is never dropped.
## 2026-11-25 — A morning prep drill on Telegram, and a /progress page

#136 gives interview prep a daily rhythm and a view of how prepared the
reader is. Both only read and write the shared database; neither calls a
model.

- **Drill in the morning, answers in the evening.** At
  `DAILY_AGENT_PREP_DRILL_HOUR` (9) in `DAILY_AGENT_TIMEZONE` (Asia/Kolkata)
  the bot sends one DSA card and one design card, prompt only, each linked to
  `/i/<key>` in the feed. At `DAILY_AGENT_PREP_ANSWER_HOUR` (20) it sends
  their answers: a DSA card's Pattern and Key idea, a design card's 30-second
  recap (else its first step). Plain text with no `parse_mode`, so card
  markdown can't break a send. Grading stays in the feed.
- **Picking.** Due or never-seen cards come first. Then cards on the reader's
  weakest tags (for DSA, canonical patterns only), then ones not drilled this
  week, then must-do cards, then problems before pattern quizzes. Ties rotate
  by day. A card drilled yesterday is never picked, and neither is a hidden
  one. A track with nothing eligible sits the day out.
- **Exactly once, from either machine.** The loop runs inside `daily-agent
  web` wherever Telegram is configured (`DAILY_AGENT_PREP_DRILL_TELEGRAM=false`
  turns it off). Each (local day, slot) is a `prep_drills` row, claimed with an
  insert-once and RETURNING, so the Mac and the server can't both send. A
  failed send is tried up to three times, 10 minutes apart. A runner that dies
  mid-send is not retried, because a duplicate message is worse than a missing
  one.
- **Catch-up.** A machine that slept through the morning sends the drill
  when it wakes, until the evening hour. Answers go out only after a drill
  did. The feed's quiet hours hold both.
- **`/progress`** reads only the shared database, so the server shows it too.
  It has a countdown to `DAILY_AGENT_INTERVIEW_DATE` (hidden when unset), the
  streak of local days with a grade, and per track the cards, seen, graded
  and got-it rate. There is a tile per canonical DSA pattern (a pattern with
  no cards shows as a gap) and per design topic; each links to the Interview
  tab filtered by track and tag. Then the 5 weakest tags and the last 7 days
  of grading as bars. Everything goes by each card's latest grade. The
  Interview tab's header links to it.
- A bad `DAILY_AGENT_TIMEZONE` falls back to UTC with a warning instead of
  stopping the feed server.
## 2026-11-25 — A daily system design writer: one case study and one building block

The maintainer is preparing for a mid-level system design round, using Hello
Interview's Delivery Framework. #134 has Claude write system design cards from
a curated topic list, a little every day.

- **A topic list in code, not open-ended generation.** About 45 topics in
  `feed/design_topics.py`. Each topic has a brief that fixes its scope, so a
  rewrite answers the same question. Building-block slugs are the tag
  vocabulary: a case study is tagged with the blocks it uses. That way a weak
  block pulls the case studies built on it forward, and the reverse. The
  topics are generic and public. Quick-commerce topics get a short public
  description of the business model as context, never interview notes.
- **Mid level, with senior material marked optional.** The Delivery
  Framework's sections are the steps. Senior-only depth sits in "Senior
  extras (optional)", so the core stays what a mid-level answer must cover.
- **Limits live in the JSON schema** (lengths and item counts), as #102
  learned. A case study is asked for in 700-900 words, and the schema keeps
  it to about 5k characters, a few minutes per step on a phone. Headings and code fences in model text are flattened, so
  only our own `### ` lines start steps. A diagram too wide or too tall for a
  phone is dropped.
- **A daily pace, not a backlog.** Each local day queues
  `prep_design_per_day` case studies and `prep_blocks_per_day` building blocks
  (1 each). The loop in `daily-agent web` checks every 15 minutes. After the
  Mac sleeps, it writes today's cards and skips the missed days. Cards asked
  for by hand (`--limit`, `--topic`) don't use up a day. A topic is written
  once. Failures use `StoryQueue`'s backoff, then wait behind every untried
  topic.
- **The loop wraps the app instead of living in `web/app.py`.** `daily-agent
  web` puts an ASGI wrapper around the feed. The wrapper runs `sync_forever`
  for the app's lifespan, so the web app needs no new parameters. It runs only
  where `claude_available()` and `DAILY_AGENT_WEB_PREP_DESIGN_SYNC` allow,
  which means never on the feed server.
- **The cheat sheet is hand-written.** Latency and throughput numbers are
  checked once in code, so they never drift between model runs.

## 2026-11-25 — Practice packs and talk-track notes become prep cards as written

The maintainer already had a DSA practice pack (an index README, problem
statements and answer write-ups) and a system design talk track as markdown.
#135 imports them through `PrepItems.put` instead of having Claude rewrite
them.

- **Their words, our steps.** A pack problem is one `dsa` card: the statement
  is the prompt, and the answer is cut into fixed steps (Pattern, Key idea,
  Brute force, Optimal solution, Walkthrough, Edge cases & follow-ups). The
  answer's sections are matched to those steps by heading, and their content is
  never rewritten. A section no rule recognises stays with the step before it,
  so nothing is dropped. A dry run on the real pack lost no source lines.
- **Only our steps start with `### `.** Headings inside a prompt or a step
  become bold lines. Otherwise a nested `### Alternative` would split a step,
  and the feed's renderer shows bold but not headings. Fences are left alone
  (`split_steps` already ignores `###` in code), and a fence left open at the
  end of a step is closed so it can't swallow the next one.
- **One pattern vocabulary.** `DSA_PATTERNS` in `sources/practice_pack.py`
  lists the 25 canonical slugs, shared with the DSA writers and the weak-spot
  reader. Free-text patterns map to it by keyword rules, and a more specific
  slug replaces the one it implies (`binary-search-on-answer` over
  `binary-search`). The pack's company tag (`blinkit`) and `must-do` name a
  source and a priority, not a skill. Consumers that want skills keep only
  tags in `DSA_PATTERNS`.
- **Re-runnable, per source.** Each pack or notes file is its own source
  (`dsa-<folder>`, `notes-<file>` by default), imported with `replace=True`.
  An edit updates the card in place and keeps its grades and schedule. An
  empty or wrong folder is an error, so it can't wipe a source.
- **Talk tracks:** one file is one card on a chosen track. The H1 is the
  title. The prompt is the question, derived from the H1's topic ("Rate
  limiter: interview talk track" gives "Design a rate limiter. Talk me through
  it.") or given with `--question`. Each `## ` section is a step, in order.
  The topic slug is a tag.

## 2026-11-25 — Interview prep has three tracks, one card store, and self-grading

The maintainer's focus is now interview prep, with a DSA round and a system
design round, and they asked for several prep features to be built in
parallel (#130 and the PRs that follow it). They all share one foundation, so
that each feature only adds cards or reads grades:

- **Tracks** (`feed/prep_tracks.py`): Resume (`interview`, `concept`), DSA
  (`dsa` problems, `drill` "which pattern?" quizzes) and System design
  (`design` walkthroughs, building blocks, recall cards). `PREP_TYPES` lives
  there now. Every prep type stays out of For you and Latest, as in #116.
- **One way in:** features put cards in the feed with `PrepItems.put(source,
  label, items)`. Each card is a `web-only` insights row with a `prep:` key,
  and its source label (e.g. "Blinkit DSA pack") shows as the publisher. A
  re-import with `replace=True` only touches its own source's cards.
- **Steps, not one answer:** a card's text reveals in steps. The prompt comes
  first, then one tap per `### <title>` section (Pattern, Key idea,
  Complexity, Solution). Resume flashcards keep their single hidden answer.
- **Self-grading** (`feed/prep_grades.py`): Got it, Shaky or Missed, kept as
  a history. A grade reschedules the card: missed comes back tomorrow, shaky
  in 3 days, and got-it in 7, 21, then 60 days while got-its run on. That's
  stricter than the view-count gaps, because a card read isn't a card
  answered. Each card's latest grade per tag gives the weak spots that the
  daily writers aim at and the progress page shows.

## 2026-11-14 — Merging to main deploys; each machine pulls

The maintainer wanted a merge to `main` to deploy (#128). The repo is public
and the server is reachable only over the tailnet, so the deploy is **pull,
not push**. Neither machine is reachable from GitHub, and GitHub holds no SSH
key, tailnet key or runner on our machines. A self-hosted runner on a public
repo would let any PR run code there.

- **The trigger.** Every 2 minutes (a systemd timer on the server, launchd on
  the Mac), each machine fetches `main`. A new commit is deployed only once
  both CI checks have passed *for that commit*. That is read from GitHub's
  public check-runs API without a token. A failed commit is remembered and
  never deployed.
- **Safety.**
  - Server first, with a `pg_dump` before every deploy (14 kept, on top of
    Lightsail's daily snapshots).
  - The Mac waits for the server's `/version` to show the commit, so the
    backup and any schema change happen once, on the server, before either
    machine runs the new code.
  - `update.sh` is pinned to the commit (`DEPLOY_SHA`), never a newer tip.
  - Health = `/version` reports the commit. Otherwise roll back to the
    previous commit and remember the bad one.
  - A checkout with local edits is left alone.
  - A file-based pause switch.
  - Telegram reports each deploy, failure and rollback.
- **Limits.** Rolling back the code doesn't undo a schema change; the dump is
  there for that. So PRs keep schema changes additive (AGENTS.md).
- **CI hardening, done at the same time.**
  - `permissions: contents: read`.
  - Actions pinned to commit SHAs.
  - `tests (postgres)` is required on `main` too.
  - Workflows from outside contributors' PRs wait for approval.

## 2026-11-14 — Rate items 👍 / 👎, and the extractor learns from it

The maintainer found some generated items useless. They compared four
clickable mockups:
- **A:** swipe
- **B:** ✕ plus reasons
- **C:** rate it
- **D:** a tidy-up mode

They chose **C** (#126).

- **Where it shows.** A 👎 on every card, and "Was this worth reading?
  👍 / 👎" at the end of every item, where the judgment is fresh.
- **👎 is a hide plus a rating.** It reuses `web_feed_state.dismissed_at`, so
  the item leaves For you, Latest and Interview and lands in Hidden. Undo
  clears both. A short sheet asks why. It's optional and multi-select, with
  four fixed reasons plus "Fewer from <source>" and "Fewer <type>". 👍 on a
  hidden item brings it back.
- **A new table, no migration.** One row per item in `feed_ratings` (latest
  rating wins), created with `create_all`. Existing tables are untouched.
- **Teaching the extractor.** `extraction_feedback` turns the latest 20 👎 and
  10 👍 *coding insights* into a note: headline, type, project and reasons,
  plus the projects and types the reader wants fewer of. The note goes into
  the extraction prompt, together with the session's project, so "fewer from
  daily-agent" can apply. The system prompt explains how to use it.
  - Feedback is read once per run, and a failure to read it never blocks
    extraction.
  - Ratings of videos, posts and prep cards don't steer the extractor, which
    doesn't write those.

## 2026-11-14 — A quiet YouTube channel brings one older video a day

The maintainer asked that a followed channel with no new videos go back one
video a day: the 6th, then the 7th, and so on (#124).

- **Per source, per local day.** After each check (every 3 hours), a source
  that has queued nothing today, whether new, initial, or older, queues the
  newest video it hasn't taken. A day with a new upload brings no older one.
  "Today" starts at local midnight on the Mac, so the pace stays at one a day.
  A rolling 24 hours would drift later at every 3-hour check.
- **Where older videos come from.** The RSS feed lists only about 15 videos.
  Beyond that, the channel's public long-form uploads list (`UULF…`, newest
  first, no Shorts) is read 100 at a time through YouTube's own continuation
  requests, up to 10 pages. A playlist source walks the playlist. A video
  older than the feed is read from its watch page, for its exact upload date
  and description. There is still no API key. If YouTube changes these pages,
  going back stops and reports the error. New uploads are unaffected.
- **No schema change.** `videos.found_at` now means "found, or taken from the
  backlog", which is all the "queued today?" test needs. A private or removed
  video stays `skipped` with an `unavailable:` error, so it's never tried
  again. At most 3 are tried per check.
- **Mac only**, like all story writing. `DAILY_AGENT_VIDEO_BACKFILL=false`
  turns it off.

## 2026-11-14 — Every model task runs on Opus 5.5

The maintainer asked for Opus 5.5 for every task. All seven settings now
default to `claude-code:claude-opus-5-5`: extraction, headlines, covers,
YouTube and Instagram stories, prep explainers, and Ask answers. The full
model name is pinned rather than the `opus` alias, so a new Opus release can't
change the model silently. Opus uses the Claude plan faster than Sonnet did.
Fable stays unused.

## 2026-11-13 — The Ask box is a chat (option C)

The first Ask box (#119) looked plain on the phone. The maintainer compared
three clickable mockups:
- **A:** starter chips plus a sticky "Ask Claude" pill
- **B:** a floating button that opens a bottom sheet
- **C:** inline, just polished

They chose **C** (#121). The box stays at the end of the item, with no chips and
no floating button:
- The reader's question is a right-aligned blue bubble.
- Claude's answer is a soft card marked "✦ Claude". Open questions get the same
  card with a shimmering placeholder.
- The composer is a pill that grows as you type, with a round send button.

## 2026-11-13 — Ask Claude about an item; Telegram says when it's answered

The maintainer asked for a way to question any article or interview card from
the feed, with a Telegram message and a feed link once the answer is ready
(#119).

- **Asynchronous by necessity.** The phone reads the feed server, which has no
  `claude` (#111, #114). Asking only stores the question in `feed_questions`,
  in the shared Postgres. The Mac's `daily-agent web` polls for it every 15s
  (gated on `claude_available()` like the other writers), answers with
  `claude -p` (Sonnet), and sends the Telegram message. Questions wait while
  the Mac sleeps. The 15s poll is a single indexed query, so it's cheap.
- **Same queue as stories.** Questions reuse `StoryQueue` (claim, 1h/2h/4h
  retries, give up after 4). It now has an oldest-first option, so questions
  are answered in the order asked and a follow-up sees the earlier answer.
- **Context.** Claude gets the item, the earlier Q&A on it, and, for interview
  prep, that resume point's deep-dive notes. It never invents facts about the
  reader's work. The answer uses the reader's small markdown subset, plus "• "
  lines.
- **Telegram:** a plain-text message to the bot chat (`TELEGRAM_CHAT_ID`), not
  the per-type insight channels. It carries the question, up to 1,200
  characters of the answer, and `DAILY_AGENT_FEED_URL/i/<key>#ask-<id>`. A
  failed send is retried 3 times, 5 minutes apart and growing, and dropped
  after a day.
- **Reader UX:** the box sits under the text, after a flashcard's folded answer.
  While a question is open, the page re-fetches only the thread every 10s, so
  text being typed is kept. Everything works without JS too.
- **Limits:** 1,000 characters per question, 20 waiting at once, and 50 per
  item.

## 2026-11-13 — The Interview tab is a rotating practice deck

The fixed resume-point order from #115 never changed, so the same questions
always came first. The maintainer asked for rotation (#117). They chose a
practice deck over "seen ones go last" and over "fully random":

- Every visit builds a fresh deck with the same builder and view tracking as
  For you: unseen first (weighted shuffle), and seen questions come back after
  1d, 3d, 1w, 3w, then 2mo (sooner if saved).
- A question counts as seen once its card has been on screen, the same rule as
  everywhere else.
- Point chips build a deck for just that resume point.
- The end of a deck says when the next question is due. For you's "next comes
  back" no longer counts prep, and the Interview deck's counts only prep.

## 2026-11-12 — Interview prep gets its own tab, in resume-point order

After the 269 flashcards were imported, they took over For you: 14 of the
first 20 cards. The maintainer asked for a separate section (#115) and chose:

- **Only in the Interview tab.** Flashcards and concept explainers stay out of
  For you and Latest, their type chips, the unseen count and the "new stories"
  banner. Saved, Hidden and search still include them (search now also matches
  headlines, so a question finds its card).
- **Resume-point order, not a shuffled deck.** Points follow the tracker (their
  files sort that way: `01-tranzact/...` before `02-edra-labs/...`). Within a
  point come its questions in order, then its explainers. Chips pick one point.
- Flashcard cards have no cover or time, since the question is the card.
  Read next under prep suggests only prep, and under anything else never prep.
- Concept explainers aren't written automatically on the Mac for now
  (`DAILY_AGENT_WEB_PREP_SYNC=false` in the live `.env`): the maintainer asked
  for the flashcards only. `daily-agent prep write` writes them on demand.

## 2026-11-12 — Interview prep from the resume deep dive: flashcards + explainers

The maintainer keeps interview prep for their resume in a local deep-dive
folder: one file per resume point, in a fixed section format (#108). They asked
for two things in the feed:

- **Flashcards:** the written Q&A, with the answer hidden until tapped.
- **Explainers:** one per "concept to master", written by Claude.

Their constraints were only resume points (the tracker rows under a job, not
skills or general) and no recurring daily drip.

- **A one-time CLI import** (`daily-agent prep import <folder>`), re-runnable
  after editing. There's no folder watcher. Card keys are
  `prep:<point>-q<n>`, so a re-import updates answers in place and keeps the
  reader's seen and saved state. It also removes cards whose question is gone
  and rewrites explainers whose concept text changed.
- **No answer, no card.** Questions whose answer is still `⬜ OPEN` with
  nothing written (98 of 367) get no card. "Reference design — confirm"
  drafts are dropped as unconfirmed.
- **Hidden answers.** The card teaser shows the level, never the answer. The
  reader folds the answer in a native `<details>`, so it needs no JavaScript.
- **Explainers send the whole point file to `claude -p`** (Sonnet). That's how
  they can use the reader's real numbers and incidents, and the prompt forbids
  inventing any. Measured at about $0.048 each, roughly $5 for all 111. They're
  written by the web server's background loop through the shared story queue.
- **All at once.** The cards are web-only and lead For you as fresh items for
  three days, broken up by the existing type-run limit. The maintainer chose
  this over a daily drip. The Interview and Concept type chips filter them.

## 2026-11-12 — One shared Postgres; the feed is served from an always-on server

The phone could only read the feed while the Mac was awake, because the feed
was served from the Mac through `tailscale serve` (issue #111). Decisions:

- **Hosting off the Mac is now allowed.** The maintainer said data privacy is no
  longer a blocker. This supersedes the 2026-11-11 decision to keep the feed on
  the Mac.
- **One database, read and written directly by both machines; no sync layer.**
  The stores open `DAILY_AGENT_DATABASE_URL` when it is set and the SQLite file
  otherwise. The Mac captures, extracts, writes stories and delivers to Telegram;
  the server only serves the feed and records reader state. No table needs
  merging because there is only one copy.
- **Cheapest AWS setup: one Lightsail server running both Postgres and the
  feed** (Mumbai, `micro_3_1`, 1 GB, about $7/month plus about $1 of daily
  snapshots). Managed RDS was about $26–28/month for the same job. The cost of
  self-hosting is doing our own OS updates (unattended-upgrades) and backups
  (Lightsail daily automatic snapshots).
- **Tailnet only.** Postgres and the feed are reachable only over Tailscale; the
  Lightsail firewall has no public ports open. So the feed still needs no
  login, and the database is never exposed to the internet.
- **Stories are still written on the Mac.** The server runs with
  `DAILY_AGENT_WEB_VIDEO_SYNC=false` because `claude -p` needs the Mac's signed-in
  Claude Code. Following a channel on the phone stores and queues it in the
  shared database; the Mac's feed job writes the stories within about 10 minutes
  of waking.
- **When the Mac is offline, nothing is lost.** Writes fail and the transcript
  cursors don't advance, so the next sweep re-reads them. Stale connections are
  replaced (`pool_pre_ping`).
- **Postgres databases use the `C` collation.** The stores compare and sort ISO
  timestamp strings and keys (feed cursors, watermarks). SQLite compares bytes;
  Postgres's default `en_US` collation ignores punctuation and would reorder
  them. `db copy` and the Postgres test run refuse other collations.
- **Inserts report new rows through `RETURNING`, not `rowcount`.** psycopg's
  `rowcount` is -1 for SQLAlchemy INSERTs, which made every insert look like a
  duplicate.
- **The whole offline suite also runs on Postgres** when
  `DAILY_AGENT_TEST_DATABASE_URL` is set (CI job `tests (postgres)`). Each SQLite
  path a test opens maps to its own schema, so tests didn't need rewriting; the
  four that hand-build an old SQLite file are marked `sqlite_only`.

## 2026-11-12 — Follow Instagram accounts through the official Graph API

The maintainer asked to follow Instagram accounts the same way as YouTube
channels (issue #107). Decisions:

- **Official API only, no scraping.** Business Discovery (Instagram API with
  Facebook Login) reads public posts of Business and Creator accounts through
  the maintainer's own professional account. Scrapers break Instagram's terms,
  break often, and can get the account blocked. The cost: personal and private
  accounts can't be followed.
- **A Page token, saved to `.env`.** `daily-agent instagram connect` swaps a
  short-lived Graph API Explorer token for a long-lived user token, then takes
  the linked Page's token from it. A Page token made this way doesn't expire,
  so there's no 60-day renewal. It is sent in an `Authorization` header, never
  in a URL, so it can't reach logs. The connect command never prints it.
- **Claude sees the images.** Carousels carry their content in the slides, so
  `claude -p` gets up to 4 images as base64 image blocks in one
  `--input-format stream-json` message. It still runs with no tools. A reel's
  audio isn't available; its story covers only the caption and cover frame
  (transcribing reels is a possible follow-up).
- **Images are stored.** Instagram's CDN links expire within days, so each
  post's images are downloaded once (only from Instagram/Facebook CDN hosts,
  over https, without the token, at most 8 MB each) and served from
  `/ig/<shortcode>/<n>.jpg`. Expired links on a queued post are renewed by
  re-reading the account.
- **Shared queue.** Claiming, retries and source bookkeeping moved from
  `feed/videos.py` into `feed/story_queue.py`, so both platforms use the same
  code instead of two copies.
- Stories are insights with key `ig:<shortcode>`, type `instagram`, status
  `web-only` (never Telegram), and the account as their source.

## 2026-11-12 — Follow a YouTube channel even while YouTube's RSS server is down

Following `@anthonywritescode` failed with "no public video feed". The link
was fine; YouTube's RSS server was answering 404 for every channel (#103).
These outages recur, often for hours a day, and YouTube has never
acknowledged them. So a feed 404 now means "try later", never "bad link".
When following, a feed that doesn't answer falls back to the channel's or
playlist's own page to confirm it exists. The source is then followed,
unchecked, and the background loop queues its latest videos once the feed
answers. We kept RSS as the only video list rather than adding a fallback
scraper of the channel page or the YouTube Data API. Outages only delay
stories by hours, which is fine for a reading feed. The Data API would need a
Google key.


## 2026-11-12 — Follow YouTube channels; Claude writes a story per video

The maintainer wanted feed stories from outside the coding sessions: paste a
YouTube channel link, and its latest videos turn into feed stories in the
background, with the video embedded in the reader (issue #99). The
maintainer's calls: one article per video; the latest 5 on follow, then every
new upload; mixed into For you and Latest with a Sources page to manage
channels; and written the same way as all other model work, through Claude
Code (#95).

- **Captions in, not the video.** `claude -p` runs with no tools, so it can't
  open a link. The app fetches captions with `youtube-transcript-api` and sends
  them as text, marked untrusted like transcripts. No YouTube API key: channels
  resolve through their public page and RSS feed. Only `youtube.com` is ever
  fetched, since pasted links are rebuilt on it. A new video without captions
  waits up to 6 hours for auto-captions, then is written from its title and
  description.
- **Stored as insights** (`video:<id>`, type `video`, status `web-only`), so
  saving, hiding, views, revisits, search, and Read next work unchanged. The
  outbox only queues `new` insights, so video stories never reach Telegram
  (Telegram pacing is unchanged). Channel and queue state live in
  `video_sources` and `videos`.
- **Written by the web server**, in a background loop. It is the one process
  that always runs under launchd, and Follow starts it at once. A conditional
  claim keeps it and a manual `videos sync` from writing the same video twice.
  A claim left by a crash expires after 15 minutes.
- **Limits in the JSON schema, not just the prompt.** Sonnet ignored "at most
  75 characters" (headlines ran to 100+). Claude Code validates
  `--json-schema` replies and has the model retry, so `maxLength` holds.
- **YouTube images are loaded from YouTube.** Cards use the video thumbnail
  (`i.ytimg.com`, no referrer), and the reader embeds `youtube-nocookie.com`.
  This is the first thing the feed loads from outside the Mac. It is limited to
  public video content the maintainer chose to follow. Insight covers still
  come from the database.
- Cost: about $0.03-0.04 per video story with Sonnet (measured on 5 videos of
  about 7 minutes each).

## 2026-11-12 — All model work runs through Claude Code in the background

The Vertex AI sign-in for the work account stopped refreshing about 9 hours
after it was created ("Reauthentication is needed"), which looks like a
Workspace re-sign-in policy; an unattended job can't run on it. Claude Code is
always installed and signed in on the Mac, and the maintainer wants every model
call to go through it (issue #95). This supersedes Gemini on Vertex as the
default; Gemini remains available through pydantic-ai model strings.

- **`claude-code:<alias>`** model strings run headless `claude -p` with JSON
  output: extraction uses `--json-schema` structured output, covers return SVG
  text. Defaults: `sonnet` for extraction, headlines, and covers. Covers
  started on `fable` (the subagent-drawn covers the maintainer liked were
  Fable's) but moved to `sonnet` the same day: Fable exhausts the plan's
  limits, so it isn't used for anything (issue #100). The scheduled sweep on
  the Mac currently runs with `--max-covers 0` (maintainer stopped image
  generation).
- **Locked down, because prompts carry transcript text:** `--tools ""` (no
  tools), `--strict-mcp-config` (no MCP), `disableAllHooks` (the `SessionEnd`
  hook would start another flush), `--no-session-persistence` (the sweep would
  otherwise read the call back as a session), a task system prompt instead of
  Claude Code's, an empty working directory, prompt on stdin, and parent-session
  variables (`CLAUDECODE`) stripped. 300 s timeout per call.
- **Headlines and covers are now written automatically** by the sweep after
  capture (up to 100 headlines and 10 covers per run), with the same briefs the
  subagents used, and still never by Gemini. `titles-generate` writes headlines
  on demand; `titles-import` and `covers-import` remain for hand-made batches.
- **Cost:** usage counts against the signed-in Claude plan; the sweep logs the
  per-run total Claude Code reports at API rates.
- Tests can't reach the real CLI: `tests/conftest.py` points
  `DAILY_AGENT_CLAUDE_BIN` at a missing file, and the backend is tested against
  a fake `claude` script.

## 2026-11-12 — A timed sweep reads every project, not just sessions that end

Insights were captured only when a Claude Code session ended: the `SessionEnd`
hook flushes the ended session's folder. Most sessions run inside Zed over ACP,
which keeps each thread's Claude process alive until Zed quits, so they rarely
end. Over 30 days 19 of 41 Zed transcripts were never read, and folders used only
from Zed were never read at all (issue #91).

- **`insights sweep` on a 30-minute launchd timer** reads every
  `<project>/<session>.jsonl` under `~/.claude/projects` that was written to
  since it was last read and has been quiet for 10 minutes. A long conversation
  is therefore read in pieces at its pauses; each piece is extracted on its own.
- **The cursor records when reading started**, so the "written since last read"
  check never skips lines appended mid-read, and unchanged files aren't opened.
- **Shared with the flush:** the same per-file cursors and lock (refreshed per
  transcript so a long sweep isn't reclaimed as stale). The hook stays as the
  fast path for terminal sessions.
- **Web now, Telegram unchanged.** The sweep publishes to the web feed and
  queues for Telegram but never delivers; Telegram's pace stays tied to the
  flush until the maintainer revisits it.
- **Failure handling:** a transcript that fails keeps its cursor and is retried
  next sweep; three failures in a row end the run (a provider outage). The
  extractor now has a 120 s request timeout and 3 attempts so an unattended run
  can't hang.

## 2026-11-12 — Gemini runs on Vertex AI, not the Gemini API key

The Gemini API key's project ran out of quota (`429 ... check your plan and
billing details`), which stopped both insight extraction and cover drawing.
Gemini now runs on Vertex AI in a billed Google Cloud project
(`google-cloud:gemini-3.8-flash`, location `global`). It is the same model
for every use case (maintainer's call: only `gemini-3.8-flash`). No code
changed; Pydantic AI's `google-cloud:` provider and environment settings
cover it.

- **Dedicated credentials.** daily-agent uses its own Application Default
  Credentials in a separate gcloud config, pointed to by
  `GOOGLE_APPLICATION_CREDENTIALS`, signed in as the account with Vertex
  access. The machine's default ADC belonged to a different account with no
  Vertex access, so reusing it failed with 403. It is left untouched for
  other tools.
- **Why Vertex over just adding billing to the API key:** IAM-scoped
  credentials instead of a long-lived key in `.env`, and paid-tier data terms
  for content that includes internal company code. The project and account
  are temporary; the maintainer plans to move to a personal project later,
  which is the same steps with a different project.

## 2026-11-12 — Illustrated covers drawn by subagents replace the gradient covers

The generated gradient covers read as generic (maintainer: "awful"). Each
insight can now have an SVG illustration, a visual metaphor for its specific
idea (issue #87). The first 301 were drawn by 12 parallel Fable 5.2 subagents
from a shared art brief; how new insights get covers (the generation pipeline)
is deliberately left for later.

- **Stored in the main database** (`insight_covers`: key, svg, source,
  updated_at), so backups include them and nothing derived from private insight
  text sits in the repo. They first lived in a gitignored folder and were moved
  in at the maintainer's request. Missing covers fall back to the gradient.
- **Model-drawn covers use the same brief.** `covers-generate` sends the
  subagents' art brief to the configured model (Gemini) for insights without a
  cover, validates each SVG, and retries once with the validator's reasons.
  It's manual and not wired into the flush; the generation pipeline is still
  undecided.
- **Model-drawn files are untrusted.** `insights covers-import` accepts only a
  static SVG subset (allow-listed elements, fixed viewBox, no scripts, external
  references, images, foreignObject, event handlers, DTDs; 0.6-12 KB). They are
  served with `default-src 'none'` and shown via `<img>`, where SVG scripts
  never run.
- **No text in the art.** The headline is real text below the cover, and an
  illustrated cover keeps only the project badge overlay.

## 2026-11-12 — Discover-style cards and an article reader; model-written headlines

The web feed now looks and reads like Google Discover (issue #82, maintainer's
screenshots): a cover, headline, teaser, and source row per card, and tapping a
card opens an article-style reader.

- **Headlines are written in batches by Claude subagents, not by Gemini**
  (maintainer's call). `insights titles-export` lists insights without a
  headline. Subagents write one per insight from its text, and
  `insights titles-import` validates and stores them, keeping existing headlines
  unless told to overwrite. No model call is made for titles at capture time, so
  new insights show their first sentence until the next batch. Gemini headlines
  were tried first and dropped: the model was returning 503s, and a slow request
  could stall a flush. The first 301 were titled by 6 parallel subagents.
- **Generated covers, not images** (maintainer's call). A deterministic gradient
  per insight, with the hue family by type, the topic (first tag) in large type,
  and the project as a badge. Nothing is fetched and nothing leaves the Mac.
- **Source = project**, recovered from Claude Code's transcript directory name.
  That name is lossy (`/` and `-` both become `-`), so it is resolved by walking
  the filesystem, falling back to the last two name parts.
- **The reader is an overlay with history**, so ✕ or Back returns to the exact
  feed position. A full navigation would rebuild a new For you edition. `/i/<key>`
  also works as a standalone page. Opening an insight counts as a view.
- Static assets carry a content-hash query (`?v=`) so phones never mix a new page
  with a stale cached script.

## 2026-11-12 — "For you": a fresh, non-repeating feed every open, with spaced revisits

A strictly newest-first feed shows the same top posts on every open, which
quickly makes it boring (issue #80). The web feed's default tab is now **For
you**. Each open builds a new *edition*: unseen insights from the last 3 days
first, then the unseen backlog weighted-randomly by score. Seen insights are
mixed in about every 4th slot once their spaced-repetition gap has elapsed: 1d,
3d, 1w, 3w, then 2mo; saved insights use 1d, 2d, 4d, 10d, 1mo; hidden never.
The chronological view remains as **Latest**.

- **No short-term repeats.** Seen insights that aren't due are excluded
  outright, so an edition ends with "caught up" instead of padding with repeats.
- **Seen means on screen.** The page reports cards that were about 60% visible
  (or filled half the screen) for about 1s. A view counts once per edition. The
  #77 rule (rendered = seen) also counted cards that were only prefetched; those
  marks were reset once when the view-tracking columns were added (maintainer's
  call).
- **Editions are frozen.** The order is stored (`web_feed_sessions`, pruned after
  3 days), so infinite scroll stays stable while views and saves change state.
- **Diversity is a hard constraint where feasible.** There are never three of
  one type in a row, and same-session insights are not adjacent. Each slot takes
  the earliest fitting item from the whole queue; a short look-ahead let skipped
  gotchas (about half the corpus) pile up and force runs.
- This is the web-feed half of #64. Telegram's pacing is unchanged.

## 2026-11-11 — A local web feed shows every insight immediately; Telegram stays paced

Insights are read on a scrollable web page (`daily-agent web`, issue #77) as well
as in Telegram. The page reads the `insights` table directly, so an insight is
visible as soon as it is stored. Telegram keeps draining the outbox at its
existing pace, and its cadence will be revisited separately.

- **Ordered by publish time, not transcript time.** New `insights.stored_at`
  records when an insight entered the store; older rows fall back to
  `captured_at`. Catch-up flushes often store lessons from weeks-old sessions.
  Sorting by transcript time buried those; sorting by publish time puts them at
  the top.
- **Reader state is separate.** Seen, saved and hidden live in `web_feed_state`,
  not `insights.status`, which belongs to the delivery pipeline.
- **Local and private by default.** Server-rendered Starlette pages with a little
  vanilla JS and no frontend build. Binds to `127.0.0.1` with no login. Hosting off
  this machine was deferred because insights include internal code details.
- **Phone access goes through `tailscale serve` (tailnet-only), not a wider bind.**
  The server stays on loopback and Tailscale relays it to the signed-in devices.
  The tailnet is the access boundary. Binding to the Tailscale IP breaks loopback
  access and fails while Tailscale is down; binding to `0.0.0.0` would expose the
  feed to the LAN.
- **Starlette, not FastAPI.** Current FastAPI pulls an OpenTelemetry upgrade that
  forces major bumps to logfire and mistralai. Starlette was already installed
  and covers everything this page needs.

## 2026-09-21 — Focus exclusively on personal coding insights

The repository now has one product purpose: capture durable lessons from local
coding transcripts and resurface them later. The previous product areas were
removed, along with their commands, adapters, agents, tests, configuration,
scheduled services, and app-created Telegram channels.

The retained pipeline is transcript capture, explicit markers, Gemini extraction,
SQLite storage, durable queuing, pacing, and console/file/Telegram delivery.

## 2026-09-21 — Gemini is the default model provider

The default is `google:gemini-3.8-flash`, authenticated with `GEMINI_API_KEY`.
Model calls retry transient HTTP and transport failures with bounded exponential
backoff. Permanent failures such as invalid credentials fail immediately.

## 2026-06-30 — Explicit and inferred capture are separate lanes

Text following an `insight:` marker is captured verbatim without a model. A
structured extractor independently finds durable unmarked lessons. Both lanes use
stable semantic keys so SQLite can enforce deduplication.

## 2026-06-30 — Resurfacing uses the durable outbox

New insights become outbox items. Successful delivery records a permanent ledger
entry; failures are retried with backoff and eventually become dead letters.
Quiet hours and a per-run allowance keep delivery paced.

## 2026-06-30 — Telegram channels are owned by the application

When Telegram delivery is requested, the application provisions private channels
by insight type and records their IDs locally. It may reap only channels in that
registry. Unrelated Telegram channels are outside its authority.

## 2026-12-04 — Apply in my Chrome: Claude drives the reader's visible Chrome (#243)

For a Ready-to-apply job, "Apply in my Chrome" has the Mac run `claude -p` with
one MCP server only, the Playwright MCP attached over CDP to the reader's own
visible, logged-in Chrome (`DAILY_AGENT_APPLY_CHROME_URL`, default
`http://127.0.0.1:9333`, profile `DAILY_AGENT_APPLY_CHROME_PROFILE`). No shell,
file or web tools. The reader watches. Claude never types passwords, OTPs or
solves CAPTCHAs; it stops (`needs_you`) and the reader acts in the window, then
taps Continue. It always stops before the final Submit until the reader taps
Submit it. Each run is a fresh `claude -p` (no session persistence): the Chrome
tab carries the state, plus a short progress note. One run at a time, in the
background of the Ask loop. A run left running by a dead Mac is handed to the
reader, never restarted (it may have submitted).

## 2026-12-05 — Standing answers: experience and notice questions never stall (#248)

The reader's instruction: any "years of experience" question, whatever the
skill or role, is answered with their total years from the job profile;
notice-period / joining / "last working day" questions with the profile's
notice period ("15 days notice period; can join within 15 days"), never a
resignation date. Claude's prompt says so, and `with_standing_answers` fills
these after Claude's reply wherever it left them empty or needs_you, for
Naukri questionnaires and ATS forms alike. An answers-bank answer Claude gave
still wins.
## 2026-12-05 — Apply in my Chrome makes job-site accounts itself (#246)

The reader asked the Chrome bot not to stop at Workday's Create Account. Where
the application site wants an account and has no Google sign-in, Claude signs
in, creates the account, or resets the password, with the profile's email and
a password the Mac makes per site (host) and keeps in the macOS login Keychain
(service `daily-agent-apply`), never in the DB or on the server. It's given
only for that site; never for LinkedIn, Google or the job boards. Verification
and reset links are opened from Gmail in the reader's Chrome (only that email).
CAPTCHAs and SMS codes still hand over. Chrome's own "Save password" bubble
lets the reader keep it in Google Password Manager (Claude can't click
browser UI). `DAILY_AGENT_APPLY_CREATE_ACCOUNTS=false` restores stopping.

## 2026-12-05 — Naukri's last question is answered; cities match by any spelling (#251)

Naukri sends the chat's last question with `isLeafNode: true`. It was read as
"done", so the last answer (and the application) never went. Now a leaf that
asks a question still gets answered, and the chat then sends the application.
Location questions with city options pick the profile's preferred cities,
matched across spellings (Bangalore/Bengaluru, Gurgaon/Gurugram,
Bombay/Mumbai), or Remote when the profile allows it.

## 2026-12-05 — Every Resume-stage job is tailored; the JD's stack goes in (#250)

The reader asked for a tailored resume on every job that reaches Resume, next
to the original pick, so they choose which to send. `ResumePrep` still asks
Claude for the best base resume but ignores its as-is verdict: it always plans
and builds a tailored draft, and never moves a job to Ready to apply on its
own. The job card offers "Send the original as is" next to the tailored draft's
Finalise. Jobs already moved to Ready by the old as-is rule are left alone.

The reader is open to any backend or full-stack role whatever the stack, and
avoids frontend-only and mobile-only roles. So: (1) the matcher no longer
scores a different stack lower and scores frontend-only or mobile-only roles
below 50; (2) tailoring puts the JD's missing tech (language, framework,
database, cloud, tooling) into the resume: Skills, the headline, and
alongside the closest real work, as *stretch* edits that name the real work
they map to (`built_on`) and what to learn before the interview (`defend`).
This replaces the earlier "technologies they never touched are gaps" line,
at the reader's request. Employers, titles, dates, degrees and certifications
are still never invented, and the work in each bullet stays real. Gaps are now
only what a line can't cover (years, a degree, an untouched domain).

## 2026-12-05 — Answer to get shortlisted; every answer lands in the job's notes (#254)

Applying used to stop on any question the profile didn't literally answer.
The reader's goal is to get shortlisted at scale, so open-ended questions
(examples, "how have you used AI", "why this role") are written from the
resume and experience bank (true, specific, real numbers); needs_you is kept
for facts that can't be known (referral names, IDs, attestations, dates). The
Chrome bot now gets the resume's text and the experience bank, and returns
every question it answered.

`application_answers` keeps what each application said (Chrome, Naukri,
Greenhouse/Lever/Ashby). Once applied, an "Application notes" block in the
company's notes holds Claude's fit, the strengths to lead with, the gaps to
prepare for, the resume sent, and every Q&A (replaced, never duplicated; the
reader's own notes kept). The answers also go to the answers bank.

## 2026-12-05 — The matcher takes AI-engineering roles; 3 years stretches to posts asking up to 5 (#260)

Live data from Dec 3–5: 50 of 113 jobs scored under 60, mostly for "the post
wants 4–6 years, you have 3", and AI roles weren't treated as the reader's
field. The reader wants 30+ applications a day, with a backend + AI
engineering profile. Decisions:

- **Roles.** Backend, full-stack and AI engineering that builds software
  (LLM apps, RAG, agents, evals, AI platform / ML infra) all fit, whatever
  the stack. Frontend-only, mobile-only, QA, and research / model-training
  roles are below 50. Data engineering, analytics and MLOps-only roles are
  partial fits (50–69).
- **Years.** The profile gets `stretch_years` (default 2; form: "Apply to
  posts asking up to this many years more"). The matcher sees only
  `max_post_years` = years + stretch. A post whose minimum is at or under it
  is never pushed below 60 for years alone. Above it, or a Staff / Principal
  / Architect / Director / Manager title, is below 50. The reader chose
  "up to 5 years" with 3 years of experience.

## 2026-12-05 — The job pipeline has its own loops; scoring in parallel; the plan limit pauses Claude (#259)

All background model work on the Mac used to run in one serial loop
(`QuestionSync.run_once`), one `claude -p` at a time, so an Ask answer could
wait behind a tailored resume build (several Opus calls, minutes) and
scoring waited behind tailoring. The goal is 30+ applications a day.

- **Loops.** The Ask loop keeps questions, mock interviews, the assistant,
  company research and messages. The job pipeline runs beside it in
  `feed/job_loops.py`, each loop with its own wake event in the web app:
  `jobs` (find + score), `resumes` (decide → plan → build → drafts, in that
  order), `applying` (Greenhouse / Lever / Ashby, Naukri / Instahyre on-site,
  then application mail), and `quick`: starting Apply in my Chrome runs and
  "Save to my resumes folder" (no Claude). Those two are what the reader
  waits for, so they never queue behind a resume build or an application
  pass; a folder copy is claimed once, so the resume loop may also do it.
  Every web action wakes the loop that does its work. The loops start only
  where `claude` exists, like the Ask loop (#114). `daily-agent questions
  answer` now runs only the Ask work.
- **One opener of the jobs browser.** Finding (Naukri / Instahyre sources)
  and applying on those sites now run in different loops but share one
  Chrome profile, which Chrome refuses to open twice ("ProcessSingleton").
  `job_portals.chrome()` wraps each browser in a per-profile asyncio lock
  (`sources/browser_lock.py`); whoever comes second waits.
- **Parallel scoring.** `JobSync` scores up to `DAILY_AGENT_JOB_SCORE_PARALLEL`
  (default 2) claimed postings at once with a semaphore.
- **Plan limit.** A `claude` failure that says the plan's limit was hit (a 429,
  "hit your … limit", "usage limit", "resets <time>") raises `PlanLimitError`
  with the reset time read from the message (30 min when it can't be read)
  and pauses a process-wide gate (`claude_code.PLAN_GATE`). While paused,
  every Claude call fails fast without starting `claude`. Job scoring, resume
  prep, tailoring, drafts and Ask answers put the item back without counting
  an attempt (questions wait until the reset); the Naukri apply waits until
  the reset without counting a try. One log line on pause, one on resume.
  Not covered yet: Greenhouse / Lever / Ashby application prep (retried
  after its claim expires), mock interviews, the assistant, research and
  mail still count the failure as before.

## 2026-12-05 — LinkedIn jobs from the public guest search, logged out (#257)

LinkedIn's job-alert emails (#195) bring about no jobs a day, and the reader
wants 30+ applications a day. They approved a read-only, paced LinkedIn
search. It uses LinkedIn's **public guest search**
(`jobs-guest/jobs/api/seeMoreJobPostings/search`, what the logged-out jobs
page loads more results from), then reads each new job from its public
page (the search card's own link, `in.linkedin.com/jobs/view/<slug>-<id>`,
which the alerts' `parse_guest_page` reads as is). **No login, no account, no cookies**: the reader's LinkedIn account
can't be restricted by it, because it's never involved.

- Queries come from the job profile: each role in each city, plus remote in
  India (`f_WT=2`), posted in the last 24 h (`f_TPR=r86400`) at associate /
  mid-senior level (`f_E=3,4`). Roles needing the same title words are one
  query (SDE2 = Software Engineer); "A/B Engineer" is two; a bare
  "Developer" isn't searched (that's every job). Each check runs a few of
  them in turn; the turn follows from the time slot, so nothing is stored.
- Results go through `job_filter.prefilter` and the inbox's dedup before any
  job page is read. At most `DAILY_AGENT_LINKEDIN_SEARCH_NEW` (15) new jobs
  a check are read in full, since each costs an Opus score. Defaults are 3
  queries of 1 page, so a check makes at most ~18 requests: LinkedIn refused
  this IP after ~20 test requests in 40 minutes, and a refusal costs 6 h, so
  the budget starts low and goes up only once live checks pass. Every 2.5 h, on
  the Mac only (where `claude` runs, so from the home IP, never the server).
- Postings are `source=linkedin` with LinkedIn's job id, so a job found by
  both the emails and the search is one job. The search's checks are kept
  under their own name, `linkedin_search`, so the two sources keep separate
  intervals and errors. `JobSync` learned `SourceStopped`: a source that
  stops partway has what it read stored and the stop recorded.

Risks: guest endpoints aren't an API, and LinkedIn may change the markup
(the parser then finds no jobs; nothing breaks) or rate-limit the IP. Limits
are per IP. While building this, LinkedIn refused Python's own HTTP stack
outright: httpx got a 429 (a JavaScript challenge) for a search that `curl`,
with the same Chrome User-Agent and headers, got 200 for a second later, even
with httpx over HTTP/2. It tells them apart by the TLS / HTTP/2 handshake,
which no header changes. So the search sends its requests through the system
`curl` (`sources/curl_transport.py`, an httpx transport: the code stays httpx
and the tests keep `httpx.MockTransport`). The email alerts' guest-page reads
still use httpx and likely meet the same 429; moving them to the curl
transport is a one-line follow-up. The guest `jobPosting/<id>` API kept
answering 429 (even through curl) while the job's public page answered 200,
so the search reads the public page. Requests go one at a time, 3-8 s
apart, and the first 429 / 999, sign-in wall or challenge page stops the
check, records the error in `job_sources`, and pauses the search for 6
hours. After ~20 test requests in 40 minutes, LinkedIn refused this IP's
second or third request at that pace; if that holds once the IP has cooled,
the pace (`PAUSE`) or the per-check caps should come down. The worst case is
the home IP being refused the logged-out pages for a while, not anything on
the account.

## 2026-12-07 — Self-identification answers follow the answers bank

The reader filled their answers bank and chose to self-identify on
voluntary EEO questions (gender, race, veteran, disability) instead of
declining. Until now the ATS lane declined those questions in code
(`job_apply.standard_answer`) before Claude saw them, and the form writer's
prompt always declined too, so a banked answer was never used. Now:

- `standard_answer` still declines a self-identification question without
  Claude, unless the reader's bank answers that topic (gender, race /
  ethnicity, veteran, disability, sexual orientation; matched per topic,
  so a banked gender isn't used for disability). Then Claude gets it.
- The writer prompt (ATS and Naukri on-site) and the Chrome apply prompt
  pick the option that matches the bank's answer, and decline only when
  the bank says nothing about it.

A banked answer that itself declines ("Prefer not to say") counts as no
answer, so behaviour is unchanged for anyone who hasn't banked one.

## 2026-12-07 — Antigravity (`agy`) is the backup for Claude Code (#274)

The maintainer asked whether daily-agent could use Antigravity because it's
cheaper and has generous limits. After the feasibility check they chose to
move nothing: Antigravity is only a backup in case Claude Code access is
lost. Every task stays on Claude Opus 5.5 while Claude works.

- **One choke point.** Every writer calls `claude_code.run_claude`, which
  now routes by `DAILY_AGENT_ANTIGRAVITY`: `off` (default), `auto` (Antigravity
  while Claude Code is signed out, has lost access or isn't installed) or
  `always`. No writer changed.
- **Lost access is not the plan limit.** "Not logged in · Please run
  /login" (checked live), an invalid key or token, or HTTP 401/403 raises
  `AccessLostError`. That is a `PlanLimitError`, so queued work waits
  instead of being marked failed, and `ACCESS_GATE` pauses Claude for 30
  minutes. In `auto` the backup answers meanwhile. The 5-hour and weekly
  limits still only pause: the backup isn't a way to get past them.
- **Tools on.** Headless `agy` has no `--tools ""`. In testing, a default
  run executed a shell command, and `--sandbox` didn't stop it; only
  `--mode=plan` did. The maintainer chose to let it run anything
  (`--dangerously-skip-permissions`), knowing emails, job posts and
  transcripts reach the prompts.
- **Mapping (agy 1.2.4):**
  - The task's system prompt heads the prompt, because agy's own can't be
    replaced (about 10.7k tokens of overhead per call).
  - The prompt is a single `--print=` argument with stdin closed. Prompts
    over 200 kB go in `task.md` in the run's folder.
  - Images are written as files in that folder, since headless agy accepts
    only text blocks.
  - `--json-schema` returns `structured_output`.
  - A quota error pauses `AGY_GATE` until the reset `agy usage` reports.
  - A model agy doesn't know is retried on its default model.
- **Not covered yet:** Chrome apply (it needs the Chrome DevTools MCP server
  on agy) and a scheduled backup check with an alert. `daily-agent backup
  check` runs the check by hand.
- **Terms:** Google hasn't clearly said whether scripting `agy -p` on a
  consumer plan is allowed; forum replies disagree. That's acceptable for
  backup-only use.

## 2026-12-19 — Mock rounds from lumen-desk become a CS & Python track

lumen-desk's mock interviewer (the practice app for the live-interview overlay)
now writes study cards after each round: one per technical question asked,
with the answer as it's said out loud, the key points, what the candidate got
wrong or left out, and the likeliest follow-up. Most of those rounds are CS
fundamentals and Python, which none of the three tracks fit.

- **A fourth track, CS & Python** (`cs`, type `fundamental`): step cards like
  System design's, graded and rescheduled the same way. It shows in the
  Interview tab's chips and on the Progress page; the morning drill stays DSA
  and design.
- **`prep import-mock <file>`** reads lumen-desk's `<report>.study.json`.
  Concept and Python questions go to CS & Python, design to System design,
  coding and object-oriented design to DSA. Behavioral questions are skipped:
  answers about your own work come from the experience bank, not a mock round.
- **One source per round** (`mock-<round id>`): importing the same file again
  updates its cards in place and keeps what was seen and graded.
- **No model call here.** lumen-desk writes the cards (its answer model) and
  runs the import itself after the round.

## 2026-12-24 — Applying restarts, with Easy Apply left to the reader (#292)

- `DAILY_AGENT_CHROME_APPLY_EASY=false` keeps LinkedIn Easy Apply jobs, and
  jobs whose apply kind isn't known, out of the automatic queue: automated
  Easy Apply is activity on the reader's own LinkedIn account. They stay under
  Ready to apply and can be started by hand. The default stays on.
- Claude uses only the Google account with the profile's email, since the
  apply Chrome can be signed in to more than one.

## 2026-12-27 — LinkedIn alert jobs apply by themselves, and a LinkedIn warning stops the lane

- The reader wants only the jobs in LinkedIn's alert emails applied to, Easy
  Apply included, submitted by itself when sure. LinkedIn's own search is off
  (`DAILY_AGENT_LINKEDIN_SEARCH=false`); `DAILY_AGENT_CHROME_APPLY_EASY=true`.
- Easy Apply runs in the reader's own account. If LinkedIn shows a security
  check, a CAPTCHA, an unusual-activity notice, a limit or a restriction, the
  run waits for the reader (`linkedin_warning`) and nothing more is queued
  automatically until they tap Continue or Stop (a day, if it still applied).
  Before, only that one run stopped and the next job started.

## 2026-12-27 — One password for every application site, given before the site is known (#296)

- The reader asked for accounts to be made with their email and one password
  everywhere. Every site now gets the Keychain's `shared` password (made here,
  16 characters: some sites want 15). Workday keeps the password the reader
  chose for it (#281), which is too short for those sites.
- Jobs from LinkedIn's emails only have a LinkedIn link, so no login was given
  and Claude stopped at every sign-up page (BNP Paribas, JioStar). The login is
  now given without a site, for the company's own application site only.
- Claude accepts all cookies when a site asks (the reader's choice).

## 2026-12-27 — Posted pay below the reader's current pay is not applied to (#298)

- The reader takes only roles that can pay at least their current pay. Jobs
  from LinkedIn's emails arrive without the post, so the matcher can't see the
  pay; Claude checks it in Chrome instead, against the profile's current CTC,
  and ends the run as failed with the pay it saw. No pay stated: it applies.
- The answers bank holds 100 answers (was 50, and full, so answers from new
  applications were no longer kept).

## 2026-12-27 — Up to three applications side by side (#300)

- The reader asked for 2-3 applications at the same time.
  `DAILY_AGENT_CHROME_APPLY_PARALLEL` (default 1, at most 3) sets it. They
  share the one signed-in Chrome, each in its own tab. Checked with three
  Playwright MCP servers on that Chrome: the tabs behind keep working.
- To keep LinkedIn calm, runs start at least 20 seconds apart, and a LinkedIn
  warning still stops every new automatic run. Runs already going finish.
- Never two at one company at once: they'd sign in to the same account there.

## Collaboration

Implementation starts from a `ready` GitHub Issue, uses one branch and feature per
PR, and includes offline tests. Changes involving real model output, Telegram, or
the live database carry `needs-local-verification`. Only the maintainer merges.
