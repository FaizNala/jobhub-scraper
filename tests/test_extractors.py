from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path

from jobhub_scraper.adapters.dealls import DeallsAdapter, extract_dealls_jobs
from jobhub_scraper.adapters.glints import extract_glints_jobs
from jobhub_scraper.adapters.jobstreet import extract_jobstreet_jobs
from jobhub_scraper.adapters.kalibrr import KalibrrAdapter
from jobhub_scraper.adapters.karirhub import extract_karirhub_jobs
from jobhub_scraper.adapters.lokerid import parse_lokerid_html
from jobhub_scraper.adapters.techinasia import extract_techinasia_jobs
from jobhub_scraper.adapters.workday import WorkdayTenant, parse_workday_payload
from jobhub_scraper.hydrator import extract_detail_description, hydrate_batch
from jobhub_scraper.extractors import (
    extract_job_postings_from_html,
    extract_kalibrr_jobs,
    extract_next_data,
    extract_wwr_rss,
)
from jobhub_scraper.fetchers.scrapling_fetcher import FetchResult, make_selector
from jobhub_scraper.guardrails import BlockedSourceError
from jobhub_scraper.models import UnhydratedVacancy

FIXTURES = Path(__file__).parent / "fixtures"


def test_extract_jsonld_idr_and_remote_postings() -> None:
    html = (FIXTURES / "jsonld_sample.html").read_text(encoding="utf-8")
    jobs = extract_job_postings_from_html(
        html, page_url="https://careers.nusantarafintech.id/jobs", provider="career_page"
    )
    assert len(jobs) == 2

    be = jobs[0]
    assert be.title == "Senior Backend Engineer"
    assert be.company == "Nusantara Fintech"
    assert be.country_code == "ID"
    assert be.salary_currency == "IDR"
    assert be.salary_min == 18_000_000
    assert be.salary_max == 25_000_000
    assert be.salary_period == "monthly"

    designer = jobs[1]
    assert designer.workplace_type == "Remote"
    assert designer.location == "Worldwide"


def test_extract_kalibrr_next_data() -> None:
    html = (FIXTURES / "kalibrr_nextdata.html").read_text(encoding="utf-8")
    next_data = extract_next_data(html)
    assert next_data is not None

    ref_now = datetime(2026, 12, 15, tzinfo=timezone.utc)
    jobs = extract_kalibrr_jobs(next_data, max_age_days=30, now=ref_now)
    assert len(jobs) == 2

    mkt = jobs[0]
    assert mkt.source_provider == "kalibrr"
    assert mkt.company == "Kopi Nusantara"
    assert mkt.workplace_type == "Hybrid"
    assert mkt.country_code == "ID"
    assert mkt.salary_min == 12_000_000
    assert mkt.salary_currency == "IDR"

    qa = jobs[1]
    assert qa.workplace_type == "Remote"
    assert qa.employment_type == "Contract"


def test_extract_lokerid_and_scrapling_adaptive_relocation(tmp_path: Path) -> None:
    storage_db = str(tmp_path / "adaptive.db")
    html = (FIXTURES / "lokerid_sample.html").read_text(encoding="utf-8")
    jobs = parse_lokerid_html(html, adaptive_storage_path=storage_db)
    assert len(jobs) == 1
    assert jobs[0].title == "Staff Akuntansi & Pajak"
    assert jobs[0].company == "PT Maju Jaya"
    assert jobs[0].country_code == "ID"
    assert jobs[0].raw_url == "https://www.loker.id/lowongan/finance-staff-surabaya"

    # Verify Scrapling adaptive element tracking survives renamed CSS classes.
    v1_html = '<html><body><div class="job-card"><h2 class="old-title">Operations Lead</h2></div></body></html>'
    v2_html = '<html><body><section class="job-card"><h2 class="renamed-role-heading">Operations Lead</h2></section></body></html>'

    sel_v1 = make_selector(v1_html, url="https://adaptive-test.example.id", adaptive=True, storage_file=storage_db)
    saved = sel_v1.css(".old-title", auto_save=True)
    assert len(saved) == 1

    sel_v2 = make_selector(v2_html, url="https://adaptive-test.example.id", adaptive=True, storage_file=storage_db)
    relocated = sel_v2.css(".old-title", adaptive=True)
    assert len(relocated) == 1
    assert relocated[0].css("::text").get("").strip() == "Operations Lead"


