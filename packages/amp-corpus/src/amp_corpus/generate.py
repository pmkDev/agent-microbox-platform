# The corpus is typeset text: en dashes, typographic apostrophes, Turkish dotless i.
# ruff: noqa: RUF001, RUF002
"""The corpus generator: about 200 invented job postings with planted, labelled PII.

``amp-corpus-generate`` rewrites ``data/postings.jsonl``. It is seeded, so the same code
always writes the same corpus; a test checks that the committed file is exactly what it
writes. Change the corpus here, never by hand, and move the eval baselines in the same
change (ADR-0008: the corpus is maintained as code).

Nothing in it is real. Companies and places are invented (the tools postings ask for are
real products); people are random combinations of common given names and surnames. The
planted values are fictional by construction where a reserved range exists:

- e-mail addresses are on ``example.com``, ``example.org`` and ``example.net`` (RFC 2606),
  usually on an invented company subdomain such as ``kranichsand.example.com``. Not
  ``.test``: Presidio rejects a domain without a public suffix, which no real address has.
- UK phone numbers are from Ofcom's geographic ranges for drama (never assigned).
- German IBANs carry a valid ISO 7064 check (a detector discards an invalid one, so an
  invalid IBAN would test nothing) but a bank code starting with 0, which no German bank
  code has (the first digit is the clearing area, 1 to 8).
- German phone numbers are Bundesnetzagentur drama numbers, reserved for media
  productions: the Berlin block 030 23125 000-999, the mobile block 0171 39200 00-99, and
  numbers whose subscriber part starts with 0 right after the area code, which no German
  subscriber number does.
"""

import argparse
import random
import re
import string
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from amp_corpus import PiiLabel, Posting, Salary, corpus_file, dumps

SEED = 20261219
POSTINGS_PER_LANGUAGE = 100


@dataclass(frozen=True)
class _Planted:
    entity_type: str
    value: str


_Segment = str | _Planted
_Rich = list[_Segment]


def _fill(template: str, **values: str | _Planted | _Rich) -> _Rich:
    """``template`` with ``{name}`` placeholders replaced; planted values stay marked."""
    rich: _Rich = []
    for index, part in enumerate(re.split(r"\{(\w+)\}", template)):
        if index % 2 == 0:
            if part:
                rich.append(part)
            continue
        value = values[part]
        if isinstance(value, list):
            rich.extend(value)
        else:
            rich.append(value)
    return rich


def _join(parts: Sequence[_Rich], separator: str) -> _Rich:
    joined: _Rich = []
    for index, part in enumerate(parts):
        if index:
            joined.append(separator)
        joined.extend(part)
    return joined


def _plain(rich: _Rich) -> str:
    return "".join(s if isinstance(s, str) else s.value for s in rich)


def _labelled(rich: _Rich) -> tuple[str, tuple[PiiLabel, ...]]:
    text: list[str] = []
    labels: list[PiiLabel] = []
    position = 0
    for segment in rich:
        value = segment if isinstance(segment, str) else segment.value
        if isinstance(segment, _Planted):
            labels.append(PiiLabel(segment.entity_type, position, position + len(value), value))
        text.append(value)
        position += len(value)
    return "".join(text), tuple(labels)


# --- People ------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Person:
    first: str
    last: str
    female: bool

    @property
    def full(self) -> _Planted:
        return _Planted("PERSON", f"{self.first} {self.last}")

    @property
    def given(self) -> _Planted:
        return _Planted("PERSON", self.first)

    @property
    def surname(self) -> _Planted:
        return _Planted("PERSON", self.last)


_GERMAN_FEMALE = (
    "Lena", "Anna-Lena", "Katharina", "Miriam", "Jana", "Sophie", "Aylin", "Friederike",
    "Johanna", "Leonie", "Marlene", "Doris", "Svenja", "Elif", "Ute", "Greta", "Nele",
    "Hanna", "Magdalena", "Zeynep",
)  # fmt: skip
_GERMAN_MALE = (
    "Jonas", "Tobias", "Lukas", "Florian", "Matthias", "Jörg", "Björn", "Emre", "Niklas",
    "Hans-Peter", "Moritz", "Jürgen", "Kai", "Malte", "Sören", "Till", "Yusuf", "Klaus",
    "Benedikt", "Ole",
)  # fmt: skip
_GERMAN_SURNAMES = (
    "Albers", "Brenner", "Dörfler", "Engelhaupt", "Fuchslocher", "Gärtner", "Haberland", "Iske",
    "Kaltenbach", "Lorenz", "Möller", "Neuhalm", "Oberländer", "Pfeiffer", "Quast",
    "Reinholz", "Sauter", "Thalmann", "Ulbrich", "Vogt", "Wendland", "Yıldız", "Zander",
    "Özdemir", "Weißenborn", "Krüger-Albers", "von Hagen", "Kowalczyk", "Schulte-Bräuning",
    "Nguyen", "Lindqvist", "Hoffmeister",
)  # fmt: skip
_ENGLISH_FEMALE = (
    "Priya", "Amelia", "Chloe", "Aisha", "Hannah", "Siobhan", "Mei Lin", "Grace", "Fatima",
    "Zoe", "Imogen", "Niamh", "Tamsin", "Abigail", "Yasmin", "Eleanor", "Rosie", "Ngozi",
)  # fmt: skip
_ENGLISH_MALE = (
    "Oliver", "Daniel", "Marcus", "Tom", "Kwame", "Rhys", "Liam", "Arjun", "Ewan", "Samuel",
    "Callum", "Hamish", "Tariq", "George", "Declan", "Femi", "Owen", "Rory",
)  # fmt: skip
_ENGLISH_SURNAMES = (
    "Raman", "Whitfield", "Okafor", "Hartley", "Chen", "Pemberton", "Adeyemi", "O'Neill",
    "Fairbairn", "Holloway", "Nakamura", "Ashworth", "Kowalski", "McAllister", "Brennan",
    "Osei", "Llewellyn", "Patel-Hughes", "Garside", "Mensah", "Featherstone", "Doyle",
    "Iqbal", "Ramsbottom", "Thackeray", "Abernethy",
)  # fmt: skip


