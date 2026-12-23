# SPDX-License-Identifier: AGPL-3.0-only
"""The adapter against fake websites served by httpx.MockTransport (no network)."""

import json

import httpx
import pytest
from fastapi.testclient import TestClient
from sellbird.collectors import profile as sb_profile

import sellbird_adapter.app as adapter

PAD = "<p>" + "Filler text about the business. " * 30 + "</p>"
HOME = f"""<html><head><title>Acme Digital | SEO agency</title>
<script async src="https://www.googletagmanager.com/gtag/js?id=AW-123"></script>
<script src="https://connect.facebook.net/en_US/fbevents.js"></script></head>
<body><h1>Acme Digital</h1><a href="/careers">Careers</a><a href="/team">Team</a>
<script src="/wp-content/themes/x.js"></script>{PAD}</body></html>"""
TEAM = f"""<html><body><h1>Our team</h1>
<div class="team-member"><h3>Priya Sharma</h3><p>Founder &amp; CEO</p></div>
<div class="team-member"><h3>Rahul Verma</h3><p>Head of Marketing</p></div>
<div class="team-member"><h3>Jithin Paul</h3><p>Founder - Earfit</p></div>{PAD}</body></html>"""
CONTACT = f"""<html><body><h1>Contact</h1><a href="mailto:hello@acmedigital.in">hello@acmedigital.in</a>
<form action="/send"><input name="x"></form>{PAD}</body></html>"""
CAREERS = f"""<html><body><a href="https://boards.greenhouse.io/acmedigital">Open roles</a>{PAD}</body></html>"""
BOARD = {"departments": [{"name": "Marketing", "jobs": [
    {"title": "SEO Specialist", "absolute_url": "https://boards.greenhouse.io/acmedigital/jobs/1",
     "location": {"name": "Pune"}, "updated_at": "2026-12-01T00:00:00Z"},
    {"title": "Office Manager", "absolute_url": "https://boards.greenhouse.io/acmedigital/jobs/2",
     "location": {"name": "Pune"}, "updated_at": "2026-12-01T00:00:00Z"}]}]}

PAGES = {"/": HOME, "/team": TEAM, "/contact": CONTACT, "/careers": CAREERS}


def site(request: httpx.Request) -> httpx.Response:
    if request.url.host == "boards-api.greenhouse.io":
        return httpx.Response(200, json=BOARD)
    if request.url.host == "acmedigital.in" and request.url.scheme == "https" and request.url.path in PAGES:
        return httpx.Response(200, html=PAGES[request.url.path])
    return httpx.Response(404, html="not found")


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(adapter, "TOKEN", "t0ken")
    monkeypatch.setattr(sb_profile, "public_http_client",
                        lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(site), **kw))
    with TestClient(adapter.app) as c:
        c.headers["Authorization"] = "Bearer t0ken"
        yield c


def test_requires_token(client):
    assert client.post("/v1/profile", json={"domain": "acmedigital.in"}, headers={"Authorization": "Bearer nope"}).status_code == 401
    assert client.get("/health").json()["ok"] is True


def test_refuses_without_configured_token(monkeypatch):
    monkeypatch.setattr(adapter, "TOKEN", "")
    with TestClient(adapter.app) as c:
        assert c.post("/v1/profile", json={"domain": "acmedigital.in"}).status_code == 503


@pytest.mark.parametrize(("title", "staff"), [
    ("Founder & CEO", True), ("Head of Marketing", True), ("Founder - Acme Digital", True),
    ("Founder - Earfit", False), ("Digital Marketing Head - Greenspace Industrial", False),
    ("Co-founder and CEO at Bluefinch Labs", False), ("LinkedIn Marketing", False), ("Select Service", False), ("", False),
])
def test_is_staff(title, staff):
    assert adapter.is_staff(title, "acmedigital.in", "Acme Digital") is staff


@pytest.mark.parametrize("bad", ["localhost", "127.0.0.1", "169.254.169.254", "not a domain", "intranet"])
def test_rejects_non_public_domains(client, bad):
    assert client.post("/v1/profile", json={"domain": bad}).status_code == 422