def test_extract_wwr_rss_and_workday_json() -> None:
    rss_xml = (FIXTURES / "wwr_sample.xml").read_text(encoding="utf-8")
    wwr_jobs = extract_wwr_rss(rss_xml)
    assert len(wwr_jobs) == 1
    assert wwr_jobs[0].company == "Linear"
    assert wwr_jobs[0].title == "Staff Backend Engineer"
    assert wwr_jobs[0].workplace_type == "Remote"
    assert wwr_jobs[0].posted_at == "2026-12-10"

    wd_json = json.loads((FIXTURES / "workday_sample.json").read_text(encoding="utf-8"))
    tenant = WorkdayTenant(
        slug="goto",
        company="GoTo Group",
        host="goto.wd5.myworkdayjobs.com",
        site="GoTo",
        country_code="ID",
    )
    wd_jobs = parse_workday_payload(wd_json, tenant)
    assert len(wd_jobs) == 2
    assert wd_jobs[0].company == "GoTo Group"
    assert wd_jobs[0].country_code == "ID"
    assert wd_jobs[0].posted_at == "2026-12-10"
    assert wd_jobs[1].posted_at is None


async def test_kalibrr_search_api_pagination_uses_company_info_and_qualifications() -> None:
    page1_jobs = [
        {
            "id": 1000 + i,
            "name": f"Software Engineer {i}",
            "company_name": "PT Teknologi Nusantara",
            "company_info": {"code": "tekno-nusantara"},
            "slug": f"software-engineer-{i}",
            "activation_date": "2026-12-10T08:00:00+00:00",
            "description": "<p>Build scalable payment APIs.</p>",
            "qualifications": "<ul><li>Minimal 3 tahun pengalaman Go</li></ul>",
            "tenure": "Full time",
            "is_work_from_home": False,
            "is_hybrid": True,
            "base_salary": 15000000,
            "maximum_salary": 22000000,
            "salary_currency": "IDR",
            "salary_interval": "month",
            "google_location": {
                "address_components": {"city": "South Jakarta", "country": "Indonesia"}
            },
        }
        for i in range(50)
    ]
    page2_jobs = [
        {
            "id": 2001,
            "name": "Finance Analyst",
            "company_name": "PT Karya Mandiri",
            "company_info": {"code": "karya-mandiri"},
            "slug": "finance-analyst",
            "google_location": {"address_components": {"city": "Bandung", "country": "Indonesia"}},
        }
    ]
    calls: list[dict[str, str]] = []

    class _StubFetcher:
        async def get(self, url: str, params: dict[str, str] | None = None) -> FetchResult:
            calls.append(params or {})
            offset = (params or {}).get("offset")
            body = {"jobs": page1_jobs if offset == "0" else page2_jobs}
            return FetchResult(url=url, status_code=200, text=json.dumps(body))

    adapter = KalibrrAdapter(_StubFetcher())  # type: ignore[arg-type]
    items = await adapter.fetch(None)

    assert len(calls) == 2
    assert calls[0]["offset"] == "0" and calls[1]["offset"] == "50"
    assert len(items) == 51
    assert items[0].raw_url == "https://www.kalibrr.com/c/tekno-nusantara/jobs/1000/software-engineer-0"
    assert items[0].description is not None and "<h3>Qualifications</h3>" in items[0].description
    assert items[50].country_code == "ID"
    assert items[50].location == "Bandung, Indonesia"