def _person(rng: random.Random, language: str) -> _Person:
    female = rng.random() < 0.5
    if language == "de":
        first = rng.choice(_GERMAN_FEMALE if female else _GERMAN_MALE)
        return _Person(first, rng.choice(_GERMAN_SURNAMES), female)
    first = rng.choice(_ENGLISH_FEMALE if female else _ENGLISH_MALE)
    return _Person(first, rng.choice(_ENGLISH_SURNAMES), female)


def _genitive(person: _Person, language: str) -> _Rich:
    """``Lenas`` or ``Jonas’`` in German, ``Priya's`` in English; the label is the name."""
    if language == "de":
        ending = "’" if person.first[-1] in "sxzß" else "s"
        return [person.given, ending]
    return [person.given, "'s"]


# --- Companies, places, roles ------------------------------------------------------------


@dataclass(frozen=True)
class _Company:
    name: str
    domain: str
    field: str


_GERMAN_COMPANIES = (
    _Company("Nordlichtel Software GmbH", "nordlichtel.example.com", "software"),
    _Company("Wolkenkai Cloud GmbH", "wolkenkai.example.net", "software"),
    _Company("Blauwalden Analytics GmbH", "blauwalden.example.com", "data"),
    _Company("Sandhafener Finanz AG", "sandhafener-finanz.example.org", "finance"),
    _Company("Feldmoor Energie GmbH", "feldmoor.example.net", "finance"),
    _Company("Kranichsand Logistik AG", "kranichsand.example.com", "logistics"),
    _Company("Brücksteiner Bau GmbH & Co. KG", "bruecksteiner.example.org", "logistics"),
    _Company("Tannenmoos Pflege gGmbH", "tannenmoos.example.org", "care"),
    _Company("Lindgrünau Gesundheit GmbH", "lindgruenau.example.com", "care"),
    _Company("Morgentauwerk Medien GmbH", "morgentauwerk.example.net", "marketing"),
    _Company("Eisvogelhaus Robotics GmbH", "eisvogelhaus.example.com", "data"),
    _Company("Haselbrucker Kaffeerösterei", "haselbrucker.example.org", "marketing"),
)
_ENGLISH_COMPANIES = (
    _Company("Quillstone Software Ltd", "quillstone.example.com", "software"),
    _Company("Owlbrook Games Ltd", "owlbrook.example.net", "software"),
    _Company("Copperkettle Data Ltd", "copperkettle.example.com", "data"),
    _Company("Brightmoor Robotics plc", "brightmoor.example.org", "data"),
    _Company("Hollowmere Bank plc", "hollowmere.example.com", "finance"),
    _Company("Larkspur & Vane Consulting LLP", "larkspurvane.example.net", "finance"),
    _Company("Gannetfield Freight Ltd", "gannetfield.example.org", "logistics"),
    _Company("Pinecastle Energy Ltd", "pinecastle.example.com", "logistics"),
    _Company("Mistlefen Health Ltd", "mistlefen.example.org", "care"),
    _Company("Fernhollow Care Homes", "fernhollow.example.net", "care"),
    _Company("Tidewick Media Ltd", "tidewick.example.com", "marketing"),
    _Company("Saltwhistle Studio", "saltwhistle.example.org", "marketing"),
)
_GERMAN_CITIES = (
    "Haselbrück", "Kranichsee", "Moorbachtal", "Ostwaldenau", "Birkenhain-Süd",
    "Seewiesen am Rhein", "Lerchenfurt", "Altkiefern", "Neumöwenhof", "Fichtelsheim",
)  # fmt: skip
_ENGLISH_CITIES = (
    "Brightwater", "Eastholm", "Kingsmere", "Larkhaven", "Port Elsby", "Westmarsh",
    "Saltcombe Bay", "Thistlebury", "Ashford Vale", "Northwick-on-Sea",
)  # fmt: skip
_GERMAN_STREETS = (
    "Hafenstraße", "Mühlweg", "Am Lindenhof", "Kirchgasse", "Industriering",
    "Uferpromenade", "Kastanienallee", "Zum Wasserturm",
)  # fmt: skip
_ENGLISH_STREETS = (
    "Quarry Lane", "Harbour Road", "Mill Street", "Station Approach", "Ropewalk",
    "Foundry Yard", "Chapel Row", "Wharf Side",
)  # fmt: skip


