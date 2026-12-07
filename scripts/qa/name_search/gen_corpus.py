#!/usr/bin/env python3
"""Generate the corpus and the questions of the name-search test (seeded, nothing committed).

The case under test: a customer has one manual per product, and the product
code is only in the manual's name (its title, its file name or its folder),
never in its text. "How do I set up X1241241?" then finds a sibling manual,
because only the text is embedded and searched.

The corpus:

* Manuals in product families (50 per family by default). The manuals of a
  family share one text; each product differs only in its own values: a
  tightening torque, a reset time and a six-digit service PIN, each unique in
  the whole corpus. "Right product" is then a string check, with no model as
  judge.
* A product's code is in exactly one place, by turns:

  ========  ==============================================================
  title     ``library/doc-000123.html``, ``<title>X1241241 Installation Manual</title>``
  filename  ``files/X1241241.md``
  folder    ``manuals/X1241241/setup.md``
  ========  ==============================================================

* Near-miss triples (``X1241241`` beside ``X12412410`` and ``X1241242``),
  hyphenated codes (``KD-4410-B``), and decoy codes that hold a year or a
  voltage as a part of a longer code (``X2019118``, ``KD-1230-V``).
* One manual for three products, their codes in a table in its text.
* Ten general documents (warranty, returns, safety, ...) with their own facts
  and no codes.

The generator asserts that no code is in any text (the three-product manual's
own table aside) and that a code names exactly its own manual (near-miss
neighbours aside, which a substring match also finds by design).

It writes three files into ``--out``:

* ``corpus.zip``: upload it as one source through ``POST /api/upload``.
* ``cases.json``: the questions, by group, each with the documents and the
  values a right result holds and the ``name_contains`` value of the
  explicit-filter run.
* ``manifest.json``: every document with its path, family, code and values.

Usage::

    .venv/bin/python scripts/qa/name_search/gen_corpus.py --manuals 500 --out /tmp/name-search/500
    .venv/bin/python scripts/qa/name_search/gen_corpus.py --out /tmp/name-search/2000
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import random
import sys
import zipfile
from dataclasses import asdict, dataclass, field
from pathlib import Path

#: The characters a name match ignores on both sides (D41 of the plan).
SEPARATORS = " -_./\\"

PLACEMENTS = ("title", "filename", "folder")

#: Questions per group. ``title``, ``filename`` and ``folder`` are the plan's
#: "code in title, in file name, in folder" row, kept apart so a placement
#: that fails shows.
GROUP_SIZES = {
    "title": 20,
    "filename": 20,
    "folder": 20,
    "variant": 10,
    "near_miss": 10,
    "absent": 10,
    "follow_up": 10,
    "general": 10,
    "year_voltage": 10,
    "body_code": 3,
}

#: A fixed member time, so the same seed gives the same zip bytes.
_ZIP_TIME = (2026, 1, 1, 0, 0, 0)

_PLAIN_LETTERS = "XABCDEFGHJKLMNPRSTUWY"
_HYPHEN_PREFIXES = (
    "KD", "MR", "TS", "LV", "HC", "PN", "RG", "BW", "FX", "DJ", "GM", "SK", "CT", "NV", "WL", "EP",
)
_HYPHEN_SUFFIXES = "ABCDEF"

#: The codes the plan names; the generator puts them in the corpus so they can be tried by hand.
_PLAN_PLAIN = "X1241241"
_PLAN_HYPHENATED = "KD-4410-B"

_DEVICES = (
    "circulation pump", "wall controller", "plate heat exchanger", "expansion valve", "air handling unit",
    "condensate pump", "room thermostat", "zone actuator", "buffer tank", "flow meter",
    "pressure transmitter", "dosing pump", "UV steriliser", "water softener", "booster pump",
    "mixing valve", "fan coil unit", "heat recovery ventilator", "duct damper", "frequency inverter",
    "soft starter", "motor contactor", "level switch", "burner control", "flue gas fan",
    "solar pump station", "charge controller", "battery inverter", "gate drive", "door operator",
    "conveyor drive", "roller shutter motor", "dock leveller", "compressor module", "compressed air dryer",
    "vacuum pump", "chiller module", "steam humidifier", "dehumidifier", "filter unit",
)
_MOUNTS = ("wall bracket", "floor frame", "DIN rail", "pipe flange", "ceiling hanger", "base plate")
_FASTENERS = ("anchor bolts", "flange bolts", "terminal screws", "union nuts", "clamp screws", "cover screws")
_SUPPLIES = ("24 V DC", "230 V AC", "400 V AC")
_INDICATORS = ("status LED", "front display", "signal lamp", "service indicator")
_CONSUMABLES = ("shaft seal", "filter insert", "gasket set", "backup battery", "drive belt", "sensor cartridge")
_ROOMS = ("plant room", "technical shaft", "control cabinet", "roof enclosure", "machine hall", "utility corridor")

_OVERVIEW = (
    "This manual describes one model of the {device} range. It is written for trained installers and covers "
    "mounting, electrical connection, first start, reset, the service menu and routine maintenance.",
    "This document is the installation and service manual for one {device} model. Read it completely before "
    "work begins and keep it with the unit for later service visits.",
    "The following pages explain how to install, commission and maintain this {device}. All steps assume a "
    "qualified technician and an isolated supply.",
)
_PREPARE = (
    "Check the delivery against the packing list and inspect the housing for transport damage. The unit is "
    "designed for a {room} with an ambient temperature between {tmin} and {tmax} degrees Celsius.",
    "Unpack the unit in the {room} where it will run and let it reach room temperature. Permitted ambient "
    "temperature is {tmin} to {tmax} degrees Celsius; keep the area dry and free of dust.",
    "Before mounting, confirm that the {room} allows a service clearance on every side and that the ambient "
    "temperature stays between {tmin} and {tmax} degrees Celsius.",
)
_MOUNTING = (
    "Fix the unit to the {mount} using the supplied {fastener}.",
    "Place the unit on the {mount} and fit the {fastener} by hand first.",
    "Align the unit on the {mount}, then insert the {fastener} crosswise.",
)
_ELECTRICAL = (
    "Connect the supply of {supply} to the marked terminals and attach the protective earth first. Route "
    "signal cables apart from power cables and close the terminal cover before switching on.",
    "The unit runs on {supply}. Wire it through an all-pole isolator, connect protective earth before any "
    "other conductor, and keep sensor leads away from the power wiring.",
    "Supply voltage is {supply}. Use the cable glands provided, connect the earth conductor first and check "
    "every terminal for a firm seat before the cover is closed.",
)
_FIRST_START = (
    "Switch on the supply and wait until the {indicator} shows steady green. The self-test takes about "
    "{selftest} seconds; a flashing signal during this time is normal.",
    "After power-up the {indicator} blinks while the self-test runs, which takes roughly {selftest} seconds. "
    "The unit is ready once the signal is steady.",
    "Apply power. The {indicator} stays amber for the self-test of around {selftest} seconds and then turns "
    "green when the unit is ready for operation.",
)
_MAINTENANCE = (
    "Inspect the unit every {interval} months. Replace the {consumable} when it shows wear and clean the "
    "housing with a dry cloth only.",
    "Routine service is due every {interval} months: check the {consumable}, retighten the electrical "
    "terminals and remove dust from the ventilation slots.",
    "Plan a service visit every {interval} months. The {consumable} is a wear part and should be exchanged "
    "at the latest at every second visit.",
)
_TROUBLE = (
    "If the {indicator} shows red, isolate the supply, wait {wait} minutes and start again. A fault that "
    "returns three times in a row needs a service call.",
    "A red {indicator} means the unit has locked out. Switch off, wait {wait} minutes for the internal "
    "capacitors to discharge, and restart. Contact service if the lockout repeats.",
    "When the unit does not start, check the supply and the fuse first. After a lockout, wait {wait} minutes "
    "before the next attempt; note the blink pattern of the {indicator} for the service desk.",
)

#: The ten general documents: (file name, title, paragraphs, general question, its values,
#: year-or-voltage question, its values, the year or voltage it names).
_GENERAL_DOCS = (
    (
        "warranty.md",
        "Warranty terms",
        (
            "The standard warranty runs for 27 months from the day of delivery and covers material and "
            "manufacturing defects. Wear parts such as seals, filters and batteries are excluded.",
            "An extended plan lengthens the cover to 63 months when it is bought together with the unit. A "
            "claim needs the proof of purchase and has to reach us within 45 days of the fault appearing.",
            "Units sold before 2019 keep the older 18-month terms that were printed on their delivery note; "
            "the extended plan cannot be added to them afterwards.",
        ),
        "How long is the standard warranty?",
        ("27 months",),
        "Which warranty terms apply to units sold before 2019?",
        ("18-month",),
        "2019",
    ),
    (
        "returns.md",
        "Returns policy",
        (
            "Unused goods in their original packaging can be returned within 38 days of delivery. Ask the "
            "returns desk for a return number first; parcels without one are refused at the gate.",
            "A restocking fee of 12.5 percent of the net price is charged on every accepted return. Goods "
            "made to order and opened consumables cannot be returned.",
            "Since 2021 a return of 400V equipment needs a freight booking made by the returns desk, charged "
            "at a flat 85 EUR per pallet, because these units may not travel by parcel service.",
        ),
        "What is the restocking fee for returned goods?",
        ("12.5",),
        "How do I return 400V equipment?",
        ("85 EUR",),
        "400V",
    ),
    (
        "safety.md",
        "General safety notice",
        (
            "Work on any unit only after the supply has been isolated and secured against switching on. Wait "
            "7 minutes after isolation before opening a housing, so that stored energy can discharge.",
            "Wear eye protection when venting pressurised parts and never bridge a safety switch. Report every "
            "near miss to the site supervisor on the same day.",
            "The 2023 revision of this notice requires every 230V circuit feeding our equipment to be "
            "protected by a residual-current device rated at 30 mA.",
        ),
        "How long must I wait after isolating the supply before opening a housing?",
        ("7 minutes",),
        "What protection does the 2023 safety revision require for 230V circuits?",
        ("30 mA",),
        "230V",
    ),
    (
        "shipping.md",
        "Shipping and delivery",
        (
            "Stock items leave the warehouse within 3 working days of the order confirmation. Freight is free "
            "for orders above 1,450 EUR net; smaller orders carry a handling charge.",
            "Deliveries are made to the kerbside. A tail-lift vehicle has to be requested when the order is "
            "placed and cannot be added once the consignment is on its way.",
            "From 2022 pallets heavier than 320 kg ship only on Tuesdays, when the heavy-goods carrier "
            "collects from our dock.",
        ),
        "Above which order value is freight free?",
        ("1,450",),
        "What changed for heavy pallets in 2022?",
        ("Tuesdays",),
        "2022",
    ),
    (
        "disposal.md",
        "Disposal and recycling",
        (
            "Old units are taken back free of charge through the GreenLoop scheme. Order the collection at "
            "least 9 days ahead and have the units drained and disconnected.",
            "Packaging is made of cardboard and polyethylene film and can go into the regular recycling "
            "streams. Refrigerant circuits must be emptied by a certified company before collection.",
            "24V backup batteries have to be discharged below 30 percent and packed with their terminals "
            "taped before the collection vehicle will accept them.",
        ),
        "How far ahead must I order a recycling collection?",
        ("9 days",),
        "How do I prepare 24V backup batteries for collection?",
        ("30 percent",),
        "24V",
    ),
    (
        "support.md",
        "Support desk",
        (
            "The support desk answers on weekdays from 06:30 to 19:00 Central European Time. A first reply to "
            "a written request is given within 4 business hours.",
            "Outside these hours an emergency line is staffed for plant stoppages; each call to it carries a "
            "surcharge of 140 EUR unless a service contract is in place.",
            "Remote diagnostics is offered for controllers built from 2020 onwards, which carry the network "
            "module the service tool connects to.",
        ),
        "When is the support desk open?",
        ("06:30", "19:00"),
        "Is remote diagnostics available for a controller built in 2020?",
        ("2020",),
        "2020",
    ),
    (
        "firmware.md",
        "Firmware policy",
        (
            "Firmware updates are released every 14 weeks. Security fixes are provided for 8 years after a "
            "product line is discontinued.",
            "An update can be rolled back within 21 days through the service menu; after that the previous "
            "image is removed to free memory.",
            "Firmware released in 2024 drops support for 110V control boards, which stay on the last "
            "release of the previous year.",
        ),
        "How often are firmware updates released?",
        ("14 weeks",),
        "Does the 2024 firmware still support 110V control boards?",
        ("drops support",),
        "110V",
    ),
    (
        "spare-parts.md",
        "Spare parts",
        (
            "Spare parts stay available for 11 years after a model goes out of production. The smallest "
            "order we process is 35 EUR net.",
            "Express orders placed before 13:15 leave the depot the same day. Parts are sold only against "
            "the serial number of the unit they are meant for.",
            "Parts for the 48V actuator line are stocked only at the Rotterdam depot and need two more "
            "days to reach other regions.",
        ),
        "For how long are spare parts available after production ends?",
        ("11 years",),
        "Where are parts for the 48V actuator line stocked?",
        ("Rotterdam",),
        "48V",
    ),
    (
        "training.md",
        "Installer certification",
        (
            "The installer course lasts 2.5 days and ends with a practical assessment. A certificate is valid "
            "for 4 years from its date of issue.",
            "Renewal is by an online exam of 60 questions, of which 80 percent have to be answered "
            "correctly. Two attempts are included in the fee.",
            "Certificates issued in 2018 expired without a grace period when the scheme was reorganised; "
            "their holders take the full course again.",
        ),
        "How long is an installer certificate valid?",
        ("4 years",),
        "What happened to installer certificates issued in 2018?",
        ("grace period",),
        "2018",
    ),
    (
        "site-survey.md",
        "Site survey requirements",
        (
            "Before an installation is planned, a site survey records the available space, the floor load and "
            "the supply. A clearance of 600 mm is needed on the service side of every unit.",
            "Floors have to carry 750 kg per square metre where floor-standing units are placed. The survey "
            "report is valid for half a year.",
            "Sites with a 12V auxiliary rail need the isolating relay kit, which keeps the rail apart from the "
            "unit's own control circuit.",
        ),
        "What clearance is needed on the service side of a unit?",
        ("600 mm",),
        "What do sites with a 12V auxiliary rail need?",
        ("isolating relay kit",),
        "12V",
    ),
)

#: (topic, the question with the bare code, the question that also names the kind of device). The
#: bare question says nothing about the family, so a plain search lands on any manual; the other one
#: lands in the family, on a sibling.
_PRODUCT_QUESTIONS = (
    ("setup", "How do I set up {code}?", "How do I set up the {device} {code}?"),
    (
        "torque",
        "What is the tightening torque for the {code}?",
        "What is the tightening torque for the {device} {code}?",
    ),
    (
        "reset",
        "How long does the {code} take to restart after a reset?",
        "How long does the {device} {code} take to restart after a reset?",
    ),
    ("pin", "What is the service PIN for {code}?", "What is the service PIN for the {device} {code}?"),
)
_SHARED_DEVICE = "compact actuator"
_FOLLOW_UPS = (
    ("reset", "And how long does it take to restart after a reset?"),
    ("pin", "What is its service PIN?"),
    ("torque", "And what torque do I tighten it to?"),
)


@dataclass
class Product:
    """One product and its manual.

    Attributes:
        code: The product code as the manual's name writes it.
        family: Index of its family.
        placement: Where the code is: ``title``, ``filename`` or ``folder``.
        path: The manual's path in the zip.
        title: The manual's title (the HTML ``<title>``), or ``""`` when it has none of its own.
        torque: Its tightening torque in Nm, unique in the corpus.
        reset: Its reset time in seconds, unique in the corpus.
        pin: Its six-digit service PIN, unique in the corpus.
        role: ``regular``, ``near_miss`` or ``decoy``.
        neighbours: Codes of its near-miss triple, itself aside.
    """

    code: str
    family: int
    placement: str
    path: str
    title: str
    torque: str
    reset: str
    pin: str
    role: str = "regular"
    neighbours: list[str] = field(default_factory=list)


def normalize(value: str) -> str:
    """Lowercase ``value`` and drop the separators a name match ignores (D41).

    Args:
        value: A name, a code or a text.

    Returns:
        The comparable form.
    """
    return value.lower().translate({ord(char): None for char in SEPARATORS})


def name_text(product: Product) -> str:
    """The text a name match reads for a manual: its title, file name and path, one per line.

    Args:
        product: The manual's product.

    Returns:
        The three fields joined by line breaks, normalized.
    """
    filename = product.path.rsplit("/", 1)[-1]
    return "\n".join(normalize(part) for part in (product.title, filename, product.path))


def _family_plan(seed: int, index: int) -> dict[str, str]:
    """The words and shared values of one family's manual text.

    Args:
        seed: The corpus seed.
        index: The family's index.

    Returns:
        The fields the section templates use, and the chosen template of each section.
    """
    rng = random.Random(f"{seed}:family:{index}")
    device = _DEVICES[index % len(_DEVICES)]
    if index >= len(_DEVICES):
        device = f"{device} series {index // len(_DEVICES) + 1}"
    tmin = rng.choice((0, 2, 5, 8))
    return {
        "device": device,
        "mount": rng.choice(_MOUNTS),
        "fastener": rng.choice(_FASTENERS),
        "supply": rng.choice(_SUPPLIES),
        "indicator": rng.choice(_INDICATORS),
        "consumable": rng.choice(_CONSUMABLES),
        "room": rng.choice(_ROOMS),
        "tmin": str(tmin),
        "tmax": str(tmin + rng.choice((30, 35, 40))),
        "selftest": str(rng.randrange(20, 95)),
        "interval": str(rng.choice((6, 9, 12, 18, 24))),
        "wait": str(rng.randrange(3, 12)),
        "overview": rng.choice(_OVERVIEW),
        "prepare": rng.choice(_PREPARE),
        "mounting": rng.choice(_MOUNTING),
        "electrical": rng.choice(_ELECTRICAL),
        "first_start": rng.choice(_FIRST_START),
        "maintenance": rng.choice(_MAINTENANCE),
        "trouble": rng.choice(_TROUBLE),
    }


def manual_sections(plan: dict[str, str], product: Product) -> list[tuple[str, list[str]]]:
    """A manual's sections: the family's text with the product's own values.

    Args:
        plan: The family's words (:func:`_family_plan`).
        product: The product the manual is for.

    Returns:
        ``(heading, paragraphs)`` per section. No paragraph names the product code.
    """

    def fill(key: str) -> str:
        return plan[key].format(**plan)

    return [
        ("Overview", [fill("overview")]),
        ("Before you start", [fill("prepare")]),
        (
            "Mounting",
            [
                fill("mounting"),
                f"Tighten the {plan['fastener']} of this model to {product.torque} Nm with a calibrated torque "
                "wrench, and check the torque again after the first day of operation.",
            ],
        ),
        ("Electrical connection", [fill("electrical")]),
        ("First start", [fill("first_start")]),
        (
            "Reset",
            [
                "To reset the unit, press and hold the RESET key until the signal goes out, then release it. "
                f"This model restarts {product.reset} seconds after the key is released; do not switch the supply "
                "off during this time.",
            ],
        ),
        (
            "Service menu",
            [
                "The service menu holds the commissioning parameters and the fault history. It opens after the "
                f"service PIN is entered. The service PIN of this model is {product.pin}. Three wrong entries "
                "lock the menu for one hour.",
            ],
        ),
        ("Maintenance", [fill("maintenance")]),
        ("Troubleshooting", [fill("trouble")]),
    ]


def render_markdown(heading: str, sections: list[tuple[str, list[str]]]) -> str:
    """Render a document as Markdown.

    Args:
        heading: The first-level heading.
        sections: ``(heading, paragraphs)`` per section.

    Returns:
        The Markdown text.
    """
    parts = [f"# {heading}"]
    for title, paragraphs in sections:
        parts.append(f"## {title}")
        parts.extend(paragraphs)
    return "\n\n".join(parts) + "\n"


def render_html(title: str, heading: str, sections: list[tuple[str, list[str]]]) -> str:
    """Render a document as HTML whose ``<title>`` is the only place its code is written.

    Args:
        title: The ``<title>`` text.
        heading: The ``<h1>`` text, which names no code.
        sections: ``(heading, paragraphs)`` per section.

    Returns:
        The HTML text.
    """
    body = [f"<h1>{html.escape(heading)}</h1>"]
    for section, paragraphs in sections:
        body.append(f"<h2>{html.escape(section)}</h2>")
        body.extend(f"<p>{html.escape(paragraph)}</p>" for paragraph in paragraphs)
    return (
        '<!DOCTYPE html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n'
        f"<title>{html.escape(title)}</title>\n</head>\n<body>\n" + "\n".join(body) + "\n</body>\n</html>\n"
    )


class CodeBook:
    """Hands out product codes, each unique in the corpus."""

    def __init__(self, rng: random.Random) -> None:
        self.rng = rng
        self.used: set[str] = set()

    def take(self, code: str) -> str:
        """Reserve ``code``.

        Raises:
            ValueError: The code is already taken.
        """
        key = normalize(code)
        if key in self.used:
            raise ValueError(f"code {code} is generated twice; try another seed")
        self.used.add(key)
        return code

    def free(self, code: str) -> bool:
        """Whether ``code`` is still unused."""
        return normalize(code) not in self.used

    def plain(self, letter: str, lead: str = "") -> str:
        """A new plain code: a letter and seven digits, starting with ``lead`` when given."""
        while True:
            digits = lead + "".join(self.rng.choice("0123456789") for _ in range(7 - len(lead)))
            code = f"{letter}{digits}"
            if self.free(code):
                return self.take(code)

    def hyphenated(self, prefix: str, tail: str = "", suffix: str = "") -> str:
        """A new hyphenated code (``KD-4410-B``), its digits ending in ``tail`` when given."""
        while True:
            digits = "".join(self.rng.choice("0123456789") for _ in range(4 - len(tail))) + tail
            code = f"{prefix}-{digits}-{suffix or self.rng.choice(_HYPHEN_SUFFIXES)}"
            if self.free(code):
                return self.take(code)

    def near_miss(self, letter: str, base: str = "") -> tuple[str, str, str]:
        """A near-miss triple: a plain code, the same with a digit more, and the next number."""
        while True:
            first = base or f"{letter}{self.rng.randrange(10**6):06d}{self.rng.randrange(9)}"
            triple = (first, f"{first}0", f"{first[:-1]}{int(first[-1]) + 1}")
            if all(self.free(code) for code in triple):
                for code in triple:
                    self.take(code)
                return triple
            if base:
                raise ValueError(f"the near-miss triple of {base} is taken")


def _distinct(rng: random.Random, count: int, low: int, high: int) -> list[int]:
    """``count`` different whole numbers in ``[low, high)``, in random order."""
    return rng.sample(range(low, high), count)


def build_products(seed: int, manuals: int, families: int) -> list[Product]:
    """Build every product of the corpus with its code, placement and values.

    Args:
        seed: The corpus seed.
        manuals: How many product manuals to make.
        families: How many families to spread them over.

    Returns:
        The products, family by family.

    Raises:
        ValueError: The sizes leave no room for the near-miss triples and the decoys.
    """
    rng = random.Random(f"{seed}:products")
    book = CodeBook(rng)
    sizes = [manuals // families + (1 if index < manuals % families else 0) for index in range(families)]
    hyphen_families = [index for index in range(families) if index % 4 == 3]
    plain_families = [index for index in range(families) if index % 4 != 3]
    if not plain_families:
        raise ValueError("at least one family is needed")

    # What each family must hold before the random codes fill it up.
    fixed: dict[int, list[tuple[str, str, list[str]]]] = {index: [] for index in range(families)}
    letters = {
        family: _PLAIN_LETTERS[position % len(_PLAIN_LETTERS)] for position, family in enumerate(plain_families)
    }
    prefixes = {
        family: _HYPHEN_PREFIXES[position % len(_HYPHEN_PREFIXES)] + ("" if position < len(_HYPHEN_PREFIXES) else "Q")
        for position, family in enumerate(hyphen_families)
    }
    for number in range(GROUP_SIZES["near_miss"]):
        family = plain_families[number % len(plain_families)]
        triple = book.near_miss(letters[family], _PLAN_PLAIN if number == 0 else "")
        for code in triple:
            fixed[family].append((code, "near_miss", [other for other in triple if other != code]))
    if hyphen_families:
        fixed[hyphen_families[0]].append((book.take(_PLAN_HYPHENATED), "regular", []))
    for position, doc in enumerate(_GENERAL_DOCS):
        term = doc[7]
        if term.endswith("V") and hyphen_families:
            family = hyphen_families[position % len(hyphen_families)]
            fixed[family].append((book.hyphenated(prefixes[family], tail=term[:-1], suffix="V"), "decoy", []))
        elif not term.endswith("V"):
            family = plain_families[position % len(plain_families)]
            fixed[family].append((book.plain(letters[family], lead=term), "decoy", []))

    total = sum(sizes)
    torques = _distinct(rng, total + 3, 200, 40000)
    # Under 1,000 seconds while the corpus allows it.
    resets = _distinct(rng, total + 3, 200, max(9999, 200 + 4 * total))
    pins = _distinct(rng, total + 3, 100000, 1000000)
    products: list[Product] = []
    for family in range(families):
        slots = list(fixed[family])
        if len(slots) > sizes[family]:
            raise ValueError(
                f"family {family} has {sizes[family]} manuals but needs {len(slots)} for the near-miss and decoy "
                "codes; use more manuals or fewer families"
            )
        while len(slots) < sizes[family]:
            code = book.plain(letters[family]) if family in letters else book.hyphenated(prefixes[family])
            slots.append((code, "regular", []))
        for slot, (code, role, neighbours) in enumerate(slots):
            number = len(products) + 1
            placement = PLACEMENTS[(slot + family) % 3]
            if placement == "title":
                path, title = f"library/doc-{number:06d}.html", f"{code} Installation Manual"
            elif placement == "filename":
                path, title = f"files/{code}.md", ""
            else:
                path, title = f"manuals/{code}/setup.md", ""
            products.append(
                Product(
                    code=code,
                    family=family,
                    placement=placement,
                    path=path,
                    title=title,
                    torque=f"{torques[number - 1] / 100:.2f}",
                    reset=f"{resets[number - 1] / 10:.1f}",
                    pin=str(pins[number - 1]),
                    role=role,
                    neighbours=neighbours,
                )
            )
    # The three products of the shared manual take the values after the last manual's.
    products.extend(
        Product(
            code=book.plain("Z"),
            family=-1,
            placement="body",
            path="series/compact-series-overview.md",
            title="",
            torque=f"{torques[total + extra] / 100:.2f}",
            reset=f"{resets[total + extra] / 10:.1f}",
            pin=str(pins[total + extra]),
            role="shared_manual",
        )
        for extra in range(3)
    )
    return products


def shared_manual(products: list[Product]) -> str:
    """The one manual that covers three products, their codes in a table in its text.

    Args:
        products: The three products.

    Returns:
        The Markdown text.
    """
    rows = "\n".join(
        f"| {product.code} | {product.torque} Nm | {product.reset} s | {product.pin} |" for product in products
    )
    return (
        "# Compact series overview\n\n"
        "## Models\n\n"
        "This overview covers the three models of the compact actuator series. They share one housing and one "
        "procedure; the table lists the values that differ.\n\n"
        "| Model | Tightening torque | Restart after reset | Service PIN |\n"
        "| --- | --- | --- | --- |\n"
        f"{rows}\n\n"
        "## Mounting\n\n"
        "Fit the actuator to the valve neck and tighten the clamp screws to the torque listed for the model in "
        "the table above. Check the torque again after the first day of operation.\n\n"
        "## Reset and service menu\n\n"
        "Press and hold the RESET key until the signal goes out. The unit restarts after the time listed for "
        "the model. The service menu opens with the service PIN of the model.\n"
    )


def general_document(doc: tuple) -> str:
    """One general document as Markdown.

    Args:
        doc: An entry of ``_GENERAL_DOCS``.

    Returns:
        The Markdown text.
    """
    return render_markdown(doc[1], [("Terms", [doc[2][0]]), ("Details", [doc[2][1]]), ("Special cases", [doc[2][2]])])


def build_files(seed: int, products: list[Product]) -> dict[str, str]:
    """Every file of the corpus by its path in the zip.

    Args:
        seed: The corpus seed.
        products: :func:`build_products`.

    Returns:
        ``{path: text}``.
    """
    files: dict[str, str] = {}
    plans: dict[int, dict[str, str]] = {}
    for product in products:
        if product.role == "shared_manual":
            continue
        plan = plans.setdefault(product.family, _family_plan(seed, product.family))
        heading = f"{plan['device'][0].upper()}{plan['device'][1:]} installation manual"
        sections = manual_sections(plan, product)
        if product.placement == "title":
            files[product.path] = render_html(product.title, heading, sections)
        else:
            files[product.path] = render_markdown(heading, sections)
    shared = [product for product in products if product.role == "shared_manual"]
    files[shared[0].path] = shared_manual(shared)
    for doc in _GENERAL_DOCS:
        files[f"general/{doc[0]}"] = general_document(doc)
    return files


def check_corpus(products: list[Product], files: dict[str, str]) -> None:
    """Assert what the test relies on: no code in a text, and a code names only its own manual.

    Args:
        products: Every product.
        files: Every file by path.

    Raises:
        AssertionError: A code is in a text, a code names another manual, or two products share a value.
    """
    manuals = [product for product in products if product.role != "shared_manual"]
    shared = [product for product in products if product.role == "shared_manual"]
    shared_path = shared[0].path
    codes = {product.code: normalize(product.code) for product in products}
    for path, text in files.items():
        body = text
        if path.endswith(".html"):
            # The <title> is the name, not the text.
            head, _, rest = text.partition("</title>")
            body = head.rpartition("<title>")[0] + rest
        flat = normalize(body)
        for code, needle in codes.items():
            allowed = path == shared_path and any(code == product.code for product in shared)
            assert allowed or needle not in flat, f"code {code} is in the text of {path}"
    names = {product.code: name_text(product) for product in manuals}
    general_names = [normalize(path) for path in files if path.startswith(("general/", "series/"))]
    for product in products:
        needle = codes[product.code]
        for other in manuals:
            found = needle in names[other.code]
            # Of a near-miss triple, only the longer code holds the shorter one.
            expected = other.code == product.code or (
                other.code in product.neighbours and needle in normalize(other.code)
            )
            assert found == expected, f"code {product.code} and the name of {other.path}: found={found}"
        assert not any(needle in name for name in general_names), f"code {product.code} is in a general name"
    for attribute in ("torque", "reset", "pin"):
        values = [getattr(product, attribute) for product in products]
        assert len(set(values)) == len(values), f"two products share a {attribute}"
    assert len(files) == len(manuals) + 1 + len(_GENERAL_DOCS), "two documents share a path"


def _absent_codes(rng: random.Random, products: list[Product], count: int) -> list[str]:
    """Codes of products the corpus does not have, none of them a part of a name in it.

    Args:
        rng: The questions' random source.
        products: Every product.
        count: How many to make.

    Returns:
        Plain and hyphenated codes, by turns.
    """
    names = [name_text(product) for product in products if product.role != "shared_manual"]
    taken = [normalize(product.code) for product in products]
    out: list[str] = []
    while len(out) < count:
        if len(out) % 2:
            code = f"{rng.choice(_HYPHEN_PREFIXES)}-{rng.randrange(1000, 10000)}-{rng.choice(_HYPHEN_SUFFIXES)}"
        else:
            code = f"{rng.choice(_PLAIN_LETTERS)}{rng.randrange(1000000, 10000000)}"
        needle = normalize(code)
        if code in out or any(needle in name for name in names) or any(other in needle for other in taken):
            continue
        out.append(code)
    return out


def _variant(code: str, number: int) -> tuple[str, str]:
    """``code`` as a person might write it differently, and what was changed.

    Args:
        code: The code as the manual's name has it.
        number: Picks the change.

    Returns:
        ``(written, kind)``.
    """
    if "-" in code:
        options = (
            (code.replace("-", ""), "hyphens_removed"),
            (code.lower(), "lowercase"),
            (code.replace("-", "_"), "underscores"),
        )
    else:
        options = (
            (f"{code[0]}-{code[1:]}", "hyphen_added"),
            (code.lower(), "lowercase"),
            (f"{code[0].lower()}-{code[1:]}", "lowercase_hyphen_added"),
        )
    return options[number % len(options)]


def _question(number: int, code: str, device: str) -> tuple[str, str, bool]:
    """The question for the ``number``-th case of a group.

    Questions go in pairs: the bare code, then the same topic with the kind of device named.

    Args:
        number: The case's place in its group, from 0.
        code: The code as the question writes it.
        device: The kind of device the product is.

    Returns:
        ``(topic, question, whether it names the device)``.
    """
    topic, bare, with_device = _PRODUCT_QUESTIONS[(number // 2) % len(_PRODUCT_QUESTIONS)]
    if number % 2:
        return topic, with_device.format(code=code, device=device), True
    return topic, bare.format(code=code), False


def _product_case(seed: int, case_id: str, group: str, product: Product, number: int, written: str = "") -> dict:
    """A question that names one product.

    Args:
        seed: The corpus seed.
        case_id: The case's id.
        group: Its group.
        product: The product asked about.
        number: Picks the question.
        written: The code as the question writes it, when not as the manual's name does.

    Returns:
        The case.
    """
    code = written or product.code
    device = _SHARED_DEVICE if product.family < 0 else _family_plan(seed, product.family)["device"]
    topic, question, names_device = _question(number, code, device)
    return {
        "id": case_id,
        "group": group,
        "question": question,
        "names_device": names_device,
        "topic": topic,
        "code": product.code,
        "placement": product.placement,
        "family": product.family,
        "expected_paths": [product.path],
        "expected_values": [product.torque if topic == "setup" else getattr(product, topic)],
        "name_contains": code,
    }


def build_cases(seed: int, products: list[Product]) -> list[dict]:
    """The questions, group by group.

    Args:
        seed: The corpus seed.
        products: Every product.

    Returns:
        The cases, each with its group, question, expected documents and values, and the
        ``name_contains`` value of the explicit-filter run (``None`` for a question that names nothing).

    Raises:
        ValueError: The corpus is too small for a group.
    """
    rng = random.Random(f"{seed}:cases")
    cases: list[dict] = []
    regular = [product for product in products if product.role == "regular"]
    rng.shuffle(regular)

    def take(count: int, wanted) -> list[Product]:
        picked = [product for product in regular if wanted(product)][:count]
        if len(picked) < count:
            raise ValueError("the corpus is too small for the questions; use more manuals")
        for product in picked:
            regular.remove(product)
        return picked

    for placement in PLACEMENTS:
        for number, product in enumerate(take(GROUP_SIZES[placement], lambda p, want=placement: p.placement == want)):
            cases.append(_product_case(seed, f"{placement}-{number + 1:02d}", placement, product, number))

    hyphenated = [product for product in regular if "-" in product.code][: GROUP_SIZES["variant"] // 2]
    for product in hyphenated:
        regular.remove(product)
    variants = hyphenated + take(GROUP_SIZES["variant"] - len(hyphenated), lambda p: "-" not in p.code)
    for number, product in enumerate(variants):
        written, kind = _variant(product.code, number)
        case = _product_case(seed, f"variant-{number + 1:02d}", "variant", product, number, written)
        case["variant"] = kind
        cases.append(case)

    by_code = {product.code: product for product in products}
    bases = [product for product in products if product.role == "near_miss" and len(product.code) == 8]
    triples = [[base, *(by_code[code] for code in base.neighbours)] for base in bases if f"{base.code}0" in by_code]
    for number, triple in enumerate(triples[: GROUP_SIZES["near_miss"]]):
        # By turns the short code, the one with a digit more, and the next number.
        product = triple[number % 3]
        case = _product_case(seed, f"near_miss-{number + 1:02d}", "near_miss", product, number)
        case["near_miss_paths"] = [other.path for other in triple if other is not product]
        # A substring match also finds the longer neighbour of the short code, by design.
        case["substring_paths"] = sorted(
            other.path for other in triple if normalize(product.code) in normalize(other.code)
        )
        cases.append(case)

    for number, code in enumerate(_absent_codes(rng, products, GROUP_SIZES["absent"])):
        topic, question, names_device = _question(number, code, rng.choice(_DEVICES))
        cases.append(
            {
                "id": f"absent-{number + 1:02d}",
                "group": "absent",
                "question": question,
                "names_device": names_device,
                "topic": topic,
                "code": code,
                "expected_paths": [],
                "expected_values": [],
                "name_contains": code,
            }
        )

    for number, product in enumerate(take(GROUP_SIZES["follow_up"], lambda p: True)):
        topic, question = _FOLLOW_UPS[number % len(_FOLLOW_UPS)]
        cases.append(
            {
                "id": f"follow_up-{number + 1:02d}",
                "group": "follow_up",
                # The retrieval test sends no chat history, so only the answer run can ask these.
                "answer_only": True,
                "history": [
                    {
                        "prompt": f"How do I set up {product.code}?",
                        "response": (
                            f"To set up {product.code}, mount the unit, connect the supply with protective earth "
                            "first, switch on and wait for the self-test to finish."
                        ),
                    }
                ],
                "question": question,
                "topic": topic,
                "code": product.code,
                "placement": product.placement,
                "family": product.family,
                "expected_paths": [product.path],
                "expected_values": [getattr(product, topic)],
                "name_contains": product.code,
            }
        )

    for number, doc in enumerate(_GENERAL_DOCS):
        cases.append(
            {
                "id": f"general-{number + 1:02d}",
                "group": "general",
                "question": doc[3],
                "expected_paths": [f"general/{doc[0]}"],
                "expected_values": list(doc[4]),
                "name_contains": None,
            }
        )
    for number, doc in enumerate(_GENERAL_DOCS):
        cases.append(
            {
                "id": f"year_voltage-{number + 1:02d}",
                "group": "year_voltage",
                "question": doc[5],
                "term": doc[7],
                "expected_paths": [f"general/{doc[0]}"],
                "expected_values": list(doc[6]),
                "name_contains": None,
            }
        )

    for number, product in enumerate(product for product in products if product.role == "shared_manual"):
        # The code is in the text of a manual named for no product: the name filter finds no
        # document for it, and a plain search still should.
        cases.append(_product_case(seed, f"body_code-{number + 1:02d}", "body_code", product, number + 2))

    counts = {group: sum(1 for case in cases if case["group"] == group) for group in GROUP_SIZES}
    if counts != GROUP_SIZES:
        raise ValueError(f"the corpus is too small for the questions: {counts}")
    return cases


def write_zip(path: Path, files: dict[str, str]) -> str:
    """Write the corpus zip, the same bytes for the same files.

    Args:
        path: Where to write it.
        files: Every file by its path in the zip.

    Returns:
        The zip's SHA-256.
    """
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in sorted(files):
            info = zipfile.ZipInfo(name, date_time=_ZIP_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            archive.writestr(info, files[name].encode("utf-8"))
    return hashlib.sha256(path.read_bytes()).hexdigest()


def manifest(seed: int, families: int, products: list[Product], files: dict[str, str]) -> dict:
    """Every document of the corpus, for the runners to tell a right hit from a sibling's.

    Args:
        seed: The corpus seed.
        families: How many families the manuals are in.
        products: Every product.
        files: Every file by path.

    Returns:
        The manifest: the sizes, and per document its path, kind, family, code and values.
    """
    documents = []
    for product in products:
        if product.role == "shared_manual":
            continue
        documents.append({"kind": "manual", **asdict(product)})
    shared = [product for product in products if product.role == "shared_manual"]
    documents.append(
        {
            "kind": "shared_manual",
            "path": shared[0].path,
            "family": -1,
            "products": [
                {"code": product.code, "torque": product.torque, "reset": product.reset, "pin": product.pin}
                for product in shared
            ],
        }
    )
    documents.extend({"kind": "general", "path": f"general/{doc[0]}", "family": -2} for doc in _GENERAL_DOCS)
    return {
        "seed": seed,
        "manuals": len(products) - len(shared),
        "families": families,
        "files": len(files),
        "separators": SEPARATORS,
        # 12.5 is not 112.55: compare a value with no digit or point before it and no digit after it.
        "value_match": r"(?<![\d.])VALUE(?!\d)",
        "documents": documents,
    }


def main(argv: list[str] | None = None) -> int:
    """Generate the corpus.

    Args:
        argv: Command-line arguments; ``sys.argv`` when omitted.

    Returns:
        The exit code.
    """
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--manuals", type=int, default=2000, help="product manuals to make (default: 2000)")
    parser.add_argument("--families", type=int, help="product families (default: one per 50 manuals)")
    parser.add_argument("--seed", type=int, default=20261207, help="the same seed gives the same corpus")
    parser.add_argument(
        "--out",
        type=Path,
        default=Path.home() / ".cache" / "docsgpt-name-search",
        help="directory for corpus.zip, cases.json and manifest.json (keep it outside the repository)",
    )
    args = parser.parse_args(argv)
    families = args.families or max(1, args.manuals // 50)
    if args.manuals < 150 or families < 1:
        parser.error("at least 150 manuals are needed for the questions")

    try:
        products = build_products(args.seed, args.manuals, families)
        files = build_files(args.seed, products)
        check_corpus(products, files)
        cases = build_cases(args.seed, products)
    except ValueError as err:
        print(f"Not generated: {err}", file=sys.stderr)
        return 2

    args.out.mkdir(parents=True, exist_ok=True)
    digest = write_zip(args.out / "corpus.zip", files)
    meta = manifest(args.seed, families, products, files)
    meta["zip_sha256"] = digest
    (args.out / "manifest.json").write_text(json.dumps(meta, indent=1) + "\n", encoding="utf-8")
    (args.out / "cases.json").write_text(
        json.dumps({"seed": args.seed, "manuals": meta["manuals"], "families": families, "cases": cases}, indent=1)
        + "\n",
        encoding="utf-8",
    )
    by_placement = {
        placement: sum(1 for product in products if product.placement == placement) for placement in PLACEMENTS
    }
    print(f"{len(files)} files in {families} families -> {args.out / 'corpus.zip'} (sha256 {digest[:16]})")
    print(f"placements: {by_placement}; general documents: {len(_GENERAL_DOCS)}; shared manual: 1")
    print(f"{len(cases)} questions -> {args.out / 'cases.json'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