def test_extract_dealls_jobs_and_kalibrr_expiry_filter() -> None:
    ref_now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    dealls_payload = {
        "props": {
            "pageProps": {
                "dehydratedState": {
                    "queries": [
                        {
                            "queryKey": ["/v1/explore-job/job"],
                            "state": {
                                "data": {
                                    "pages": [
                                        {
                                            "docs": [
                                                {
                                                    "id": "d-fresh",
                                                    "slug": "kasir-store",
                                                    "role": "Store Cashier",
                                                    "status": "active",
                                                    "workplaceType": "onSite",
                                                    "employmentTypes": ["fullTime"],
                                                    "publishedAt": "2026-12-14T09:00:00.000Z",
                                                    "salaryRange": {"start": 3200000, "end": 4000000},
                                                    "city": {"name": "Surabaya"},
                                                    "country": {"name": "Indonesia"},
                                                    "company": {
                                                        "name": "Kopi Kenangan UMKM",
                                                        "slug": "kopi-umkm",
                                                        "sector": "Food & Beverage",
                                                    },
                                                },
                                                {
                                                    "id": "d-stale",
                                                    "slug": "old-role",
                                                    "role": "Old Role",
                                                    "status": "active",
                                                    "publishedAt": "2026-10-01T09:00:00.000Z",
                                                    "company": {"name": "OldCo", "slug": "oldco"},
                                                },
                                            ]
                                        }
                                    ]
                                }
                            },
                        }
                    ]
                }
            }
        }
    }

    dealls_items = extract_dealls_jobs(dealls_payload, max_age_days=30, now=ref_now)
    assert len(dealls_items) == 1
    assert dealls_items[0].source_provider == "dealls"
    assert dealls_items[0].country_code == "ID"
    assert dealls_items[0].location == "Surabaya, Indonesia"
    assert dealls_items[0].salary_min == 3_200_000
    assert dealls_items[0].salary_max == 4_000_000
    assert dealls_items[0].salary_currency == "IDR"
    assert dealls_items[0].salary_period == "monthly"
    assert dealls_items[0].raw_url == "https://dealls.com/loker/kasir-store~kopi-umkm"

    expired_kalibrr = {
        "jobs": [
            {
                "id": 999,
                "name": "Expired Role",
                "company_name": "ExpiredCo",
                "activation_date": "2026-12-10T00:00:00Z",
                "application_end_date": "2026-12-12T00:00:00Z",
            }
        ]
    }
    assert extract_kalibrr_jobs(expired_kalibrr, max_age_days=30, now=ref_now) == []


async def test_dealls_adapter_uses_json_api_sorted_by_created_at_and_stops_on_stale() -> None:
    recent_date = datetime.now(timezone.utc).date().isoformat() + "T08:00:00.000Z"
    page1_docs = [
        {
            "id": f"d-api-{i}",
            "slug": f"staff-admin-{i}",
            "role": f"Staff Admin {i}",
            "status": "active",
            "workplaceType": "onSite",
            "employmentTypes": ["fullTime"],
            "publishedAt": recent_date,
            "salaryRange": {"start": 4500000, "end": 6000000},
            "city": {"name": "Bekasi"},
            "country": {"name": "Indonesia"},
            "company": {"name": "CV Berkah Bersama", "slug": "cv-berkah", "sector": "Retail"},
        }
        for i in range(50)
    ]
    page2_docs = [
        {
            "id": "d-api-stale",
            "slug": "stale-role",
            "role": "Stale Role",
            "status": "active",
            "publishedAt": "2020-01-01T00:00:00.000Z",
            "company": {"name": "Old Shop", "slug": "old-shop"},
        }
    ]
    calls: list[tuple[str, dict[str, str]]] = []

    class _StubFetcher:
        async def get(self, url: str, params: dict[str, str] | None = None) -> FetchResult:
            calls.append((url, params or {}))
            page = (params or {}).get("page")
            docs = page1_docs if page == "1" else page2_docs
            return FetchResult(url=url, status_code=200, text=json.dumps({"data": {"docs": docs}}))

    adapter = DeallsAdapter(_StubFetcher())  # type: ignore[arg-type]
    items = await adapter.fetch(None)

    assert len(calls) == 2
    assert calls[0][0] == "https://api.sejutacita.id/v1/explore-job/job"
    assert calls[0][1]["sortParam"] == "createdAt"
    assert calls[0][1]["sortBy"] == "desc"
    assert len(items) == 50
    assert items[0].country_code == "ID"
    assert items[0].salary_currency == "IDR"
    assert items[0].raw_url == "https://dealls.com/loker/staff-admin-0~cv-berkah"


