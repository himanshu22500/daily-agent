"""My resume, and attaching it to outreach (#186). Offline: a hand-made PDF,
fake connectors, httpx.MockTransport for Gmail and the WhatsApp daemon."""

from __future__ import annotations

import asyncio
import base64
import json
from datetime import datetime, timedelta, timezone
from email import message_from_bytes

import httpx
import pytest
from starlette.testclient import TestClient

from daily_agent.agents.assistant_agent import Action
from daily_agent.db_copy import STORE_MODULES
from daily_agent.feed.assistant import Applier, job_state
from daily_agent.feed.job_search import JobSearch
from daily_agent.feed.messages import (
    DRAFT,
    GMAIL,
    LINKEDIN,
    QUEUED,
    WHATSAPP,
    MessageError,
    MessageStore,
    MessageSync,
    Outgoing,
    Sent,
)
from daily_agent.feed.resume import (
    MAX_BANK,
    ResumeError,
    Resumes,
    clean_filename,
    language_of,
    pick_resume,
)
from daily_agent.sources.gmail import Gmail
from daily_agent.sources.whatsapp import WhatsApp
from daily_agent.web.app import create_app

NOW = datetime(2026, 12, 1, 6, 0, tzinfo=timezone.utc)


def make_pdf(text: str) -> bytes:
    """A one-page PDF with ``text`` in Helvetica (enough for pypdf)."""
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out, offsets = bytearray(b"%PDF-1.4\n"), []
    for n, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % n + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1,
        xref,
    )
    return bytes(out)


PDF = make_pdf("Himanshu Mishra Backend Engineer Node.js Postgres")


@pytest.fixture
def db(tmp_path) -> str:
    return str(tmp_path / "cv.db")


def test_a_resume_uploads_with_its_text_and_versions(db):
    resumes = Resumes(db)
    assert resumes.current() is None
    old = resumes.upload("old cv.pdf", PDF, now=NOW.replace(day=1, month=11))
    new = resumes.upload(
        "Himanshu_Resume_2026", make_pdf("Senior Backend Engineer"), now=NOW
    )
    assert "Himanshu Mishra Backend Engineer" in old.text
    assert resumes.current().id == new.id and new.filename == "Himanshu_Resume_2026.pdf"
    assert [r.id for r in resumes.all()] == [new.id, old.id]
    filename, data = resumes.file(old.id)
    assert filename == "old cv.pdf" and data == PDF
    resumes.delete(new.id)
    assert resumes.current().id == old.id
    assert "resume" in STORE_MODULES


@pytest.mark.parametrize(
    "data, error",
    [
        (b"", "Pick a PDF first."),
        (b"hello", "Upload your resume as a PDF."),
        (b"%PDF" + b"x" * (5 * 1024 * 1024), "over 5 MB"),
        (b"%PDF-1.4 broken", "couldn't be read"),
    ],
)
def test_bad_files_are_refused(db, data, error):
    with pytest.raises(ResumeError, match=error):
        Resumes(db).upload("x.pdf", data)


def test_filenames_are_cleaned():
    assert clean_filename("../../etc/pass wd") == "pass wd.pdf"
    assert clean_filename('a"b<c>.pdf') == "abc.pdf"


def test_the_resume_page(db):
    client = TestClient(create_app(db), follow_redirects=False)
    assert "Upload your resume" in client.get("/resume").text
    res = client.post("/resume", files={"file": ("cv.pdf", PDF, "application/pdf")})
    assert res.status_code == 303
    page = client.get("/resume").text
    assert "cv.pdf" in page and "Himanshu Mishra Backend Engineer" in page
    (r,) = Resumes(db).all()
    pdf = client.get(f"/resume/{r.id}.pdf")
    assert pdf.content == PDF and pdf.headers["content-type"] == "application/pdf"
    bad = client.post("/resume", files={"file": ("cv.txt", b"text", "text/plain")})
    assert bad.status_code == 400 and "as a PDF" in bad.text
    client.post("/resume", files={"file": ("cv2.pdf", PDF, "application/pdf")})
    assert client.get("/resume").text.count("The text Claude reads") == 2
    client.post("/resume", data={"delete": r.id})
    assert len(Resumes(db).all()) == 1
    assert client.get("/resume/nope.pdf").status_code == 404
    cross = client.post(
        "/resume", data={"delete": "x"}, headers={"Origin": "https://evil.example"}
    )
    assert cross.status_code == 403


