"""Fetch a page a lookup quoted, and record which version was read (Ruling D56 (2)).

A lookup's citations are the provider's word that it read a page. This module
reads the page itself, so a quoted passage can be looked for in what the page
actually says. Every fetch records what it read: the final address, when, the
sha256 of the bytes, and the server's own version marks (Last-Modified, ETag),
so a later reader can tell whether the page has changed since.

The addresses come from model output, and a page can steer a model, so a fetch
refuses anything that is not a public web address: no other scheme, no
loopback, private or link-local network. Each redirect is checked the same way.
The request goes to the address the check approved, with the name in the Host
header and the TLS server name, so the name is resolved once per hop: a name
that answers one way to the check and another to the connection cannot pass
(D56, amended 2026-10-28; the first version resolved it twice).
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import ipaddress
import json
import logging
import re
import socket
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Any, Callable
from urllib.parse import urljoin, urlsplit
from xml.etree import ElementTree

import httpx

from autornd.knowledge.pdf_read import PdfFailed, PdfUnavailable, read_pdf

logger = logging.getLogger(__name__)

# The whole fetch, redirects included, in seconds. A lookup's pages are
# fetched together, so it waits for its slowest page, not the sum. Was 10,
# set by judgment. Measured live 2026-11-12: three of seven quoted pages, all
# PDFs from one standards body, gave no answer within 10 s, and their answers
# went unverified. 25 is still a judgment, not a measured optimum: long
# enough for a PDF of a few megabytes on a slow host, short beside a run
# that takes minutes.
#
# 25 -> 60, the owner's ruling of 2026-11-20 to let the fetch take more time,
# after the eleven-question rerun: 24 of 28 lookups had a page that gave no
# answer in 25 s. Measured free the same day on 36 pages of six such lookups,
# fetched together as a lookup does: the downloads take 0.5-2 s, the time goes
# on pypdf, which is CPU-bound, so a lookup's PDFs queue behind each other.
# Pages read by limit: 25 s 15, 60 s 19, 120 s 20, 210 s 27 (the rest, whole
# NIST SP 800-53 among them, had not finished at 300 s). 60 is the most the
# run budget allows: a run fetches at most six rounds (two rounds a lookup,
# three lookups), 360 s at 60 against the 558 s that config.py leaves; 210
# would be 1,260 s and would starve the search calls. The faster read was
# done 2026-11-21 (pdf_read.py: PDFs read in processes that are stopped when
# this limit runs out; the reader was changed from pypdf to PDFium the same
# day, 9 to 39 times faster on 16 sample PDFs, see pdf_read.py). Read together under this limit, as a lookup does, on
# a two-core laptop: six IAEA PDFs, 1 read before and 6 after (all by 23.5
# s); six heavy ones (three datasheets of 555, 653 and 653 pages, SP 800-53,
# a 323-page specification and a 228-page building regulation), 0 before and
# 3 after. The limit is unchanged.
FETCH_TIMEOUT_SECONDS = 60.0

# A page larger than this is not read. Was 2 MB, sized for HTML. Measured
# live 2026-11-12: a quoted specification PDF was over it. Standards and
# datasheets as PDF run to several megabytes; 15 MB covers them and still
# bounds what a run holds. 15 -> 37.5 MB (x2.5), the owner's ruling of
# 2026-11-20: four documents were cut by it in the 2026-11-17 and 2026-11-19
# runs, the traffic manual at 29.4 MB, a datasheet at 24.8 MB, a specification
# page at 18.6 MB and a vendor datasheet over 15 MB (size not measured). A run
# can hold eight such pages at once, up to 300 MB of raw bytes.
FETCH_MAX_BYTES = 37_500_000

# Redirects followed, each checked as the first address was.
MAX_REDIRECTS = 3

# Distinct pages fetched for one lookup. A bundled lookup quotes a few pages
# per question; past this many the rest are recorded unfetched.
MAX_FETCHES = 8

# What can be read as text. A PDF is read through PDFium, in processes of its
# own (pdf_read.py; pypdf in a thread only where processes cannot start):
# standards bodies and makers publish datasheets and codes as PDF, and before this every one
# of them was recorded unfetched (audit of 2026-11-11). A scanned PDF has no
# text layer and is recorded failed, so the gap shows.
# XML is read as HTML is, its markup dropped: govinfo.gov publishes the Code
# of Federal Regulations as XML, and on 2026-11-12 both such pages a lookup
# quoted were recorded unfetched for their content type.
# Feeds are XML too: open paper indexes answer a query as Atom.
HTML_TYPES = ("text/html", "application/xhtml+xml", "application/xml",
              "text/xml", "application/atom+xml", "application/rss+xml")
TEXT_TYPES = ("text/plain", "text/markdown", "text/csv",
              "text/tab-separated-values")
PDF_TYPES = ("application/pdf",)
# The answer of a public database's web interface (a paper index, a
# chemical or materials register, a standards catalogue) is JSON. It is
# read as its keys and values, one per line, so a quoted value is found as
# written and not behind JSON's escapes. Any type ending +json is JSON.
JSON_TYPES = ("application/json", "text/json")
# Books and office documents: each is a zip of XML, read with the standard
# library. Added on the owner's word of 2026-11-13, to read as much of what
# a lookup can quote as the fetch safely can; none has been met live yet.
EPUB_TYPES = ("application/epub+zip",)
DOCX_TYPES = ("application/vnd.openxmlformats-officedocument"
              ".wordprocessingml.document",)
PPTX_TYPES = ("application/vnd.openxmlformats-officedocument"
              ".presentationml.presentation",)
XLSX_TYPES = ("application/vnd.openxmlformats-officedocument"
              ".spreadsheetml.sheet",)
# A server that does not say what a file is. Makers' sites serve datasheets
# this way. The file is then read by its first bytes and, for a zip, by the
# members that mark it as a book or an office document; anything else is
# refused as before.
UNNAMED_TYPES = ("application/octet-stream", "binary/octet-stream",
                 "application/zip", "application/x-zip-compressed", "")

# What one zipped document may unpack to, in bytes, summed over the members
# read. A zip can hold far more than its size, so the read is bounded as the
# fetch is. A judgment: four times the fetch cap, above any real book's text.
ZIP_MAX_BYTES = 60_000_000

# The eCFR's reader page answers an automated client with a "Request Access"
# challenge, HTTP 200; its renderer API returns the same section as HTML
# (read live 2026-11-11: the section text came back and its quote was
# found). A section address is fetched through the API instead.
_ECFR_SECTION = re.compile(
    r"^https?://(?:www\.)?ecfr\.gov/current/title-(?P<title>\d+)/"
    r"(?:[^?#]*/)?section-(?P<part>\d+)\.(?P<section>[\w.-]+?)/?(?:[?#].*)?$",
    re.IGNORECASE)

# The same for a whole part, or one subpart of it. Measured live 2026-11-13:
# three of six quoted pages were part-level addresses, and each got the
# challenge page; the renderer returned Part 15 of Title 47 whole (0.9 MB).
_ECFR_PART = re.compile(
    r"^https?://(?:www\.)?ecfr\.gov/current/title-(?P<title>\d+)/"
    r"(?:[^?#]*/)?part-(?P<part>\d+)(?:/subpart-(?P<subpart>[A-Za-z]+))?"
    r"/?(?:[?#].*)?$",
    re.IGNORECASE)

# Sites whose address serves a page built by a script, so the bytes hold a frame and no document
# (measured 2026-11-24 over the stored runs: 13 of 37 proofs of absence on pages under 3,000
# characters were legislation.gov.au pages of 1,770 to 2,081 characters, and 5 were NVD CVE pages of
# 72). Each has an address of its own that returns the document itself to an automated client, read
# live on 2026-11-25: the Federal Register's API sends the PDF of an instrument, NVD's API sends the
# record as JSON. Only the forms that name no date are routed: a dated compilation needs the version
# list first, and is left alone (so it fails as a shell, below, and is not read).
_LEGISLATION_AU = re.compile(
    r"^https?://(?:www\.)?legislation\.gov\.au/(?P<id>[A-Z]\d{4}[A-Z]\d{5})"
    r"(?:/(?P<version>latest|asmade))?(?:/text)?/?(?:[?#].*)?$", re.IGNORECASE)
_NVD_RECORD = re.compile(
    r"^https?://nvd\.nist\.gov/vuln/detail/(?P<cve>CVE-\d{4}-\d{4,})(?:[/?#].*)?$",
    re.IGNORECASE)

# A DSpace 7 repository (iris.who.int and others) answers every address of a document with a frame and keeps
# the file behind its own API: handle -> item -> ORIGINAL bundle -> bitstream -> content. Read live on 2026-11-25
# for the WHO air quality guidelines (item 5b0ca7ab..., one PDF of 7,321,751 bytes), each hop returns JSON to a
# plain client. Used only after a frame with the <ds-app> root is read, never on an address by its look alone.
_DSPACE_ADDRESS = re.compile(
    r"^https?://[^/]+/(?:(?:bitstream/)?handle/(?P<handle>\d+/\d+)(?:/(?P<file>[^/?#]+))?"
    r"|items/(?P<item>[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}))(?:[?#].*)?$",
    re.IGNORECASE)
DSPACE_JSON_MAX_BYTES = 2_000_000

# What a page built by a script carries in its own bytes: the empty element the script fills.
_SHELL_MARKS = ("<app-root", "<ds-app", "ng-version=", 'id="root"', "id='root'")
# A page with this little text that loads a script is a frame whatever its root element is called. Measured
# 2026-11-25 (X3): iris.who.int answered a PDF address with a 755-byte DSpace frame whose root is <ds-app>, which
# no mark above named; it was recorded as fetched with 33 characters of text, the same size as the page the
# proof code already refuses (MIN_PROOF_PAGE_CHARS), and the PDF it stood for was never read.
FRAME_MAX_CHARS = 200
# ... and the text is under a tenth of the page's bytes: the frames read were 3 to 5 percent text (DSpace 33 of 755,
# NVD 72 of 2,268), a short real page that carries a script is mostly its own words (the test page is about a third).
FRAME_TEXT_SHARE_INVERSE = 10
# A page that has one of those marks and less text than this has no document in it. The shells read
# measured 72 to 2,081 characters; a page the script had already filled (server-rendered) is longer.
SHELL_MAX_CHARS = 3000

# A page that asks the reader to prove they are a person. It arrives as HTTP
# 200 with a little text, so without this it was recorded as fetched and
# every quote read as "not found in the page" when the page was never read.
_CHALLENGE_MARKS = ("captcha", "request access", "verify you are human",
                    "are you a robot", "unusual traffic",
                    "enable javascript and cookies")
# A real page that mentions one of the marks is longer than this. Not
# measured: the eCFR challenge page read on 2026-11-11 was about 900
# characters of text.
CHALLENGE_MAX_CHARS = 2500

USER_AGENT = "AutoRnD-OS source check"

# The suite blocks the network: tests set an httpx.MockTransport here.
_transport: httpx.AsyncBaseTransport | None = None


@dataclass
class Source:
    """One fetch of one page: what was read, and which version it was."""

    url: str
    status: str                  # "fetched", "refused" or "failed"
    reason: str = ""
    final_url: str = ""
    fetched_at: str = ""         # UTC, ISO 8601, to the second
    sha256: str = ""             # of the bytes read
    last_modified: str = ""
    etag: str = ""
    content_type: str = ""
    text: str = ""
    # How many pages the document has, when a PDF was read in processes (which report it); 0 for
    # anything else. Owner's ruling of 2026-11-21 (option C): a proof of absence names the size of
    # the document it searched.
    pages: int = 0

    @property
    def fetched(self) -> bool:
        return self.status == "fetched"


async def fetch_source(url: str) -> Source:
    """Fetch one page. Never raises: the Source says what happened."""
    progress: dict[str, int] = {}
    try:
        async with asyncio.timeout(FETCH_TIMEOUT_SECONDS):
            source = await _fetch(url, progress)
            if source.fetched:
                source.pages = progress.get("pages", 0)
            return source
    except TimeoutError:
        reason = f"no answer within {FETCH_TIMEOUT_SECONDS:g} s"
        # A PDF that ran out of time says how far it had got, so a record of
        # the miss tells a slow read from one that never started.
        if progress.get("pages"):
            reason += (f" (read {progress.get('done', 0)} of "
                       f"{progress['pages']} pages)")
        return Source(url, "failed", reason)
    except Exception as exc:
        return Source(url, "failed", f"{type(exc).__name__}: {exc}"[:200])


def readable_address(url: str) -> str:
    """The address to fetch for `url`: itself, or a route known to return
    the same text to an automated client."""
    match = _ECFR_SECTION.match(url.strip())
    if match:
        return ("https://www.ecfr.gov/api/renderer/v1/content/enhanced/current/"
                f"title-{match['title']}?part={match['part']}"
                f"&section={match['part']}.{match['section']}")
    match = _ECFR_PART.match(url.strip())
    if match:
        subpart = f"&subpart={match['subpart']}" if match["subpart"] else ""
        return ("https://www.ecfr.gov/api/renderer/v1/content/enhanced/current/"
                f"title-{match['title']}?part={match['part']}{subpart}")
    match = _LEGISLATION_AU.match(url.strip())
    if match:
        return ("https://api.prod.legislation.gov.au/v1/documents/find("
                f"titleId='{match['id'].upper()}',"
                f"asAtSpecification='{(match['version'] or 'latest').lower()}',"
                "type='Primary',format='Pdf',uniqueTypeNumber=0,volumeNumber=0,"
                "rectificationVersionNumber=0)")
    match = _NVD_RECORD.match(url.strip())
    if match:
        return ("https://services.nvd.nist.gov/rest/json/cves/2.0?cveId="
                + match["cve"].upper())
    return url


def shell_page(html: str, text: str) -> bool:
    """Is this a frame a script fills, not the document? Typed, no model: the page's own bytes carry
    the empty root element, and the text the reader sees is short."""
    if len(text) >= SHELL_MAX_CHARS:
        return False
    folded = html.casefold()
    if len(text) < FRAME_MAX_CHARS and len(text) * FRAME_TEXT_SHARE_INVERSE < len(html) and "<script" in folded:
        return True
    return any(mark in folded for mark in _SHELL_MARKS)


def challenge_page(text: str) -> bool:
    """Is this the text of a prove-you-are-a-person page, not of a source?"""
    if len(text) > CHALLENGE_MAX_CHARS:
        return False
    folded = text.casefold()
    return any(mark in folded for mark in _CHALLENGE_MARKS)


class UnreadableDocument(ValueError):
    """A document the fetch holds but cannot turn into text."""


class PasswordProtected(UnreadableDocument):
    """A PDF that needs a password to open."""


class UnpacksTooLarge(UnreadableDocument):
    """A zipped document that unpacks past ZIP_MAX_BYTES."""


def pdf_text(raw: bytes) -> str:
    """The text layer of a PDF, pages in order, read by pypdf in this thread.

    Not how a PDF is read: PDFium reads it, in processes of their own
    (pdf_read.py, pdf_worker.py). This is what is left when those processes
    cannot be started here, and it gives a different text (a hyphen that ends
    a line is followed by the line break, for one). Raises when it cannot be
    read.

    Many datasheets are encrypted with an empty password, to forbid editing
    and not reading; a viewer opens them without asking. They are opened the
    same way. Measured live 2026-11-13: one such PDF was recorded failed
    with DependencyError, the cipher library not being installed. A PDF
    that needs a real password stays unread and says so.
    """
    from pypdf import PdfReader
    reader = PdfReader(io.BytesIO(raw))
    if reader.is_encrypted and not reader.decrypt(""):
        raise PasswordProtected("the PDF needs a password")
    return "\n".join(page.extract_text() or "" for page in reader.pages)


class _Zip:
    """A zipped document's members, read under one size bound."""

    def __init__(self, raw: bytes) -> None:
        self.archive = zipfile.ZipFile(io.BytesIO(raw))
        self.names = self.archive.namelist()
        self._read = 0

    def read(self, name: str) -> str:
        self._read += self.archive.getinfo(name).file_size
        if self._read > ZIP_MAX_BYTES:
            raise UnpacksTooLarge(f"unpacks past {ZIP_MAX_BYTES} bytes")
        return self.archive.read(name).decode("utf-8", errors="replace")


