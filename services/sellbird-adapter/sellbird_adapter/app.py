# Copyright (C) 2026 the Groundwork authors.
# SPDX-License-Identifier: AGPL-3.0-only
#
# This program is free software: you can redistribute it and/or modify it under the terms of the
# GNU Affero General Public License as published by the Free Software Foundation, version 3.
# It uses Sellbird (https://github.com/ethanplusai/sellbird), Copyright Voyage Studios LLC
# d/b/a Sellbird, AGPL-3.0-only, unmodified, at the commit pinned in scripts/bootstrap.sh.
"""Sellbird as a service.

Groundwork's API never imports Sellbird. It calls this process over HTTP with JSON, and this
process calls the unmodified Sellbird engine. Every endpoint is stateless: Sellbird's SQLite
state is not used, so no tenant data is kept here.

Endpoints
  GET  /health                      liveness, Sellbird version and pinned commit
  GET  /source                      where to get this service's Corresponding Source (AGPL §13)
  POST /v1/profile                  read one company's site: signals, people, open roles, emails
  GET  /v1/discovery/providers      Sellbird's discovery sources and whether each is configured
  POST /v1/discover                 run one Sellbird discovery source
  POST /v1/gate                     Sellbird's deterministic pre-send checks for one email
  POST /v1/deliverability           SPF, DKIM, DMARC and MX checks for a sending domain
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import os
import re
from dataclasses import asdict
from importlib.metadata import version

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field
from sellbird import deliverability, gate
from sellbird.collectors import discover as sb_discover
from sellbird.collectors import people as sb_people
from sellbird.collectors import profile as sb_profile
from sellbird.signals import SIGNAL_CATALOG

log = logging.getLogger("sellbird_adapter")

TOKEN = os.environ.get("SELLBIRD_ADAPTER_TOKEN", "")
SOURCE_URL = os.environ.get("SELLBIRD_ADAPTER_SOURCE_URL", "")
SELLBIRD_COMMIT = os.environ.get("SELLBIRD_COMMIT", "see scripts/bootstrap.sh")
PROFILE_TIMEOUT_S = float(os.environ.get("SELLBIRD_PROFILE_TIMEOUT_S", "60"))
DISCOVER_TIMEOUT_S = float(os.environ.get("SELLBIRD_DISCOVER_TIMEOUT_S", "120"))
MAX_CONCURRENT = int(os.environ.get("SELLBIRD_MAX_CONCURRENT", "4"))

# Every signal the profile collector knows, so a profile run collects all of them.
PROFILE_CODES = {s["code"] for s in SIGNAL_CATALOG if s.get("collector") in ("profile", "people")}
# Signals that need Sellbird's own database (search hits) and so never fire here.
STATEFUL_CODES = {"YC_BACKED"}
PEOPLE_CODES = {"CONTACT_FOUND", "DECISION_MAKER_TITLE"}
SIGNAL_INFO = {s["code"]: {"label": s.get("label", s["code"]), "category": s.get("category", "")} for s in SIGNAL_CATALOG}

DOMAIN_RE = re.compile(r"^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")

app = FastAPI(title="Sellbird adapter", version="0.1.0", docs_url=None, redoc_url=None)
_slots = asyncio.Semaphore(MAX_CONCURRENT)


def auth(authorization: str = Header(default="")) -> None:
    """Shared-secret bearer token. The adapter refuses to serve without one configured."""
    if not TOKEN:
        raise HTTPException(503, "SELLBIRD_ADAPTER_TOKEN is not set")
    given = authorization.removeprefix("Bearer ").strip()
    if not hmac.compare_digest(given.encode(), TOKEN.encode()):
        raise HTTPException(401, "bad token")


def provider_env() -> dict[str, str]:
    """Sellbird reads provider keys by lowercase name (serper_api_key); operators set SERPER_API_KEY."""
    return {k.lower(): v for k, v in os.environ.items()}


def clean_domain(value: str) -> str:
    d = sb_discover.normalize_domain(value or "")
    if not DOMAIN_RE.match(d):
        raise HTTPException(422, "not a public domain name")
    return d


@app.get("/health")
async def health() -> dict:
    return {"ok": True, "sellbird_version": version("sellbird"), "sellbird_commit": SELLBIRD_COMMIT}


@app.get("/source")
async def source() -> dict:
    """AGPL-3.0 §13: users interacting with this program over a network are offered its source."""
    return {
        "license": "AGPL-3.0-only",
        "adapter_source": SOURCE_URL or "not configured: set SELLBIRD_ADAPTER_SOURCE_URL before serving users",
        "sellbird_source": "https://github.com/ethanplusai/sellbird",
        "sellbird_commit": SELLBIRD_COMMIT,
        "sellbird_modified": False,
    }


# ── profile ──────────────────────────────────────────────────────────────────────────────────


class ProfileIn(BaseModel):
    domain: str = Field(min_length=3, max_length=253)
    role_keywords: list[str] = Field(default_factory=list, max_length=30)


class Observation(BaseModel):
    code: str
    label: str
    value_num: float | None = None
    value_text: str = ""
    confidence: float
    evidence_url: str


class Person(BaseModel):
    full_name: str
    title: str = ""
    owner: bool = False
    evidence: str = ""
    evidence_url: str = ""


class ProfileOut(BaseModel):
    domain: str
    site: str = ""
    site_name: str = ""
    status: str  # reachable | unreachable | challenged
    observations: list[Observation] = []
    people: list[Person] = []
    emails: list[dict] = []  # addresses the site itself publishes, with the page they were on


ROLE_WORD = re.compile(
    r"(?i)\b(owner|co-?founder|founder|ceo|cto|coo|cfo|cmo|chief|president|vp|vice president|director|head|"
    r"manager|lead|leader|partner|principal|officer|executive|proprietor|chair(?:man|woman|person)?|"
    r"specialist|consultant|strategist|analyst|engineer|developer|designer|architect|editor|writer|"
    r"coordinator|associate|advisor|adviser|accountant|administrator|recruiter|supervisor|intern|"
    r"doctor|dentist|physician|lawyer|attorney|counsel)\b")
ORG_AFTER_DASH = re.compile(r"\s+[-–—|@]\s+(.+)$")


def is_staff(title: str, domain: str, site_name: str) -> bool:
    """Keep people the site names as its own staff; drop what Sellbird's page reading lets through.

    Adds two checks on top of Sellbird's own title_names_other_org:
    - a title must name a role ("LinkedIn Marketing" under "Meta Ads" is a service, not a person);
    - "Founder - Earfit" names another organisation after a dash, which is how agencies quote clients.
    """
    title = (title or "").strip()
    if not title or not ROLE_WORD.search(title):
        return False
    if sb_people.title_names_other_org(title, domain, site_name):
        return False
    m = ORG_AFTER_DASH.search(title)
    return not (m and not sb_people.names_business(m.group(1), domain, site_name))


async def run_profile(domain: str, role_keywords: list[str]) -> ProfileOut:
    collector = sb_profile.ProfileCollector(
        state=None, confirmed=PROFILE_CODES - STATEFUL_CODES, role_keywords=role_keywords
    )
    resolve, seen_sites = collector._resolve_site, {}

    async def resolve_once(d: str) -> tuple[str, str]:  # profile_company resolves the site; reuse its answer
        if d not in seen_sites:
            seen_sites[d] = await resolve(d)
        return seen_sites[d]

    collector._resolve_site = resolve_once  # type: ignore[method-assign]
    async with collector:
        obs = await collector.profile_company("x", domain)
        site, home = await collector._resolve_site(domain)
        if not home:
            status = "challenged" if domain in collector.challenged else "unreachable"
            return ProfileOut(domain=domain, status=status)
        site_name = collector.site_names.get("x", "") or sb_discover.site_name_from_html(home, domain)
        pages = [(site, home)]
        for paths in (sb_profile.TEAM_PATHS, sb_profile.CONTACT_PATHS):
            url, html = await collector._first_present(site, paths)
            if html:
                pages.append((url, html))
    people = [
        Person(
            full_name=p.get("full_name") or f"{p['first_name']} {p['last_name']}".strip(),
            title=p.get("title", ""),
            owner=bool(p.get("owner")),
            evidence=p.get("evidence", "")[:300],
            evidence_url=p.get("evidence_url") or p.get("url") or "",
        )
        for p in sb_people.find_people(pages, domain, site_name)
        if is_staff(p.get("title", ""), domain, site_name)
    ][:25]
    emails, seen = [], set()
    for url, html in pages:
        for addr in sb_people.emails_on_page(html):
            if addr not in seen:
                seen.add(addr)
                emails.append({"email": addr, "source_url": url})
    observations = [
        Observation(
            code=o["signal_code"],
            label=SIGNAL_INFO.get(o["signal_code"], {}).get("label", o["signal_code"]),
            value_num=o.get("value_num"),
            value_text=(o.get("value_text") or "")[:500],
            confidence=float(o.get("confidence") or 0),
            evidence_url=o.get("evidence_url") or site,
        )
        for o in obs
        if o["signal_code"] not in PEOPLE_CODES  # people come back as structured, filtered records below
    ]
    return ProfileOut(domain=domain, site=site, site_name=site_name, status="reachable",
                      observations=observations, people=people, emails=emails[:20])


@app.post("/v1/profile", response_model=ProfileOut, dependencies=[Depends(auth)])
async def profile(body: ProfileIn) -> ProfileOut:
    domain = clean_domain(body.domain)
    async with _slots:
        try:
            return await asyncio.wait_for(run_profile(domain, body.role_keywords), PROFILE_TIMEOUT_S)
        except TimeoutError:
            raise HTTPException(504, "profile timed out") from None


# ── discovery ────────────────────────────────────────────────────────────────────────────────


class _MemoryState:
    """Just enough of Sellbird's state for geocoding: a per-process cache."""

    def __init__(self) -> None:
        self._s: dict[str, str] = {}

    async def get_setting(self, key: str) -> str:
        return self._s.get(key, "")

    async def set_setting(self, key: str, value: str) -> None:
        self._s[key] = value


