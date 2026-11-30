"""A browser on Greenhouse, Lever and Ashby application forms (#197).

``PlaywrightForm`` is the ``FormDriver`` the Mac applies with
(``feed/job_apply.py``). It drives the installed Google Chrome
(``channel="chrome"``; no ``playwright install`` needed) with a dedicated,
persistent profile under ``~/.local/state/daily-agent/apply-browser``, never
the reader's own Chrome profile. It's headless unless
``DAILY_AGENT_APPLY_HEADLESS=false``.

Playwright is imported only when a form is opened, so the feed server (which
never applies) never loads it.

Reading a form: every visible input, text area and select with a name or an
id is a field; radio buttons and checkboxes sharing a name are one field
whose options are their labels; a combobox's options are read by opening it;
Ashby's Yes/No buttons are a choice. The label comes from the ``<label>``,
``aria-labelledby``/``aria-label``, or the question's container. Each control
is tagged with a ``data-da-f`` attribute while the page is open, so filling
finds it again without building selectors from the page's own names.

It stops (``HandOver``) on a visible CAPTCHA (a reCAPTCHA or hCaptcha
checkbox or challenge, Cloudflare Turnstile; an invisible reCAPTCHA badge
isn't one), a password field or a "sign in to apply" page, a page that moved
to another site, or a page with no form.

Greenhouse forms are also read from Greenhouse's public questions API
(``boards-api.greenhouse.io/v1/boards/<token>/jobs/<id>?questions=true``):
its labels, required flags and options win over what the page shows, since
its dropdowns only list their options once opened.
"""

from __future__ import annotations

import html
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from ..feed.job_applications import (
    GREENHOUSE,
    CHECKBOX,
    DATE,
    EMAIL,
    FILE,
    MULTISELECT,
    NO,
    NUMBER,
    SELECT,
    TEL,
    TEXT,
    TEXTAREA,
    URL,
    YES,
    FormField,
    pick_option,
    target_from_link,
)
from ..feed.job_apply import HandOver, SubmitResult

_LOG = logging.getLogger(__name__)

PROFILE_DIR = Path.home() / ".local" / "state" / "daily-agent" / "apply-browser"
LOAD_TIMEOUT_MS = 45_000
FORM_TIMEOUT_MS = 25_000
SUBMIT_TIMEOUT_S = 60
MAX_SHOT_BYTES = 1_500_000
MAX_OPTIONS = 300

GREENHOUSE_API = "https://boards-api.greenhouse.io/v1/boards/{}/jobs/{}?questions=true"
HEADERS = {"User-Agent": "daily-agent job watcher", "Accept": "application/json"}

CAPTCHA = "There's a CAPTCHA on the form"
LOGIN = "The form asks you to sign in or create an account"

