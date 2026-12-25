import asyncio
import html
import json
import re
import unicodedata
from collections.abc import AsyncIterator, Awaitable, Collection
from contextlib import asynccontextmanager
from html.parser import HTMLParser
from typing import Literal, NamedTuple
from urllib.parse import parse_qs, urljoin, urlsplit
from weakref import WeakKeyDictionary

import httpx
from bs4 import BeautifulSoup

ENGINEERING = re.compile(r"engineer|developer|エンジニア|開発", re.IGNORECASE)


def is_engineering(title: str) -> bool:
    return bool(ENGINEERING.search(title))


class TextOnly(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag in {"br", "p", "div", "li", "tr"}:
            self.parts.append("\n")


def html_to_text(fragment: str) -> str:
    parser = TextOnly()
    parser.feed(fragment)
    lines = (line.strip() for line in "".join(parser.parts).splitlines())
    return "\n".join(line for line in lines if line)


def page_text(soup: BeautifulSoup) -> str:
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    return soup.get_text("\n", strip=True)


def job_posting_ld(soup: BeautifulSoup) -> dict:
    for block in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(block.get_text())
        except json.JSONDecodeError:
            continue
        nodes = data.get("@graph", [data]) if isinstance(data, dict) else data
        for node in nodes:
            if isinstance(node, dict) and node.get("@type") == "JobPosting":
                return node
    return {}


def hiring_organization_name(posting: dict) -> str | None:
    organization = posting.get("hiringOrganization")
    name = organization.get("name") if isinstance(organization, dict) else None
    if not isinstance(name, str):
        return None
    return name.strip() or None


def job_location(posting: dict) -> str:
    places = posting.get("jobLocation") or []
    if isinstance(places, dict):
        places = [places]
    for place in places:
        address = place.get("address") if isinstance(place, dict) else None
        if isinstance(address, dict):
            location = address.get("addressLocality") or address.get("addressCountry")
            if location:
                return location
    return ""


def lever_text(raw: dict) -> str:
    parts = [raw["descriptionPlain"]]
    for section in raw.get("lists", []):
        parts.append(section.get("text", ""))
        parts.append(html_to_text(section.get("content", "")))
    parts.append(raw.get("additionalPlain", ""))
    return "\n\n".join(part for part in parts if part)


GREENHOUSE_BOARD = "https://boards-api.greenhouse.io/v1/boards/{token}/jobs"
GREENHOUSE_JOB = "https://boards-api.greenhouse.io/v1/boards/{token}/jobs/{job_id}"
LEVER_BOARD = "https://api.lever.co/v0/postings/{token}?mode=json"
GREENHOUSE_BOARD_INFO = "https://boards-api.greenhouse.io/v1/boards/{token}"
LEVER_BOARD_PAGE = "https://jobs.lever.co/{token}"
GREENHOUSE_BOARD_PAGE = "https://job-boards.greenhouse.io/{token}"
ASHBY_BOARD = "https://api.ashbyhq.com/posting-api/job-board/{token}"
ASHBY_GRAPHQL = "https://jobs.ashbyhq.com/api/non-user-graphql?op=ApiOrganizationFromHostedJobsPageName"
ASHBY_ORGANIZATION_QUERY = """
query ApiOrganizationFromHostedJobsPageName(
  $organizationHostedJobsPageName: String!, $searchContext: OrganizationSearchContext
) {
  organization: organizationFromHostedJobsPageName(
    organizationHostedJobsPageName: $organizationHostedJobsPageName,
    searchContext: $searchContext
  ) { name theme { logoSquareImageUrl } }
}
"""
HRMOS_BOARD = "https://hrmos.co/pages/{token}/jobs"
HRMOS_JOB = "https://hrmos.co/pages/{token}/jobs/{job_id}"


def from_greenhouse(raw: dict, token: str) -> dict:
    return {
        "source": "greenhouse",
        "token": token,
        "id": str(raw["id"]),
        "title": raw["title"],
        "url": raw["absolute_url"],
        "posted_at": raw["updated_at"],
        "location": raw["location"]["name"],
        "company_name": None,
        "description": None,
        "headline": None,
    }


def from_lever(raw: dict, token: str) -> dict:
    return {
        "source": "lever",
        "token": token,
        "id": raw["id"],
        "title": raw["text"],
        "url": raw["hostedUrl"],
        "posted_at": raw["createdAt"],
        "location": raw["categories"]["location"],
        "company_name": None,
        "description": lever_text(raw),
        "headline": None,
    }


def from_ashby(raw: dict, token: str) -> dict:
    locations = [raw["location"], *(secondary["location"] for secondary in raw["secondaryLocations"])]
    return {
        "source": "ashby",
        "token": token,
        "id": raw["id"],
        "title": raw["title"],
        "url": raw["jobUrl"],
        "posted_at": raw["publishedAt"],
        "location": " / ".join(locations),
        "company_name": None,
        "description": raw["descriptionPlain"],
        "headline": None,
    }


def hrmos_location(posting: dict) -> str:
    places = posting.get("jobLocation") or []
    if isinstance(places, dict):
        places = [places]
    locations = []
    for place in places:
        address = place.get("address") if isinstance(place, dict) else None
        if isinstance(address, dict):
            parts = [address.get("addressRegion"), address.get("addressLocality")]
            locations.append(" ".join(part.strip() for part in parts if isinstance(part, str) and part.strip()))
    return " / ".join(dict.fromkeys(location for location in locations if location))


def from_hrmos(page: str, token: str, job_id: str, headline: str) -> dict:
    posting = job_posting_ld(BeautifulSoup(page, "html.parser"))
    description = posting.get("description")
    return {
        "source": "hrmos",
        "token": token,
        "id": job_id,
        "title": posting.get("title"),
        "url": HRMOS_JOB.format(token=token, job_id=job_id),
        "posted_at": posting.get("datePosted"),
        "location": hrmos_location(posting),
        "company_name": None,
        "description": html_to_text(description) if isinstance(description, str) else "",
        "headline": headline,
    }


def says_more_than(text: str, names: list[str]) -> bool:
    rest = text.casefold()
    # Longest first, so "SRE" doesn't leave "@ Acme" behind from "SRE @ Acme".
    for name in sorted(names, key=len, reverse=True):
        rest = rest.replace(name.casefold(), "")
    return bool(re.search(r"\w", rest))


def from_url(page: str, url: str) -> dict:
    soup = BeautifulSoup(page, "html.parser")
    posting = job_posting_ld(soup)
    heading = soup.h1 or soup.title
    title = posting.get("title") or (heading.get_text(strip=True) if heading else "")
    company_name = hiring_organization_name(posting)
    shown = [tag.get_text(strip=True) for tag in (soup.title, soup.h1) if tag]
    names = [name for name in (title, company_name, *shown) if name]
    ld_description = posting.get("description")
    # Script-rendered pages show only their title, while some sites' JSON-LD holds only a teaser.
    candidates = [page_text(soup), html_to_text(ld_description) if isinstance(ld_description, str) else ""]
    description = max(candidates, key=lambda text: (says_more_than(text, names), len(text)))
    if not says_more_than(description, names):
        raise ValueError(f"{url} has no posting text beyond its title")
    return {
        "source": "url",
        "token": urlsplit(url).netloc,
        "id": url,
        "title": title,
        "url": url,
        "posted_at": posting.get("datePosted"),
        "location": job_location(posting),
        "company_name": company_name,
        "description": description,
        "headline": None,
    }


async def get_json(client: httpx.AsyncClient, url: str) -> dict | list:
    # Streamed, because a response that has read its body keeps it until a garbage collection.
    async with client.stream("GET", url) as response:
        response.raise_for_status()
        body = b"".join([chunk async for chunk in response.aiter_bytes()])
    return json.loads(body)


class Pace:
    """Spaces the requests to one ATS and caps how many are out at once, across everything one client fetches."""

    def __init__(self, per_minute: int, concurrency: int) -> None:
        self.interval = 60 / per_minute
        self.concurrency = concurrency
        self.next_turn: WeakKeyDictionary[httpx.AsyncClient, float] = WeakKeyDictionary()
        self.limits: WeakKeyDictionary[httpx.AsyncClient, asyncio.Semaphore] = WeakKeyDictionary()

    async def turn(self, client: httpx.AsyncClient) -> None:
        now = asyncio.get_running_loop().time()
        turn = max(now, self.next_turn.get(client, now))
        self.next_turn[client] = turn + self.interval
        await asyncio.sleep(turn - now)

    @asynccontextmanager
    async def slot(self, client: httpx.AsyncClient) -> AsyncIterator[None]:
        limit = self.limits.setdefault(client, asyncio.Semaphore(self.concurrency))
        # The turn comes after the slot, so requests can't pile up past their turns and leave in a burst.
        async with limit:
            await self.turn(client)
            yield


# Greenhouse answers 429 past 500 requests a minute from one address, so kansei sends 480.
GREENHOUSE = Pace(per_minute=480, concurrency=20)
# jobs.ashbyhq.com answers 429 past about 100 requests a minute; api.ashbyhq.com took 4,900 in one run.
# At 15 at once, even a run where every request times out keeps this pace.
ASHBY_PAGES = Pace(per_minute=90, concurrency=15)


async def greenhouse_get(client: httpx.AsyncClient, url: str) -> httpx.Response:
    async with GREENHOUSE.slot(client):
        response = await client.get(url)
    response.raise_for_status()
    return response


async def greenhouse_json(client: httpx.AsyncClient, url: str) -> dict:
    async with GREENHOUSE.slot(client):
        return await get_json(client, url)


async def fetch_posting(client: httpx.AsyncClient, token: str, job_id: str) -> str:
    posting = await greenhouse_json(client, GREENHOUSE_JOB.format(token=token, job_id=job_id))
    return html_to_text(html.unescape(posting["content"]))


async def fetch_greenhouse(client: httpx.AsyncClient, token: str) -> list[dict]:
    board = await greenhouse_json(client, GREENHOUSE_BOARD.format(token=token))
    return [from_greenhouse(raw, token) for raw in board["jobs"]]


async def fetch_lever(client: httpx.AsyncClient, token: str) -> list[dict]:
    return [from_lever(raw, token) for raw in await get_json(client, LEVER_BOARD.format(token=token))]


async def fetch_ashby(client: httpx.AsyncClient, token: str) -> list[dict]:
    board = await get_json(client, ASHBY_BOARD.format(token=token))
    return [from_ashby(raw, token) for raw in board["jobs"]]


HRMOS_CONCURRENCY = 4
# Keyed by client so every board fetched through one client shares the cap.
HRMOS_LIMITS: WeakKeyDictionary[httpx.AsyncClient, asyncio.Semaphore] = WeakKeyDictionary()


async def hrmos_get(client: httpx.AsyncClient, url: str) -> str:
    limit = HRMOS_LIMITS.setdefault(client, asyncio.Semaphore(HRMOS_CONCURRENCY))
    async with limit:
        response = await client.get(url)
    response.raise_for_status()
    return response.text


def hrmos_headlines(soup: BeautifulSoup, token: str) -> dict[str, str]:
    job_path = re.compile(rf"/pages/{re.escape(token)}/jobs/([^/]+)/?")
    headlines = {}
    for link in soup.find_all("a", href=True):
        match = job_path.fullmatch(urlsplit(link["href"]).path)
        if match and link.h2:
            headlines[match[1]] = link.h2.get_text(" ", strip=True)
    return headlines


def links_to_page(soup: BeautifulSoup, page: int) -> bool:
    return any(
        parse_qs(urlsplit(link["href"]).query).get("page") == [str(page)]
        for link in soup.find_all("a", href=True)
    )


class HrmosListing(NamedTuple):
    engineering_headlines: dict[str, str]
    pages: int


async def fetch_hrmos_listing(client: httpx.AsyncClient, token: str) -> HrmosListing:
    first_page = HRMOS_BOARD.format(token=token)
    url: str | None = first_page
    headlines: dict[str, str] = {}
    page_number = 1
    while url is not None:
        listing = BeautifulSoup(await hrmos_get(client, url), "html.parser")
        headlines |= hrmos_headlines(listing, token)
        page_number += 1
        url = f"{first_page}?page={page_number}" if links_to_page(listing, page_number) else None
        # The next page can wait minutes behind other boards, and a parsed page takes megabytes.
        del listing
    engineering = {job_id: headline for job_id, headline in headlines.items() if is_engineering(headline)}
    return HrmosListing(engineering, page_number - 1)


async def fetch_hrmos(client: httpx.AsyncClient, token: str) -> list[dict]:
    listing = await fetch_hrmos_listing(client, token)
    return list(await asyncio.gather(
        *(fetch_hrmos_job(client, token, job_id, headline) for job_id, headline in listing.engineering_headlines.items())
    ))


async def fetch_hrmos_job(client: httpx.AsyncClient, token: str, job_id: str, headline: str) -> dict:
    try:
        job_page = await hrmos_get(client, HRMOS_JOB.format(token=token, job_id=job_id))
    except httpx.HTTPError:
        # No page means no title, so validation counts the job invalid instead of failing the board.
        job_page = ""
    return from_hrmos(job_page, token, job_id, headline)


async def fetch_url(client: httpx.AsyncClient, url: str) -> dict:
    response = await client.get(url, follow_redirects=True)
    response.raise_for_status()
    content_type = response.headers.get("content-type", "")
    if response.url.path != httpx.URL(url).path:
        raise ValueError(f"{url} redirected to {response.url}")
    if "text/html" not in content_type:
        raise ValueError(f"{url} returned {content_type or 'no content type'}, not HTML")
    return from_url(response.text, url)


async def greenhouse_name(client: httpx.AsyncClient, token: str) -> str:
    response = await greenhouse_get(client, GREENHOUSE_BOARD_INFO.format(token=token))
    board = response.json()
    name = board.get("name") if isinstance(board, dict) else None
    return name if isinstance(name, str) else ""


async def lever_name(client: httpx.AsyncClient, token: str) -> str:
    response = await client.get(LEVER_BOARD_PAGE.format(token=token))
    response.raise_for_status()
    title = BeautifulSoup(response.text, "html.parser").title
    return title.get_text() if title else ""


class GraphQLError(ValueError):
    pass


async def ashby_organization(client: httpx.AsyncClient, token: str) -> dict:
    async with ASHBY_PAGES.slot(client):
        response = await client.post(ASHBY_GRAPHQL, json={
            "operationName": "ApiOrganizationFromHostedJobsPageName",
            # "JobBoard", which the hosted page sends, finds nothing for some boards the posting API still answers.
            "variables": {"organizationHostedJobsPageName": token, "searchContext": None},
            "query": ASHBY_ORGANIZATION_QUERY,
        })
    response.raise_for_status()
    body = response.json()
    if isinstance(body, dict) and body.get("errors"):
        raise GraphQLError(body["errors"])
    data = body.get("data") if isinstance(body, dict) else None
    organization = data.get("organization") if isinstance(data, dict) else None
    return organization if isinstance(organization, dict) else {}


def ashby_name(organization: dict) -> str:
    name = organization.get("name")
    return name if isinstance(name, str) else ""


async def hrmos_name(client: httpx.AsyncClient, token: str) -> str:
    heading = BeautifulSoup(await hrmos_get(client, HRMOS_BOARD.format(token=token)), "html.parser").h1
    return re.sub(r"(すべての)?求人一覧$", "", heading.get_text(strip=True)) if heading else ""


def image_url(page: httpx.Response, src: str | None) -> str:
    return urljoin(str(page.url), src.strip()) if src and src.strip() else ""


async def greenhouse_logo(client: httpx.AsyncClient, token: str) -> str:
    response = await greenhouse_get(client, GREENHOUSE_BOARD_PAGE.format(token=token))
    images = BeautifulSoup(response.text, "html.parser").find_all("img", alt=True)
    logo = next((image for image in images if image["alt"].strip().lower().endswith("logo")), None)
    return image_url(response, logo.get("src") if logo else None)


async def lever_logo(client: httpx.AsyncClient, token: str) -> str:
    response = await client.get(LEVER_BOARD_PAGE.format(token=token))
    response.raise_for_status()
    logo = BeautifulSoup(response.text, "html.parser").select_one(".main-header-logo img")
    return image_url(response, logo.get("src") if logo else None)


def ashby_logo(organization: dict) -> str:
    theme = organization.get("theme")
    logo = theme.get("logoSquareImageUrl") if isinstance(theme, dict) else None
    return logo if isinstance(logo, str) else ""


async def hrmos_logo(client: httpx.AsyncClient, token: str) -> str:
    page = BeautifulSoup(await hrmos_get(client, HRMOS_BOARD.format(token=token)), "html.parser")
    image = page.find("meta", property="og:image")
    return image.get("content", "") if image else ""


SOURCES = {"greenhouse": fetch_greenhouse, "lever": fetch_lever, "ashby": fetch_ashby, "hrmos": fetch_hrmos}
NAMES = {"greenhouse": greenhouse_name, "lever": lever_name, "hrmos": hrmos_name}
LOGOS = {"greenhouse": greenhouse_logo, "lever": lever_logo, "hrmos": hrmos_logo}

type Detail = Literal["name", "logo"]


class NameAndLogo(NamedTuple):
    name: str | None
    logo: str | None
    failures: dict[Detail, str]


def failure_reason(error: Exception) -> str:
    match error:
        case httpx.HTTPStatusError():
            return f"HTTP {error.response.status_code}"
        case httpx.TimeoutException():
            return "timeout"
        case _:
            return type(error).__name__


async def answer_or_error[T](answer: Awaitable[T]) -> T | Exception:
    try:
        return await answer
    except (httpx.HTTPError, ValueError) as error:
        return error


async def names_and_logos_or_errors(
    client: httpx.AsyncClient, source: str, token: str, wanted: Collection[Detail]
) -> dict[Detail, str | Exception]:
    if source == "ashby":
        organization = await answer_or_error(ashby_organization(client, token))
        if isinstance(organization, Exception):
            return dict.fromkeys(wanted, organization)
        read = {"name": ashby_name, "logo": ashby_logo}
        return {detail: read[detail](organization) for detail in wanted}
    fetch = {"name": NAMES[source], "logo": LOGOS[source]}
    answers = await asyncio.gather(*(answer_or_error(fetch[detail](client, token)) for detail in wanted))
    return dict(zip(wanted, answers))


def is_web_address(text: str) -> bool:
    try:
        return urlsplit(text).scheme in {"http", "https"}
    except ValueError:
        return False


async def fetch_name_and_logo(
    client: httpx.AsyncClient, source: str, token: str, wanted: Collection[Detail] = ("name", "logo")
) -> NameAndLogo:
    found: dict[Detail, str] = {}
    failures: dict[Detail, str] = {}
    for detail, answer in (await names_and_logos_or_errors(client, source, token, wanted)).items():
        if isinstance(answer, Exception):
            failures[detail] = failure_reason(answer)
        # The page puts the logo in an <img src>, so only a web address will do.
        elif answer.strip() and (detail == "name" or is_web_address(answer.strip())):
            found[detail] = answer.strip()
        else:
            failures[detail] = f"no {detail}"
    return NameAndLogo(found.get("name"), found.get("logo"), failures)


BOARD_HOSTS = {
    "boards.greenhouse.io": "greenhouse",
    "job-boards.greenhouse.io": "greenhouse",
    "jobs.lever.co": "lever",
    "jobs.ashbyhq.com": "ashby",
    "hrmos.co": "hrmos",
}
# Starts with a letter or digit, so `.` and `..` can't walk up the ATS's API paths.
SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")


class NotABoard(ValueError):
    pass


def parse_board_url(url: str) -> tuple[str, str]:
    url = url.strip()
    parts = urlsplit(url if "://" in url else f"https://{url}")
    source = BOARD_HOSTS.get((parts.hostname or "").lower())
    if source is None:
        raise NotABoard(
            "kansei can only add boards on boards.greenhouse.io, job-boards.greenhouse.io, "
            "jobs.lever.co, jobs.ashbyhq.com and hrmos.co."
        )
    segments = parts.path.split("/")[1:] if parts.path.startswith("/") else []
    if source == "hrmos":
        # HRMOS boards live at /pages/{token}/jobs.
        segments = segments[1:] if segments[:1] == ["pages"] else []
    token = segments[0] if segments else ""
    if not SLUG.fullmatch(token):
        raise NotABoard("That URL doesn't name a board.")
    return source, token


def looks_like_url(text: str) -> bool:
    text = text.strip()
    return "/" in text or text.lower() in BOARD_HOSTS


COMPANY_SUFFIXES = {"inc", "incorporated", "ltd", "limited", "co", "corp", "corporation", "llc", "gmbh", "kk", "gk", "yk", "plc", "pte"}


def name_slugs(name: str) -> list[str]:
    # NFKD makes é and full-width Ａ plain ASCII; what's left non-ASCII, such as 株式会社, is dropped.
    plain = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    words = [
        word
        for part in re.split(r"[\s,]+", plain)
        if re.sub(r"[^a-z0-9]", "", part) not in COMPANY_SUFFIXES
        for word in re.findall(r"[a-z0-9]+", part)
    ]
    return [slug for slug in dict.fromkeys(["".join(words), "-".join(words)]) if SLUG.fullmatch(slug)]