def test_a_reply_can_carry_the_resume_to_the_connector(db):
    mail, resumes = MessageStore(db), Resumes(db)
    cv = resumes.upload("cv.pdf", PDF)
    mail.set_handles("p1", {"gmail": "ankit@x.com", "linkedin": "ankit"})
    out = mail.queue(
        "p1",
        GMAIL,
        "Please find my resume.",
        subject="Referral",
        now=NOW,
        resume_id=cv.id,
    )
    assert mail.attachment(out.id) == cv.id
    with pytest.raises(MessageError, match="LinkedIn"):
        mail.queue("p1", LINKEDIN, "hi", now=NOW, resume_id=cv.id)
    got = []

    class Channel:
        channel = GMAIL

        async def account(self):
            return "me@x.com"

        async def fetch(self, handles, *, since):
            return []

        async def send(self, out, *, reply_to, attachment=None):
            got.append(attachment)
            return Sent("t1", "m1", NOW)

    asyncio.run(MessageSync(db, [Channel()]).run_once())
    assert got == [("cv.pdf", PDF)]
    second = mail.queue("p1", GMAIL, "again", subject="x", now=NOW, resume_id=cv.id)
    resumes.delete(cv.id)
    asyncio.run(MessageSync(db, [Channel()]).run_once())
    assert mail.outgoing(second.id).error == "the attached resume was deleted"


def test_gmail_and_whatsapp_send_the_pdf():
    sent = []

    def gmail(request):
        if "oauth2" in str(request.url):
            return httpx.Response(200, json={"access_token": "t", "expires_in": 3600})
        if request.url.path.endswith("/profile"):
            return httpx.Response(200, json={"emailAddress": "me@x.com"})
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"id": "s", "threadId": "t"})

    out = Outgoing(
        "o1",
        "p1",
        GMAIL,
        "ankit@x.com",
        "",
        "Referral",
        "Resume attached.",
        QUEUED,
        NOW,
    )
    asyncio.run(
        Gmail("c", "s", "r", transport=httpx.MockTransport(gmail)).send(
            out, reply_to=None, attachment=("cv.pdf", PDF)
        )
    )
    mail = message_from_bytes(base64.urlsafe_b64decode(sent[0]["raw"]))
    parts = [p for p in mail.walk() if p.get_filename()]
    assert (
        parts[0].get_filename() == "cv.pdf" and parts[0].get_payload(decode=True) == PDF
    )

    def daemon(request):
        sent.append(json.loads(request.content))
        return httpx.Response(
            200, json={"id": "x", "chat": "9198", "timestamp": 1764567600}
        )

    wa_out = Outgoing(
        "o2", "p1", WHATSAPP, "9198", "", "", "Resume attached", QUEUED, NOW
    )
    asyncio.run(
        WhatsApp("tok", transport=httpx.MockTransport(daemon)).send(
            wa_out, reply_to=None, attachment=("cv.pdf", PDF)
        )
    )
    doc = sent[-1]["document"]
    assert (
        doc["filename"] == "cv.pdf"
        and base64.b64decode(doc["data"]) == PDF
        and sent[-1]["text"] == "Resume attached"
    )


def test_the_assistant_reads_the_resume_and_can_attach_it(db):
    jobs, mail, resumes = JobSearch(db), MessageStore(db), Resumes(db)
    cv = resumes.upload("cv.pdf", PDF)
    ankit = jobs.save_person({"name": "Ankit"})
    mail.set_handles(ankit.id, {"gmail": "ankit@x.com"})
    assert "Backend Engineer" in job_state(jobs, mail, cv.text)["resume"]
    applier = Applier(jobs, NOW.date(), mail)
    applier.apply(
        [
            Action(
                "draft_message",
                ankit.id,
                fields={
                    "channel": "gmail",
                    "subject": "Referral",
                    "text": "Hi Ankit",
                    "attach_resume": "yes",
                },
            )
        ]
    )
    (draft,) = mail.outbox(ankit.id)
    assert draft.state == DRAFT and mail.attachment(draft.id) == cv.id
    page = TestClient(create_app(db)).get(f"/people/{ankit.id}").text
    assert "📎 resume" in page and "Attach my resume (cv.pdf" in page


def test_several_named_resumes_and_a_default(db):
    resumes = Resumes(db)
    a = resumes.upload("a.pdf", PDF, name="  Backend   ", now=NOW.replace(day=1))
    b = resumes.upload("b.pdf", PDF, now=NOW.replace(day=2))
    assert (a.label, b.label) == ("Backend", "b")
    assert resumes.current().id == b.id  # no choice made: the newest
    resumes.make_default(a.id, now=NOW)
    assert [r.id for r in resumes.all()] == [a.id, b.id]
    assert resumes.current().is_default and resumes.current().id == a.id
    resumes.rename(b.id, "Full-stack")
    assert resumes.get(b.id).label == "Full-stack"
    assert resumes.for_job(b.id).id == b.id
    assert resumes.for_job("").id == a.id and resumes.for_job("gone").id == a.id
    resumes.delete(a.id)
    assert resumes.current().id == b.id
    with pytest.raises(KeyError):
        resumes.make_default("gone")


def test_the_experience_bank(db):
    resumes = Resumes(db)
    assert resumes.bank() == ""
    resumes.save_bank("  Built X\r\nScaled Y  ")
    assert resumes.bank() == "Built X\nScaled Y"
    resumes.save_bank("Only Z")
    assert Resumes(db).bank() == "Only Z"
    # #268: the bank is the one record of their work, so it holds more.
    assert MAX_BANK == 60_000
    resumes.save_bank("x" * MAX_BANK)
    with pytest.raises(ResumeError, match="over 60,000"):
        resumes.save_bank("x" * (MAX_BANK + 1))


