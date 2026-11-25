"""Tidy names and the company from a job link (the same cases as packages/shared/src/job-names.test.ts)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.automation.evidence import Evidence, fuse, url_evidence
from app.automation.names import company_from_url, final_names, tidy_company, tidy_role

CASES = json.loads((Path(__file__).parent / "fixtures" / "job_names_cases.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize(("raw", "expected"), CASES["company"])
def test_tidy_company(raw: str, expected: str) -> None:
    assert tidy_company(raw) == expected


@pytest.mark.parametrize(("raw", "company", "expected"), CASES["role"])
def test_tidy_role(raw: str, company: str, expected: str) -> None:
    assert tidy_role(raw, company or None) == expected


@pytest.mark.parametrize(("url", "expected"), CASES["url"])
def test_company_from_url(url: str, expected: list | None) -> None:
    found = company_from_url(url)
    assert (None if found is None else [found.name, found.trust, found.origin]) == expected


def test_a_blocked_page_still_gets_its_company_from_the_link() -> None:
    assert final_names("", "", "https://jobs.lever.co/palantir/abc") == ("", "Palantir")
    assert final_names("Data Engineer - Remote", "Acme, Inc.", "https://jobs.lever.co/x/1") == ("Data Engineer", "Acme")


def test_the_link_helps_the_right_company_win_and_the_page_spelling_is_kept() -> None:
    # A generic page reading picked up the wrong name; the board name in the link agrees with the listing.
    fused = fuse(
        [
            Evidence("dom", role="Data Engineer", company="Remote Jobs Inc"),
            Evidence("listing", role="Data Engineer", company="Acme Robotics"),
            url_evidence("https://boards.greenhouse.io/acmerobotics/jobs/1"),  # type: ignore[list-item]
        ]
    )
    assert fused.company.value == "Acme Robotics"
    # Alone, the link fills the gap.
    only = fuse([Evidence("dom", role="Engineer"), url_evidence("https://jobs.ashbyhq.com/openai/1")])  # type: ignore[list-item]
    assert only.company.value == "Openai" and only.company.source == "url"


def test_fused_names_are_tidied() -> None:
    fused = fuse([Evidence("ldjson", role="Staff Engineer (Remote - US) | R-1234", company="Globex Corporation")])
    assert (fused.role.value, fused.company.value) == ("Staff Engineer", "Globex")


@pytest.mark.parametrize(("url", "expected"), CASES["urlKey"])
def test_url_key_cases_shared_with_the_web_app(url: str, expected: str) -> None:
    from app.automation.job_rules import url_key

    assert url_key(url) == expected