_geo_state = _MemoryState()


@app.get("/v1/discovery/providers", dependencies=[Depends(auth)])
async def providers() -> list[dict]:
    env = provider_env()
    return [
        {"key": p.key, "label": p.label, "kind": p.kind, "cost_note": p.cost_note, "caveat": p.caveat,
         "configured": p.configured(env), "missing_keys": [k.upper() for k in p.missing_keys(env)]}
        for p in sb_discover.PROVIDERS.values()
    ]


class DiscoverIn(BaseModel):
    provider: str
    term: str = Field(min_length=2, max_length=120)
    location: str = Field(default="", max_length=120)
    limit: int = Field(default=25, ge=1, le=200)


class BusinessOut(BaseModel):
    name: str
    domain: str = ""
    website: str = ""
    phone: str = ""
    address: str = ""
    location: str = ""
    category: str = ""
    rating: float | None = None
    review_count: int | None = None
    external_id: str = ""
    source_url: str = ""
    provider: str


class DiscoverOut(BaseModel):
    provider: str
    businesses: list[BusinessOut]
    cost_usd: float = 0.0
    warnings: list[str] = []


@app.post("/v1/discover", response_model=DiscoverOut, dependencies=[Depends(auth)])
async def discover(body: DiscoverIn) -> DiscoverOut:
    known = sb_discover.PROVIDERS.get(body.provider)
    if known is None:
        raise HTTPException(422, f"unknown provider; one of {sorted(sb_discover.PROVIDERS)}")
    p = type(known)()  # providers keep per-run cost and errors on the instance: never share one across requests
    env = provider_env()
    if not p.configured(env):
        raise HTTPException(409, f"{p.label} is not configured: missing {', '.join(k.upper() for k in p.missing_keys(env))}")
    query = sb_discover.DiscoveryQuery(term=body.term, location=body.location, limit=body.limit)
    async with _slots, httpx.AsyncClient(timeout=sb_discover.TIMEOUT) as client:
        try:
            if p.needs_coordinates:
                await sb_discover.resolve_coordinates(_geo_state, [query], client=client)
            found = await asyncio.wait_for(p.fetch(client, env, query), DISCOVER_TIMEOUT_S)
        except TimeoutError:
            raise HTTPException(504, "discovery timed out") from None
        except sb_discover.ProviderExhausted as e:
            raise HTTPException(402, str(e)) from None
    warnings = [w for w in (p.last_error, p.stop_reason) if w]
    out = []
    for b in found[: body.limit]:
        if sb_discover.is_junk(b.domain, b.name):
            continue
        d = {k: v for k, v in asdict(b).items() if k in BusinessOut.model_fields}
        d["provider"] = b.provider or p.key
        out.append(BusinessOut(**d))
    return DiscoverOut(provider=p.key, businesses=out, cost_usd=float(p.last_cost or 0), warnings=warnings)


