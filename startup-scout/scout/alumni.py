"""Startups, die schon bei uns waren (ZEBRA-Programme), aus dem Scouting heraushalten.

Quelle ist die Seite "Unsere Startups" auf zebra-startups.de. Die Liste dort wird per JavaScript aus der
WordPress-Schnittstelle geladen (Divi-"Projekte"); genau diese Schnittstelle lesen wir hier direkt aus.
Pro Projekt steht die Website des Startups im Kurztext (excerpt).

Abgeglichen wird über die Domain und zusätzlich über den Namen (falls ein Startup die Domain gewechselt hat).
Ist die Seite nicht erreichbar, läuft der Scout normal weiter (nur mit Warnung).
"""
import html
import json
import re
import unicodedata

from .net import domain_of, host_only

URL_RE = re.compile(r"""https?://[^\s"'<>]+""", re.I)
BARE_DOMAIN_RE = re.compile(r"\b(?:www\.)?([a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:de|com|eu|io|ai|bio|net|org|tech|app|energy|nrw|co|at|ch))\b", re.I)
# Firmen-Websites, die keine Startup-Domains sind (z. B. Links auf Social Media)
IGNORE_HOSTS = ("linkedin.com", "instagram.com", "facebook.com", "youtube.com", "x.com", "twitter.com",
                "zebra-startups.de", "startupvillage.nrw")


def norm_name(name: str) -> str:
    """Vergleichbarer Name: klein, ohne Akzente, ohne Rechtsform und Sonderzeichen ("requAIre GmbH" -> "requaire")."""
    s = unicodedata.normalize("NFKD", html.unescape(name or "")).encode("ascii", "ignore").decode().lower()
    s = re.sub(r"\b(gmbh|ug|haftungsbeschrankt|ag|gbr|e\.?\s?v|ltd|inc|s\.?r\.?l|co\.?\s?kg|kg)\b", " ", s)
    return re.sub(r"[^a-z0-9]", "", s)


def _domains_in(text: str):
    text = html.unescape(text or "")
    found = {domain_of(u) for u in URL_RE.findall(text)}
    found |= {m.lower() for m in BARE_DOMAIN_RE.findall(text)}
    out = set()
    for d in found:
        h = host_only(d)
        if h.startswith("www."):
            h = h[4:]
        if h.startswith("ww."):  # Tippfehler wie "ww.firma.com" auf der Seite abfangen
            h = h[3:]
        if h and not any(h == i or h.endswith("." + i) for i in IGNORE_HOSTS):
            out.add(h)
    return out


def parse(items):
    """Projekte der WordPress-Schnittstelle -> (Domains, Namen)."""
    domains, names = set(), set()
    for it in items or []:
        title = (it.get("title") or {}).get("rendered", "") if isinstance(it.get("title"), dict) else str(it.get("title") or "")
        excerpt = (it.get("excerpt") or {}).get("rendered", "") if isinstance(it.get("excerpt"), dict) else str(it.get("excerpt") or "")
        n = norm_name(re.sub(r"<[^>]+>", " ", title))
        if len(n) >= 3:
            names.add(n)
        domains |= _domains_in(excerpt)
    return domains, names


def load(fetcher, cfg: dict):
    """Gibt (Domains, Namen, Statuszeile) zurück. Bei Fehlern leere Mengen."""
    c = cfg.get("bereits_bei_uns", {}) or {}
    if not c.get("enabled"):
        return set(), set(), ""
    api = c.get("api", "https://zebra-startups.de/wp-json/wp/v2/project")
    items = []
    for page in range(1, int(c.get("max_pages", 20)) + 1):
        res = fetcher.get(f"{api}?per_page=100&page={page}&_fields=title,excerpt")
        if not res:
            break  # nach der letzten Seite antwortet WordPress mit Fehler 400
        try:
            batch = json.loads(res[0])
        except ValueError:
            break
        if not isinstance(batch, list) or not batch:
            break
        items += batch
        if len(batch) < 100:
            break
    domains, names = parse(items)
    extra = [x.strip().lower() for x in c.get("zusaetzlich", []) or [] if x.strip()]
    for x in extra:  # manuell ergänzte Startups (Domain oder Name)
        (domains if "." in x else names).add(x if "." in x else norm_name(x))
    if not items:
        msg = "Abgleich 'bereits bei uns': Website nicht erreichbar – dieser Lauf ohne Abgleich."
        print(f"::warning::{msg}")
        return domains, names, msg
    msg = f"Abgleich 'bereits bei uns': {len(items)} Startups von der Website ({len(domains)} Domains)"
    print(msg)
    return domains, names, msg


def matches(domain: str, name: str, domains: set, names: set) -> bool:
    h = host_only(domain or "")
    if h.startswith("www."):
        h = h[4:]
    if h and any(h == d or h.endswith("." + d) for d in domains):
        return True
    n = norm_name(name)
    return len(n) >= 4 and n in names