# Reads the form. Returns [{id, key, label, kind, how, required, options}].
_READ_JS = r"""
() => {
  const clean = t => (t || '').replace(/[✱*]+/g, ' ').replace(/\s+/g, ' ').trim();
  const shown = el => {
    if (!el) return false;
    if (el.closest('[aria-hidden="true"]')) return false;
    if (typeof el.checkVisibility === 'function' &&
        !el.checkVisibility({checkVisibilityCSS: true})) return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const firstLine = el => {
    const lines = (el.innerText || el.textContent || '').split('\n')
      .map(clean).filter(Boolean);
    return lines[0] || '';
  };
  const marked = el => !!el && (/[*✱]/.test(el.innerText || el.textContent || '') ||
    /required/i.test(el.className || ''));
  const BOX = '.application-question, .ashby-application-form-field-entry, fieldset, ' +
    '.field, .form-field, [class*="question"], [class*="field-entry"], [class*="FormField"]';
  const boxOf = el => el.closest(BOX);
  const headOf = el => {
    const box = boxOf(el);
    if (!box) return null;
    return box.querySelector('legend, .application-label, ' +
      '.ashby-application-form-question-title, label, [class*="label"], [class*="title"]');
  };
  const byIds = ids => ids.split(/\s+/).map(i => document.getElementById(i))
    .filter(Boolean).map(firstLine).join(' ');
  const labelOf = el => {
    const lab = el.labels && el.labels[0];
    if (lab && firstLine(lab)) return [firstLine(lab), lab];
    const lb = el.getAttribute('aria-labelledby');
    if (lb && byIds(lb)) return [byIds(lb), document.getElementById(lb.split(/\s+/)[0])];
    const al = el.getAttribute('aria-label');
    if (al) return [clean(al), null];
    const head = headOf(el);
    if (head && firstLine(head)) return [firstLine(head), head];
    return [clean(el.getAttribute('placeholder') || el.name || el.id), null];
  };
  const optionText = el => {
    const lab = el.labels && el.labels[0];
    if (lab) return clean(lab.innerText || lab.textContent);
    const next = el.nextElementSibling;
    if (next) return clean(next.innerText || next.textContent);
    return clean(el.value);
  };
  // A file input's own label is often its button ("Attach"): the question
  // is a label-like element further up.
  const GENERIC = /^(attach|upload|browse|choose|select|drop|enter manually)\b.{0,20}$/i;
  const fileLabel = el => {
    let box = el.parentElement;
    for (let i = 0; i < 6 && box; i++, box = box.parentElement) {
      for (const cand of box.querySelectorAll('label, legend, [id*="label"], [class*="label"]')) {
        const t = firstLine(cand);
        if (t && !GENERIC.test(t) && !cand.contains(el)) return [t, cand];
      }
    }
    return [clean(el.name || el.id), null];
  };
  const SKIP = new Set(['hidden', 'submit', 'button', 'reset', 'image', 'search', 'password']);
  const CAPTCHA_NAMES = /recaptcha|hcaptcha|turnstile|captcha/i;
  const fields = [];
  const groups = {};
  let n = 0;
  const add = (el, f) => {
    f.id = 'f' + (n++);
    el.setAttribute('data-da-f', f.id);
    fields.push(f);
    return f;
  };
  const controls = document.querySelectorAll('input, textarea, select');
  for (const el of controls) {
    const type = (el.type || '').toLowerCase();
    const name = el.getAttribute('name') || '';
    const id = el.id || '';
    if (!name && !id) continue;
    if (SKIP.has(type) || CAPTCHA_NAMES.test(name) || CAPTCHA_NAMES.test(id)) continue;
    const key = name ? 'n:' + name : 'i:' + id;
    if (type === 'radio' || type === 'checkbox') {
      const text = optionText(el);
      const box = boxOf(el);
      const buttons = box ? [...box.querySelectorAll('button')].filter(shown) : [];
      if (!shown(el) && type === 'checkbox' && buttons.length >= 2 && buttons.length <= 6) {
        // Ashby: a hidden checkbox behind Yes / No buttons.
        const head = headOf(el);
        add(box, {key, label: head ? firstLine(head) : clean(name), kind: 'select',
          how: 'buttons', required: el.required || marked(head),
          options: buttons.map(b => clean(b.innerText)).filter(Boolean)});
        continue;
      }
      const lab = el.labels && el.labels[0];
      if (!shown(el) && !(lab && shown(lab))) continue;
      const same = name ? document.querySelectorAll(
        `input[type="${type}"][name="${CSS.escape(name)}"]`).length : 1;
      if (type === 'checkbox' && same === 1) {
        const [label, labEl] = labelOf(el);
        const head = headOf(el);
        const question = head && firstLine(head) && firstLine(head) !== text
          ? firstLine(head) : label;
        add(el, {key, label: question, kind: 'checkbox', how: 'check',
          required: el.required || el.getAttribute('aria-required') === 'true' ||
            marked(labEl) || marked(head), options: []});
        continue;
      }
      let g = groups[key];
      if (!g) {
        const head = headOf(el);
        g = groups[key] = add(el, {key, label: head ? firstLine(head) : clean(name),
          kind: type === 'radio' ? 'select' : 'multiselect', how: type,
          required: false, options: []});
        g.marked = marked(head);
      }
      el.setAttribute('data-da-f', g.id);
      el.setAttribute('data-da-o', String(g.options.length));
      g.options.push(text);
      g.required = g.required || el.required || g.marked ||
        el.getAttribute('aria-required') === 'true';
      continue;
    }
    if (type !== 'file' && !shown(el)) continue;
    let [label, labEl] = labelOf(el);
    if (type === 'file' && GENERIC.test(label)) [label, labEl] = fileLabel(el);
    const required = el.required || el.getAttribute('aria-required') === 'true' ||
      marked(labEl) || (!labEl && marked(headOf(el)));
    let kind = 'text', how = 'input', options = [];
    if (el.tagName === 'TEXTAREA') kind = 'textarea';
    else if (el.tagName === 'SELECT') {
      kind = el.multiple ? 'multiselect' : 'select';
      how = 'select';
      options = [...el.options].filter(o => o.value !== '' &&
        !/^(select|choose|please select|--)/i.test(clean(o.text))).map(o => clean(o.text));
    } else if (type === 'file') { kind = 'file'; how = 'file'; }
    else if (el.getAttribute('role') === 'combobox') { kind = 'select'; how = 'combobox'; }
    else if (['email', 'tel', 'url', 'number', 'date'].includes(type)) kind = type;
    if (type === 'file' && !(label || '').trim()) continue;
    add(el, {key, label, kind, how, required: !!required, options});
  }
  return fields.map(({marked, ...f}) => f);
}
"""