@dataclass(frozen=True)
class _Field:
    titles: tuple[str, ...]
    about: tuple[str, ...]
    tasks: tuple[str, ...]
    requirements: tuple[str, ...]
    salary: tuple[int, int]


_GERMAN_FIELDS = {
    "software": _Field(
        titles=(
            "Senior Backend-Entwickler:in (m/w/d) Python",
            "Frontend-Entwickler (m/w/d) React",
            "DevOps Engineer (w/m/d)",
            "Softwareentwickler:in Embedded (m/w/d)",
        ),
        about=(
            "{company} entwickelt Software für die Planung von Wartungseinsätzen. "
            "Rund 60 Menschen arbeiten bei uns in kleinen, selbstständigen Teams.",
            "Wir bauen bei {company} eine Plattform, über die Stadtwerke ihre Netze steuern. "
            "Unser Code läuft in drei Rechenzentren und wird täglich ausgeliefert.",
        ),
        tasks=(
            "Entwicklung und Betrieb unserer Python-Services",
            "Code-Reviews und Pair-Programming im Team",
            "Automatisierung unserer Build- und Deploy-Pipelines",
            "Mitgestaltung der Architektur neuer Produktbereiche",
            "Rufbereitschaft im Wechsel, etwa eine Woche pro Quartal",
            "Gemeinsame Planung mit Produktmanagement und Design",
        ),
        requirements=(
            "Mehrjährige Erfahrung mit Python oder TypeScript",
            "Sicherer Umgang mit Git, Linux und Containern",
            "Erfahrung mit relationalen Datenbanken, idealerweise PostgreSQL",
            "Freude an Tests und sauberer Dokumentation",
            "Sehr gute Deutsch- und gute Englischkenntnisse",
            "Abgeschlossenes Studium der Informatik oder vergleichbare Erfahrung",
        ),
        salary=(55000, 85000),
    ),
    "data": _Field(
        titles=(
            "Data Engineer (m/w/d)",
            "Data Scientist (w/m/d) Prognosemodelle",
            "Machine-Learning-Ingenieur:in Bildverarbeitung",
        ),
        about=(
            "{company} hilft mittelständischen Herstellern, ihre Maschinendaten zu nutzen. "
            "Unsere Modelle sagen Ausfälle voraus, bevor sie passieren.",
            "Bei {company} bauen wir Sensorik und Software für autonome Lagerroboter.",
        ),
        tasks=(
            "Aufbau und Pflege von Datenpipelines",
            "Entwicklung von Prognosemodellen mit Kunden aus der Industrie",
            "Bewertung der Datenqualität und Monitoring der Modelle",
            "Visualisierung von Ergebnissen für Fachabteilungen",
            "Betreuung unserer Datenplattform in der Cloud",
        ),
        requirements=(
            "Sehr gute Kenntnisse in SQL und Python",
            "Erfahrung mit Spark, dbt oder vergleichbaren Werkzeugen",
            "Solides Verständnis von Statistik",
            "Analytisches Denken und eine strukturierte Arbeitsweise",
            "Gute Deutschkenntnisse (mindestens C1)",
        ),
        salary=(58000, 90000),
    ),
    "finance": _Field(
        titles=(
            "Finanzbuchhalter:in in Teilzeit (m/w/d)",
            "Controller (m/w/d)",
            "Sachbearbeitung Kreditorenbuchhaltung (w/m/d)",
        ),
        about=(
            "{company} ist ein regionaler Anbieter mit über 300 Beschäftigten "
            "und Kundinnen und Kunden in ganz Norddeutschland.",
            "Seit über 40 Jahren steht {company} für solide Finanzen und kurze Wege.",
        ),
        tasks=(
            "Kontierung und Buchung laufender Geschäftsvorfälle",
            "Mitwirkung bei Monats- und Jahresabschlüssen",
            "Abstimmung der Debitoren- und Kreditorenkonten",
            "Erstellung von Auswertungen für die Geschäftsführung",
            "Zusammenarbeit mit Steuerberatung und Wirtschaftsprüfung",
        ),
        requirements=(
            "Abgeschlossene kaufmännische Ausbildung oder Studium",
            "Mehrjährige Berufserfahrung in der Buchhaltung",
            "Sicherer Umgang mit DATEV und Excel",
            "Sorgfalt, Zuverlässigkeit und Diskretion",
            "Kenntnisse im HGB",
        ),
        salary=(42000, 68000),
    ),
    "logistics": _Field(
        titles=(
            "Fachkraft für Lagerlogistik (m/w/d)",
            "Disponent:in Nahverkehr",
            "Projektleiter:in Tiefbau (m/w/d)",
            "Berufskraftfahrer CE (m/w/d)",
        ),
        about=(
            "{company} betreibt vier Standorte und beliefert Handel und Industrie "
            "in der ganzen Region.",
            "Mit über 120 Mitarbeitenden plant und baut {company} Infrastruktur "
            "für Kommunen und Versorger.",
        ),
        tasks=(
            "Annahme, Prüfung und Einlagerung von Waren",
            "Planung von Touren und Einsatz der Fahrzeuge",
            "Kommissionierung und Verladung",
            "Abstimmung mit Kunden, Subunternehmern und Behörden",
            "Pflege der Bestände im Warenwirtschaftssystem",
        ),
        requirements=(
            "Abgeschlossene Ausbildung in Logistik oder Bau",
            "Staplerschein oder die Bereitschaft, ihn zu erwerben",
            "Führerschein Klasse B, für Fahrer:innen CE mit Modulen",
            "Teamgeist und Belastbarkeit",
            "Bereitschaft zur Schichtarbeit",
        ),
        salary=(36000, 62000),
    ),
    "care": _Field(
        titles=(
            "Pflegefachkraft (m/w/d) Vollzeit oder Teilzeit",
            "Medizinische:r Fachangestellte:r (MFA)",
            "Stationsleitung Pflege (w/m/d)",
        ),
        about=(
            "{company} betreibt zwei Pflegeeinrichtungen mit insgesamt 140 Plätzen "
            "und einen ambulanten Dienst.",
            "In unseren Praxen in der Region versorgt {company} jährlich über 20.000 Patientinnen "
            "und Patienten.",
        ),
        tasks=(
            "Grund- und Behandlungspflege nach aktuellen Standards",
            "Pflegeplanung und Dokumentation",
            "Beratung von Angehörigen",
            "Anleitung von Auszubildenden",
            "Zusammenarbeit mit Ärztinnen, Ärzten und Therapeuten",
        ),
        requirements=(
            "Abgeschlossene Ausbildung als Pflegefachkraft oder MFA",
            "Empathie und Freude am Umgang mit Menschen",
            "Bereitschaft zu Wochenend- und Feiertagsdiensten",
            "Gute Deutschkenntnisse in Wort und Schrift",
        ),
        salary=(38000, 58000),
    ),
    "marketing": _Field(
        titles=(
            "Marketing Manager:in (m/w/d)",
            "Content Manager (m/w/d)",
            "Social-Media-Redakteur:in",
        ),
        about=(
            "{company} produziert Podcasts, Videos und Kampagnen für Kunden aus Kultur "
            "und Tourismus.",
            "{company} röstet seit 2011 Kaffee aus direktem Handel und verkauft ihn online "
            "und in drei eigenen Cafés.",
        ),
        tasks=(
            "Planung und Umsetzung unserer Kampagnen",
            "Erstellung von Texten, Bildern und kurzen Videos",
            "Betreuung unserer Kanäle auf Social Media",
            "Auswertung von Reichweite und Conversion",
            "Pflege des Online-Shops und des Newsletters",
        ),
        requirements=(
            "Studium im Bereich Kommunikation, Medien oder Marketing",
            "Ein gutes Gespür für Sprache und Bilder",
            "Erste Erfahrung mit Canva, Figma oder der Adobe Creative Cloud",
            "Selbstständige und kreative Arbeitsweise",
        ),
        salary=(34000, 56000),
    ),
}