def test_extract_glints_jobs_parses_umkm_location_salary_and_freshness() -> None:
    ref_now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    html = '<a href="/id/opportunities/jobs/kasir-toko/11111111-1111-1111-1111-111111111111?utm_referrer=explore">Kasir</a>'
    payload = {
        "props": {
            "pageProps": {
                "initialJobs": {
                    "jobsInPage": [
                        {
                            "id": "11111111-1111-1111-1111-111111111111",
                            "title": "Kasir Toko",
                            "workArrangementOption": "ONSITE",
                            "status": "OPEN",
                            "type": "FULL_TIME",
                            "createdAt": "2026-12-10T03:00:00Z",
                            "updatedAt": "2026-12-14T08:00:00Z",
                            "company": {
                                "name": "Toko Roti Maju",
                                "industry": {"name": "Food & Beverage"},
                            },
                            "country": {"code": "ID", "name": "Indonesia"},
                            "salaries": [
                                {
                                    "salaryMode": "MONTH",
                                    "minAmount": 3500000,
                                    "maxAmount": 4500000,
                                    "CurrencyCode": "IDR",
                                }
                            ],
                            "location": {
                                "level": 4,
                                "formattedName": "Cibinong",
                                "parents": [
                                    {
                                        "level": 3,
                                        "formattedName": "Kab. Bogor",
                                        "parents": [{"level": 2, "formattedName": "Jawa Barat"}],
                                    }
                                ],
                            },
                            "hierarchicalJobCategory": {"name": "Retail Operations"},
                        },
                        {
                            "id": "22222222-2222-2222-2222-222222222222",
                            "title": "Expired Stale",
                            "workArrangementOption": "REMOTE",
                            "status": "OPEN",
                            "updatedAt": "2026-10-01T00:00:00Z",
                            "company": {"name": "OldCo"},
                        },
                    ]
                }
            }
        }
    }

    jobs = extract_glints_jobs(payload, max_age_days=30, now=ref_now, html=html)
    assert len(jobs) == 1
    job = jobs[0]
    assert job.source_provider == "glints"
    assert job.company == "Toko Roti Maju"
    assert job.country_code == "ID"
    assert job.location == "Kab. Bogor, Jawa Barat, Indonesia"
    assert job.workplace_type == "On-Site"
    assert job.employment_type == "Full-time"
    assert job.salary_min == 3_500_000
    assert job.salary_max == 4_500_000
    assert job.salary_currency == "IDR"
    assert job.salary_period == "monthly"
    assert job.raw_url == "https://glints.com/id/opportunities/jobs/kasir-toko/11111111-1111-1111-1111-111111111111"
    assert job.tags == []


def test_extract_techinasia_jobs_parses_idr_salary_and_freshness() -> None:
    ref_now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    payload = {
        "data": [
            {
                "id": "tia-101",
                "status": "published",
                "title": "Backend Go Engineer",
                "company": {"name": "PT Dompet Kilat"},
                "city": {"name": "Jakarta"},
                "work_arrangement": "hybrid",
                "is_remote": False,
                "job_type": {"name": "Full-time"},
                "is_salary_visible": True,
                "salary_min": 18000000,
                "salary_max": 26000000,
                "currency": {"currency_code": "IDR"},
                "period": "MONTHLY",
                "published_at": "2026-12-14 04:10:00",
                "expires_at": "2027-01-10 00:00:00",
                "description": "<p>Build resilient Go APIs.</p>",
                "position": {"name": "Engineering"},
                "job_skills": [{"name": "Go"}, {"name": "PostgreSQL"}],
            },
            {
                "id": "tia-stale",
                "status": "published",
                "title": "Old Role",
                "company": {"name": "Old Startup"},
                "published_at": "2026-10-01 00:00:00",
            },
        ]
    }

    jobs = extract_techinasia_jobs(payload, max_age_days=30, now=ref_now)
    assert len(jobs) == 1
    job = jobs[0]
    assert job.source_provider == "techinasia"
    assert job.company == "PT Dompet Kilat"
    assert job.location == "Jakarta, Indonesia"
    assert job.workplace_type == "Hybrid"
    assert job.country_code == "ID"
    assert job.salary_min == 18_000_000
    assert job.salary_max == 26_000_000
    assert job.salary_currency == "IDR"
    assert job.salary_period == "monthly"
    assert job.raw_url == "https://www.techinasia.com/jobs/tia-101"
    assert job.tags == ["Engineering", "Go", "PostgreSQL"]


