"""The jobs inbox's cheap first filter (``feed/job_filter.py``, #194): titles
against the profile's roles, locations against its cities and remote, avoid
words, and the cap. Used by LinkedIn's search (#257)."""

from __future__ import annotations

import pytest

from daily_agent.feed.job_filter import avoided, location_fits, prefilter, title_fits
from daily_agent.feed.job_postings import NewPosting
from daily_agent.feed.job_profile import Profile


@pytest.mark.parametrize(
    "title, roles, fits",
    [
        ("Senior Backend Engineer II", ["Backend engineer"], True),
        ("Software Engineer, Backend", ["Backend engineer"], True),
        ("Sr. Back-end Developer", ["Backend engineer"], True),
        ("Backend Engineering Manager", ["Backend engineer"], False),
        ("Frontend Engineer", ["Backend engineer"], False),
        ("Software Development Engineer II", ["SDE-2"], True),
        ("SDE II", ["SDE 2 (Backend)"], True),
        ("Software Engineer", ["SDE2"], True),
        ("Senior Software Engineer, Payments", ["Software engineer"], True),
        ("Site Reliability Engineer", ["SRE"], True),
        ("Machine Learning Engineer", ["ML engineer"], True),
        ("Full-Stack Engineer", ["Fullstack developer"], True),
        ("Product Manager", ["Backend engineer", "Software engineer"], False),
        ("Anything at all", [], True),
        ("Anything at all", ["Senior"], True),  # only a level: no constraint
    ],
)
def test_titles_fit_roles_loosely(title, roles, fits):
    assert title_fits(title, roles) is fits


@pytest.mark.parametrize(
    "location, cities, remote_ok, fits",
    [
        ("Bengaluru, Karnataka, India", ["Bangalore"], False, True),
        ("Bangalore Urban (Hybrid)", ["Bengaluru"], False, True),
        ("Hybrid - Gurgaon", ["Gurugram"], False, True),
        ("San Francisco / Bengaluru", ["Bangalore"], False, True),
        ("San Francisco, CA", ["Bangalore"], False, False),
        ("Remote - India", ["Bangalore"], False, False),
        ("Remote - India", ["Bangalore"], True, True),
        ("Remote", [], True, True),
        ("Remote (APAC)", ["Pune"], True, True),
        ("Remote, USA", ["Bangalore"], True, False),
        ("Brazil - Remote", [], True, False),
        ("Remote - Bengaluru, India", ["Bangalore"], False, True),
        ("Mumbai", [], True, False),  # only remote is wanted
        ("San Francisco, CA", [], False, True),  # no wishes: anywhere
        ("", ["Bangalore"], False, True),  # unknown passes
        ("Multiple Locations", ["Bangalore"], False, True),
        ("India", ["Bangalore"], False, True),
    ],
)
def test_locations_fit_cities_or_remote(location, cities, remote_ok, fits):
    profile = Profile(locations=cities, remote_ok=remote_ok)
    assert location_fits(location, profile) is fits


def test_avoid_words_and_the_cap():
    assert avoided("Software Engineer Intern", ["intern", "php"]) == "intern"
    assert avoided("Senior PHP Developer", ["PHP"]) == "PHP"
    assert avoided("Internal Tools Engineer", ["intern"]) == ""
    assert avoided("Sales Engineer", ["sale"]) == "sale"  # plurals fold

    def posting(n, title="Backend Engineer", location="Bengaluru"):
        return NewPosting(
            "linkedin", f"acme:{n}", "https://x.io", title, "Acme", location
        )

    jobs = [
        posting(1),
        posting(2, "Backend Engineer Intern"),
        posting(3, location="Paris"),
        posting(4, "Designer"),
        posting(5),
        posting(6),
    ]
    profile = Profile(
        roles=["Backend engineer"], locations=["Bangalore"], avoid=["intern"]
    )
    assert [p.external_id for p in prefilter(jobs, profile, cap=10)] == [
        "acme:1",
        "acme:5",
        "acme:6",
    ]
    assert [p.external_id for p in prefilter(jobs, profile, cap=2)] == [
        "acme:1",
        "acme:5",
    ]
    assert len(prefilter(jobs, Profile(), cap=4)) == 4  # empty profile: just the cap