_ENGLISH_FIELDS = {
    "software": _Field(
        titles=(
            "Senior Backend Engineer (Go)",
            "Full-Stack Developer",
            "Site Reliability Engineer",
            "Software Engineer, Platform",
        ),
        about=(
            "{company} builds scheduling software for community transport operators. "
            "We are a team of 45 spread across two offices.",
            "At {company} we make small, strange and well-loved games for consoles and PC.",
        ),
        tasks=(
            "Design, build and run services that handle millions of requests a day",
            "Review code and pair with other engineers",
            "Improve our build, test and release tooling",
            "Take part in a light on-call rota, roughly one week in eight",
            "Shape technical decisions with product and design",
        ),
        requirements=(
            "Several years of experience with Go, Rust or Python",
            "Comfortable with Linux, containers and CI pipelines",
            "Experience with PostgreSQL or another relational database",
            "You care about tests, observability and clear writing",
            "The right to work in the UK",
        ),
        salary=(45000, 90000),
    ),
    "data": _Field(
        titles=(
            "Data Engineer",
            "Machine Learning Engineer, Computer Vision",
            "Analytics Engineer",
        ),
        about=(
            "{company} turns messy operational data into forecasts that logistics firms "
            "actually trust.",
            "{company} designs inspection robots for wind turbines and offshore platforms.",
        ),
        tasks=(
            "Build and maintain batch and streaming pipelines",
            "Train, evaluate and ship models with the research team",
            "Monitor data quality and model drift",
            "Work with customers to understand their data",
            "Document datasets so others can use them",
        ),
        requirements=(
            "Strong SQL and Python",
            "Experience with Spark, dbt or similar",
            "A solid grounding in statistics",
            "Curiosity and a structured way of working",
        ),
        salary=(50000, 95000),
    ),
    "finance": _Field(
        titles=(
            "Management Accountant",
            "Payroll Officer (part-time)",
            "Risk Analyst",
        ),
        about=(
            "{company} is an independent firm advising charities and small businesses since 1998.",
            "{company} is a community bank with eleven branches and a growing digital team.",
        ),
        tasks=(
            "Prepare monthly management accounts",
            "Run payroll for around 400 employees",
            "Reconcile ledgers and support the year-end audit",
            "Model credit and liquidity risk",
            "Support budgeting and forecasting",
        ),
        requirements=(
            "ACCA, CIMA or ACA qualified, or studying towards it",
            "Advanced Excel skills",
            "Experience with Xero or Sage",
            "Attention to detail and discretion",
        ),
        salary=(32000, 65000),
    ),
    "logistics": _Field(
        titles=(
            "Warehouse Team Leader",
            "Transport Planner",
            "HGV Class 1 Driver",
            "Site Manager, Solar Farm Construction",
        ),
        about=(
            "{company} moves fresh produce from farms to shops across the region every night.",
            "{company} builds and maintains solar and battery sites for local councils.",
        ),
        tasks=(
            "Lead a team of eight on the night shift",
            "Plan routes and allocate vehicles",
            "Check deliveries in and out against orders",
            "Keep the site safe, tidy and compliant",
            "Liaise with subcontractors and landowners",
        ),
        requirements=(
            "Experience in a warehouse, transport or construction role",
            "A full UK driving licence; Class 1 for drivers",
            "Forklift licence desirable",
            "Calm under pressure and good with people",
        ),
        salary=(28000, 55000),
    ),
    "care": _Field(
        titles=(
            "Registered Nurse, Nights",
            "Senior Care Assistant",
            "Practice Nurse",
        ),
        about=(
            "{company} runs three residential homes with a focus on dementia care.",
            "{company} is a group of GP practices serving 30,000 patients on the coast.",
        ),
        tasks=(
            "Deliver person-centred care and keep accurate records",
            "Administer medication safely",
            "Support and mentor care assistants",
            "Talk with families and other professionals",
            "Run clinics for long-term conditions",
        ),
        requirements=(
            "NMC registration for nursing roles",
            "Experience in residential, community or primary care",
            "Kindness, patience and good humour",
            "Willingness to work some weekends",
        ),
        salary=(26000, 48000),
    ),
    "marketing": _Field(
        titles=(
            "Content Designer",
            "Social Media Manager",
            "Marketing Executive",
        ),
        about=(
            "{company} is an independent studio making documentaries and branded films.",
            "{company} makes podcasts, newsletters and campaigns for museums and festivals.",
        ),
        tasks=(
            "Plan and run campaigns across our channels",
            "Write, edit and publish content",
            "Report on reach and engagement",
            "Work with freelancers and partners",
        ),
        requirements=(
            "A portfolio that shows how you write",
            "Experience with social media scheduling tools",
            "Comfortable with Figma or Canva",
            "Organised, curious and kind",
        ),
        salary=(24000, 50000),
    ),
}