def _language_resumes(db):
    resumes = Resumes(db)
    for n, name in enumerate(("Java", "Go", "Node.js", "Python")):
        resumes.upload(f"{n}.pdf", PDF, name=name, now=NOW + timedelta(n))
    return resumes  # Python is the newest: the default


def test_each_resume_is_for_the_language_its_name_says(db):
    labels = {r.label: language_of(r) for r in _language_resumes(db).all()}
    assert labels == {
        "Python": "Python",
        "Node.js": "Node.js",
        "Go": "Go",
        "Java": "Java",
    }
    other = Resumes(db).upload("x.pdf", PDF, name="Backend (JavaScript)")
    assert language_of(other) == "Node.js"  # JavaScript is never Java
    assert language_of(Resumes(db).upload("y.pdf", PDF, name="Backend")) == ""


@pytest.mark.parametrize(
    "title, post, sent",
    [
        ("Backend Developer, Golang", "Go services on Kubernetes.", "Go"),
        ("Java Developer", "Java 17, Spring Boot. Some JavaScript.", "Java"),
        ("SDE II", "Node.js, Express.js and MongoDB.", "Node.js"),
        (
            "Full Stack Engineer",
            "React, TypeScript frontend; Python/Django API.",
            "Python",
        ),
        ("AI Engineer", "LLMs, RAG and agents.", "Python"),  # none: the default
        ("Platform Engineer", "Go-to-market tools; we go live weekly.", "Python"),
        ("Backend Engineer", "Kubernetes node pools, graph nodes.", "Python"),
        ("Backend Engineer (Java)", "Python scripting is a plus.", "Java"),  # title
    ],
)
def test_a_job_is_sent_the_resume_for_the_language_it_asks_for(db, title, post, sent):
    # #283: no tailoring; the resume for the post's language, no Claude call.
    resumes = _language_resumes(db)
    picked, why = resumes.pick(title, post)
    assert picked.label == sent
    if sent == "Python" and "ython" not in post:
        assert why == "Your default: the post asks for none of your languages"
    else:
        assert why == f"The post asks for {sent}"


def test_a_tie_goes_to_the_default_and_no_resume_is_no_pick(db):
    resumes = _language_resumes(db)
    picked, _ = resumes.pick("Backend Engineer", "Python or Go.")
    assert picked.label == "Python"
    resumes.make_default(next(r.id for r in resumes.all() if r.label == "Go"))
    assert resumes.pick("Backend Engineer", "Python or Go.")[0].label == "Go"
    assert pick_resume("Go dev", "Go", []) == (None, "")
    # A resume named for no language is sent only as the default.
    plain = Resumes(db).upload("p.pdf", PDF, name="Backend")
    assert pick_resume("Go dev", "Golang", [plain]) == (
        plain,
        "Your default: the post asks for none of your languages",
    )


def test_an_older_resumes_table_gains_the_new_columns(db):
    from sqlalchemy import text

    from daily_agent.db import make_engine

    engine = make_engine(db)  # Postgres too, when the suite runs on it
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE resumes (id TEXT PRIMARY KEY, filename TEXT, size INT,"
                " text TEXT NOT NULL DEFAULT '', data TEXT NOT NULL, uploaded_at TEXT)"
            )
        )
        conn.execute(
            text("INSERT INTO resumes VALUES ('r1', 'old.pdf', 3, 'hi', 'eA==', :at)"),
            {"at": NOW.isoformat()},
        )
    (old,) = Resumes(db).all()
    assert (old.id, old.label, old.is_default) == ("r1", "old", True)


def test_the_resume_page_names_defaults_and_the_bank(db):
    client = TestClient(create_app(db), follow_redirects=False)
    client.post(
        "/resume",
        data={"name": "Backend"},
        files={"file": ("a.pdf", PDF, "application/pdf")},
    )
    client.post(
        "/resume",
        data={"name": "Full-stack", "default": "1"},
        files={"file": ("b.pdf", PDF, "application/pdf")},
    )
    resumes = Resumes(db)
    full, backend = resumes.all()
    assert (full.label, full.is_default, backend.label) == (
        "Full-stack",
        True,
        "Backend",
    )
    client.post("/resume", data={"do": "default", "id": backend.id})
    assert resumes.current().id == backend.id
    client.post("/resume", data={"do": "rename", "id": full.id, "name": "Frontend"})
    assert resumes.get(full.id).label == "Frontend"
    assert client.post("/resume", data={"do": "rename", "id": "x"}).status_code == 404
    res = client.post("/resume", data={"do": "bank", "bank": "Led the UPI rewrite"})
    assert res.headers["location"] == "/resume?saved=bank#bank"
    page = client.get("/resume?saved=bank").text
    assert "Led the UPI rewrite" in page and "Saved." in page and "Default" in page
    client.post("/resume", data={"do": "delete", "id": full.id})
    assert [r.id for r in resumes.all()] == [backend.id]
    assert "experience_bank" in {
        t.name for t in __import__("daily_agent.db_copy", fromlist=["x"]).store_tables()
    }