def test_extract_jobstreet_jobs_parses_redux_idr_salary_and_teaser() -> None:
    ref_now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    redux_payload = {
        "results": {
            "results": {
                "jobs": [
                    {
                        "id": "96477514",
                        "title": "Customer Service",
                        "companyName": "Dana Purna Investama",
                        "listingDate": "2026-12-15T03:01:17.000Z",
                        "salaryLabel": "Rp 3.500.000 – Rp 3.855.894 per month",
                        "locations": [{"label": "Banjarmasin, Kalimantan Selatan"}],
                        "workTypes": ["Full time"],
                        "workArrangements": {"data": [{"label": {"text": "Hybrid"}}]},
                        "teaser": "Melayani pelanggan dan menangani keluhan secara cepat.",
                        "bulletPoints": ["Minimal pengalaman CS 1 tahun"],
                        "classifications": [
                            {
                                "classification": {"description": "Customer Support"},
                                "subclassification": {"description": "Service Desk"},
                            }
                        ],
                    },
                    {
                        "id": "96497538",
                        "title": "Project Lead (Data Centre)",
                        "companyName": "Cushman & Wakefield",
                        "listingDate": "2026-12-15T04:00:00.000Z",
                        "salaryLabel": "Corporate perks, wellness & growth opportunities.",
                        "locations": [{"label": "Batam"}],
                    },
                    {
                        "id": "96000001",
                        "title": "Old Archive",
                        "companyName": "OldCo",
                        "listingDate": "2026-10-01T00:00:00.000Z",
                    },
                ]
            }
        }
    }
    html = (
        "<script>window.SEEK_REDUX_DATA = "
        + json.dumps(redux_payload)
        + ';window.SEEK_CONFIG = undefined;</script>'
    )

    jobs = extract_jobstreet_jobs(html, max_age_days=30, now=ref_now)
    assert len(jobs) == 2
    job = jobs[0]
    assert job.source_provider == "jobstreet"
    assert job.external_id == "96477514"
    assert job.location == "Banjarmasin, Kalimantan Selatan, Indonesia"
    assert job.workplace_type == "Hybrid"
    assert job.salary_min == 3_500_000
    assert job.salary_max == 3_855_894
    assert job.salary_currency == "IDR"
    assert job.salary_period == "monthly"
    assert "Melayani pelanggan" in (job.description or "")
    assert job.requirements == ["Minimal pengalaman CS 1 tahun"]
    assert job.raw_url == "https://id.jobstreet.com/id/job/96477514"
    assert jobs[1].salary == ""
    assert jobs[1].salary_min is None


def test_extract_karirhub_jobs_parses_rsc_payload_and_expiry() -> None:
    ref_now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    future_exp = int(ref_now.timestamp()) + 86_400 * 30
    past_exp = int(ref_now.timestamp()) - 3600
    rsc_rows = [
        {
            "id": "kh-1",
            "employerId": "emp-1",
            "title": "Barista UMKM",
            "companyName": "Calf On The Road",
            "cityName": "KOTA SURABAYA",
            "industryName": "Food & Beverage",
            "jobFunctionName": "Hospitality",
            "jobTypeName": "Full time",
            "showSalary": True,
            "minSalaryAmount": 3200000,
            "maxSalaryAmount": 4200000,
            "minSalaryCurrency": "IDR",
            "createdAt": "2026-12-15 10:42:28",
            "expiresAt": future_exp,
            "canceled": False,
            "skills": ["Espresso", "Service"],
        },
        {
            "id": "kh-expired",
            "employerId": "emp-2",
            "title": "Expired Role",
            "companyName": "OldUMKM",
            "createdAt": "2026-12-10 08:00:00",
            "expiresAt": past_exp,
            "canceled": False,
        },
    ]
    inner_payload = json.dumps({"jobs": rsc_rows})
    escaped_push = json.dumps(inner_payload)[1:-1]
    html = f'<script>self.__next_f.push([1,"{escaped_push}"])</script>'

    jobs = extract_karirhub_jobs(html, max_age_days=30, now=ref_now)
    assert len(jobs) == 1
    job = jobs[0]
    assert job.source_provider == "karirhub"
    assert job.company == "Calf On The Road"
    assert job.location == "Kota Surabaya, Indonesia"
    assert job.country_code == "ID"
    assert job.salary_min == 3_200_000
    assert job.salary_max == 4_200_000
    assert job.salary_currency == "IDR"
    assert job.salary_period == "monthly"
    assert job.raw_url == "https://karirhub.kemnaker.go.id/lowongan-dalam-negeri/lowongan/kh-1"