def _local(tag: str) -> str:
    """An XML tag without its namespace."""
    return tag.rsplit("}", 1)[-1]


def _numbered(names: list[str], pattern: str) -> list[str]:
    """The members matching `pattern`, ordered by the number it captures."""
    found = [(int(m.group(1)), n) for n in names
             if (m := re.fullmatch(pattern, n))]
    return [n for _, n in sorted(found)]


def epub_text(raw: bytes) -> str:
    """A book's text, chapters in reading order.

    The order is the package file's spine. A book whose package file cannot
    be followed is read in the order of its member names instead.
    """
    book = _Zip(raw)
    pages: list[str] = []
    try:
        container = ElementTree.fromstring(book.read("META-INF/container.xml"))
        package_name = next(e.get("full-path") for e in container.iter()
                            if _local(e.tag) == "rootfile")
        package = ElementTree.fromstring(book.read(package_name))
        items = {e.get("id"): e.get("href") for e in package.iter()
                 if _local(e.tag) == "item"}
        base = package_name.rsplit("/", 1)[0] + "/" if "/" in package_name else ""
        for ref in (e for e in package.iter() if _local(e.tag) == "itemref"):
            href = (items.get(ref.get("idref")) or "").split("#")[0]
            if base + href in book.names:
                pages.append(base + href)
    except (KeyError, StopIteration, TypeError, ElementTree.ParseError):
        pages = []
    if not pages:
        pages = sorted(n for n in book.names
                       if n.lower().endswith((".xhtml", ".html", ".htm")))
    return "\n".join(html_text(book.read(name)) for name in pages)