# ── sending safety ───────────────────────────────────────────────────────────────────────────


class GateIn(BaseModel):
    to_email: str = Field(max_length=320)
    subject: str = Field(max_length=500)
    body: str = Field(max_length=20000)
    kind: str = Field(default="sequence", pattern="^(sequence|reply)$")
    postal_address: str = Field(default="", max_length=500)
    do_not_contact: list[str] = Field(default_factory=list, max_length=50000)


@app.post("/v1/gate", dependencies=[Depends(auth)])
async def pre_send(body: GateIn) -> dict:
    r = gate.pre_send_check(body.to_email, body.subject, body.body, kind=body.kind,
                            postal_address=body.postal_address, do_not_contact=body.do_not_contact)
    return {"ok": r.ok, "reasons": r.reasons}


class DeliverabilityIn(BaseModel):
    domain: str = Field(min_length=3, max_length=253)
    dkim_selector: str = Field(default="", max_length=63, pattern=r"^[a-zA-Z0-9._-]*$")


@app.post("/v1/deliverability", dependencies=[Depends(auth)])
async def check_domain(body: DeliverabilityIn) -> dict:
    domain = clean_domain(body.domain)

    def run() -> list:
        return [deliverability.check_mx(domain), deliverability.check_spf(domain),
                deliverability.check_dmarc(domain), deliverability.check_dkim(domain, body.dkim_selector)]

    checks = await asyncio.to_thread(run)
    return {"domain": domain, "checks": [
        {**asdict(c), "how_to_fix": deliverability.how_to_fix(c, domain)} for c in checks
    ]}