def test_extract_detail_description_for_glints_jsonld_and_jobstreet_html() -> None:
    glints_html = """
    <html><head>
    <script type="application/ld+json">
    {
      "@context": "https://schema.org",
      "@type": "JobPosting",
      "title": "Admin Gudang",
      "hiringOrganization": {"name": "CV Jaya Abadi"},
      "description": "<p>Mengelola stok masuk dan keluar gudang harian.</p><ul><li>Pengalaman admin logistik minimal 1 tahun.</li></ul>"
    }
    </script></head><body></body></html>
    """
    g_desc, _ = extract_detail_description(
        "glints", glints_html, "https://glints.com/id/opportunities/jobs/admin/123"
    )
    assert g_desc is not None and "Mengelola stok" in g_desc

    jobstreet_html = """
    <html><body>
      <div data-automation="jobAdDetails">
        <p>Mengelola pembukuan harian dan rekonsiliasi bank perusahaan.</p>
        <ul><li>Minimal D3/S1 Akuntansi dengan pengalaman pajak 2 tahun.</li></ul>
      </div>
    </body></html>
    """
    js_desc, _ = extract_detail_description(
        "jobstreet", jobstreet_html, "https://id.jobstreet.com/id/job/96477514"
    )
    assert js_desc is not None and "Mengelola pembukuan" in js_desc


async def test_hydrate_batch_classifies_permanent_and_transient_failures() -> None:
    candidates = [
        UnhydratedVacancy(id=1, source_provider="karirhub", external_id="k1", raw_url="https://boss.id/job/1"),
        UnhydratedVacancy(id=2, source_provider="dealls", external_id="d1", raw_url="https://dealls.com/loker/missing"),
        UnhydratedVacancy(id=3, source_provider="glints", external_id="g1", raw_url="https://glints.com/job/temp-503"),
        UnhydratedVacancy(id=4, source_provider="glints", external_id="g2", raw_url="https://glints.com/job/ok"),
    ]

    class _StubFetcher:
        async def get(self, url: str, params=None) -> FetchResult:
            if "boss.id" in url:
                raise BlockedSourceError("boss.id", 403, "HTTP 403 rate-limit or access denied")
            if "missing" in url:
                return FetchResult(url=url, status_code=404, text="Not found")
            if "temp-503" in url:
                return FetchResult(url=url, status_code=503, text="Service unavailable")
            html = """
            <script type="application/ld+json">
            {"@context":"https://schema.org","@type":"JobPosting","title":"Cashier","hiringOrganization":{"name":"Toko"},"description":"<p>Handle daily store checkout and cash reconciliation cleanly.</p>"}
            </script>
            """
            return FetchResult(url=url, status_code=200, text=html)

    class _StubClient:
        def __init__(self) -> None:
            self.pushed_updates = []
            self.pushed_failures = []

        async def fetch_unhydrated(self, limit: int = 50):
            return candidates[:limit]

        async def push_hydrations(self, updates, failures=()):
            self.pushed_updates = list(updates)
            self.pushed_failures = list(failures)
            return len(self.pushed_updates)

    client = _StubClient()
    checked, hydrated, errors = await hydrate_batch(_StubFetcher(), client, limit=10)  # type: ignore[arg-type]

    assert checked == 4
    assert hydrated == 1
    assert errors == 3
    assert [u.id for u in client.pushed_updates] == [4]
    failure_map = {f.id: f.permanent for f in client.pushed_failures}
    assert failure_map == {1: False, 2: True, 3: False}


def test_scraper_tag_hygiene_query_filtering_and_nextdata_hydration() -> None:
    from jobhub_scraper.adapters.jobstreet import _build_search_url

    assert _build_search_url("Software Engineer, Fullstack Developer") == "https://id.jobstreet.com/id/software-engineer-jobs"

    glints_data = {
        "props": {
            "pageProps": {
                "initialJobs": {
                    "jobsInPage": [
                        {
                            "id": "g-99",
                            "status": "OPEN",
                            "title": "Maintenance Bangunan (Daily Worker)",
                            "company": {"name": "PT Test", "industry": {"name": "IT"}},
                            "hierarchicalJobCategory": {"name": "Maintenance Engineer"},
                            "skills": [{"skill": {"name": "Plumbing"}}],
                            "updatedAt": datetime.now(timezone.utc).isoformat(),
                        }
                    ]
                }
            }
        }
    }
    glints_jobs = extract_glints_jobs(glints_data)
    assert len(glints_jobs) == 1
    assert glints_jobs[0].tags == ["Plumbing"]

    ref_now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    future_exp = int(ref_now.timestamp()) + 86_400 * 30
    rsc_rows = [
        {
            "id": "kh-swe",
            "employerId": "e1",
            "title": "Backend Engineer",
            "companyName": "TechCo",
            "industryName": "Construction",
            "workplaceType": "Remote",
            "createdAt": "2026-12-15 10:00:00",
            "expiresAt": future_exp,
            "skills": ["Go", "PostgreSQL"],
        },
        {
            "id": "kh-satpam",
            "employerId": "e2",
            "title": "Satpam",
            "companyName": "GuardCo",
            "industryName": "IT",
            "createdAt": "2026-12-15 10:00:00",
            "expiresAt": future_exp,
        },
    ]
    escaped = json.dumps(json.dumps({"jobs": rsc_rows}))[1:-1]
    kh_html = f'<script>self.__next_f.push([1,"{escaped}"])</script>'
    kh_filtered = extract_karirhub_jobs(kh_html, max_age_days=30, now=ref_now, query="backend engineer")
    assert len(kh_filtered) == 1
    assert kh_filtered[0].external_id == "kh-swe"
    assert kh_filtered[0].workplace_type == "Remote"
    assert kh_filtered[0].tags == ["Go", "PostgreSQL"]

    dealls_html = (
        '<script id="__NEXT_DATA__" type="application/json">'
        + json.dumps({
            "props": {
                "pageProps": {
                    "job": {
                        "description": "Build and scale distributed backend APIs with Go, PostgreSQL, and clean automated testing across microservices."
                    }
                }
            }
        })
        + "</script>"
    )
    d_desc, _ = extract_detail_description("dealls", dealls_html, "https://dealls.com/loker/swe")
    assert d_desc is not None and "distributed backend APIs" in d_desc