_BLOCKER_JS = r"""
() => {
  const big = el => {
    if (typeof el.checkVisibility === 'function' &&
        !el.checkVisibility({checkOpacity: true, checkVisibilityCSS: true})) return false;
    const r = el.getBoundingClientRect();
    return r.width > 30 && r.height > 30 && r.bottom > 0 && r.right > 0;
  };
  for (const f of document.querySelectorAll('iframe')) {
    const src = f.src || '';
    if (!big(f)) continue;
    if (/recaptcha/.test(src) && /\/anchor/.test(src) && !/size=invisible/.test(src)) return 'captcha';
    if (/recaptcha/.test(src) && /\/bframe/.test(src)) return 'captcha';
    if (/hcaptcha/.test(src) && /frame=(challenge|checkbox)/.test(src) &&
        !/size=invisible/.test(src)) return 'captcha';
    if (/challenges\.cloudflare\.com|turnstile|arkoselabs|funcaptcha/.test(src)) return 'captcha';
  }
  for (const el of document.querySelectorAll('input[type=password]')) {
    const r = el.getBoundingClientRect();
    if (r.width > 0 && r.height > 0) return 'login';
  }
  const text = (document.body && document.body.innerText || '').slice(0, 30000);
  if (/verify (that )?you are (a )?human|are you a robot|complete the (captcha|security check)/i
      .test(text)) return 'captcha';
  if (/(sign|log) ?in to (apply|continue)|create an account to (apply|continue)/i.test(text))
    return 'login';
  return '';
}
"""

_ERRORS_JS = r"""
() => {
  const out = [];
  const els = document.querySelectorAll('[role=alert], [aria-invalid=true], .error, ' +
    '.error-message, [class*="error"], [class*="Error"]');
  for (const el of els) {
    const r = el.getBoundingClientRect();
    if (!(r.width > 0 && r.height > 0)) continue;
    const t = (el.innerText || '').replace(/\s+/g, ' ').trim();
    if (t && t.length < 300 && !out.includes(t)) out.push(t);
  }
  return out.slice(0, 3);
}
"""

_SUBMIT_NAME = re.compile(
    r"^\s*(submit( (my |your )?application)?|apply( now| for this job)?|"
    r"send( (my )?application)?)\s*$",
    re.IGNORECASE,
)
_CONFIRMED_URL = re.compile(
    r"confirm|thank|success|submitted|applied|complete", re.IGNORECASE
)
_CONFIRMED_TEXT = re.compile(
    r"thanks? (you )?for (applying|your application|your interest)|"
    r"application (has been |was )?(submitted|received)|"
    r"we(.ve| have) received your application|"
    r"your application (has been|was) (sent|submitted|received)",
    re.IGNORECASE,
)
_SUGGEST = (
    "[role=listbox] [role=option]:visible, .dropdown-results .dropdown-location:visible,"
    " .pac-item:visible"
)


