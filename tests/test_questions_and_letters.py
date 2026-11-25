"""Cover letters and the job site's own questions, generated with each resume."""

from __future__ import annotations

import copy
import json

from app.automation import questions as q
from app.automation.prompt import compose_prompt
from app.automation.resume_payload import parse_resume_payload, validate_resume
from app.documents import render_document
from app.documents.cover_letter_pdf import has_cover_letter
from app.documents.template import DEFAULT_TEMPLATE
from tests.factories import RESUME

GREENHOUSE = {
    "questions": [
        {"label": "First Name", "required": True, "fields": [{"name": "first_name", "type": "input_text"}]},
        {"label": "Resume/CV", "required": True, "fields": [{"name": "resume", "type": "input_file"}]},
        {
            "label": "Are you willing to work from our NYC office 3 days a week?",
            "required": True,
            "fields": [
                {
                    "name": "question_1",
                    "type": "multi_value_single_select",
                    "values": [{"label": "Yes", "value": 1}, {"label": "No", "value": 0}],
                }
            ],
        },
        {"label": "Why do you want to join us? *", "required": False, "fields": [{"name": "q2", "type": "textarea"}]},
        {"label": "LinkedIn Profile", "required": False, "fields": [{"name": "q3", "type": "input_text"}]},
    ]
}


def test_greenhouse_questions_keep_only_real_questions():
    found = q.finish(q.parse_greenhouse_questions(GREENHOUSE))
    assert [item.label for item in found] == [
        "Are you willing to work from our NYC office 3 days a week?",
        "Why do you want to join us?",
    ]
    assert found[0].kind == "select" and found[0].options == ["Yes", "No"] and found[0].required


def test_page_questions_are_cleaned_and_deduplicated():
    raw = [
        {"label": "Email *", "kind": "text", "required": True, "options": []},
        {"label": "How many years of Python?", "kind": "select", "required": True, "options": ["Select...", "1-3", "4+"]},
        {"label": "How many years of Python?", "kind": "select", "required": True, "options": ["1-3", "4+"]},
        {"label": "Upload", "kind": "file", "required": False, "options": []},
    ]
    found = q.finish(q.parse_page_questions(raw))
    assert len(found) == 1 and found[0].options == ["1-3", "4+"]


def test_form_urls_for_atss_that_keep_the_form_apart():
    urls = q.form_urls(["https://jobs.lever.co/acme/0b1c2d3e-1111-4222-8333-444455556666"])
    assert urls == ["https://jobs.lever.co/acme/0b1c2d3e-1111-4222-8333-444455556666/apply"]
    assert q.form_urls(["https://example.com/careers/1"]) == []


def test_the_prompt_asks_for_a_cover_letter_and_the_answers():
    questions = q.prompt_section([q.Question("Why us?", "textarea"), q.Question("Relocate?", "select", True, ["Yes", "No"])])
    prompt = compose_prompt(
        prompt_text="Write my resume.",
        original_resume_text=None,
        candidate_name="Anthony Fox",
        role="Engineer",
        company="Acme",
        job_url="https://acme.test/1",
        jd_text="Build things.",
        output_schema="{}",
        cover_letter=True,
        questions=questions,
    )
    assert "GENERATE COVER LETTER\ntrue" in prompt
    assert '"coverLetter"' in prompt
    assert "1. Why us?" in prompt and "2. Relocate? [choose one: Yes | No]" in prompt
    assert prompt.index("<<<QUESTIONS_END>>>") < prompt.index("OUTPUT SCHEMA")
    plain = compose_prompt(
        prompt_text="Write my resume.",
        original_resume_text=None,
        candidate_name="Anthony Fox",
        role="Engineer",
        company="Acme",
        job_url="",
        jd_text="Build things.",
        output_schema="{}",
    )
    assert "GENERATE COVER LETTER\nfalse" in plain and "APPLICATION QUESTIONS" not in plain


def test_answers_and_letter_survive_validation():
    data = copy.deepcopy(RESUME)
    data["coverLetter"] = {"greeting": "Dear team,", "paragraphs": ["I build systems.", "Let's talk."], "closing": "Anthony"}
    data["applicationAnswers"] = [
        {"question": "Why us?", "answer": "Your platform."},
        {"question": "Skills", "answer": ["Python", "Go"]},
        {"question": "", "answer": "dropped"},
        "junk",
    ]
    resume, issues = validate_resume(data)
    assert not issues and resume is not None
    assert resume["applicationAnswers"] == [
        {"question": "Why us?", "answer": "Your platform."},
        {"question": "Skills", "answer": "Python; Go"},
    ]
    assert has_cover_letter(resume)
    assert parse_resume_payload(json.dumps(data)).ok


def test_the_cover_letter_pdf_is_made_on_this_pc():
    data = copy.deepcopy(RESUME)
    data["coverLetter"] = {"paragraphs": ["I build systems at scale.", "I would like to help Acme do the same."]}
    resume, _ = validate_resume(data)
    assert resume is not None
    content, filename = render_document(resume, DEFAULT_TEMPLATE, "Acme", "Engineer", "letter")
    assert content.startswith(b"%PDF") and filename.endswith("_Cover_Letter.pdf") and "Acme" in filename