_GERMAN_ROLES_F = ("Recruiterin", "Teamleiterin", "Leiterin Personal", "Geschäftsführerin")
_GERMAN_ROLES_M = ("Recruiter", "Teamleiter", "Leiter Personal", "Geschäftsführer")
_ENGLISH_ROLES = (
    "Talent Partner",
    "Head of Engineering",
    "People Lead",
    "Hiring Manager",
    "Operations Director",
    "Clinical Lead",
)


# --- Planted values ----------------------------------------------------------------------


def _ascii(text: str) -> str:
    for umlaut, replacement in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss"), ("ı", "i")):
        text = text.replace(umlaut, replacement)
    return re.sub(r"[^a-z.-]", "", text.lower().replace(" ", "."))


def _email(rng: random.Random, company: _Company, person: _Person | None) -> _Planted:
    if person is None:
        german = company in _GERMAN_COMPANIES
        local = rng.choice(("jobs", "karriere", "bewerbung") if german else ("careers", "talent"))
    else:
        first, last = _ascii(person.first), _ascii(person.last)
        local = rng.choice((f"{first}.{last}", f"{first[0]}.{last}", f"{first}{last}", first))
    domain = company.domain
    if rng.random() < 0.12:
        return _Planted("EMAIL_ADDRESS", f"{local} {rng.choice(('(at)', '[at]'))} {domain}")
    return _Planted("EMAIL_ADDRESS", f"{local}@{domain}")


def _digits(rng: random.Random, count: int) -> str:
    return "".join(rng.choice(string.digits) for _ in range(count))


def _german_phone(rng: random.Random) -> _Planted:
    """A Bundesnetzagentur drama number: reserved for media, never a subscriber's.

    The Berlin block 030 23125 000-999, the mobile block 0171 39200 00-99, or any area code
    followed by a subscriber number starting with 0, which no German subscriber number does.
    """
    kind = rng.random()
    if kind < 0.25:
        number = "39200" + _digits(rng, 2)
        formats = (
            f"0171 {number}",
            f"+49 171 {number[:5]} {number[5:]}",
            f"0171-{number[:3]} {number[3:]}",
            f"0171 / {number}",
        )
        return _Planted("PHONE_NUMBER", rng.choice(formats))
    if kind < 0.5:
        area, number = "30", "23125" + _digits(rng, 3)
    else:
        area = rng.choice(("40", "89", "69", "221", "711", "341", "351", "511"))
        number = "0" + _digits(rng, 7 if len(area) == 2 else 6)
    formats = (
        f"+49 {area} {number}",
        f"0{area} {number}",
        f"0{area}/{number}",
        f"0{area} / {number[:3]} {number[3:5]} {number[5:]}",
        f"(0{area}) {number[:4]} {number[4:]}",
        f"+49 (0){area} {number[:-3]}-{number[-3:]}",
        f"0{area}-{number}",
        f"+49{area}{number}",
    )
    return _Planted("PHONE_NUMBER", rng.choice(formats))


