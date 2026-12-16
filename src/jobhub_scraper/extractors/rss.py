from __future__ import annotations

import email.utils
import xml.etree.ElementTree as ET

from ..models import NormalizedVacancy


def extract_wwr_rss(xml_text: str) -> list[NormalizedVacancy]:
    """Parse We Work Remotely RSS feeds into normalized remote vacancies."""
    if not xml_text or not xml_text.strip():
        return []

    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []

    out: list[NormalizedVacancy] = []
    for item in root.findall("./channel/item"):
        raw_title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        guid = (item.findtext("guid") or link).strip()
        description = (item.findtext("description") or "").strip() or None
        region = (item.findtext("region") or "Worldwide").strip() or "Worldwide"
        category = (item.findtext("category") or "").strip()
        pub_date = _parse_rss_date(item.findtext("pubDate") or "")

        company, role_title = _split_wwr_title(raw_title)
        if not role_title or not guid:
            continue

        out.append(
            NormalizedVacancy(
                title=role_title,
                company=company,
                location=region,
                workplace_type="Remote",
                category=category,
                description=description,
                posted_at=pub_date,
                source_provider="wwr",
                external_id=guid,
                raw_url=link or None,
            )
        )
    return out


def _split_wwr_title(raw_title: str) -> tuple[str, str]:
    if ":" in raw_title:
        company, title = raw_title.split(":", 1)
        return company.strip() or "Remote Company", title.strip()
    return "Remote Company", raw_title.strip()


def _parse_rss_date(raw: str) -> str | None:
    trimmed = raw.strip()
    if not trimmed:
        return None
    try:
        dt = email.utils.parsedate_to_datetime(trimmed)
        return dt.strftime("%Y-%m-%d")
    except (TypeError, ValueError):
        return None
