"""Tests for job_scraper.py. No network access: HTTP is replaced by a fake session."""

import csv
import json

import pytest
import requests

import job_scraper as js


# -- helpers ------------------------------------------------------------------
@pytest.fixture
def cfg():
    return {
        "min_salary": 50000,
        "adzuna_where": "Springfield, IL",
        "usajobs_location_name": "Springfield, IL",
        "radius_miles": 25,
        "searches_adzuna_local": ["analyst"],
        "searches_adzuna_remote": ["analyst"],
        "searches_usajobs": ["analyst"],
        "exclude_locations": ["example city"],
        "exclude_title_keywords": ["intern"],
        "exclude_companies": ["example corp"],
        "exclude_usajobs_locations": ["example territory"],
        "scoring_high": {"spreadsheet": 2},
        "scoring_medium": {"scheduling": 1},
        "scoring_negative": {"unpaid": -1},
        "pages_adzuna": 2,
        "pages_usajobs": 2,
    }


CREDS = {
    "ADZUNA_APP_ID": "id",
    "ADZUNA_APP_KEY": "key",
    "USAJOBS_API_KEY": "usakey",
    "USAJOBS_EMAIL": "me@example.com",
}


class FakeResponse:
    def __init__(self, status=200, payload=None, bad_json=False):
        self.status_code = status
        self._payload = payload if payload is not None else {}
        self._bad_json = bad_json

    def json(self):
        if self._bad_json:
            raise ValueError("not json")
        return self._payload


