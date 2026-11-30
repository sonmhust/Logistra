from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

_DIRECTIONALS = {
    "n": "north",
    "no": "north",
    "north": "north",
    "s": "south",
    "so": "south",
    "south": "south",
    "e": "east",
    "east": "east",
    "w": "west",
    "west": "west",
    "ne": "northeast",
    "northeast": "northeast",
    "nw": "northwest",
    "northwest": "northwest",
    "se": "southeast",
    "southeast": "southeast",
    "sw": "southwest",
    "southwest": "southwest",
}

_DIR_ABBREV = {
    "north": "n",
    "south": "s",
    "east": "e",
    "west": "w",
    "northeast": "ne",
    "northwest": "nw",
    "southeast": "se",
    "southwest": "sw",
}

_STREET_TYPES = {
    "st": "street",
    "str": "street",
    "street": "street",
    "ave": "avenue",
    "av": "avenue",
    "avenue": "avenue",
    "rd": "road",
    "road": "road",
    "blvd": "boulevard",
    "boulevard": "boulevard",
    "dr": "drive",
    "drv": "drive",
    "drive": "drive",
    "ln": "lane",
    "lane": "lane",
    "ct": "court",
    "court": "court",
    "pl": "place",
    "place": "place",
    "way": "way",
    "wy": "way",
    "pkwy": "parkway",
    "pky": "parkway",
    "parkway": "parkway",
    "cir": "circle",
    "circle": "circle",
    "ter": "terrace",
    "terr": "terrace",
    "terrace": "terrace",
    "trl": "trail",
    "trail": "trail",
    "hwy": "highway",
    "highway": "highway",
    "aly": "alley",
    "alley": "alley",
    "loop": "loop",
    "lp": "loop",
    "plz": "plaza",
    "plaza": "plaza",
    "sq": "square",
    "square": "square",
    "xing": "crossing",
    "crossing": "crossing",
    "fw": "freeway",
    "fwy": "freeway",
    "freeway": "freeway",
    "expy": "expressway",
    "expressway": "expressway",
}

_TYPE_ABBREV = {
    "street": "st",
    "avenue": "ave",
    "road": "rd",
    "boulevard": "blvd",
    "drive": "dr",
    "lane": "ln",
    "court": "ct",
    "place": "pl",
    "way": "way",
    "parkway": "pkwy",
    "circle": "cir",
    "terrace": "ter",
    "trail": "trl",
    "highway": "hwy",
    "alley": "aly",
    "loop": "loop",
    "plaza": "plz",
    "square": "sq",
    "crossing": "xing",
    "freeway": "fwy",
    "expressway": "expy",
}

_UNIT_RE = re.compile(
    r"(?:,|\s)+(?:apt|apartment|ste|suite|unit|bldg|building|fl|floor|rm|room|lot|spc|space)\b\.?\s*[#\-a-z0-9]*\s*$",
    re.IGNORECASE,
)
_HASH_UNIT_RE = re.compile(r"\s+#\s*[a-z0-9\-]+\s*$", re.IGNORECASE)
_HOUSE_NUM_RE = re.compile(r"^\s*(\d+)(?:\s*[-/]\s*\d+)?[a-z]?\s+(.+?)\s*$", re.IGNORECASE)
_ZIP_RE = re.compile(r"^\s*(\d{5})(?:-\d{4})?\s*$")
_COORD_RE = re.compile(r"^\s*([+-]?\d+(?:\.\d+)?)\s*[,\s]\s*([+-]?\d+(?:\.\d+)?)\s*$")


@dataclass
class ParsedUSAddress:
    raw_full: str
    house_number: Optional[int] = None
    parity: str = "all"
    street_clean: str = ""
    street_osm_full: str = ""
    street_usps_short: str = ""
    street_variants: List[str] = field(default_factory=list)
    city_norm: str = ""
    state_norm: str = "wa"
    zip5: str = ""
    is_wa_state: bool = True
    is_wa_zip: bool = True
    canonical_key: str = ""


def strip_secondary_unit(street: str) -> str:
    s = (street or "").strip()
    while True:
        new_s = _UNIT_RE.sub("", s).strip()
        new_s = _HASH_UNIT_RE.sub("", new_s).strip()
        if new_s == s:
            break
        s = new_s
    return s.strip(" ,.")


def normalize_zip5(zip_code: str) -> Tuple[str, bool]:
    s = (zip_code or "").strip()
    if not s:
        return "", True
    m = _ZIP_RE.match(s)
    if not m:
        return "", False
    z5 = m.group(1)
    zi = int(z5)
    return z5, (98000 <= zi <= 99499)