def _uk_phone(rng: random.Random) -> _Planted:
    """A geographic number from Ofcom's drama ranges: never assigned, safe to publish.

    Not the drama mobile range (07700 900xxx): libphonenumber, and so Presidio, treats it as
    invalid, which no real mobile number is, so it would only measure the test data.
    """
    tail = _digits(rng, 3)
    if rng.random() < 0.4:
        formats = (
            f"020 7946 0{tail}",
            f"+44 20 7946 0{tail}",
            f"+44 (0)20 7946 0{tail}",
            f"(020) 7946 0{tail}",
            f"0207 946 0{tail}",
            f"02079460{tail}",
        )
    else:
        area = rng.choice(("113", "114", "116", "117", "118", "121", "131", "141", "161", "191"))
        formats = (
            f"0{area} 496 0{tail}",
            f"+44 {area} 496 0{tail}",
            f"(0{area}) 496 0{tail}",
            f"0{area}-496-0{tail}",
        )
    return _Planted("PHONE_NUMBER", rng.choice(formats))


def _iban(rng: random.Random) -> _Planted:
    """A German IBAN with a valid check and an unassigned bank code (starting with 0)."""
    bban = "0" + _digits(rng, 7) + _digits(rng, 10)
    check = 98 - int(bban + "131400") % 97  # "DE00" moved to the end, D=13, E=14
    iban = f"DE{check:02d}{bban}"
    if rng.random() < 0.6:
        iban = " ".join(iban[i : i + 4] for i in range(0, len(iban), 4))
    return _Planted("IBAN_CODE", iban)


# --- German postings ---------------------------------------------------------------------

_DE_REMOTE = {
    "onsite": "Vor Ort in {city}",
    "hybrid": "Hybrid: {city} und mobil (2–3 Tage im Büro)",
    "remote": "100 % remote (Büro in {city})",
}


def _de_ansprech(person: _Person) -> str:
    return "Ansprechpartnerin" if person.female else "Ansprechpartner"


def _de_anrede(person: _Person) -> str:
    return "Frau" if person.female else "Herr"


def _de_role(rng: random.Random, person: _Person) -> str:
    return rng.choice(_GERMAN_ROLES_F if person.female else _GERMAN_ROLES_M)


def _de_contact(
    rng: random.Random, company: _Company, formal: bool, person: _Person, other: _Person
) -> _Rich:
    phone = _german_phone(rng)
    email = _email(rng, company, person)
    generic = _email(rng, company, None)
    title = "Dr. " if rng.random() < 0.15 else ""
    role = _de_role(rng, person)
    if formal:
        templates = (
            "Ihr{e} {ansprech}: {anrede} {title}{name}\nTel.: {phone}\n{email}",
            "Bitte senden Sie Ihre vollständigen Unterlagen unter Angabe der Kennziffer "
            "an {an} {title}{surname}: {email}.",
            "Für Rückfragen steht Ihnen {anrede} {surname} telefonisch unter {phone} "
            "zur Verfügung.",
            "Ihre Bewerbung richten Sie bitte an {generic}. Telefonische Auskünfte erteilt "
            "{name} ({role}), Telefon {phone}.",
            "Wir freuen uns auf Ihre Bewerbung über unser Online-Portal.",
            "Mit freundlichen Grüßen\n{name}\nPersonalabteilung\nE-Mail: {email}",
            "Ihre Unterlagen senden Sie bitte per E-Mail an {generic}.",
        )
    else:
        templates = (
            "Dein{e} {ansprech}: {name}, {role}\nTelefon: {phone}\nE-Mail: {email}",
            "Fragen beantwortet dir {given} gern unter {phone} oder per Mail an {email}. "
            "Wir freuen uns auf dich!",
            "Schick deine Unterlagen einfach an {email} – {name} meldet sich innerhalb "
            "einer Woche bei dir.",
            "Bewirb dich direkt über unser Karriereportal. Bei Fragen erreichst du uns "
            "unter {phone}.",
            "Wir freuen uns auf deine Bewerbung!\n\nViele Grüße\n{name}\n{role}\n{email} · {phone}",
            "Bewerbungen bitte nur über das Formular auf unserer Website, nicht per E-Mail.",
            "Du hast Fragen? {name} ({role}) und {other} aus dem Fachteam helfen dir "
            "weiter: {generic}",
        )
    contact = _fill(
        rng.choice(templates),
        e="e" if person.female else "",
        ansprech=_de_ansprech(person),
        anrede=_de_anrede(person),
        an="Frau" if person.female else "Herrn",
        title=title,
        name=person.full,
        surname=person.surname,
        given=person.given,
        other=other.full,
        role=role,
        phone=phone,
        email=email,
        generic=generic,
    )
    extras: list[_Rich] = [contact]
    if rng.random() < 0.15:
        extras.append(
            _fill("Telefonisch erreichbar Mo–Fr 9–16 Uhr unter {phone}.", phone=_german_phone(rng))
        )
    if rng.random() < 0.3:
        street = f"{rng.choice(_GERMAN_STREETS)} {rng.randint(1, 140)}"
        city = rng.choice(_GERMAN_CITIES)
        extras.append([f"{company.name}, Personalabteilung, {street}, {_digits(rng, 5)} {city}"])
    if rng.random() < 0.25:
        extras.append(
            _fill(
                rng.choice(
                    (
                        "Bankverbindung für Rechnungen freier Mitarbeitender: IBAN {iban}, "
                        "Kontoinhaber {company}.",
                        "Reisekosten zum Vorstellungsgespräch erstatten wir. Unsere "
                        "Buchhaltung zahlt von IBAN {iban} aus.",
                        "Spenden für unser Sommerfest nimmt {name} entgegen: {iban}",
                    )
                ),
                iban=_iban(rng),
                company=company.name,
                name=other.full,
            )
        )
    return _join(extras, "\n\n")


