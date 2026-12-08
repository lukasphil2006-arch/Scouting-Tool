"""Optionale KI-Prüfung der vorgefilterten Kandidaten (OpenAI-kompatible Schnittstelle, Standard: Mistral).

- Läuft nur, wenn in config.yaml `ai.enabled: true` steht UND der API-Schlüssel als Umgebungsvariable
  (GitHub-Secret, Standard: AI_API_KEY) gesetzt ist. Sonst bleibt alles regelbasiert.
- Geschickt wird nur öffentlicher Text von Startseite / "Über uns" (kein Impressum, keine Personennamen).
- Fällt die KI aus (Limit, Netzwerk, Fehler), läuft der Scout regelbasiert weiter.
"""
import json
import os
import re
import time

import requests

SYSTEM = """Du prüfst Firmen-Websites für das Startup-Scouting eines Gründerzentrums.
Antworte ausschließlich mit JSON im Format {"results": [...]}, ein Objekt pro Firma, gleiche Reihenfolge, mit:
  "id": die übergebene id,
  "ist_startup": true nur bei einem jungen, innovativen, wachstumsorientierten Unternehmen (in der Regel jünger als
     10 Jahre, eigenes Produkt/Technologie). false bei: etablierten Firmen/Konzernen, Agenturen, Beratungen, Kanzleien,
     Handwerk/Fertigung im Kundenauftrag, Forschungsinstituten, Hochschulen, Behörden, Verbänden, Netzwerken,
     Inkubatoren/Acceleratoren, Investoren, Medien, Events, Bildungsträgern, Shops ohne eigene Innovation, Spam,
  "sicherheit": "hoch", "mittel" oder "niedrig",
  "grund": ein kurzer deutscher Satz, warum (max. 20 Wörter),
  "name": der Firmen- bzw. Produktname, wie er sich selbst nennt (ohne Slogan, ohne Rechtsform),
  "beschreibung": 1–2 sachliche deutsche Sätze, was die Firma anbietet und für wen (max. 40 Wörter, keine Werbesprache),
  "kategorie": "Greentech", "Impact", "Deeptech" oder "Weitere",
  "land": Land des Firmensitzes auf Deutsch oder "" wenn unklar,
  "stadt": Stadt des Firmensitzes oder "" wenn unklar,
  "gruendungsjahr": Zahl oder null, wenn nicht erkennbar,
  "phase": "Idee / Gründung", "Pre-Seed / Prototyp", "Seed", "Wachstum" oder "unbekannt".
Greentech = Klima, Energie, Kreislaufwirtschaft, Umwelt. Impact = gesellschaftlicher/sozialer Mehrwert als Kern.
Deeptech = eigene wissenschaftlich-technische Innovation (Materialien, Photonik, Quanten, Biotech, Robotik, Raumfahrt,
  neue Hardware/Sensorik …). Reine Software-, KI- oder SaaS-Anwendungen (z. B. für Finanzen, Recruiting, Vertrieb,
  Verwaltung) ohne eigene Forschungstechnologie sind NICHT Deeptech, sondern "Weitere" – außer ihr Kern ist Klima/Umwelt
  (Greentech) oder gesellschaftlicher Nutzen (Impact).
Phase nur nach klaren Belegen im Text: Idee / Gründung = in Gründung, Gründungsstipendium (z. B. EXIST), noch kein Produkt;
  Pre-Seed / Prototyp = Prototyp, MVP, Pilotkunden, Pre-Seed-Runde; Seed = Seed-Runde, erstes Produkt am Markt mit Kunden;
  Wachstum = eine Series-A-, Series-B- oder spätere Runde wird genannt, ODER mehrere harte Belege zusammen:
  Finanzierung ab ca. 10 Mio. €, Serienproduktion bzw. Rollout in mehreren Ländern, deutlich mehr als 30 Mitarbeitende.
  Kunden, Referenzen, internationale Ausrichtung oder Wörter wie "Skalierung"/"Wachstum" allein reichen NICHT:
  ein Produkt am Markt mit Kunden ohne solche Belege ist "Seed".
  Pläne ("wir wollen …") sind kein Beleg. Im Zweifel die frühere Phase wählen oder "unbekannt".
  Gründungsjahr auch aus Formulierungen wie "seit 2015", "founded in 2015", "© 2015–…" oder Jubiläen ablesen.
Fehlende Angaben (kein Gründungsjahr, keine Finanzierung, wenig Text) sind KEIN Grund für ist_startup false:
  wirkt die Firma jung und hat ein eigenes Produkt/eine eigene Technologie, dann ist_startup true (ggf. sicherheit "niedrig").
  ist_startup false nur bei positiven Belegen für einen der oben genannten Ausschlussgründe.
Etablierte Firma statt Startup (ist_startup false oder höchstens "niedrig"): erkennbar älter als 10 Jahre, deutlich mehr als
  50 Mitarbeitende, mehrere internationale Standorte, Series B oder später, Konzernbeteiligung/Übernahme, lange Produkthistorie.
Erfinde nichts: wenn etwas nicht im Text steht, leer lassen bzw. null."""