@dataclass
class _Widget:
    id: str  # data-da-f
    how: str  # input, select, combobox, radio, checkbox, check, buttons, file
    field: FormField


def greenhouse_questions(data: object) -> dict[str, dict]:
    """Greenhouse's questions API reply as ``{field name: {label, required,
    options}}``: the questions, location questions, and the compliance (EEO)
    questions."""
    if not isinstance(data, dict):
        return {}
    questions = list(data.get("questions") or [])
    questions += list(data.get("location_questions") or [])
    for block in data.get("compliance") or []:
        if isinstance(block, dict):
            questions += list(block.get("questions") or [])
    found: dict[str, dict] = {}
    for question in questions:
        if not isinstance(question, dict):
            continue
        label = " ".join(html.unescape(str(question.get("label") or "")).split())
        for item in question.get("fields") or []:
            if not isinstance(item, dict) or not item.get("name"):
                continue
            options = [
                " ".join(str(v.get("label") or "").split())
                for v in item.get("values") or []
                if isinstance(v, dict)
            ]
            found[str(item["name"])] = {
                "label": label,
                "required": bool(question.get("required")),
                "options": [o for o in options if o],
            }
    return found


def _kind(value: str) -> str:
    known = (TEXT, TEXTAREA, EMAIL, TEL, URL, NUMBER, DATE)
    return value if value in known + (SELECT, MULTISELECT, CHECKBOX, FILE) else TEXT