def _paragraphs(xml: str, prefix: str) -> str:
    """Office XML as text, each paragraph on its own line."""
    xml = re.sub(rf"</{prefix}:p>|<{prefix}:br\s*/>", "\n", xml)
    return html_text(re.sub(rf"<{prefix}:tab\s*/>", "\t", xml))


def docx_text(raw: bytes) -> str:
    """A word-processor document's body text."""
    return _paragraphs(_Zip(raw).read("word/document.xml"), "w")


def pptx_text(raw: bytes) -> str:
    """A slide deck's text, slides in order."""
    deck = _Zip(raw)
    return "\n".join(_paragraphs(deck.read(name), "a") for name in
                     _numbered(deck.names, r"ppt/slides/slide(\d+)\.xml"))


def xlsx_text(raw: bytes) -> str:
    """A workbook's cells: a row per line, cells tab-separated, sheets in order."""
    book = _Zip(raw)
    shared: list[str] = []
    if "xl/sharedStrings.xml" in book.names:
        strings = ElementTree.fromstring(book.read("xl/sharedStrings.xml"))
        shared = ["".join(t.text or "" for t in item.iter()
                          if _local(t.tag) == "t")
                  for item in strings if _local(item.tag) == "si"]
    lines: list[str] = []
    for name in _numbered(book.names, r"xl/worksheets/sheet(\d+)\.xml"):
        sheet = ElementTree.fromstring(book.read(name))
        for row in (e for e in sheet.iter() if _local(e.tag) == "row"):
            cells: list[str] = []
            for cell in (e for e in row if _local(e.tag) == "c"):
                value = "".join(e.text or "" for e in cell.iter()
                                if _local(e.tag) in ("v", "t"))
                if cell.get("t") == "s" and value.isdigit():
                    value = shared[int(value)] if int(value) < len(shared) else ""
                cells.append(value)
            if any(cells):
                lines.append("\t".join(cells))
    return "\n".join(lines)


