import re
import unicodedata
from pathlib import Path

from docx import Document
from docx.shared import Mm, Pt, RGBColor
from jinja2 import Environment
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright
from pypdf import PdfReader

from companysearcher.config import browser_options
from companysearcher.domain import QAIssue, QAReport, Severity
from companysearcher.errors import CompanySearcherError
from companysearcher.tailoring.compose import Draft

HTML = Environment(autoescape=True).from_string("""
<!doctype html><html lang="{{ layout.language }}"><meta charset="UTF-8">
<style>
@page {size: {{layout.paper}}; margin: 18mm;}
body {font: {{size}}pt/1.35 Arial, sans-serif; margin: 0; color: #202020;}
p {margin: 0 0 {{space}}pt; white-space: pre-wrap; overflow-wrap: anywhere;}
.head {font-size: 1.13em; color: {{layout.accent}}; font-weight: bold;
       break-after: avoid; margin-top: .85em;}
p:first-child {font-size: 1.6em; font-weight: bold; color: {{layout.accent}};}
</style><body>
{% for line in lines %}<p{% if line in headings %} class="head"{% endif %}>{{line}}</p>
{% endfor %}</body></html>""")


def normalized(text: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))


def render(draft: Draft, folder: Path, report: QAReport) -> None:
    layout = draft.layout
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(**browser_options())
            page = browser.new_page(java_script_enabled=False)
            page.route("**/*", lambda route: route.abort())
            for name, lines, limit in (
                ("resume", draft.resume, layout.pages),
                ("cover_letter", draft.letter, 1),
            ):
                headings = set(layout.headings.values()) if name == "resume" else set()
                pdf = folder / f"{name}.pdf"
                for size in (11, 10):
                    space = 4 if name == "resume" else 9
                    page.set_content(
                        HTML.render(
                            layout=layout, size=size, space=space, lines=lines, headings=headings
                        )
                    )
                    page.pdf(path=pdf, prefer_css_page_size=True, print_background=True)
                    reader = PdfReader(pdf)
                    if len(reader.pages) <= limit:
                        break
                if len(reader.pages) > limit:
                    report.issues.append(
                        QAIssue(
                            code="pages",
                            message=f"{name} exceeds {limit} pages",
                            severity=Severity.blocker,
                        )
                    )
                doc = Document()
                sec = doc.sections[0]
                width, height = (216, 279) if layout.paper == "Letter" else (210, 297)
                sec.page_width, sec.page_height = Mm(width), Mm(height)
                sec.left_margin = sec.right_margin = sec.top_margin = sec.bottom_margin = Mm(18)
                for i, line in enumerate(lines):
                    para = doc.add_paragraph()
                    para.paragraph_format.space_after = Pt(space)
                    run = para.add_run(line)
                    run.font.name = "Arial"
                    run.font.size = Pt(size)
                    if not i or line in headings:
                        para.paragraph_format.keep_with_next = True
                        run.bold = True
                        run.font.size = Pt(17 if not i else size + 2)
                        run.font.color.rgb = RGBColor.from_string(layout.accent[1:])
                word = folder / f"{name}.docx"
                doc.save(word)
                roundtrips = {
                    "PDF": "\n".join(p.extract_text() or "" for p in reader.pages),
                    "DOCX": "\n".join(p.text for p in Document(word).paragraphs),
                }
                for fmt, text in roundtrips.items():
                    if normalized(text) != normalized("\n".join(lines)) or "\ufffd" in text:
                        report.issues.append(
                            QAIssue(
                                code="roundtrip",
                                severity=Severity.blocker,
                                message=f"{name} {fmt}: extracted text differs. Check fonts.",
                            )
                        )
            browser.close()
    except PlaywrightError as exc:
        raise CompanySearcherError(
            "PDF renderer failed. Check Edge/Chrome or install Chromium.",
            "python -m playwright install chromium",
        ) from exc