def test_hydrator_scoped_lookup_rsc_jobstreet_redux_and_karirhub_raw_url() -> None:
    # 1. Karirhub keeps its own detail URL instead of overwriting with external platformLink.
    ref_now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    future_exp = int(ref_now.timestamp()) + 86_400 * 30
    rsc_rows = [
        {
            "id": "kh-ext-1",
            "employerId": "e1",
            "title": "Store Supervisor",
            "companyName": "Kopi Nusantara",
            "platformLink": "https://external-blocked.example/jobs/999",
            "createdAt": "2026-12-15 10:00:00",
            "expiresAt": future_exp,
        }
    ]
    kh_list_html = f'<script>self.__next_f.push([1,"{json.dumps(json.dumps({"jobs": rsc_rows}))[1:-1]}"])</script>'
    kh_items = extract_karirhub_jobs(kh_list_html, max_age_days=30, now=ref_now)
    assert kh_items[0].raw_url == "https://karirhub.kemnaker.go.id/lowongan-dalam-negeri/lowongan/kh-ext-1"

    # 2. Karirhub detail RSC extraction matches the target job id.
    detail_rsc = json.dumps(
        {
            "id": "kh-ext-1",
            "employerId": "e1",
            "description": "Mengelola operasional toko harian, jadwal barista, serta laporan kas bulanan.",
        }
    )
    kh_detail_html = f'<script>self.__next_f.push([1,"{json.dumps(detail_rsc)[1:-1]}"])</script>'
    kh_desc, _ = extract_detail_description("karirhub", kh_detail_html, kh_items[0].raw_url, external_id="kh-ext-1")
    assert kh_desc is not None and "operasional toko harian" in kh_desc

    # 3. Scoped __NEXT_DATA__ ignores company/seo/similarJobs descriptions.
    scoped_next = (
        '<script id="__NEXT_DATA__" type="application/json">'
        + json.dumps(
            {
                "props": {
                    "pageProps": {
                        "seo": {"description": "SEO meta description that should never be picked as the job description."},
                        "company": {"description": "Company boilerplate overview that should never be picked as the job body."},
                        "similarJobs": [{"description": "Unrelated similar job description that must be ignored completely."}],
                        "job": {
                            "id": "real-job-7",
                            "description": "Design and maintain PostgreSQL schemas and scalable Go backend services.",
                        },
                    }
                }
            }
        )
        + "</script>"
    )
    g_desc, _ = extract_detail_description("glints", scoped_next, "https://glints.com/id/job/real-job-7", external_id="real-job-7")
    assert g_desc is not None and "PostgreSQL schemas" in g_desc

    # 4. JobStreet SEEK_REDUX_DATA fallback works when CSS selector is absent.
    redux_detail = {
        "jobdetails": {
            "result": {
                "job": {
                    "content": "<p>Menangani pembukuan bulanan, pajak PPh 21, dan rekonsiliasi bank.</p>"
                }
            }
        }
    }
    js_html = f"<script>window.SEEK_REDUX_DATA = {json.dumps(redux_detail)};</script>"
    js_desc, _ = extract_detail_description("jobstreet", js_html, "https://id.jobstreet.com/id/job/123")
    assert js_desc is not None and "rekonsiliasi bank" in js_desc