def json_text(text: str) -> str:
    """JSON as its keys and values, one per line; the text itself if it is not JSON."""
    try:
        data = json.loads(text)
    except ValueError:
        return text
    lines: list[str] = []

    def walk(value: Any, key: str) -> None:
        if isinstance(value, dict):
            for k, v in value.items():
                walk(v, str(k))
        elif isinstance(value, list):
            for v in value:
                walk(v, key)
        elif value is not None:
            shown = value if isinstance(value, str) else json.dumps(value)
            lines.append(f"{key}: {shown}" if key else str(shown))

    walk(data, "")
    return "\n".join(lines)


# The documents read from their bytes, not decoded as text: kind -> (the
# name a failure gives it, what it says when it holds no text, its reader).
_DOCUMENT_READERS: dict[str, tuple[str, str, Callable[[bytes], str]]] = {
    "pdf": ("PDF", "the PDF has no text layer", pdf_text),
    "epub": ("EPUB", "the EPUB has no text", epub_text),
    "docx": ("document", "the document has no text", docx_text),
    "pptx": ("slide deck", "the slide deck has no text", pptx_text),
    "xlsx": ("workbook", "the workbook has no text", xlsx_text),
}
_KIND_BY_TYPE: dict[str, str] = {
    **{t: "html" for t in HTML_TYPES}, **{t: "text" for t in TEXT_TYPES},
    **{t: "json" for t in JSON_TYPES}, **{t: "pdf" for t in PDF_TYPES},
    **{t: "epub" for t in EPUB_TYPES}, **{t: "docx" for t in DOCX_TYPES},
    **{t: "pptx" for t in PPTX_TYPES}, **{t: "xlsx" for t in XLSX_TYPES},
}


