"""Job Search, manual mode: save the job page the user is looking at, when they ask.

In manual mode the user browses any job site and presses "Save job" on a
posting they have reviewed. The page is read the same way as in auto mode
(page text, page data, the page's own API answers) and the AI check confirms
role and company. Then:

  * everything found (role, company, a real description) -> saved at once;
  * something missing, or the AI check doubts the page -> the review dialog
    opens with what was found, and the user completes or corrects it;
  * a page that can never become a resume is refused with a toast: LinkedIn
    (the generator skips LinkedIn jobs), ChatGPT, a JobRight page that is not a
    job, or a page that needs sign-in / a human check and shows no description.

The app only READS the page. It never clicks Apply or submits anything.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, replace

from PySide6.QtWebEngineCore import QWebEnginePage

from app.automation.evidence import fuse, page_evidence
from app.automation.extractor import extract_page
from app.automation.job_rules import MIN_JD_CHARS, blocked_toast, is_jobright_detail_url, saved_toast, site_of, url_key
from app.automation.names import final_names
from app.data.store import Store
from app.services.dedupe import job_key
from app.services.jobcheck import check_job
from app.sync.api_client import WebApi

log = logging.getLogger(__name__)

TOAST_MANUAL_LINKEDIN = "Not saved: LinkedIn jobs can't be generated"
TOAST_MANUAL_NOT_A_JOB = "Not saved: open a job posting first"
TOAST_MANUAL_JOBRIGHT_LIST = "Not saved: open the job's own page on JobRight first"
TOAST_ALREADY_SAVED = "Already in Saved Jobs"
TOAST_ALREADY_GENERATED = "Already in Generated Resumes"

DOUBT_NOT_A_POSTING = "The AI check thinks this page may not be a single job posting. Check the details before saving."
DOUBT_NO_DESCRIPTION = "The AI check found no full job description on this page. Paste it below if you can see it."
MISSING_DETAILS = "Some details could not be read from this page. Fill them in, then save."


@dataclass(frozen=True)
class ManualDraft:
    """What was read from the page, ready to save or to show in the review dialog."""

    url: str
    source_site: str
    role: str = ""
    company: str = ""
    jd_text: str = ""
    confidence: float | None = None
    #: Employer apply page scraped from the listing (JobRight Apply links); never clicked.
    apply_url: str | None = None
    #: Why this page cannot be saved at all (a toast); None when it can.
    refused: str | None = None
    #: Why the user should look before saving (shown in the dialog); None when all is clear.
    doubt: str | None = None

    @property
    def complete(self) -> bool:
        return bool(self.role.strip() and self.company.strip() and len(self.jd_text.strip()) >= MIN_JD_CHARS)

    @property
    def ready(self) -> bool:
        """Can be saved without asking: nothing refused, nothing missing, nothing doubtful."""
        return self.refused is None and self.doubt is None and self.complete


@dataclass(frozen=True)
class ManualSaveResult:
    #: saved | duplicate_saved | duplicate_generated | invalid
    code: str
    toast: str
    #: success | info | warning
    kind: str
    job_id: str | None = None

    @property
    def saved(self) -> bool:
        return self.code == "saved"


def source_for(url: str) -> str:
    site = site_of(url)
    return site if site in ("jobright", "hiring_cafe") else "other"


async def read_manual(page: QWebEnginePage, api: WebApi) -> ManualDraft:
    """Read the job on `page` for a manual save."""
    extraction = await extract_page(page)
    url = extraction.url or page.url().toString()
    site = site_of(url)
    if not url.startswith(("http://", "https://")):
        return ManualDraft(url, "other", refused=TOAST_MANUAL_NOT_A_JOB)
    if extraction.is_linkedin or extraction.linkedin_source or site == "linkedin":
        return ManualDraft(url, source_for(url), refused=TOAST_MANUAL_LINKEDIN)
    if site == "chatgpt":
        return ManualDraft(url, "other", refused=TOAST_MANUAL_NOT_A_JOB)
    if site == "jobright" and not is_jobright_detail_url(url):
        return ManualDraft(url, "jobright", refused=TOAST_MANUAL_JOBRIGHT_LIST)
    if extraction.blocked and not extraction.has_jd:
        return ManualDraft(url, source_for(url), refused=blocked_toast(extraction.block_reason))

    # The same sources as the generator: page data and API answers beat a layout reading.
    fused = fuse(page_evidence(extraction))
    jd_text = fused.jd.value or (extraction.jd_text.strip() if extraction.has_jd else "")
    role = fused.role.value or extraction.role
    company = fused.company.value or extraction.company

    check = await check_job(api, extraction, jd_text or extraction.jd_text)
    doubt: str | None = None
    if not check.unchecked:
        role = check.role or role
        company = check.company or company
        if not check.is_job_posting:
            doubt = DOUBT_NOT_A_POSTING
        elif not check.has_job_description and len(jd_text) < MIN_JD_CHARS:
            doubt = DOUBT_NO_DESCRIPTION
    role, company = final_names(role, company, url)
    draft = ManualDraft(
        url=url,
        source_site=source_for(url),
        role=role.strip()[:160],
        company=company.strip()[:160],
        jd_text=jd_text,
        confidence=check.confidence,
        apply_url=extraction.external_apply_url(),
        doubt=doubt,
    )
    if doubt is None and not draft.complete:
        draft = replace(draft, doubt=MISSING_DETAILS)
    log.info(
        "manual.read site=%s ready=%s role=%s company=%s jd_length=%d",
        draft.source_site,
        draft.ready,
        bool(draft.role),
        bool(draft.company),
        len(draft.jd_text),
    )
    return draft


def save_manual(
    store: Store,
    *,
    url: str,
    role: str,
    company: str,
    jd_text: str,
    confidence: float | None = None,
    apply_url: str | None = None,
) -> ManualSaveResult:
    """Add the job to Saved Jobs, exactly like an auto-mode save (it syncs and generates the same way)."""
    role, company, jd_text = role.strip(), company.strip(), jd_text.strip()
    if not url.startswith(("http://", "https://")) or not role or not company or len(jd_text) < MIN_JD_CHARS:
        return ManualSaveResult("invalid", "Not saved: role, company and the job description are needed", "warning")
    result = store.add_saved_job(
        url=url[:2048],
        url_key=url_key(url),
        source_site=source_for(url),
        role=role[:160],
        company=company[:160],
        jd_text=jd_text,
        confidence=confidence,
        apply_url=apply_url,
    )
    log.info("manual.save outcome=%s source=%s jd_length=%d", result.outcome, source_for(url), len(jd_text))
    if result.outcome == "duplicate_generated":
        return ManualSaveResult("duplicate_generated", TOAST_ALREADY_GENERATED, "info")
    if not result.saved:
        return ManualSaveResult("duplicate_saved", TOAST_ALREADY_SAVED, "info")
    return ManualSaveResult("saved", saved_toast(role, company), "success", result.job.id if result.job else None)


# ---------------------------------------------------------------------------
# Saved Jobs → Add job: a job typed in by hand
# ---------------------------------------------------------------------------

#: The job description a typed job may hold (the web app's limit).
TYPED_JD_MAX = 50_000
TOAST_LOOKS_SAVED = "A job with this company and role is already in Saved Jobs"
TOAST_LOOKS_GENERATED = "A resume for this company and role was already generated"


def typed_job_problem(url: str, role: str, company: str, jd_text: str) -> str | None:
    """What is wrong with the Add job form, in plain words; None when it can be saved."""
    url, role, company, jd_text = url.strip(), role.strip(), company.strip(), jd_text.strip()
    missing = [name for name, value in (("company", company), ("role", role)) if not value]
    if len(jd_text) < MIN_JD_CHARS:
        missing.append(f"a job description (at least {MIN_JD_CHARS} characters)")
    if missing:
        return "Still needed: " + ", ".join(missing)
    if url and not url.startswith(("http://", "https://")):
        return "The job URL must start with http:// or https:// (or leave it empty)."
    if len(url) > 2048:
        return "The job URL is too long."
    if len(company) > 160 or len(role) > 160:
        return "Company and role must be 160 characters or fewer."
    if len(jd_text) > TYPED_JD_MAX:
        return f"The job description must be {TYPED_JD_MAX:,} characters or fewer."
    return None


def typed_job_lookalike(store: Store, role: str, company: str) -> str | None:
    """A job without a link can't be matched by its page: warn when the same company and role is
    already saved or generated. Returns the warning, or None."""
    identity = job_key(company, role)
    if identity is None:
        return None
    context = store.shared_import_context()
    if identity in context.generated_keys:
        return TOAST_LOOKS_GENERATED
    if identity in context.saved_keys:
        return TOAST_LOOKS_SAVED
    return None


def save_typed_job(store: Store, *, url: str, role: str, company: str, jd_text: str) -> ManualSaveResult:
    """Add a job typed in by hand to Saved Jobs (source "manual"). With a link, the same duplicate
    check as Job Search; without one, it gets a private key and is never put on the shared list."""
    url, role, company, jd_text = url.strip(), role.strip(), company.strip(), jd_text.strip()
    problem = typed_job_problem(url, role, company, jd_text)
    if problem is not None:
        return ManualSaveResult("invalid", problem, "warning")
    key = url_key(url) if url else f"manual:{uuid.uuid4()}"
    result = store.add_saved_job(
        url=url,
        url_key=key,
        source_site="manual",
        role=role[:160],
        company=company[:160],
        jd_text=jd_text,
        confidence=None,
    )
    log.info("manual.typed outcome=%s with_link=%s jd_length=%d", result.outcome, bool(url), len(jd_text))
    if result.outcome == "duplicate_generated":
        return ManualSaveResult("duplicate_generated", TOAST_ALREADY_GENERATED, "info")
    if not result.saved:
        return ManualSaveResult("duplicate_saved", TOAST_ALREADY_SAVED, "info")
    return ManualSaveResult("saved", saved_toast(role, company), "success", result.job.id if result.job else None)