def test_profile_reads_signals_people_roles_and_emails(client):
    r = client.post("/v1/profile", json={"domain": "https://www.acmedigital.in/", "role_keywords": ["seo"]})
    assert r.status_code == 200, r.text
    p = r.json()
    assert p["status"] == "reachable" and p["site"] == "https://acmedigital.in"
    codes = {o["code"]: o for o in p["observations"]}
    assert codes["RUNNING_GOOGLE_ADS"]["value_num"] == 1
    assert codes["RUNNING_META_ADS"]["value_num"] == 1
    assert "WordPress" in codes["TECH_STACK"]["value_text"]
    assert codes["OPEN_ROLES"]["value_num"] == 2
    hiring = [o for o in p["observations"] if o["code"] == "HIRING_ROLE"]
    assert len(hiring) == 1 and "SEO Specialist" in hiring[0]["value_text"]  # only the role that matches
    assert all(o["evidence_url"].startswith("https://") for o in p["observations"])
    names = {x["full_name"]: x for x in p["people"]}
    assert names["Priya Sharma"]["owner"] is True and names["Priya Sharma"]["evidence_url"].endswith("/team")
    assert "Rahul Verma" in names
    assert "Jithin Paul" not in names  # a client's founder, quoted on the site
    assert not {"CONTACT_FOUND", "DECISION_MAKER_TITLE"} & set(codes)
    assert p["emails"] == [{"email": "hello@acmedigital.in", "source_url": "https://acmedigital.in/contact"}]


def test_profile_unreachable_site(client):
    r = client.post("/v1/profile", json={"domain": "gone-away.in"})
    assert r.json() == {"domain": "gone-away.in", "site": "", "site_name": "", "status": "unreachable",
                        "observations": [], "people": [], "emails": []}


def test_gate_blocks_do_not_contact_and_bad_addresses(client):
    ok = client.post("/v1/gate", json={"to_email": "priya@acmedigital.in", "subject": "Quick question",
                                       "body": "Hi Priya,\n\nSaw your SEO role. Worth a chat?\n\nAsha"}).json()
    blocked = client.post("/v1/gate", json={"to_email": "priya@acmedigital.in", "subject": "Quick question",
                                            "body": "Hi", "do_not_contact": ["acmedigital.in"]}).json()
    bad = client.post("/v1/gate", json={"to_email": "nope", "subject": "x", "body": "y"}).json()
    assert ok["ok"] is True, ok
    assert blocked["ok"] is False and any("do-not-contact" in x for x in blocked["reasons"])
    assert bad["ok"] is False


def test_discovery_providers_report_configuration(client, monkeypatch):
    monkeypatch.delenv("SERPER_API_KEY", raising=False)
    ps = {p["key"]: p for p in client.get("/v1/discovery/providers").json()}
    assert ps["osm"]["configured"] is True
    assert ps["serper"]["configured"] is False and ps["serper"]["missing_keys"] == ["SERPER_API_KEY"]
    r = client.post("/v1/discover", json={"provider": "serper", "term": "seo agency", "location": "Pune"})
    assert r.status_code == 409


def test_discover_runs_a_provider(client, monkeypatch):
    monkeypatch.setenv("SERPER_API_KEY", "test-key")
    calls = []

    async def fake_fetch(self, http, env, query):
        calls.append((query.term, query.location, env["serper_api_key"]))
        return [adapter.sb_discover.Business(name="Acme Digital", domain="acmedigital.in",
                                             website="https://acmedigital.in", provider="serper"),
                adapter.sb_discover.Business(name="Yelp", domain="yelp.com", provider="serper")]

    monkeypatch.setattr(adapter.sb_discover.Serper, "fetch", fake_fetch)
    r = client.post("/v1/discover", json={"provider": "serper", "term": "seo agency", "location": "Pune", "limit": 10})
    assert r.status_code == 200, r.text
    out = r.json()
    assert calls == [("seo agency", "Pune", "test-key")]
    assert [b["domain"] for b in out["businesses"]] == ["acmedigital.in"]  # Sellbird's junk filter drops directories


def test_source_offer(client):
    s = client.get("/source").json()
    assert s["license"] == "AGPL-3.0-only" and s["sellbird_modified"] is False
    assert json.dumps(s)