def readable_type(content_type: str) -> bool:
    """Can a body of this type be read, or looked into to find out?"""
    return (content_type in _KIND_BY_TYPE or content_type in UNNAMED_TYPES
            or content_type.endswith("+json"))


def document_kind(content_type: str, raw: bytes) -> str | None:
    """How a body is read: by its stated type, else by what its bytes show.

    None when it is nothing the fetch reads as text.
    """
    # A PDF's own bytes win over its stated type. Found by the final audit of
    # 2026-12-02: a PDF served as text/html was decoded as 234,008 characters
    # of junk, recorded as fetched, and backed a proof that three words were
    # not in it; served as application/pdf the same file read as 9 pages.
    if raw.lstrip()[:5] == b"%PDF-":
        return "pdf"
    if content_type in _KIND_BY_TYPE:
        return _KIND_BY_TYPE[content_type]
    if content_type.endswith("+json"):
        return "json"
    if content_type not in UNNAMED_TYPES:
        return None
    if raw[:2] != b"PK":
        return None
    try:
        archive = zipfile.ZipFile(io.BytesIO(raw))
        names = set(archive.namelist())
        if "mimetype" in names and archive.getinfo("mimetype").file_size < 100 \
                and archive.read("mimetype").strip() == b"application/epub+zip":
            return "epub"
    except (zipfile.BadZipFile, KeyError, OSError):
        return None
    for member, kind in (("word/document.xml", "docx"),
                         ("ppt/presentation.xml", "pptx"),
                         ("xl/workbook.xml", "xlsx")):
        if member in names:
            return kind
    return None