def normalize_wa_state(state: str) -> Tuple[str, bool]:
    s = re.sub(r"[^a-z]", "", (state or "").lower())
    if not s or s in ("wa", "washington"):
        return "wa", True
    return s, False


def try_parse_us_coord(text: str) -> Optional[Tuple[float, float]]:
    m = _COORD_RE.match(text or "")
    if not m:
        return None
    a = float(m.group(1))
    b = float(m.group(2))
    # Bounding box mở rộng của bang Washington: lat ~ [45.0, 49.5], lon ~ [-125.5, -116.5]
    if 45.0 <= a <= 49.5 and -125.5 <= b <= -116.5:
        return (a, b)
    if 45.0 <= b <= 49.5 and -125.5 <= a <= -116.5:
        return (b, a)
    return None


def _tokenize(s: str) -> List[str]:
    cleaned = re.sub(r"[.,;]+", " ", (s or "").lower())
    return [t for t in cleaned.split() if t]


def _normalize_street_tokens(tokens: List[str]) -> Tuple[str, str, List[str]]:
    if not tokens:
        return "", "", []

    full_tokens: List[str] = []
    short_tokens: List[str] = []
    core_tokens: List[str] = []

    for idx, tok in enumerate(tokens):
        is_edge = (idx == 0 or idx >= len(tokens) - 2)
        if tok in _DIRECTIONALS and is_edge:
            full_dir = _DIRECTIONALS[tok]
            full_tokens.append(full_dir)
            short_tokens.append(_DIR_ABBREV[full_dir])
        elif tok in _STREET_TYPES and idx >= len(tokens) - 2:
            full_typ = _STREET_TYPES[tok]
            full_tokens.append(full_typ)
            short_tokens.append(_TYPE_ABBREV[full_typ])
        else:
            full_tokens.append(tok)
            short_tokens.append(tok)
            core_tokens.append(tok)

    osm_full = " ".join(full_tokens)
    usps_short = " ".join(short_tokens)

    variants: List[str] = []
    def _add(v: str) -> None:
        v = v.strip()
        if v and v not in variants:
            variants.append(v)

    _add(osm_full)
    _add(usps_short)
    _add(" ".join(tokens))
    # Đảo vị trí hướng (prefix <-> suffix): vd "ne 45th street" <-> "45th street northeast"
    if len(full_tokens) >= 2 and full_tokens[0] in _DIR_ABBREV:
        _add(" ".join(full_tokens[1:] + [full_tokens[0]]))
        _add(" ".join(short_tokens[1:] + [short_tokens[0]]))
    if len(full_tokens) >= 2 and full_tokens[-1] in _DIR_ABBREV:
        _add(" ".join([full_tokens[-1]] + full_tokens[:-1]))
        _add(" ".join([short_tokens[-1]] + short_tokens[:-1]))
    if core_tokens:
        core_str = " ".join(core_tokens)
        # Chỉ thêm tên cốt lõi không hướng nếu dài >= 2 từ hoặc đủ phân biệt
        if len(core_tokens) >= 2:
            _add(core_str)

    return osm_full, usps_short, variants


def parse_us_address(
    *,
    house_number: str = "",
    street: str = "",
    city: str = "",
    state: str = "WA",
    zip_code: str = "",
) -> ParsedUSAddress:
    """Parse and normalize a US (Washington) address into USPS + OSM lookup keys."""
    raw_street = strip_secondary_unit(street)
    hn_str = (house_number or "").strip()
    hn_int: Optional[int] = None

    if hn_str:
        m_num = re.match(r"^\s*(\d+)", hn_str)
        if m_num:
            hn_int = int(m_num.group(1))
    else:
        m_inline = _HOUSE_NUM_RE.match(raw_street)
        if m_inline:
            hn_int = int(m_inline.group(1))
            raw_street = m_inline.group(2).strip()

    parity = "all"
    if hn_int is not None:
        parity = "even" if (hn_int % 2 == 0) else "odd"

    tokens = _tokenize(raw_street)
    osm_full, usps_short, variants = _normalize_street_tokens(tokens)

    city_norm = " ".join(_tokenize(city))
    state_norm, is_wa_state = normalize_wa_state(state)
    zip5, is_wa_zip = normalize_zip5(zip_code)

    raw_full = ", ".join(
        p for p in [
            f"{hn_int} {raw_street}".strip() if hn_int is not None else raw_street,
            city.strip(),
            f"{state.strip()} {zip5}".strip(),
        ]
        if p
    )

    canonical_parts = [
        str(hn_int) if hn_int is not None else "",
        usps_short,
        city_norm,
        state_norm,
        zip5,
    ]
    canonical_key = "|".join(canonical_parts)

    return ParsedUSAddress(
        raw_full=raw_full,
        house_number=hn_int,
        parity=parity,
        street_clean=raw_street,
        street_osm_full=osm_full,
        street_usps_short=usps_short,
        street_variants=variants,
        city_norm=city_norm,
        state_norm=state_norm,
        zip5=zip5,
        is_wa_state=is_wa_state,
        is_wa_zip=is_wa_zip,
        canonical_key=canonical_key,
    )