class FakeSession:
    """Hands back queued responses in order and records each request."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def adzuna_item(title="Analyst", company="Acme", location="Springfield, IL",
                description="Uses a spreadsheet daily.", **extra):
    item = {
        "title": title,
        "company": {"display_name": company},
        "location": {"display_name": location},
        "description": description,
        "redirect_url": "https://example.com/" + title.replace(" ", "-"),
        "salary_min": 60000,
        "salary_max": 80000,
    }
    item.update(extra)
    return item


def usajobs_item(title="Analyst", org="Agency", location="Springfield, Illinois",
                 qualifications="Spreadsheet skills.", summary=""):
    return {
        "MatchedObjectDescriptor": {
            "PositionTitle": title,
            "OrganizationName": org,
            "PositionLocation": [{"LocationName": location}],
            "PositionURI": "https://example.gov/" + title.replace(" ", "-"),
            "QualificationSummary": qualifications,
            "PositionRemuneration": [{"MinimumRange": "60000", "MaximumRange": "90000"}],
            "UserArea": {"Details": {"JobSummary": summary}},
        }
    }


def usajobs_page(*items):
    return FakeResponse(200, {"SearchResult": {"SearchResultItems": list(items)}})


# -- flags and scoring --------------------------------------------------------
@pytest.mark.parametrize("text", [
    "Active Secret clearance required at start",
    "Candidates must possess an active TS/SCI clearance.",
    "Must hold a current security clearance",
    "Top Secret clearance required",
    "Clearance will not be sponsored.",
    "No clearance sponsorship available",
])
def test_flag_clearance_true(text):
    assert js.flag_clearance(text) is True


@pytest.mark.parametrize("text", [
    "Must possess strong communication skills. Security clearance preferred but not needed.",
    "Great team, remote friendly, no travel.",
    "",
])
def test_flag_clearance_false(text):
    assert js.flag_clearance(text) is False


def test_flag_contingent():
    assert js.flag_contingent("Position is Contingent Upon contract award")
    assert not js.flag_contingent("Permanent full-time role")


def test_flag_location_matches_substring(cfg):
    assert js.flag_location("Near Example City, IL", cfg)
    assert not js.flag_location("Chicago, IL", cfg)


def test_score_relevance_adds_each_keyword_once_and_floors_at_zero(cfg):
    assert js.score_relevance("Analyst", "spreadsheet spreadsheet scheduling", cfg) == 3
    assert js.score_relevance("Analyst", "unpaid", cfg) == 0


def test_is_excluded_rules(cfg):
    assert js.is_excluded("Summer Intern", "Acme", "Springfield", "Adzuna (Local)", cfg)
    assert js.is_excluded("Analyst", "Example Corp LLC", "Springfield", "Adzuna (Local)", cfg)
    assert js.is_excluded("Analyst", "Agency", "Example Territory", "USAJobs", cfg)
    # Nationwide listings are not hit by the USAJobs location list.
    assert not js.is_excluded("Analyst", "Agency", "Remote", "USAJobs (Remote)", cfg)
    assert not js.is_excluded("Analyst", "Acme", "Springfield", "Adzuna (Local)", cfg)


def test_dedupe_keeps_best_score_and_first_seen_order():
    jobs = [
        {"title": "Analyst", "company": "Acme", "relevance_score": 1, "source": "a"},
        {"title": "Writer", "company": "Acme", "relevance_score": 0, "source": "b"},
        {"title": " analyst ", "company": "ACME", "relevance_score": 5, "source": "c"},
        {"title": "Writer", "company": "Acme", "relevance_score": 0, "source": "d"},
    ]
    result = js.dedupe(jobs)
    assert [(j["title"].strip().lower(), j["source"]) for j in result] == [
        ("analyst", "c"),
        ("writer", "b"),
    ]


def test_csv_safe_neutralises_formulas():
    assert js.csv_safe("=SUM(A1)") == "'=SUM(A1)"
    assert js.csv_safe("@cmd") == "'@cmd"
    assert js.csv_safe("+1") == "'+1"
    assert js.csv_safe("-2") == "'-2"
    assert js.csv_safe("Analyst") == "Analyst"
    assert js.csv_safe(7) == 7
    assert js.csv_safe(True) is True


def test_salary_helpers():
    assert js.adzuna_salary({"salary_min": 50000, "salary_max": 60000}) == "$50,000 - $60,000"
    assert js.adzuna_salary({"salary_max": 60000}) == "up to $60,000"
    assert js.adzuna_salary({"salary_min": 50000}) == "from $50,000"
    assert js.adzuna_salary({}) == ""
    pos = usajobs_item()["MatchedObjectDescriptor"]
    assert js.usajobs_salary(pos) == "$60,000 - $90,000"
    assert js.usajobs_salary({"PositionRemuneration": None}) == ""
    assert js.usajobs_salary({"PositionRemuneration": [{"MinimumRange": "n/a", "MaximumRange": "x"}]}) == ""


# -- credentials and config ---------------------------------------------------
def test_read_credentials_names_every_bad_variable(monkeypatch):
    for name in js.REQUIRED_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ADZUNA_APP_ID", "<your id>")
    monkeypatch.setenv("ADZUNA_APP_KEY", "fine")
    with pytest.raises(SystemExit) as exc:
        js.read_credentials()
    assert exc.value.code == 1


def test_read_credentials_ok(monkeypatch):
    for name, value in CREDS.items():
        monkeypatch.setenv(name, value)
    assert js.read_credentials() == CREDS


def test_load_env_explicit_missing_file_fails(tmp_path):
    with pytest.raises(SystemExit):
        js.load_env(str(tmp_path / "nope.env"))


def test_load_env_does_not_override_existing(tmp_path, monkeypatch):
    env_file = tmp_path / "x.env"
    env_file.write_text("ADZUNA_APP_ID=from_file\nADZUNA_APP_KEY=from_file\n")
    monkeypatch.setenv("ADZUNA_APP_ID", "from_env")
    monkeypatch.delenv("ADZUNA_APP_KEY", raising=False)
    js.load_env(str(env_file))
    assert js.os.environ["ADZUNA_APP_ID"] == "from_env"
    assert js.os.environ["ADZUNA_APP_KEY"] == "from_file"
    monkeypatch.delenv("ADZUNA_APP_KEY")


GOOD_CONFIG = """
min_salary: 50000
adzuna: {where: "Springfield, IL"}
usajobs: {location_name: "Springfield, IL"}
radius_miles: 25
searches:
  adzuna_local: ["analyst"]
  adzuna_remote: ["analyst"]
  usajobs: ["analyst"]
pages: {adzuna: 1, usajobs: 1}
exclude:
  locations: []
  title_keywords: ["Intern"]
  companies: []
  usajobs_locations: []
scoring:
  high: {"Spreadsheet": 2}
  medium: {}
  negative: {}