async def _read_document(kind: str, raw: bytes, reader: Callable[[bytes], str],
                         progress: dict[str, int] | None) -> str:
    """A document's text. A PDF is read by PDFium in processes that can be
    stopped, whatever its size (pdf_read.py); everything else, and a PDF when
    processes cannot be started here, is read in a thread, off the event loop."""
    if kind == "pdf":
        try:
            return await read_pdf(raw, progress)
        except PdfUnavailable as exc:
            logger.warning("PDF reading processes could not start (%s); "
                           "reading in a thread", exc)
    return await asyncio.to_thread(reader, raw)


def _error_name(exc: Exception) -> str:
    """The name a failed read goes by: a reading process's own error, or the
    exception's type."""
    return exc.name if isinstance(exc, PdfFailed) else type(exc).__name__


_META_CHARSET = re.compile(rb"""<meta[^>]{0,200}?charset\s*=\s*["']?([A-Za-z0-9_.:-]+)""", re.IGNORECASE)


def _page_encoding(raw: bytes, stated: str | None) -> str:
    """The header's charset, else the page's own <meta charset>, else UTF-8.

    The final audit of 2026-12-02 found a latin-1 page that names its charset
    only in a meta tag decoded with replacement characters, so its quotes
    read "not found" on a page counted as read in full."""
    if stated:
        return stated
    found = _META_CHARSET.search(raw[:4096])
    return found.group(1).decode("ascii") if found else "utf-8"