class PlaywrightForm:
    """One application form in Chrome (see the module docs)."""

    def __init__(
        self,
        *,
        headless: bool = True,
        profile_dir: Path = PROFILE_DIR,
        load_timeout_ms: int = LOAD_TIMEOUT_MS,
        submit_timeout_s: int = SUBMIT_TIMEOUT_S,
    ) -> None:
        self.headless = headless
        self.profile_dir = Path(profile_dir)
        self.load_timeout_ms = load_timeout_ms
        self.submit_timeout_s = submit_timeout_s
        self._pw = None
        self._context = None
        self._page = None
        self._host = ""
        self._widgets: dict[str, _Widget] = {}

    # --- the browser --------------------------------------------------------------- #
    async def _start(self):
        from playwright.async_api import async_playwright  # Mac only

        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self._pw = await async_playwright().start()
        self._context = await self._pw.chromium.launch_persistent_context(
            str(self.profile_dir),
            channel="chrome",
            headless=self.headless,
            viewport={"width": 1280, "height": 900},
            accept_downloads=False,
            locale="en-US",
        )
        pages = self._context.pages
        self._page = pages[0] if pages else await self._context.new_page()
        self._page.set_default_timeout(15_000)
        return self._page

    async def close(self) -> None:
        try:
            if self._context is not None:
                await self._context.close()
        finally:
            self._context = self._page = None
            if self._pw is not None:
                await self._pw.stop()
                self._pw = None

    # --- reading ----------------------------------------------------------------- #
    async def open(self, url: str) -> list[FormField]:
        page = self._page or await self._start()
        self._host = (urlsplit(url).hostname or "").lower()
        await page.goto(
            url, wait_until="domcontentloaded", timeout=self.load_timeout_ms
        )
        try:
            await page.wait_for_selector(
                "input:not([type=hidden]), textarea, select", timeout=FORM_TIMEOUT_MS
            )
        except Exception:  # noqa: BLE001 - judged below
            pass
        await page.wait_for_timeout(1500)  # scripts finish drawing the form
        self._check_host()
        why = await self.blocker()
        if why:
            raise HandOver(why)
        raw = await page.evaluate(_READ_JS)
        known = await self._greenhouse(url)
        fields = await self._fields(raw, known)
        if not any(f.kind != FILE for f in fields):
            raise HandOver("The page has no application form (the job may have closed)")
        return fields

    def _check_host(self) -> None:
        host = (urlsplit(self._page.url).hostname or "").lower()
        if host != self._host:
            raise HandOver(f"The application moved to another site ({host})")

    async def _greenhouse(self, url: str) -> dict[str, dict]:
        """A Greenhouse form's questions from the API ({} if not Greenhouse,
        or if the API fails: the page alone is used then)."""
        target = target_from_link(url)
        if target is None or target.ats != GREENHOUSE:
            return {}
        import httpx

        api = GREENHOUSE_API.format(target.token, target.job_id)
        try:
            async with httpx.AsyncClient(timeout=20.0, headers=HEADERS) as client:
                reply = await client.get(api)
                reply.raise_for_status()
                return greenhouse_questions(reply.json())
        except (httpx.HTTPError, ValueError) as exc:
            _LOG.info("Greenhouse questions for %s: %s", url, exc)
            return {}

    async def _fields(
        self, raw: list[dict], known: dict[str, dict] | None = None
    ) -> list[FormField]:
        self._widgets = {}
        fields: list[FormField] = []
        known = known or {}
        for item in raw:
            key = str(item.get("key") or "")
            if not key or key in self._widgets:
                continue
            api = known.get(key[2:]) or {}
            if api:
                item = {
                    **item,
                    "label": api["label"] or item.get("label"),
                    "required": api["required"],
                    "options": api["options"] or item.get("options"),
                }
            options = [str(o) for o in item.get("options") or [] if str(o).strip()]
            how = str(item.get("how") or "input")
            if how == "combobox" and not options:
                options = await self._combobox_options(str(item["id"]))
            field = FormField(
                key=key,
                label=str(item.get("label") or key)[:300],
                kind=_kind(str(item.get("kind") or TEXT)),
                required=bool(item.get("required")),
                options=tuple(dict.fromkeys(options))[:MAX_OPTIONS],
            )
            self._widgets[key] = _Widget(str(item["id"]), how, field)
            fields.append(field)
        return fields

    def _at(self, widget_id: str):
        return self._page.locator(f'[data-da-f="{widget_id}"]')

    async def _combobox_options(self, widget_id: str) -> list[str]:
        """A combobox's options: open it, read them, close it."""
        box = self._at(widget_id).first
        try:
            await box.click()
            shown = self._page.locator("[role=option]:visible")
            await shown.first.wait_for(timeout=2000)
            options = await shown.all_inner_texts()
        except Exception as exc:  # noqa: BLE001 - left as a free-text choice
            _LOG.info("Combobox %s: %s", widget_id, exc)
            options = []
        finally:
            try:
                await self._page.keyboard.press("Escape")
            except Exception:  # noqa: BLE001
                pass
        return [" ".join(o.split()) for o in options if o.strip()][:MAX_OPTIONS]

    async def blocker(self) -> str:
        found = await self._page.evaluate(_BLOCKER_JS)
        return {"captcha": CAPTCHA, "login": LOGIN}.get(found, "")

    # --- filling ------------------------------------------------------------------ #
    async def fill(self, values: dict[str, str]) -> list[str]:
        missed = []
        for key, value in values.items():
            widget = self._widgets.get(key)
            if widget is None or widget.how == "file":
                missed.append(key)
                continue
            try:
                ok = await self._fill_one(widget, value)
            except Exception as exc:  # noqa: BLE001 - reported as not filled
                _LOG.info("Filling %s: %s", widget.field.label, exc)
                ok = False
            if not ok:
                missed.append(key)
        return missed

    async def _fill_one(self, widget: _Widget, value: str) -> bool:
        field, page = widget.field, self._page
        at = self._at(widget.id)
        if widget.how == "input":
            box = at.first
            await box.fill(value)
            if re.search(r"location|city", field.label, re.IGNORECASE):
                await self._pick_suggestion()
            return bool((await box.input_value()).strip())
        if widget.how == "select":
            chosen = [pick_option(v, field.options) for v in value.split("\n")]
            chosen = [c for c in chosen if c]
            if not chosen:
                return False
            await at.first.select_option(label=chosen)
            return True
        if widget.how == "combobox":
            box = at.first
            await box.click()
            await box.fill(value)
            await page.wait_for_timeout(500)
            options = page.locator("[role=option]:visible")
            texts = [" ".join(t.split()) for t in await options.all_inner_texts()]
            index = next((i for i, t in enumerate(texts) if t == value), None)
            if index is None:
                index = next(
                    (i for i, t in enumerate(texts) if t.lower() == value.lower()), None
                )
            if index is None:
                await page.keyboard.press("Escape")
                return False
            await options.nth(index).click()
            return True
        if widget.how in ("radio", "checkbox"):
            wanted = [v for v in value.split("\n") if v.strip()]
            done = 0
            for want in wanted:
                chosen = pick_option(want.strip(), field.options)
                if chosen is None:
                    continue
                n = field.options.index(chosen)
                option = page.locator(f'[data-da-f="{widget.id}"][data-da-o="{n}"]')
                await option.first.evaluate("el => { if (!el.checked) el.click(); }")
                done += 1
            return done == len(wanted) and done > 0
        if widget.how == "check":
            want = value == YES
            await at.first.evaluate(
                "(el, want) => { if (el.checked !== want) el.click(); }", want
            )
            return value in (YES, NO)
        if widget.how == "buttons":
            chosen = pick_option(value, field.options)
            if chosen is None:
                return False
            await at.first.get_by_role("button", name=chosen, exact=True).first.click()
            return True
        return False

    async def _pick_suggestion(self) -> None:
        """A location box that suggests places: take the first suggestion."""
        await self._page.wait_for_timeout(1200)
        suggestions = self._page.locator(_SUGGEST)
        if await suggestions.count():
            await suggestions.first.click()

    async def attach_resume(self, path: Path, key: str = "") -> None:
        widget = self._widgets.get(key) if key else None
        if widget is None:
            widget = next(
                (
                    w
                    for w in self._widgets.values()
                    if w.how == "file"
                    and re.search(r"resume|cv", w.field.label, re.IGNORECASE)
                ),
                None,
            )
        if widget is None:
            raise HandOver("The form has no place for the resume")
        target = self._at(widget.id).first
        await target.set_input_files(str(path))
        await self._page.wait_for_timeout(2500)  # uploads and resume parsing
        count = await target.evaluate("el => (el.files || []).length")
        if not count:
            raise HandOver("The resume upload didn't take")
        errors = [
            e
            for e in await self._page.evaluate(_ERRORS_JS)
            if re.search(r"upload|file|resume|size", e, re.IGNORECASE)
        ]
        if errors:
            raise HandOver(f"The resume upload failed ({errors[0][:120]})")

    # --- sending ------------------------------------------------------------------ #
    async def submit(self) -> SubmitResult:
        page = self._page
        before = page.url
        button = page.get_by_role("button", name=_SUBMIT_NAME).filter(visible=True)
        if not await button.count():
            raise HandOver("Couldn't find the form's submit button")
        await button.last.click()
        errors: list[str] = []
        for second in range(self.submit_timeout_s):
            await page.wait_for_timeout(1000)
            if await self.blocker() == CAPTCHA:
                raise HandOver("A CAPTCHA came up after submitting")
            url = page.url
            if url != before and _CONFIRMED_URL.search(urlsplit(url).path):
                return SubmitResult(True, "the confirmation page", url)
            text = await page.evaluate(
                "() => (document.body && document.body.innerText || '').slice(0, 20000)"
            )
            found = _CONFIRMED_TEXT.search(text)
            if found:
                return SubmitResult(True, f"“{found.group(0)}”", url)
            if second >= 4:
                errors = await page.evaluate(_ERRORS_JS)
                if errors:
                    return SubmitResult(
                        False, f"The form showed an error: {errors[0][:160]}", url
                    )
        return SubmitResult(
            False,
            f"No confirmation within {self.submit_timeout_s} s",
            page.url,
        )

    async def screenshot(self) -> bytes:
        if self._page is None:
            return b""
        shot = await self._page.screenshot(type="jpeg", quality=55, full_page=True)
        if len(shot) > MAX_SHOT_BYTES:
            shot = await self._page.screenshot(type="jpeg", quality=55)
        return shot
