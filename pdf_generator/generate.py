"""Build ATS-oriented PDF summaries from the current content in index.html."""

import argparse
import asyncio
import base64
import json
import subprocess
import tempfile
from io import BytesIO
from pathlib import Path

import qrcode
from jinja2 import Environment, FileSystemLoader, select_autoescape
from pypdf import PdfReader, PdfWriter
from playwright.async_api import async_playwright


DIRECTORY = Path(__file__).resolve().parent
ROOT = DIRECTORY.parent
INDEX = ROOT / "index.html"
SITE_URL = "https://pasha-iden.github.io/"
GITHUB_URL = "https://github.com/pasha-iden"
CASE_KEYS = ("dreamcar", "hiroba", "booker", "adventure", "personal")


def extract_copy() -> dict:
    """Evaluate only the literal `copy` object from index.html with Node.js."""
    node_source = r'''
const fs = require('fs');
const source = fs.readFileSync(process.argv[1], 'utf8');
const marker = 'const copy =';
const markerIndex = source.indexOf(marker);
if (markerIndex < 0) throw new Error('copy object not found');
const start = source.indexOf('{', markerIndex);
let depth = 0, quote = null, escaped = false, end = -1;
for (let i = start; i < source.length; i += 1) {
  const char = source[i];
  if (quote) {
    if (escaped) escaped = false;
    else if (char === '\\') escaped = true;
    else if (char === quote) quote = null;
    continue;
  }
  if (char === '"' || char === "'" || char === '`') { quote = char; continue; }
  if (char === '{') depth += 1;
  if (char === '}') { depth -= 1; if (depth === 0) { end = i + 1; break; } }
}
if (end < 0) throw new Error('copy object is not balanced');
const copy = eval('(' + source.slice(start, end) + ')');
copy.ru.booker = copy.en.bookerRu;
copy.ru.adventure = copy.en.adventureRu;
copy.ru.personal = copy.en.personalRu;
console.log(JSON.stringify(copy));
'''
    result = subprocess.run(
        ["node", "-e", node_source, str(INDEX)],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return json.loads(result.stdout)


def qr_data_uri() -> str:
    image = qrcode.make(SITE_URL, border=0)
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


def data_uri(path: Path) -> str:
    return "data:font/ttf;base64," + base64.b64encode(path.read_bytes()).decode("ascii")


def case_payload(case: dict, metadata: dict) -> dict:
    if case.get("projects"):
        return {
            "kicker": metadata["title"], "title": "", "lead": metadata["subtitle"],
            "milestones": [], "projects": case["projects"], "links": [],
        }
    outcome = case.get("outcome", {})
    links = outcome.get("projectLinks") or ([] if not outcome.get("productUrl") else [{"url": outcome["productUrl"]}])
    return {
        "kicker": case.get("kicker", ""), "title": case.get("title", ""), "lead": case.get("lead", ""),
        "milestones": case.get("milestones", []), "package": case.get("package"),
        "stack": outcome.get("stack", []), "links": links,
    }


def is_compensation(milestone: dict) -> bool:
    value = f"{milestone.get('value', '')} {milestone.get('caption', '')}".lower()
    return any(token in value for token in ("руб", "usd", "$", "€", "£", "от ", "from "))


def build_context(copy: dict, lang: str) -> dict:
    content = copy[lang]
    team = dict(content["team"])
    team["milestones"] = [item for item in team.get("milestones", []) if not is_compensation(item)]
    labels = {
        "ru": {"cases": "Кейсы", "competencies": "Компетенции", "approach": "Подход", "stack": "Стек:"},
        "en": {"cases": "Cases", "competencies": "Skills", "approach": "Approach", "stack": "Stack:"},
    }[lang]
    identity = {
        "name": "Павел Диденко" if lang == "ru" else "Pavel Didenko",
        "role": "Fullstack Product Engineer",
        "site": SITE_URL,
        "note": "pdf для обработки автоматическими системами" if lang == "ru" else "PDF for automated systems",
    }
    context = {
        "lang": lang, "identity": identity, "labels": labels, "team": team,
        "cases": [case_payload(content[key], content["cases"][index]) for index, key in enumerate(CASE_KEYS)],
        "competencies": content["competencies"], "approach": content["approach"],
    }
    return normalise_pdf_text(context)


def normalise_pdf_text(value):
    """Keep PDF text ATS-friendly without changing the source website copy."""
    if isinstance(value, str):
        return value.replace("—", "-").replace("–", "-").replace("‑", "-")
    if isinstance(value, list):
        return [normalise_pdf_text(item) for item in value]
    if isinstance(value, dict):
        return {key: normalise_pdf_text(item) for key, item in value.items()}
    return value


async def render_pdf(html: str, target: Path) -> None:
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        try:
            page = await browser.new_page()
            await page.set_content(html, wait_until="networkidle")
            await page.evaluate("document.fonts.ready")
            font_state = await page.evaluate("Array.from(document.fonts).map((font) => ({family: font.family, status: font.status}))")
            if not any(font["family"] == "Resume Mono" and font["status"] == "loaded" for font in font_state):
                raise RuntimeError(f"Chromium did not load the embedded Resume Mono font: {font_state}")
            await page.pdf(path=str(target), format="A4", print_background=True, prefer_css_page_size=True)
        finally:
            await browser.close()


def merge_pdfs(cover: Path, content: Path, output: Path) -> None:
    writer = PdfWriter()
    for source in (cover, content):
        for page in PdfReader(str(source)).pages:
            writer.add_page(page)
    with output.open("wb") as stream:
        writer.write(stream)


async def generate(languages: list[str]) -> None:
    copy = extract_copy()
    env = Environment(loader=FileSystemLoader(DIRECTORY), autoescape=select_autoescape(("html",)))
    template = env.get_template("resume.html")
    css_template = env.get_template("resume.css")
    for lang in languages:
        context = build_context(copy, lang)
        header_first = f"{context['identity']['name']} · {context['identity']['role']}"
        header_second = f"{context['identity']['site']} · {context['identity']['note']}"
        content_css = css_template.render(
            regular_font_uri=data_uri(DIRECTORY / "fonts" / "JetBrainsMono-Regular.ttf"),
            semibold_font_uri=data_uri(DIRECTORY / "fonts" / "JetBrainsMono-SemiBold.ttf"),
            header_first=header_first,
            header_second=header_second,
            hide_margins_on_first_page=False,
        )
        cover_css = css_template.render(
            regular_font_uri=data_uri(DIRECTORY / "fonts" / "JetBrainsMono-Regular.ttf"),
            semibold_font_uri=data_uri(DIRECTORY / "fonts" / "JetBrainsMono-SemiBold.ttf"),
            header_first=header_first,
            header_second=header_second,
            hide_margins_on_first_page=True,
        )
        with tempfile.TemporaryDirectory() as directory:
            temp = Path(directory)
            cover_pdf = temp / "cover.pdf"
            content_pdf = temp / "content.pdf"
            await render_pdf(template.render(**context, css=cover_css, qr_data_uri=qr_data_uri(), cover=True, content=False), cover_pdf)
            await render_pdf(template.render(**context, css=content_css, qr_data_uri=qr_data_uri(), cover=False, content=True), content_pdf)
            merge_pdfs(cover_pdf, content_pdf, DIRECTORY / f"pavel_product_engineer_{lang}.pdf")


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate ATS PDF summaries from index.html.")
    parser.add_argument("--lang", choices=("ru", "en", "all"), default="all")
    args = parser.parse_args()
    asyncio.run(generate(["ru", "en"] if args.lang == "all" else [args.lang]))


if __name__ == "__main__":
    main()