async def _fetch(url: str, progress: dict[str, int] | None = None,
                 frames: bool = True) -> Source:
    current = readable_address(url)
    # trust_env=False: no proxy from the environment, which would resolve
    # the name itself, and no .netrc credentials sent to a quoted page.
    async with httpx.AsyncClient(transport=_transport, follow_redirects=False,
                                 timeout=FETCH_TIMEOUT_SECONDS, trust_env=False,
                                 headers={"User-Agent": USER_AGENT}) as client:
        for _ in range(MAX_REDIRECTS + 1):
            status, reason, address = await _check_address(current)
            if status:
                return Source(url, status, reason, final_url=current)
            name = httpx.URL(current)
            async with client.stream(
                    "GET",
                    name.copy_with(host=address, username=None, password=None),
                    headers={"Host": name.netloc.decode("ascii")},
                    extensions={"sni_hostname": name.host}) as response:
                if response.is_redirect:
                    current = urljoin(current, response.headers.get("location", ""))
                    continue
                if response.status_code != 200:
                    return Source(url, "failed", f"HTTP {response.status_code}",
                                  final_url=current)
                content_type = (response.headers.get("content-type", "")
                                .split(";")[0].strip().lower())
                unread = Source(url, "failed",
                                f"content type {content_type or 'none'} is not "
                                f"read as text", final_url=current,
                                content_type=content_type)
                if not readable_type(content_type):
                    return unread
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > FETCH_MAX_BYTES:
                        return Source(url, "failed",
                                      f"larger than {FETCH_MAX_BYTES} bytes",
                                      final_url=current, content_type=content_type)
                raw = bytes(body)
                kind = document_kind(content_type, raw)
                if kind is None:
                    return unread
                if kind in _DOCUMENT_READERS:
                    label, empty, reader = _DOCUMENT_READERS[kind]
                    try:
                        text = await _read_document(kind, raw, reader, progress)
                    except Exception as exc:
                        return Source(url, "failed",
                                      f"the {label} could not be read: "
                                      f"{_error_name(exc)}"[:200],
                                      final_url=current,
                                      content_type=content_type)
                    if not text.strip():
                        return Source(url, "failed", empty,
                                      final_url=current,
                                      content_type=content_type)
                else:
                    try:
                        text = raw.decode(_page_encoding(raw, response.charset_encoding),
                                          errors="replace")
                    except LookupError:
                        text = raw.decode("utf-8", errors="replace")
                    if kind == "html":
                        page = text
                        # Off the event loop: 11 MB of HTML took 9.5 s to read,
                        # and the time limit cannot fire while the loop is held
                        # (final audit, 2026-12-02).
                        text = await asyncio.to_thread(html_text, page)
                        if shell_page(page, text):
                            if frames and "<ds-app" in page.casefold():
                                routed = await _dspace_document(url, current, progress)
                                if routed is not None:
                                    return routed
                            return Source(url, "failed",
                                          "the page is built by a script and holds no "
                                          "document text (a shell), so it was not read",
                                          final_url=current,
                                          content_type=content_type)
                    elif kind == "json":
                        text = await asyncio.to_thread(json_text, text)
                    if challenge_page(text):
                        return Source(url, "failed",
                                      "the page asked for proof of a person "
                                      "(a challenge page), so it was not read",
                                      final_url=current,
                                      content_type=content_type)
                return Source(
                    url, "fetched", final_url=current,
                    fetched_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    sha256=hashlib.sha256(raw).hexdigest(),
                    last_modified=response.headers.get("last-modified", ""),
                    etag=response.headers.get("etag", ""),
                    content_type=content_type, text=text)
    return Source(url, "failed", f"more than {MAX_REDIRECTS} redirects",
                  final_url=current)


async def _get_json(url: str) -> Any:
    """One JSON document, through the same address check and connection as a page; raises on any failure."""
    current = url
    async with httpx.AsyncClient(transport=_transport, follow_redirects=False,
                                 timeout=FETCH_TIMEOUT_SECONDS, trust_env=False,
                                 headers={"User-Agent": USER_AGENT}) as client:
        for _ in range(MAX_REDIRECTS + 1):
            status, reason, address = await _check_address(current)
            if status:
                raise UnreadableDocument(reason)
            name = httpx.URL(current)
            async with client.stream(
                    "GET", name.copy_with(host=address, username=None, password=None),
                    headers={"Host": name.netloc.decode("ascii")},
                    extensions={"sni_hostname": name.host}) as response:
                if response.is_redirect:
                    current = urljoin(current, response.headers.get("location", ""))
                    continue
                if response.status_code != 200:
                    raise UnreadableDocument(f"HTTP {response.status_code}")
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > DSPACE_JSON_MAX_BYTES:
                        raise UnreadableDocument("a JSON answer larger than the limit")
                return json.loads(bytes(body))
    raise UnreadableDocument("too many redirects")