def _parse_with_libpostal(raw_text: str) -> Optional[dict]:
    """Optional adapter nếu deploy trên server RAM lớn có cài pypostal/libpostal."""
    try:
        from postal.parser import parse_address  # type: ignore
    except ImportError:
        return None
    parts: dict = {}
    for val, label in parse_address(raw_text):
        parts[label] = f"{parts[label]} {val}".strip() if label in parts else val
    return {
        "house_number": parts.get("house_number", ""),
        "street": parts.get("road", ""),
        "city": parts.get("city", ""),
        "state": parts.get("state", "WA"),
        "zip_code": parts.get("postcode", ""),
    }


def _parse_with_usaddress_crf(raw_text: str) -> Optional[dict]:
    """Pre-trained US CRF parser (~100KB model, <5MB RAM) cho địa chỉ tự do thiếu dấu phẩy."""
    try:
        import usaddress  # type: ignore
    except ImportError:
        return None
    try:
        tagged, _ = usaddress.tag(raw_text)
    except Exception:
        try:
            tokens = usaddress.parse(raw_text)
            tagged = {}
            for val, lbl in tokens:
                tagged[lbl] = f"{tagged[lbl]} {val}".strip() if lbl in tagged else val
        except Exception:
            return None

    street_parts = [
        tagged.get("AddressNumberPrefix", ""),
        tagged.get("StreetNamePreModifier", ""),
        tagged.get("StreetNamePreDirectional", ""),
        tagged.get("StreetNamePreType", ""),
        tagged.get("StreetName", ""),
        tagged.get("StreetNamePostType", ""),
        tagged.get("StreetNamePostDirectional", ""),
    ]
    street = " ".join(p for p in street_parts if p).strip()
    return {
        "house_number": str(tagged.get("AddressNumber", "")).strip(),
        "street": street,
        "city": str(tagged.get("PlaceName", "")).strip(),
        "state": str(tagged.get("StateName", "WA") or "WA").strip(),
        "zip_code": str(tagged.get("ZipCode", "")).strip(),
    }


def parse_freeform_us_address(raw_text: str) -> ParsedUSAddress:
    """
    Bóc tách địa chỉ Mỹ tự do (1 dòng, kể cả thiếu dấu phẩy) theo backend cấu hình:
    ADDRESS_PARSER_BACKEND = usaddress (mặc định) | libpostal (tùy chọn server lớn).
    """
    import os

    text = (raw_text or "").strip()
    if not text:
        return parse_us_address()

    backend = os.environ.get("ADDRESS_PARSER_BACKEND", "usaddress").strip().lower()
    extracted: Optional[dict] = None
    if backend == "libpostal":
        extracted = _parse_with_libpostal(text)
    if extracted is None:
        extracted = _parse_with_usaddress_crf(text)

    if extracted and (extracted.get("street") or extracted.get("city") or extracted.get("zip_code")):
        return parse_us_address(
            house_number=extracted.get("house_number", ""),
            street=extracted.get("street", ""),
            city=extracted.get("city", ""),
            state=extracted.get("state", "WA"),
            zip_code=extracted.get("zip_code", ""),
        )

    # Fallback tách dấu phẩy đơn giản nếu CRF không nhận diện được
    segs = [s.strip() for s in text.split(",") if s.strip()]
    street_s = segs[0] if len(segs) >= 1 else text
    city_s = segs[1] if len(segs) >= 2 else ""
    state_s, zip_s = "WA", ""
    if len(segs) >= 3:
        m = re.match(r"^\s*([A-Za-z]{2,})\s+(\d{5}(?:-\d{4})?)\s*$", segs[2])
        if m:
            state_s, zip_s = m.group(1), m.group(2)
        else:
            m_zip = re.search(r"\b(\d{5}(?:-\d{4})?)\b", segs[2])
            if m_zip:
                zip_s = m_zip.group(1)
    return parse_us_address(street=street_s, city=city_s, state=state_s, zip_code=zip_s)