class AIUnavailable(Exception):
    pass


class BatchFailed(Exception):
    """Nur dieser Block ging schief (z. B. ungültiges JSON) – weitermachen."""


class Checker:
    def __init__(self, cfg: dict):
        a = cfg.get("ai", {}) or {}
        self.cfg = a
        self.key = os.environ.get(a.get("key_env", "AI_API_KEY"), "")
        self.enabled = bool(a.get("enabled")) and bool(self.key)
        self.url = a.get("base_url", "https://api.mistral.ai/v1/chat/completions")
        models = a.get("models") or [a.get("model", "mistral-small-latest")]
        self.models = [m for m in models if m]
        self.model = self.models[0]
        self.batch = int(a.get("batch_size", 6))
        self.chars = int(a.get("max_chars_per_site", 2500))
        self.delay = float(a.get("delay_s", 1.5))
        self.max_calls = int(a.get("max_calls", 120))
        self.calls = 0
        self.failed = False
        self.checked = 0
        if not a.get("enabled"):
            self.status = "KI-Prüfung ausgeschaltet (config.yaml: ai.enabled)"
        elif not self.key:
            self.status = f"KI-Prüfung aus: Secret {a.get('key_env', 'AI_API_KEY')} ist im Lauf nicht angekommen"
        else:
            self.status = "KI-Prüfung aktiv, aber keine Kandidaten"
        if a.get("enabled") and not self.key:
            print(self.status)

    def _post(self, messages):
        headers = {"Authorization": f"Bearer {self.key}", "Content-Type": "application/json"}
        err = ""
        for attempt in range(6 + 2 * len(self.models)):
            body = {"model": self.model, "messages": messages, "temperature": 0.1,
                    "response_format": {"type": "json_object"}}
            time.sleep(self.delay)
            try:
                r = requests.post(self.url, headers=headers, json=body, timeout=120)
            except requests.RequestException as exc:
                err = str(exc)
                time.sleep(10)
                continue
            if r.status_code == 200:
                return r.json()["choices"][0]["message"]["content"]
            err = f"HTTP {r.status_code}: {r.text[:200]}"
            low = r.text.lower()
            # Modell gibt es (nicht mehr) -> nächstes Modell aus der Liste probieren
            if r.status_code in (400, 404) and ("model_not_found" in low or "decommissioned" in low
                                                or "does not exist" in low) and len(self.models) > 1:
                print(f"Modell {self.model} nicht verfügbar, versuche {self.models[1]}")
                self.models.pop(0)
                self.model = self.models[0]
                continue
            if r.status_code in (400, 413, 422):
                raise BatchFailed(err)
            if r.status_code in (401, 402, 403, 404):
                raise AIUnavailable(err)
            # 429 / 5xx: so lange warten, wie der Anbieter sagt (max. 2 Minuten), sonst aufgeben
            try:
                wait = float(r.headers.get("retry-after", 0)) or 15 * (attempt + 1)
            except ValueError:
                wait = 15 * (attempt + 1)
            daily = wait > 120 or "per day" in low or "(tpd)" in low or "(rpd)" in low
            if daily and len(self.models) > 1:
                # Groq-Limits gelten pro Modell: beim nächsten Modell der Liste weitermachen
                print(f"Tageslimit für {self.model} erreicht, weiter mit {self.models[1]}")
                self.models.pop(0)
                self.model = self.models[0]
                continue
            if daily:
                raise AIUnavailable(f"Tageslimit erreicht ({err})")
            time.sleep(wait)
        raise AIUnavailable(err)

    def _payload(self, items):
        out = []
        for i, it in enumerate(items):
            txt = re.sub(r"\s+", " ", it.get("about_text") or it.get("text") or "")[: self.chars]
            out.append({"id": i, "website": it["domain"], "seitentitel_name": it["name"],
                        "ort_laut_regeln": " ".join(x for x in (it.get("plz"), it.get("city")) if x),
                        "land_laut_regeln": it.get("country", ""), "text": txt})
        return out

    def check(self, items):
        """Gibt pro Eintrag ein dict (oder None) zurück. Bricht nie den Lauf ab."""
        results = [None] * len(items)
        if not self.enabled or self.failed:
            return results
        for start in range(0, len(items), self.batch):
            if self.calls >= self.max_calls:
                print(f"KI-Prüfung: Höchstzahl von {self.max_calls} Anfragen erreicht, Rest bleibt regelbasiert.")
                break
            chunk = items[start:start + self.batch]
            msgs = [{"role": "system", "content": SYSTEM},
                    {"role": "user", "content": json.dumps({"firmen": self._payload(chunk)}, ensure_ascii=False)}]
            try:
                self.calls += 1
                data = json.loads(self._post(msgs))
            except AIUnavailable as exc:
                print(f"::warning::KI-Prüfung nicht verfügbar ({exc}). Der Lauf geht regelbasiert weiter.")
                self.failed = True
                self.status = f"KI-Prüfung fehlgeschlagen nach {self.checked} Einträgen: {str(exc)[:160]}"
                break
            except BatchFailed as exc:
                print(f"KI: Block übersprungen ({str(exc)[:120]})")
                continue
            except (ValueError, KeyError, TypeError) as exc:
                print(f"KI-Antwort nicht lesbar ({exc}), dieser Block bleibt regelbasiert.")
                continue
            res = data.get("results", data if isinstance(data, list) else [])
            for j, r in enumerate(res if isinstance(res, list) else []):
                idx = r.get("id", j) if isinstance(r, dict) else j
                if isinstance(r, dict) and isinstance(idx, int) and 0 <= idx < len(chunk):
                    results[start + idx] = r
            self.checked = sum(1 for x in results if x)
            print(f"  KI: {min(start + self.batch, len(items))}/{len(items)} geprüft")
        if not self.failed:
            self.status = f"KI-Prüfung: {self.checked} von {len(items)} Kandidaten geprüft ({self.model})"
        return results


