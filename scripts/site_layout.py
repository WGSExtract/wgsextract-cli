"""Shared frame for landing pages, lessons and generated documentation."""

from html import escape

BASE_URL = "https://wgse.bio/wgsextract-cli"
REPO = "https://github.com/WGSExtract/wgsextract-cli"
NAV = [
    ("get.html", "Get WGS Extract"),
    ("files.html", "File types"),
    ("learn/index.html", "Learn"),
    ("docs.html", "Docs"),
]


def page(
    filename: str,
    title: str,
    description: str,
    body: str,
    *,
    current: str = "",
    scripts: tuple[str, ...] = (),
    stylesheet: str = "",
) -> str:
    """Render one page. `filename` may contain folders; chrome links get a ../ prefix."""
    r = "../" * filename.count("/")
    current = current or filename

    def active(href: str) -> str:
        return ' aria-current="page"' if href == current else ""

    nav = "\n".join(
        f'        <li><a href="{r}{href}"{active(href)}>{label}</a></li>'
        for href, label in NAV
    )
    full_title = "WGS Extract" if filename == "index.html" else f"{title} | WGS Extract"
    if "<pre" in body:
        scripts += (r + "copy.js",)
    script = "".join(
        f'  <script defer src="{escape(src)}"></script>\n' for src in scripts
    )
    extra = (
        f'\n  <link rel="stylesheet" href="{escape(stylesheet)}">' if stylesheet else ""
    )
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <link rel="canonical" href="{BASE_URL}/{escape(filename)}">
  <title>{escape(full_title)}</title>
  <meta name="description" content="{escape(description)}">
  <meta property="og:title" content="{escape(full_title)}">
  <meta property="og:description" content="{escape(description)}">
  <meta property="og:url" content="{BASE_URL}/{escape(filename)}">
  <meta property="og:image" content="{BASE_URL}/assets/social-preview.webp">
  <meta name="twitter:card" content="summary_large_image">
  <link rel="icon" href="{r}logo.svg" type="image/svg+xml">
  <link rel="icon" href="{r}favicon-32.png" type="image/png" sizes="32x32">
  <link rel="apple-touch-icon" href="{r}apple-touch-icon.png">
  <link rel="stylesheet" href="{r}style.css">{extra}
</head>
<body>
  <a class="skip" href="#main">Skip to content</a>
  <header class="site-header">
    <div class="wrap">
      <a class="site-name" href="{r}index.html"{active("index.html")}><img src="{r}logo.svg" alt="" width="28" height="28">WGS Extract</a>
      <nav class="site-nav" aria-label="Main">
        <ul>
{nav}
        </ul>
      </nav>
    </div>
  </header>
  <main id="main">
{body}
  </main>
  <footer class="site-footer">
    <div class="wrap">
      <p>WGS Extract is free, open-source software under the GPL-3.0-or-later licence.</p>
      <ul>
        <li><a href="{r}releases.html"{active("releases.html")}>Releases</a></li>
        <li><a href="{r}about.html"{active("about.html")}>About</a></li>
        <li><a href="{r}credits.html"{active("credits.html")}>Credits</a></li>
        <li><a href="{r}history.html"{active("history.html")}>History</a></li>
        <li><a href="{r}docs.html#report-a-problem">Report a problem</a></li>
        <li><a href="{r}privacy.html"{active("privacy.html")}>Privacy</a></li>
        <li><a href="{REPO}">Source code on GitHub</a></li>
      </ul>
    </div>
  </footer>
{script}</body>
</html>
"""


def doc_page(
    out_rel: str,
    title: str,
    body: str,
    current: str,
    crumbs: list[tuple[str, str]],
    description: str = "",
) -> str:
    """Wrap a body in the site chrome with a breadcrumb ("where am I")."""
    r = "../" * out_rel.count("/")
    trail = " / ".join(
        f'<a href="{r}{href}">{escape(label)}</a>' for href, label in crumbs
    )
    body_html = f"""    <div class="wrap doc-wrap">
      <nav class="breadcrumb" aria-label="Breadcrumb">{trail} / <span aria-current="page">{escape(title)}</span></nav>
      <article class="doc">
{body}
      </article>
    </div>"""
    return page(out_rel, title, description or title, body_html, current=current)