def test_hydrator_workday_cxs_json_and_circuit_breaker_is_transient() -> None:
    from jobhub_scraper.hydrator import _plain_length, _workday_cxs_url

    assert (
        _workday_cxs_url("https://unilever.wd3.myworkdayjobs.com/en-US/Unilever_Experienced_Professionals/job/Jakarta/Analyst_R-123")
        == "https://unilever.wd3.myworkdayjobs.com/wday/cxs/unilever/Unilever_Experienced_Professionals/job/Jakarta/Analyst_R-123"
    )
    cxs_json = json.dumps(
        {
            "jobPostingInfo": {
                "jobDescription": "<p>Own demand planning and supply analytics across Indonesia markets.</p>"
            }
        }
    )
    wd_desc, _ = extract_detail_description("workday", cxs_json, "https://unilever.wd3.myworkdayjobs.com/wday/cxs/unilever/Site/job/1")
    assert wd_desc is not None and "demand planning" in wd_desc

    # _plain_length strips script/style and unescapes entities.
    assert _plain_length("<style>.x{color:red;}</style><script>var a=1234567890;</script><p>Hi&nbsp;!</p>") == 4


async def test_hydrate_batch_treats_circuit_breaker_as_transient_and_uses_workday_cxs() -> None:
    seen_urls: list[str] = []
    candidates = [
        UnhydratedVacancy(id=10, source_provider="glints", external_id="g10", raw_url="https://glints.com/job/10"),
        UnhydratedVacancy(
            id=11,
            source_provider="workday",
            external_id="unilever:/job/11",
            raw_url="https://unilever.wd3.myworkdayjobs.com/en-US/Unilever_Experienced_Professionals/job/Jakarta/Role_11",
        ),
    ]

    class _StubFetcher:
        async def get(self, url: str, params=None) -> FetchResult:
            seen_urls.append(url)
            if "glints.com" in url:
                raise BlockedSourceError("glints.com", 429, "circuit breaker open")
            return FetchResult(
                url=url,
                status_code=200,
                text=json.dumps({"jobPostingInfo": {"jobDescription": "<p>Lead end-to-end brand analytics and media optimization.</p>"}}),
            )

    class _StubClient:
        def __init__(self) -> None:
            self.pushed_updates = []
            self.pushed_failures = []

        async def fetch_unhydrated(self, limit: int = 50):
            return candidates[:limit]

        async def push_hydrations(self, updates, failures=()):
            self.pushed_updates = list(updates)
            self.pushed_failures = list(failures)
            return len(self.pushed_updates)

    client = _StubClient()
    checked, hydrated, errors = await hydrate_batch(_StubFetcher(), client, limit=10)  # type: ignore[arg-type]
    assert checked == 2
    assert hydrated == 1
    assert errors == 1
    assert [u.id for u in client.pushed_updates] == [11]
    assert [(f.id, f.permanent) for f in client.pushed_failures] == [(10, False)]
    assert any("/wday/cxs/unilever/" in u for u in seen_urls)


def test_jsonld_handles_escaped_html_requirements_multi_location_and_emp_type() -> None:
    html = """
    <script type="application/ld+json">
    {
      "@context": "https://schema.org",
      "@type": "JobPosting",
      "title": "Staff Go Engineer",
      "hiringOrganization": {"name": "ScaleID"},
      "employmentType": ["FULL_TIME"],
      "jobLocationType": "TELECOMMUTE",
      "applicantLocationRequirements": [{"@type": "Country", "name": "ID"}],
      "description": "&lt;p&gt;Build distributed services.&lt;/p&gt;",
      "qualifications": ["5+ years Go", "PostgreSQL internals"],
      "skills": "Docker, Kubernetes",
      "baseSalary": {"currency": "USD", "value": 95000}
    }
    </script>
    """
    jobs = extract_job_postings_from_html(html, "https://scale.id/jobs/go", "career_page")
    assert len(jobs) == 1
    job = jobs[0]
    assert job.employment_type == "Full-time"
    assert job.workplace_type == "Remote"
    assert job.country_code == "ID"
    assert job.description == "<p>Build distributed services.</p>"
    assert "5+ years Go" in job.requirements
    assert "Docker, Kubernetes" in job.requirements
    assert job.salary_min == 95000
    assert job.salary_currency == "USD"