def _de_description(
    rng: random.Random, company: _Company, field: _Field, team: _Person, founder: _Person
) -> _Rich:
    parts: list[_Rich] = []
    if rng.random() < 0.1:
        parts.append(
            _fill("Hallo! Ich bin {given} und suche Verstärkung für mein Team.", given=team.given)
        )
    parts.append(_fill(rng.choice(field.about), company=company.name))
    if rng.random() < 0.45:
        der_die = "die" if team.female else "der"
        templates = (
            "Du arbeitest eng mit {name} zusammen, " + der_die + " das Team seit 2021 leitet.",
            "Ihre Führungskraft ist {name}, " + _de_role(rng, team) + ".",
            "„Bei uns zählt jede Idee“, sagt {name}, " + _de_role(rng, team) + ".",
            "{genitive} Team besteht aus sieben Leuten und freut sich auf Verstärkung.",
            "Gegründet wurde {company} 2014 von {name} und {founder}.",
            "Die Einarbeitung übernimmt {anrede} {surname} persönlich.",
        )
        parts.append(
            _fill(
                rng.choice(templates),
                name=team.full,
                genitive=_genitive(team, "de"),
                company=company.name,
                founder=founder.full,
                anrede=_de_anrede(team),
                surname=team.surname,
            )
        )
    if rng.random() < 0.12:
        parts.append(
            _fill(
                "Hinweis: Für die Schulungsunterlagen wird vorab eine Gebühr von 89 € fällig, "
                "zahlbar an {name}, IBAN {iban}.",
                name=founder.full,
                iban=_iban(rng),
            )
        )
    return _join(parts, " ")


def _de_salary(rng: random.Random, salary: Salary) -> str:
    def euro(amount: int) -> str:
        return f"{amount:,}".replace(",", ".")

    return rng.choice(
        (
            f"Gehalt: {euro(salary.minimum)}–{euro(salary.maximum)} € brutto im Jahr",
            f"Gehaltsspanne: {euro(salary.minimum)} bis {euro(salary.maximum)} EUR jährlich",
            f"Vergütung: {salary.minimum // 1000}–{salary.maximum // 1000} Tsd. € p. a.",
        )
    )


# --- English postings --------------------------------------------------------------------

_EN_REMOTE = {
    "onsite": "On-site in {city}",
    "hybrid": "Hybrid, {city} (2 days a week in the office)",
    "remote": "Fully remote (UK), office in {city}",
}


def _en_contact(rng: random.Random, company: _Company, person: _Person, other: _Person) -> _Rich:
    phone = _uk_phone(rng)
    email = _email(rng, company, person)
    generic = _email(rng, company, None)
    honorific = rng.choice(("Dr", "Ms" if person.female else "Mr"))
    templates = (
        "Contact: {name} ({role}) – {email} – {phone}",
        "Questions? Call {given} on {phone} or drop a line to {email}.",
        "Send your CV and a short note to {generic}. {name}, our {role}, reads every application.",
        "Apply through our careers page. We reply to everyone within ten working days.",
        "Looking forward to hearing from you!\n\nCheers,\n{given}\n{email}",
        "Please apply via the form on our website; we do not accept applications by email.",
        "For an informal chat, contact {honorific} {surname} on {phone}.",
        "Hiring manager: {name}\nRecruiter: {other}, {email}",
    )
    contact = _fill(
        rng.choice(templates),
        name=person.full,
        given=person.given,
        surname=person.surname,
        other=other.full,
        honorific=honorific,
        role=rng.choice(_ENGLISH_ROLES),
        phone=phone,
        email=email,
        generic=generic,
    )
    extras: list[_Rich] = [contact]
    if rng.random() < 0.15:
        extras.append(
            _fill("Phone lines are open Mon–Fri, 9am–5pm: {phone}.", phone=_uk_phone(rng))
        )
    if rng.random() < 0.3:
        street = f"{rng.randint(1, 90)} {rng.choice(_ENGLISH_STREETS)}"
        extras.append([f"{company.name}, {street}, {rng.choice(_ENGLISH_CITIES)}"])
    if rng.random() < 0.25:
        extras.append(
            _fill(
                rng.choice(
                    (
                        "Contractors: invoices are paid monthly from our EU account, IBAN {iban}.",
                        "Interview travel is reimbursed; refunds come from IBAN {iban}.",
                        "Our charity bake sale is run by {name}; donations to {iban} please.",
                    )
                ),
                iban=_iban(rng),
                name=other.full,
            )
        )
    return _join(extras, "\n\n")