def apply(info: dict, r: dict, cfg: dict, this_year: int):
    """KI-Ergebnis in den Eintrag übernehmen und Bereich (focus/other/review/None) anpassen."""
    if not r:
        return
    a = cfg.get("ai", {}) or {}
    sure = str(r.get("sicherheit", "")).lower()
    grund = str(r.get("grund") or "").strip()
    is_startup = r.get("ist_startup")
    info["ai_note"] = f'{"Startup" if is_startup else "kein Startup"} ({sure or "?"}): {grund}'.strip()

    name = str(r.get("name") or "").strip()
    if 1 < len(name) <= 60:
        info["name"] = name
    desc = str(r.get("beschreibung") or "").strip()
    if len(desc) >= 20:
        info["description"] = desc[:400]
    land, stadt = str(r.get("land") or "").strip(), str(r.get("stadt") or "").strip()
    if land:
        info["country"] = land
        if land != "Deutschland":
            info["plz"] = ""
    if stadt and (not info.get("city") or land and land != "Deutschland"):
        info["city"] = stadt
    yr = r.get("gruendungsjahr")
    if isinstance(yr, int) and 1900 <= yr <= this_year and not info.get("founded"):
        info["founded"] = yr
        info["age"] = this_year - yr
        flt = cfg["filters"]
        if yr < flt["founded_from"] or info["age"] > flt["max_age_years"]:
            info["reject_reason"] = f"zu alt (KI: gegründet {yr})"
            info["bucket"] = None
            return
        info["warum"] = " · ".join([f"gegründet {yr}"] + [w for w in (info.get("warum") or "").split(" · ") if w])

    # Phase: belegte KI-Phase hat Vorrang vor dem Stichwort-Treffer
    ph = str(r.get("phase") or "").strip()
    phases = [p["name"] for p in cfg["phases"]]
    if a.get("trust_phase", True) and ph in phases and ph != info.get("phase"):
        bonus = cfg.get("phase_bonus", {})
        old = info.get("phase") or "unbekannt"
        info["score"] = (info.get("score") or 0) - bonus.get(old, 0) + bonus.get(ph, 0)
        info["warum"] = " · ".join([ph if w == old else w for w in (info.get("warum") or "").split(" · ") if w]
                                   + ([] if old != "unbekannt" else [ph]))
        info["phase"] = ph
    kat = str(r.get("kategorie") or "").strip().lower()
    if kat in cfg["focus_themes"]:
        info["ai_category"] = kat
        if kat not in info["themes"]:
            info["themes"] = [kat] + info["themes"]
    elif kat == "weitere":
        info["ai_category"] = "weitere"

    if is_startup is False and sure in ("hoch", "mittel", ""):
        info["reject_reason"] = f"KI: kein Startup – {grund}"
        info["bucket"] = None
        return
    if is_startup is False:  # unsicher -> zum Prüfen
        info["review_notes"] = "; ".join(x for x in [info.get("review_notes"), f"KI unsicher: {grund}"] if x)
        if info["bucket"] in ("focus", "other"):
            info["review_of"], info["bucket"] = info["bucket"], "review"
        return
    # Quelle mischt Startups und etablierte Firmen (streng: true) und auch die KI fand kein Gründungsjahr -> bleibt zum Prüfen
    strict_open = info.get("strict") and not info.get("founded")
    if is_startup and sure in ("hoch", "mittel") and info["bucket"] == "review" and a.get("confirm_review", True) \
            and not strict_open:
        # KI bestätigt einen Grenzfall der Regeln -> doch in die Liste
        info["bucket"] = info.get("review_of") or "other"
        info["review_notes"] = ""
    if is_startup and kat in cfg["focus_themes"] and info["bucket"] == "other":
        info["bucket"] = "focus"
    if is_startup and kat == "weitere" and info["bucket"] == "focus" and a.get("trust_category", True):
        info["bucket"] = "other"
        info["themes"] = []