async def _dspace_document(url: str, base: str,
                           progress: dict[str, int] | None = None) -> Source | None:
    """The file a DSpace frame stands for, read as a document; None when the address is not one or any hop fails.

    Every link taken from an answer must stay on the host asked; the address check runs on each hop."""
    match = _DSPACE_ADDRESS.match(url.strip())
    if not match:
        return None
    origin = "{0.scheme}://{0.netloc}".format(urlsplit(base))
    host = urlsplit(base).netloc

    def on_host(link: str) -> str:
        # Every hop, not only the file: the final audit of 2026-12-02 found
        # the bundle and bitstream links followed to any public host.
        if urlsplit(link).netloc != host:
            raise UnreadableDocument("a link to another host")
        return link

    try:
        if match["item"]:
            item_url = f"{origin}/server/api/core/items/{match['item'].lower()}"
        else:
            item_url = f"{origin}/server/api/pid/find?id=hdl:{match['handle']}"
        item = await _get_json(item_url)
        bundles = await _get_json(on_host(item["_links"]["bundles"]["href"]))
        original = [b for b in bundles["_embedded"]["bundles"] if b.get("name") == "ORIGINAL"]
        streams = (await _get_json(on_host(original[0]["_links"]["bitstreams"]["href"])))["_embedded"]["bitstreams"]
        named = [b for b in streams if match["file"] and b.get("name") == match["file"]]
        content = (named or streams)[0]["_links"]["content"]["href"]
    except Exception as exc:
        logger.info("A DSpace frame at %s could not be followed to its file (%s)", url, _error_name(exc))
        return None
    if urlsplit(content).netloc != host:
        return None
    # frames=False: a file that is itself a frame is not followed again (a
    # content link back to the item looped 487 times, final audit 2026-12-02);
    # the progress is passed so the pages read are counted.
    source = await _fetch(content, progress, frames=False)
    if not source.fetched:
        return None
    source.url = url
    return source


async def _addresses(host: str) -> list[str]:
    """Every address `host` resolves to, IPv4 first.

    The fetch connects to the first address, so the order is the choice. Found
    2026-11-25 on the X38 miss: mutcd-dr.fhwa.dot.gov resolves to an IPv6
    address first, this machine has no IPv6 route, and every fetch of its
    pages hung to the 60 s limit ("no answer within 60 s") while curl, which
    falls back to IPv4, read the same pages in about 1 s. A longer limit would
    not have helped. A host with only IPv6 still gets its IPv6 address.
    """
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    found = [info[4][0] for info in infos]
    return sorted(found, key=lambda a: ":" in a)


async def _check_address(url: str) -> tuple[str, str, str]:
    """("", "", address) when `url` may be fetched, with the checked address
    to connect to; else the status, the reason and ""."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        return ("refused",
                f"scheme {parts.scheme or 'none'!r} is not http or https", "")
    host = parts.hostname
    if not host:
        return "refused", "the address names no host", ""
    try:
        addresses = await _addresses(host)
    except OSError as exc:
        return "failed", f"{host} does not resolve: {exc}", ""
    if not addresses:
        return "failed", f"{host} does not resolve", ""
    for address in addresses:
        if not ipaddress.ip_address(address.split("%")[0]).is_global:
            return ("refused",
                    f"{host} resolves to {address}, not a public address", "")
    return "", "", addresses[0].split("%")[0]


class _Text(HTMLParser):
    """The text a reader of the page sees: no script, style or markup."""

    SKIP = {"script", "style", "noscript", "template"}
    BLOCK = {"address", "article", "aside", "blockquote", "br", "dd", "div",
             "dl", "dt", "figcaption", "footer", "h1", "h2", "h3", "h4", "h5",
             "h6", "header", "hr", "li", "main", "nav", "ol", "p", "pre",
             "section", "table", "td", "th", "tr", "ul"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skipping = 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self._skipping += 1
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP:
            self._skipping = max(self._skipping - 1, 0)
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._skipping:
            self.parts.append(data)


def html_text(html: str) -> str:
    """A page's readable text, block elements on their own lines."""
    parser = _Text()
    parser.feed(html)
    parser.close()
    return "".join(parser.parts)