def _en_description(
    rng: random.Random, company: _Company, field: _Field, team: _Person, founder: _Person
) -> _Rich:
    parts: list[_Rich] = []
    if rng.random() < 0.1:
        parts.append(_fill("Hi, I'm {given} and I'm growing my team.", given=team.given))
    parts.append(_fill(rng.choice(field.about), company=company.name))
    if rng.random() < 0.45:
        templates = (
            "You'll report to {name}, our " + rng.choice(_ENGLISH_ROLES) + ".",
            '"We ship small and often," says {name}, ' + rng.choice(_ENGLISH_ROLES) + ".",
            "You'll join {genitive} team of six.",
            "{company} was founded in 2015 by {name} and {founder}.",
            "Your onboarding buddy will be {given}.",
        )
        parts.append(
            _fill(
                rng.choice(templates),
                name=team.full,
                given=team.given,
                genitive=_genitive(team, "en"),
                company=company.name,
                founder=founder.full,
            )
        )
    if rng.random() < 0.12:
        parts.append(
            _fill(
                "Note: a one-off equipment deposit of £120 is payable before your start "
                "date to {name}, IBAN {iban}.",
                name=founder.full,
                iban=_iban(rng),
            )
        )
    return _join(parts, " ")


def _en_salary(rng: random.Random, salary: Salary) -> str:
    return rng.choice(
        (
            f"Salary: £{salary.minimum:,}–£{salary.maximum:,} per year",
            f"£{salary.minimum // 1000}k–£{salary.maximum // 1000}k + benefits",
            f"Salary: £{salary.minimum:,} to £{salary.maximum:,} per annum, depending on "
            "experience",
        )
    )


# --- Assembly ----------------------------------------------------------------------------


def _salary(rng: random.Random, field: _Field, currency: str) -> Salary | None:
    if rng.random() < 0.3:
        return None
    low, high = field.salary
    minimum = rng.randrange(low, high - 10000, 1000)
    return Salary(minimum, min(high, minimum + rng.randrange(6000, 20001, 1000)), currency)


def _posting(rng: random.Random, language: str, number: int) -> Posting:
    german = language == "de"
    company = rng.choice(_GERMAN_COMPANIES if german else _ENGLISH_COMPANIES)
    field = (_GERMAN_FIELDS if german else _ENGLISH_FIELDS)[company.field]
    title = rng.choice(field.titles)
    city = rng.choice(_GERMAN_CITIES if german else _ENGLISH_CITIES)
    remote_policy = rng.choice(("onsite", "onsite", "hybrid", "hybrid", "remote"))
    salary = _salary(rng, field, "EUR" if german else "GBP")
    tasks = tuple(rng.sample(field.tasks, rng.randint(3, min(5, len(field.tasks)))))
    requirements = tuple(
        rng.sample(field.requirements, rng.randint(3, min(5, len(field.requirements))))
    )
    contact_person, team, other = (_person(rng, language) for _ in range(3))
    reference = f"{rng.randint(2025, 2026)}-{_digits(rng, 4)}"
    if german:
        formal = rng.random() < 0.4
        description = _de_description(rng, company, field, team, other)
        contact = _de_contact(rng, company, formal, contact_person, other)
        remote = _DE_REMOTE[remote_policy].format(city=city)
        headings = ("Über uns", "Ihre Aufgaben" if formal else "Deine Aufgaben")
        headings += ("Ihr Profil" if formal else "Dein Profil", "Kontakt")
        salary_line = None if salary is None else _de_salary(rng, salary)
        reference_line = f"Kennziffer: {reference}"
    else:
        description = _en_description(rng, company, field, team, other)
        contact = _en_contact(rng, company, contact_person, other)
        remote = _EN_REMOTE[remote_policy].format(city=city)
        headings = ("About us", "What you'll do", "What you'll bring", "How to apply")
        salary_line = None if salary is None else _en_salary(rng, salary)
        reference_line = f"Ref: {reference}"
    header = [title, f"{company.name} · {city} · {remote}"]
    if salary_line is not None:
        header.append(salary_line)
    header.append(reference_line)
    body: _Rich = [
        "\n".join(header) + f"\n\n{headings[0]}\n",
        *description,
        f"\n\n{headings[1]}\n" + "\n".join(f"- {t}" for t in tasks),
        f"\n\n{headings[2]}\n" + "\n".join(f"- {r}" for r in requirements),
        f"\n\n{headings[3]}\n",
        *contact,
        "\n",
    ]
    text, labels = _labelled(body)
    return Posting(
        id=f"{language}-{number:03d}",
        language=language,
        title=title,
        company=company.name,
        location=city,
        remote_policy=remote_policy,
        salary=salary,
        description=_plain(description),
        tasks=tasks,
        requirements=requirements,
        contact=_plain(contact),
        text=text,
        pii=labels,
    )


def generate(seed: int = SEED, per_language: int = POSTINGS_PER_LANGUAGE) -> list[Posting]:
    """The corpus for ``seed``: ``per_language`` German postings, then as many English."""
    rng = random.Random(seed)  # noqa: S311 - reproducible test data, not a secret
    return [
        _posting(rng, language, number)
        for language in ("de", "en")
        for number in range(1, per_language + 1)
    ]


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="amp-corpus-generate", description="Write the invented corpus."
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="where to write the JSON lines (default: the committed corpus in this package)",
    )
    args = parser.parse_args(argv)
    output = args.output if args.output is not None else Path(str(corpus_file()))
    output.write_text(dumps(generate()), encoding="utf-8")
    print(output)
