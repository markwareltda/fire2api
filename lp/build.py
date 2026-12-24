"""Build the public GitHub Pages tree with Python's standard library."""

import re
from html.parser import HTMLParser
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import unquote, urljoin, urlsplit
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parent
SITE = "https://markwareltda.github.io/fire2api/"

# Only pages listed in the sitemap and these named files are public.
PUBLIC = {
    "404.html",
    "api/search.json",
    "assets/bridge.svg",
    "assets/content.css",
    "assets/docs.css",
    "assets/docs.js",
    "assets/fire2api-logo.svg",
    "assets/fonts/InstrumentSans.woff2",
    "assets/fonts/JetBrainsMono-Regular.woff2",
    "assets/fonts/OFL-InstrumentSans.txt",
    "assets/fonts/OFL-JetBrainsMono.txt",
    "assets/icons.svg",
    "assets/landing.css",
    "assets/landing.js",
    "assets/LICENSE-Lucide.txt",
    "assets/og-open-source.png",
    "assets/site.css",
    "assets/uuid.js",
    "llms-full.txt",
    "llms.txt",
    "robots.txt",
    "sitemap.xml",
}


class Page(HTMLParser):
    def __init__(self, body: str):
        super().__init__()
        self.links: set[str] = set()
        self.ids: set[str] = set()
        self.feed(body)
        self.close()

    def handle_starttag(self, tag, attrs):
        for key, value in attrs:
            if key in ("href", "src") and value:
                self.links.add(value)
            if key == "id" and value:
                self.ids.add(value)


def read_public(name: str) -> bytes:
    source = ROOT / name
    if source.resolve(strict=True) != source or not source.is_file():
        raise ValueError(f"Arquivo público inválido ou link simbólico em {name}")
    return source.read_bytes()


def collect() -> dict[str, bytes]:
    files = {name: read_public(name) for name in sorted(PUBLIC)}
    xml = files["sitemap.xml"].decode()
    if "<!DOCTYPE" in xml:
        raise ValueError("O sitemap não pode declarar DTD")
    sitemap = ElementTree.fromstring(xml)  # noqa: S314 - local UTF-8 file, DTD rejected above
    for loc in sitemap.iterfind(".//{*}loc"):
        url = loc.text or ""
        path = url.removeprefix(SITE)
        if not url.startswith(SITE) or not re.fullmatch(
            r"(?:(?:conteudo|docs|en|spdata|tools)/(?:[a-z0-9-]+/)*)?", path
        ):
            raise ValueError(f"URL inválida no sitemap em {loc.text}")
        name = path + "index.html"
        files[name] = read_public(name)
    if "index.html" not in files:
        raise ValueError("Página inicial ausente no sitemap")
    return files


def validate_links(files: dict[str, bytes]) -> None:
    site = urlsplit(SITE)
    pages = {name: Page(data.decode()) for name, data in files.items() if name.endswith(".html")}
    links = {name: page.links for name, page in pages.items()}
    for name, data in files.items():
        if name.endswith(".css"):
            links[name] = set(re.findall(r"""url\(\s*["']?([^"')]+)""", data.decode()))
    for name, references in links.items():
        for ref in sorted(references):
            url = urlsplit(urljoin(SITE + name, ref))
            if url.netloc != site.netloc:
                continue
            target = unquote(url.path).removeprefix(site.path)
            if not target or target.endswith("/"):
                target += "index.html"
            if target not in files or (
                url.fragment and target in pages and unquote(url.fragment) not in pages[target].ids
            ):
                raise ValueError(f"Link interno inválido em {name} ({ref})")


def build() -> None:
    files = collect()
    validate_links(files)
    out = ROOT / "out"
    if out.resolve() != out or (out.exists() and not out.is_dir()):
        raise ValueError("lp/out precisa ser um diretório local")
    with TemporaryDirectory(dir=ROOT, prefix=".out-") as temp:
        stage = Path(temp) / "site"
        previous = Path(temp) / "previous"
        for name, data in files.items():
            destination = stage / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(data)
        if out.exists():
            out.rename(previous)
        try:
            stage.rename(out)
        except OSError:
            if previous.exists():
                previous.rename(out)
            raise
    print(f"{len(files)} arquivos públicos gerados em {out}")


if __name__ == "__main__":
    build()
