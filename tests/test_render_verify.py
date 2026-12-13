from app import config
from app.llm.verify import rule_check
from app.render.latex import latex_escape, render_tex
from app.tracker.documents import resume_context

SAMPLE = config.load_yaml(config.PROFILE_SAMPLE_PATH)

TAILORED = {
    "headline": "Backend Engineer",
    "summary": "Engineer with 5 years in Python & Go; 30% cost cut.",
    "experience": [
        {"id": "exp_acme", "bullets": [{"text": "Built a FastAPI service (2,000 req/s) #1", "source_id": "exp_acme_1"}]},
        {"id": "exp_beta", "bullets": [{"text": "Airflow ETL, 50 GB/day", "source_id": "exp_beta_1"}]},
    ],
    "projects": [],
    "skills": [{"category": "Languages", "items": ["Python", "Go"]}],
}


def test_latex_escape():
    assert latex_escape("50% & $5_a #1") == r"50\% \& \$5\_a \#1"
    assert latex_escape(None) == ""


def test_resume_renders_with_escaping():
    tex = render_tex("resume", resume_context(TAILORED, SAMPLE))
    assert r"Python \& Go" in tex
    assert r"\#1" in tex
    assert "Acme GmbH" in tex and "2022-03" in tex  # copied from profile, not the LLM
    assert "(((" not in tex and "((*" not in tex


def test_rule_check_flags_invented_items():
    bad = {
        **TAILORED,
        "experience": TAILORED["experience"] + [{"id": "exp_fake", "bullets": [{"text": "x", "source_id": "nope"}]}],
        "skills": [{"category": "Languages", "items": ["Python", "Rust"]}],
    }
    issues = {i["issue"] for i in rule_check(bad, SAMPLE)}
    assert any("unknown entry id" in i for i in issues)
    assert any("'nope'" in i for i in issues)
    assert "skill is not in the profile" in issues
    assert rule_check(TAILORED, SAMPLE) == []