"""


def write_config(tmp_path, text=GOOD_CONFIG):
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    return str(path)


def test_load_config_lowercases_keywords(tmp_path):
    cfg = js.load_config(write_config(tmp_path))
    assert cfg["exclude_title_keywords"] == ["intern"]
    assert cfg["scoring_high"] == {"spreadsheet": 2}
    assert cfg["pages_adzuna"] == 1


@pytest.mark.parametrize("old,new", [
    ("min_salary: 50000", "min_salary: lots"),
    ("pages: {adzuna: 1, usajobs: 1}", "pages: {adzuna: 0, usajobs: 1}"),
    ("radius_miles: 25\n", ""),
    ('adzuna: {where: "Springfield, IL"}', 'adzuna: {where: ""}'),
    ('  high: {"Spreadsheet": 2}', '  high: {"Spreadsheet": two}'),
])
def test_load_config_rejects_bad_values(tmp_path, old, new):
    assert old in GOOD_CONFIG
    with pytest.raises(SystemExit):
        js.load_config(write_config(tmp_path, GOOD_CONFIG.replace(old, new)))


def test_load_config_rejects_missing_and_non_mapping(tmp_path):
    with pytest.raises(SystemExit):
        js.load_config(str(tmp_path / "missing.yaml"))
    with pytest.raises(SystemExit):
        js.load_config(write_config(tmp_path, "- just\n- a list\n"))


# -- fetching -----------------------------------------------------------------
def test_fetch_adzuna_builds_rows_and_stops_on_empty_page(cfg):
    session = FakeSession(
        FakeResponse(200, {"results": [adzuna_item(), adzuna_item(title="Writer")]}),
        FakeResponse(200, {"results": []}),
    )
    jobs = js.fetch_adzuna("analyst", 5, cfg, CREDS, session)
    assert [j["title"] for j in jobs] == ["Analyst", "Writer"]
    assert len(session.calls) == 2
    assert jobs[0]["salary"] == "$60,000 - $80,000"
    assert jobs[0]["relevance_score"] == 2
    params = session.calls[0][1]["params"]
    assert params["where"] == "Springfield, IL" and params["distance"] == 25


def test_fetch_adzuna_remote_skips_listings_that_do_not_say_remote(cfg):
    session = FakeSession(FakeResponse(200, {"results": [
        adzuna_item(title="A", description="Fully remote role", location=""),
        adzuna_item(title="B", description="On site only", location="Chicago, IL"),
    ]}))
    jobs = js.fetch_adzuna_remote("analyst", 1, cfg, CREDS, session)
    assert [j["title"] for j in jobs] == ["A"]
    assert jobs[0]["location"] == "Remote"
    assert session.calls[0][1]["params"]["what"] == "analyst remote"


def test_adzuna_tolerates_null_nested_fields(cfg):
    item = adzuna_item()
    item["location"] = None
    item["company"] = None
    session = FakeSession(FakeResponse(200, {"results": [item]}))
    jobs = js.fetch_adzuna("analyst", 1, cfg, CREDS, session)
    assert jobs[0]["location"] == "" and jobs[0]["company"] == ""


def test_bad_credentials_stop_the_run(cfg):
    session = FakeSession(FakeResponse(401))
    with pytest.raises(SystemExit):
        js.fetch_adzuna("analyst", 5, cfg, CREDS, session)
    assert len(session.calls) == 1


def test_rate_limit_and_server_errors_stop_paging(cfg):
    for status in (429, 500):
        session = FakeSession(FakeResponse(status))
        assert js.fetch_adzuna("analyst", 5, cfg, CREDS, session) == []
        assert len(session.calls) == 1


def test_network_error_and_bad_json_stop_paging(cfg, capsys):
    session = FakeSession(requests.ConnectionError("secret-url-with-key"))
    assert js.fetch_adzuna("analyst", 5, cfg, CREDS, session) == []
    out = capsys.readouterr().out
    assert "ConnectionError" in out and "secret-url-with-key" not in out
    session = FakeSession(FakeResponse(200, bad_json=True))
    assert js.fetch_adzuna("analyst", 5, cfg, CREDS, session) == []


def test_fetch_usajobs_local_and_remote(cfg):
    session = FakeSession(usajobs_page(usajobs_item(), usajobs_item(title="Writer")), usajobs_page())
    jobs = js.fetch_usajobs("analyst", 3, cfg, CREDS, session)
    assert [j["source"] for j in jobs] == ["USAJobs", "USAJobs"]
    assert jobs[0]["salary"] == "$60,000 - $90,000"
    params = session.calls[0][1]["params"]
    assert params["LocationName"] == "Springfield, IL" and "RemoteIndicator" not in params
    assert session.calls[0][1]["headers"]["User-Agent"] == "me@example.com"

    session = FakeSession(usajobs_page(usajobs_item()))
    jobs = js.fetch_usajobs_remote("analyst", 1, cfg, CREDS, session)
    assert jobs[0]["location"] == "Remote" and jobs[0]["source"] == "USAJobs (Remote)"
    assert session.calls[0][1]["params"]["RemoteIndicator"] == "True"
    assert "LocationName" not in session.calls[0][1]["params"]


def test_usajobs_flags_clearance_and_contingent(cfg):
    item = usajobs_item(qualifications="Active Secret clearance. Contingent upon contract award.")
    session = FakeSession(usajobs_page(item))
    job = js.fetch_usajobs("analyst", 1, cfg, CREDS, session)[0]
    assert job["active_clearance_required"] and job["contingent"]


def test_usajobs_handles_missing_pieces(cfg):
    item = {"MatchedObjectDescriptor": {"PositionTitle": "Analyst", "UserArea": None,
                                        "PositionLocation": None, "PositionRemuneration": None}}
    session = FakeSession(usajobs_page(item))
    job = js.fetch_usajobs("analyst", 1, cfg, CREDS, session)[0]
    assert job["title"] == "Analyst" and job["location"] == "" and job["salary"] == ""


# -- command line and end to end ----------------------------------------------
@pytest.mark.parametrize("bad", ["0", "-1", "x"])
def test_limit_must_be_a_positive_whole_number(bad):
    with pytest.raises(SystemExit):
        js.parse_args(["--limit", bad])


def run_main(tmp_path, monkeypatch, session, extra=None):
    for name, value in CREDS.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(js, "make_session", lambda: session)
    out = tmp_path / "out"
    argv = ["--config", write_config(tmp_path), "--output-dir", str(out)] + (extra or [])
    path = js.main(argv)
    with open(path, newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def test_main_writes_sorted_deduped_csv(tmp_path, monkeypatch):
    session = FakeSession(
        FakeResponse(200, {"results": [
            adzuna_item(title="Clearance Analyst", company="A", description="Active secret clearance"),
            adzuna_item(title="Plain Analyst", company="B", description="spreadsheet"),
            adzuna_item(title="Summer Intern", company="C"),
        ]}),
        FakeResponse(200, {"results": [
            adzuna_item(title="Plain Analyst", company="B", description="remote role"),
        ]}),
        usajobs_page(usajobs_item(title="=HYPERLINK(x)", org="Agency")),
        usajobs_page(),
    )
    rows = run_main(tmp_path, monkeypatch, session, ["--limit", "1"])
    titles = [r["title"] for r in rows]
    assert "Summer Intern" not in titles
    assert titles.count("Plain Analyst") == 1
    assert "'=HYPERLINK(x)" in titles
    # The flagged listing sorts after every unflagged one.
    assert titles[-1] == "Clearance Analyst"
    assert list(rows[0].keys()) == js.CSV_FIELDS


def test_main_writes_header_only_csv_when_nothing_found(tmp_path, monkeypatch):
    session = FakeSession(FakeResponse(200, {"results": []}), FakeResponse(200, {"results": []}),
                          usajobs_page(), usajobs_page())
    assert run_main(tmp_path, monkeypatch, session) == []


def test_main_query_overrides_config_lists(tmp_path, monkeypatch):
    session = FakeSession(FakeResponse(200, {"results": []}), FakeResponse(200, {"results": []}),
                          usajobs_page(), usajobs_page())
    run_main(tmp_path, monkeypatch, session, ["--query", "  welder  "])
    assert session.calls[0][1]["params"]["what"] == "welder"
    assert len(session.calls) == 4


def test_main_rejects_blank_query(tmp_path, monkeypatch):
    with pytest.raises(SystemExit):
        run_main(tmp_path, monkeypatch, FakeSession(), ["--query", "   "])


def test_request_error_output_never_contains_credentials(cfg, capsys):
    session = FakeSession(requests.ConnectionError("https://x?app_key=key"), FakeResponse(500))
    js.fetch_adzuna("analyst", 1, cfg, CREDS, session)
    js.fetch_adzuna("analyst", 1, cfg, CREDS, session)
    out = capsys.readouterr().out
    assert "app_key" not in out and "usakey" not in out
