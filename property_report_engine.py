"""
Property Report Engine
Generates a Sprift-style PDF environmental report for any UK residential property.
Usage: generate_report(address, postcode, output_path)
"""

import os
import re
import math
import time
import requests
import xml.etree.ElementTree as ET
from datetime import datetime
from bs4 import BeautifulSoup
from xml.sax.saxutils import escape as _esc

from reportlab.lib.pagesizes import A4
from reportlab.lib import colors
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, HRFlowable, Image, KeepTogether, CondPageBreak
from reportlab.lib.enums import TA_LEFT, TA_CENTER, TA_RIGHT

LOGO_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cwh_logo.png")

W = 180 * mm

# ── Colours ────────────────────────────────────────────────────────────────────
DARK_BLUE  = colors.HexColor("#1B3A6B")
MID_BLUE   = colors.HexColor("#2D6EAA")
LIGHT_BLUE = colors.HexColor("#E8F1FA")
LIGHT_GREY = colors.HexColor("#F5F5F5")
WHITE      = colors.white
TEXT       = colors.HexColor("#222222")
GREY_TEXT  = colors.HexColor("#555555")
GREEN      = colors.HexColor("#19611C")
AMBER      = colors.HexColor("#D4720A")
RED        = colors.HexColor("#C0392B")
PURPLE     = colors.HexColor("#6A1A6A")
BROWN      = colors.HexColor("#6D4C24")
TEAL       = colors.HexColor("#00695C")

styles = getSampleStyleSheet()

def S(name, **kw):
    # Unique name per call to avoid ReportLab style cache collisions
    return ParagraphStyle(f"{name}_{id(kw)}", parent=styles["Normal"], **kw)

HDR  = S("HDR",  fontSize=20, textColor=WHITE,     fontName="Helvetica-Bold", leading=24)
SUB  = S("SUB",  fontSize=10, textColor=colors.HexColor("#BDD7EE"), fontName="Helvetica")
SECH = S("SECH", fontSize=11, textColor=DARK_BLUE, fontName="Helvetica-Bold", spaceBefore=4, spaceAfter=2)
LBL  = S("LBL",  fontSize=8,  textColor=GREY_TEXT, fontName="Helvetica-Bold")
VAL  = S("VAL",  fontSize=9,  textColor=TEXT,      fontName="Helvetica")
NOTE = S("NOTE", fontSize=7.5, textColor=colors.HexColor("#666666"), fontName="Helvetica-Oblique", leading=11)
DISC = S("DISC", fontSize=7,   textColor=colors.HexColor("#888888"), fontName="Helvetica-Oblique", leading=10)

def link(url, text=None):
    display = text or url
    full_url = url if url.startswith("http") else f"https://{url}"
    return f'<link href="{full_url}" color="#2D6EAA">{display}</link>'

# ── DATA FETCHERS ──────────────────────────────────────────────────────────────

HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}

def fetch_postcode(postcode):
    """Returns lat, lng, admin_district, county, region, parish from postcodes.io.
    Retries before giving up: a single transient failure here aborts the whole
    report (callers treat lat=None as unresolvable), which has silently dropped
    reports in batch runs."""
    pc = postcode.replace(" ", "")
    for attempt in range(3):
        try:
            r = requests.get(f"https://api.postcodes.io/postcodes/{pc}", timeout=10)
            d = r.json()["result"]
            return {
                "lat":    d["latitude"],
                "lng":    d["longitude"],
                "la":     d["admin_district"],
                "county": d.get("admin_county") or "",
                "region": d.get("region") or "",
                "parish": d.get("parish") or "",
            }
        except Exception:
            if attempt < 2:
                time.sleep(2)
    return {"lat": None, "lng": None, "la": "Unknown", "county": "", "region": "",
            "parish": ""}

def fetch_radon_status(lat, lng):
    """Returns (status_text, (badge_hex, badge_label)) from UKHSA live radon data via ArcGIS."""
    HIGH = ("#C0392B", "HIGH RISK")
    MED  = ("#D4720A", "MEDIUM RISK")
    LOW  = ("#19611C", "LOW RISK")
    try:
        url = (
            "https://services1.arcgis.com/0IrmI40n5ZYxTUrV/arcgis/rest/services/"
            "Maximum_radon_potential_UK_and_IoM/FeatureServer/0/query"
            f"?geometry={lng},{lat}&geometryType=esriGeometryPoint&inSR=4326"
            "&spatialRel=esriSpatialRelIntersects&outFields=CLASS_MAX,Descriptio,Advice"
            "&returnGeometry=false&f=json"
        )
        r = requests.get(url, timeout=10, headers=HEADERS)
        features = r.json().get("features", [])
        if features:
            a = features[0]["attributes"]
            cls = a.get("CLASS_MAX", 1)
            desc = a.get("Descriptio", "")
            advice = a.get("Advice", "")
            # Map CLASS_MAX (1-6) to risk band
            if cls == 1:
                badge = LOW
                text = f"Low risk — {advice}. Less than 1% of homes at or above the Action Level"
            elif cls in (2, 3):
                badge = MED
                pct = "1-3%" if cls == 2 else "3-5%"
                text = f"Elevated risk — maximum radon potential {pct} in this 1km grid square. {advice}"
            elif cls == 4:
                badge = MED
                text = f"Elevated risk — maximum radon potential 5-10% in this 1km grid square. {advice}"
            elif cls == 5:
                badge = HIGH
                text = f"High risk — maximum radon potential 10-30% in this 1km grid square. {advice}"
            else:  # cls == 6
                badge = HIGH
                text = f"High risk — maximum radon potential >30% in this 1km grid square. {advice}"
            return text, badge
    except Exception:
        pass
    # Fallback if API unavailable
    return "Indicative only — check UKHSA map for precise assessment", ("#D4720A", "CHECK REQUIRED")

def fetch_conservation_area(lat, lng):
    """Returns conservation area name or None"""
    try:
        url = f"https://www.planning.data.gov.uk/entity.json?dataset=conservation-area&longitude={lng}&latitude={lat}"
        r = requests.get(url, timeout=10)
        entities = r.json().get("entities", [])
        if entities:
            return entities[0].get("name", "Conservation Area")
        return None
    except Exception:
        return None

def fetch_listed_building(lat, lng, house_number=""):
    """Returns listed building details using Historic England's ArcGIS open data.
    Searches within 200m, prioritising entries whose name contains the house number."""
    try:
        url = (
            f"https://services-eu1.arcgis.com/ZOdPfBS3aqqDYPUQ/arcgis/rest/services/"
            f"National_Heritage_List_for_England_NHLE_v02_VIEW/FeatureServer/0/query"
            f"?geometry={lng},{lat}&geometryType=esriGeometryPoint&inSR=4326"
            f"&spatialRel=esriSpatialRelIntersects&distance=200&units=esriSRUnit_Meter"
            f"&outFields=Name,Grade,ListEntry,hyperlink&returnGeometry=true&outSR=4326&f=json"
        )
        r = requests.get(url, timeout=10, headers=HEADERS)
        features = r.json().get("features", [])

        def _dist(elat_f, elng_f):
            R = 3958.8
            dlat = math.radians(elat_f - lat); dlon = math.radians(elng_f - lng)
            a = math.sin(dlat/2)**2 + math.cos(math.radians(lat))*math.cos(math.radians(elat_f))*math.sin(dlon/2)**2
            return R * 2 * math.asin(math.sqrt(a))

        candidates = []
        for f in features:
            attrs = f.get("attributes", {})
            geom  = f.get("geometry", {})
            pts   = geom.get("points") or (geom.get("rings", [[]])[0] if geom.get("rings") else None)
            if not pts:
                continue
            elng_f, elat_f = pts[0][0], pts[0][1]
            candidates.append((attrs, _dist(elat_f, elng_f)))

        if not candidates:
            return None

        hn = str(house_number).strip()
        # First pass: look for an entry whose name contains the house number
        if hn:
            hn_matches = [(a, d) for a, d in candidates if re.search(rf'\b{re.escape(hn)}\b', a.get("Name", ""))]
            if hn_matches:
                best_attrs, _ = min(hn_matches, key=lambda x: x[1])
                entry = best_attrs.get("ListEntry", "")
                return {
                    "grade": best_attrs.get("Grade", ""),
                    "name":  best_attrs.get("Name", "Listed building"),
                    "ref":   str(entry),
                    "url":   best_attrs.get("hyperlink", "") or f"https://historicengland.org.uk/listing/the-list/list-entry/{entry}",
                }
        return None   # don't guess if no house number match
    except Exception:
        return None

COAL_RISK_LAYERS = (
    ("high", "DevelopmentHighRiskArea"),
    ("low",  "DevelopmentLowRiskArea"),
)

def fetch_coal_mining_risk(lat, lng):
    """Returns 'high', 'low', or None using the Mining Remediation Authority's
    (formerly the Coal Authority) official development risk area layers."""
    base = "https://services-eu1.arcgis.com/Qn4lKcPDVHNivEyr/arcgis/rest/services"
    for risk, layer in COAL_RISK_LAYERS:
        try:
            url = (
                f"{base}/{layer}/FeatureServer/0/query"
                f"?geometry={lng},{lat}&geometryType=esriGeometryPoint&inSR=4326"
                f"&spatialRel=esriSpatialRelIntersects&outFields=HYPERLINK"
                f"&returnGeometry=false&f=json"
            )
            r = requests.get(url, timeout=10, headers=HEADERS)
            if r.json().get("features"):
                return risk
        except Exception:
            continue
    return None

# ── Mine entries (Mining Remediation Authority open map tiles, OGL) ───────────
# The MRA publishes mine entries openly only as cached map tiles; its queryable
# feature services are locked to its own web maps. We read the "Mine Entry
# Zone of Influence" tiles, which draw each entry's zone at its real size (a
# dot c. 45 m across centred on the shaft or adit), rather than the "Mine
# Entries" tiles, whose fixed-size cross symbols are c. 170 m wide at the
# finest cached scale and would overstate how close an entry is. Pixels are
# c. 9.5 m, so positions are good to roughly 10 m and are worded as approximate.
# The MRA republishes these services each year with the year in the name
# (Mine_Entry_Zone_of_Influence_2026), so the newest one is found at run time.
MRA_TILES = "https://tiles-eu1.arcgis.com/Qn4lKcPDVHNivEyr/arcgis/rest/services"
MRA_ZOI = "Mine_Entry_Zone_of_Influence"
_MRA_SERVICE_CACHE = {}

def _mra_tile_service(base_name):
    if base_name in _MRA_SERVICE_CACHE:
        return _MRA_SERVICE_CACHE[base_name]
    year = datetime.now().year
    for y in range(year + 1, year - 4, -1):
        url = f"{MRA_TILES}/{base_name}_{y}/MapServer"
        try:
            info = requests.get(url, params={"f": "json"}, timeout=10, headers=HEADERS).json()
        except Exception:
            continue
        if info.get("tileInfo"):
            _MRA_SERVICE_CACHE[base_name] = (url, info)
            return url, info
    return None

def fetch_mine_entries(lat, lng, radius_m=100):
    """Recorded coal mine entries (shafts and adits) near the point, from the
    MRA's mine entry zone-of-influence map. Returns
      {"count", "nearest_m", "in_zone", "radius_m", "service"}
    where in_zone means the point is on (or within c. 10 m of) a zone of
    influence, or None if the MRA tiles could not be read."""
    import io
    from PIL import Image as PILImage
    svc = _mra_tile_service(MRA_ZOI)
    if not svc:
        return None
    url, info = svc
    margin_m = 30                                  # catch dots centred just inside the radius
    try:
        ti = info["tileInfo"]
        size = ti["rows"]
        ox, oy = ti["origin"]["x"], ti["origin"]["y"]
        cached = [l for l in ti["lods"] if l["scale"] >= (info.get("maxScale") or 0) - 1]
        lod = cached[-1]                           # finest level that is actually cached
        res = lod["resolution"]
        E, N = _wgs84_to_osgb(lat, lng)
        px, py = (E - ox) / res, (oy - N) / res
        reach = (radius_m + margin_m) / res
        tiles, hits = {}, set()
        for y in range(math.floor(py - reach), math.ceil(py + reach) + 1):
            for x in range(math.floor(px - reach), math.ceil(px + reach) + 1):
                if math.hypot(x + 0.5 - px, y + 0.5 - py) > reach:
                    continue
                tx, ty = x // size, y // size
                if (ty, tx) not in tiles:
                    r = requests.get(f"{url}/tile/{lod['level']}/{ty}/{tx}", timeout=15, headers=HEADERS)
                    if r.status_code == 404:       # no mine entries anywhere in this tile
                        tiles[(ty, tx)] = None
                    elif r.ok and r.content[:4] == b"\x89PNG":
                        tiles[(ty, tx)] = PILImage.open(io.BytesIO(r.content)).convert("RGBA")
                    else:
                        return None
                img = tiles[(ty, tx)]
                if img is not None and img.getpixel((x - tx * size, y - ty * size))[3] > 40:
                    hits.add((x, y))
    except Exception:
        return None

    # Group touching pixels into dots; zones close together merge into one blob
    clusters, seen = [], set()
    for start in hits:
        if start in seen:
            continue
        stack, members = [start], []
        seen.add(start)
        while stack:
            cx, cy = stack.pop()
            members.append((cx, cy))
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    nb = (cx + dx, cy + dy)
                    if nb in hits and nb not in seen:
                        seen.add(nb)
                        stack.append(nb)
        clusters.append(members)
    singles = sorted(len(m) for m in clusters if 8 <= len(m) <= 40)
    dot_area = singles[len(singles) // 2] if singles else 22   # typical single zone, in pixels
    dot_r = math.sqrt(dot_area / math.pi)

    count, nearest = 0, None
    for members in clusters:
        mx = sum(p[0] for p in members) / len(members) + 0.5
        my = sum(p[1] for p in members) / len(members) + 0.5
        centre_d = math.hypot(mx - px, my - py) * res
        edge_d = min(math.hypot(p[0] + 0.5 - px, p[1] + 0.5 - py) for p in members) * res
        n_est = max(1, round(len(members) / dot_area))
        if n_est == 1:
            if centre_d <= radius_m:
                count += 1
                nearest = centre_d if nearest is None else min(nearest, centre_d)
        elif edge_d + dot_r * res <= radius_m:
            # a merged group: count it, distance to its nearest entry is roughly edge + one zone radius
            count += n_est
            d = edge_d + dot_r * res
            nearest = d if nearest is None else min(nearest, d)
    cx, cy = math.floor(px), math.floor(py)
    in_zone = any((cx + dx, cy + dy) in hits for dx, dy in ((0, 0), (1, 0), (-1, 0), (0, 1), (0, -1)))
    return {"count": count, "nearest_m": round(nearest) if nearest is not None else None,
            "in_zone": in_zone, "radius_m": radius_m, "service": url.rsplit("/", 2)[-2]}

# ── Flood risk (Environment Agency open data, OGL) ────────────────────────────
# The EA's "check long term flood risk" web page sits behind a CAPTCHA, but
# the datasets behind it are published under the Open Government Licence as
# WMS services, which we point-query with GetFeatureInfo. Unversioned layer
# names are used on purpose: the EA also publishes dated copies
# (e.g. rofrs_4band_15_12_2026) whose names change with every release.
EA_WMS = "https://environment.data.gov.uk/spatialdata/{svc}/wms"
EA_FLOOD_LAYERS = (
    ("rivers_sea",    "nafra2-risk-of-flooding-from-rivers-and-sea", "rofrs_4band"),
    ("surface_water", "nafra2-risk-of-flooding-from-surface-water",  "rofsw"),
    ("flood_zone",    "flood-map-for-planning-flood-zones",          "Flood_Zones_2_3_Rivers_and_Sea"),
    ("reservoir_dry", "reservoir-flood-extents-dry-day",             "Reservoir_Flood_Extents_Dry_Day"),
    ("reservoir_wet", "reservoir-flood-extents-wet-day",             "Reservoir_Flood_Extents_Wet_Day"),
    ("recorded",      "recorded-flood-outlines",                     "Recorded_Flood_Outlines"),
)
EA_GAP_SECONDS = 1.5     # the EA answers 429 "too many requests" to rapid bursts
FLOOD_BAND_ORDER = ("high", "medium", "low", "very low")

def _to_web_mercator(lat, lng):
    x = lng * 20037508.34 / 180
    y = math.log(math.tan((90 + lat) * math.pi / 360)) / (math.pi / 180) * 20037508.34 / 180
    return x, y

def _ea_feature_info(svc, layer, lat, lng, attempts=4):
    """Attributes of every feature at the point: [] if there are none, None if
    the lookup failed (so a failure is never reported as 'no risk')."""
    x, y = _to_web_mercator(lat, lng)
    d = 10
    params = {
        "SERVICE": "WMS", "VERSION": "1.3.0", "REQUEST": "GetFeatureInfo",
        "LAYERS": layer, "QUERY_LAYERS": layer, "STYLES": "",
        "CRS": "EPSG:3857", "BBOX": f"{x - d:.2f},{y - d:.2f},{x + d:.2f},{y + d:.2f}",
        "WIDTH": "21", "HEIGHT": "21", "I": "10", "J": "10",
        "INFO_FORMAT": "application/json", "FEATURE_COUNT": "25",
    }
    for attempt in range(attempts):
        try:
            r = requests.get(EA_WMS.format(svc=svc), params=params, timeout=20, headers=HEADERS)
            if r.status_code == 429:
                time.sleep(5 * (attempt + 1))
                continue
            r.raise_for_status()
            return [f.get("properties") or {} for f in r.json().get("features", [])]
        except Exception:
            if attempt < attempts - 1:
                time.sleep(2)
    return None

def fetch_flood_risk(lat, lng):
    """All EA flood datasets at the point. Each value is None if that lookup failed.
      rivers_sea / surface_water : 'high' | 'medium' | 'low' | 'very low'
      flood_zone                 : '1' | '2' | '3'   (planning flood zones, ignoring defences)
      reservoir_dry / _wet       : list of reservoir names whose failure could flood the point
      recorded                   : list of {name, start, cause, source}, newest first
    """
    raw = {}
    for i, (key, svc, layer) in enumerate(EA_FLOOD_LAYERS):
        if i:
            time.sleep(EA_GAP_SECONDS)
        raw[key] = _ea_feature_info(svc, layer, lat, lng)

    def band(feats):
        if feats is None:
            return None
        if not feats:
            return "very low"                # outside every modelled extent
        found = {str(f.get("risk_band", "")).strip().lower() for f in feats}
        for b in FLOOD_BAND_ORDER:
            if b in found:
                return b
        return None                          # unrecognised attributes: treat as a failed lookup

    out = {"rivers_sea": band(raw["rivers_sea"]), "surface_water": band(raw["surface_water"])}

    fz = raw["flood_zone"]
    if fz is None:
        out["flood_zone"] = None
    else:
        zones = {str(f.get("flood_zone", "")).upper() for f in fz}
        out["flood_zone"] = "3" if "FZ3" in zones else "2" if "FZ2" in zones else "1"

    for key in ("reservoir_dry", "reservoir_wet"):
        feats = raw[key]
        out[key] = None if feats is None else sorted(
            {(f.get("reservoir") or "").strip() for f in feats if f.get("reservoir")})

    rec = raw["recorded"]
    if rec is None:
        out["recorded"] = None
    else:
        events = {}
        for f in rec:
            # outlines the EA itself rejected from its Historic Flood Map are left out
            if "rejected" in str(f.get("hfm_status", "")).lower():
                continue
            name = (f.get("name") or "Unnamed flood event").strip()
            start = str(f.get("start_date") or "")[:10]
            if name not in events or start > events[name]["start"]:
                events[name] = {"name": name, "start": start,
                                "cause": f.get("flood_caus") or "", "source": f.get("flood_src") or ""}
        out["recorded"] = sorted(events.values(), key=lambda e: e["start"], reverse=True)
    return out

# ── Article 4 directions and tree preservation orders (Planning Data, OGL) ────
PLANNING_DATA = "https://www.planning.data.gov.uk/entity.json"

def _planning_entities(dataset, lat=None, lng=None, wkt=None, limit=20):
    params = {"dataset": dataset, "limit": limit}
    if wkt:
        params.update({"geometry": wkt, "geometry_relation": "intersects"})
    else:
        params.update({"longitude": f"{lng:.6f}", "latitude": f"{lat:.6f}"})
    r = requests.get(PLANNING_DATA, params=params, timeout=15, headers=HEADERS)
    r.raise_for_status()
    return [e for e in r.json().get("entities", []) if not e.get("end-date")]

def _box_wkt(lat, lng, half_m):
    dlat = half_m / 111320
    dlng = half_m / (111320 * math.cos(math.radians(lat)))
    w, e, s, n = lng - dlng, lng + dlng, lat - dlat, lat + dlat
    return f"POLYGON(({w:.6f} {s:.6f},{e:.6f} {s:.6f},{e:.6f} {n:.6f},{w:.6f} {n:.6f},{w:.6f} {s:.6f}))"

def fetch_article4(lat, lng):
    """Article 4 direction areas covering the point: list of {name, start}, or None on failure."""
    try:
        ents = _planning_entities("article-4-direction-area", lat, lng)
    except Exception:
        return None
    seen, out = set(), []
    for e in ents:
        name = (e.get("name") or "Article 4 direction").strip()
        if name.lower() in seen:
            continue
        seen.add(name.lower())
        out.append({"name": name, "start": e.get("start-date") or ""})
    return out

def fetch_tree_preservation(lat, lng, radius_m=50):
    """TPO areas covering the point and individually protected trees within radius_m.
    Returns {"zones": [...], "trees": [...]}, or None on failure."""
    try:
        zones = _planning_entities("tree-preservation-zone", lat, lng)
        trees = _planning_entities("tree", wkt=_box_wkt(lat, lng, radius_m), limit=50)
    except Exception:
        return None
    def label(e):
        return (e.get("tree-preservation-order") or e.get("name") or e.get("reference") or "TPO").strip()
    return {"zones": sorted({label(e) for e in zones}),
            "trees": sorted({label(e) for e in trees}),
            "tree_count": len(trees)}

# ── Planning applications (PlanIt aggregator) ─────────────────────────────────
# PlanIt's FAQ: data may be used for anything, no attribution needed; keep to
# about one /api/applics request a minute and put a contact address in the
# User-Agent. One request per report keeps well inside that.
PLANIT_API = "https://www.planit.org.uk/api/applics/json"
PLANIT_CONTACT = os.environ.get("PLANIT_CONTACT", "survey@cwhsurveyors.co.uk")
_STREET_ABBR = {"STREET": "ST", "ROAD": "RD", "AVENUE": "AVE", "LANE": "LN", "CLOSE": "CL",
                "DRIVE": "DR", "CRESCENT": "CRES", "PLACE": "PL", "COURT": "CT", "GARDENS": "GDNS",
                "TERRACE": "TER", "SQUARE": "SQ", "GROVE": "GR"}

def _addr_key(text):
    words = _norm_words(text).split()
    return " " + " ".join(_STREET_ABBR.get(w, w) for w in words) + " "

def _subject_address_key(address):
    """'197 High Street, Cottenham' -> ' 197 HIGH ST '; keeps 'Flat 2, 10 Mill Road' together."""
    parts = [p.strip() for p in address.split(",") if p.strip()]
    if not parts:
        return ""
    first = parts[0]
    if re.match(r"^(flat|apartment|unit|apt)\b", first, re.I) and len(parts) > 1:
        first = f"{first} {parts[1]}"
    key = _addr_key(first)
    return key if len(key.split()) >= 2 else ""

PLANIT_FIELDS = "uid,address,description,app_state,start_date,distance,url,decision:other_fields->decision"

def fetch_planning_history(lat, lng, address, search_km=0.25, nearby_km=0.1):
    """Planning applications around the point. Those whose address matches the
    subject property are looked for within search_km (a postcode centre can be
    well over 100 m from the house on a long rural frontage); other applications
    are listed only if within nearby_km.
    Returns {"subject": [...], "nearby": [...], "nearby_total": n}, or None on failure."""
    params = {"lat": f"{lat:.6f}", "lng": f"{lng:.6f}", "krad": search_km, "pg_sz": 500,
              "sort": "distance", "compress": "on", "select": PLANIT_FIELDS}
    headers = {"User-Agent": f"CWH-Property-Report/1.0 (+{PLANIT_CONTACT})"}
    try:
        r = requests.get(PLANIT_API, params=params, timeout=30, headers=headers)
        r.raise_for_status()
        records = r.json().get("records", [])
    except Exception:
        return None
    key = _subject_address_key(address)
    subject, nearby, seen = [], [], set()
    for rec in records:
        ref = rec.get("uid") or ""
        if ref and ref in seen:             # PlanIt sometimes holds the same application twice
            continue
        seen.add(ref)
        item = {
            "date":        str(rec.get("start_date") or "")[:10],
            "ref":         ref,
            "url":         rec.get("url") or "",
            "address":     (rec.get("address") or "").strip(),
            "description": re.sub(r"\s+", " ", rec.get("description") or "").strip(),
            "decision":    (rec.get("decision") or rec.get("app_state") or "").strip(),
            "distance_m":  round((rec.get("distance") or 0) * 1000),
        }
        if key and key in _addr_key(item["address"]):
            subject.append(item)
        elif item["distance_m"] <= nearby_km * 1000:
            nearby.append(item)
    subject.sort(key=lambda a: a["date"], reverse=True)
    nearby.sort(key=lambda a: a["date"], reverse=True)
    return {"subject": subject, "nearby": nearby, "nearby_total": len(nearby),
            "search_m": round(search_km * 1000), "nearby_m": round(nearby_km * 1000)}

# ── Formal searches triggered by the desk data ────────────────────────────────
def _first_upper(text):
    return text[:1].upper() + text[1:]

def assess_formal_searches(coal_risk, mine_entries, flood, conservation_area, listed_building,
                           article4, tpo):
    """Which formal searches/enquiries the desk data points to, for the Section H
    legal-adviser enquiries. Returns a list of (search, status, reason) where
    status is 'RECOMMENDED', 'CONFIRM' or 'NOT TRIGGERED'."""
    rows = []

    # CON29M — coal mining
    why = []
    if coal_risk == "high":
        why.append("within a Coal Mining Development High Risk Area")
    elif coal_risk == "low":
        why.append("within the coalfield (Development Low Risk Area)")
    if mine_entries and mine_entries.get("in_zone"):
        why.append("the postcode centre falls on a mine entry zone of influence")
    if mine_entries and mine_entries.get("count"):
        n = mine_entries["count"]
        why.append(f"{n} recorded mine entr{'y' if n == 1 else 'ies'} within c. {mine_entries['radius_m']} m")
    if why:
        rows.append(("CON29M Coal Mining Report", "RECOMMENDED", _first_upper("; ".join(why)) + "."))
    elif mine_entries is None and coal_risk is None:
        rows.append(("CON29M Coal Mining Report", "CONFIRM",
                     "Mine entry lookup unavailable — legal advisers to confirm whether a coal search is needed."))
    else:
        rows.append(("CON29M Coal Mining Report", "NOT TRIGGERED", "Outside the recorded coalfield."))

    # EA Product 4 — detailed rivers & sea flood data for the site
    flood = flood or {}
    why = []
    if flood.get("flood_zone") in ("2", "3"):
        why.append(f"Flood Zone {flood['flood_zone']}")
    if flood.get("rivers_sea") in ("high", "medium"):
        why.append(f"{flood['rivers_sea']} risk from rivers and the sea")
    if flood.get("recorded"):
        why.append("within a recorded flood outline")
    if why:
        rows.append(("EA Product 4 (detailed flood risk data)", "RECOMMENDED",
                     _first_upper("; ".join(why)) + ". Gives modelled flood levels and defence details for the site."))
    elif any(flood.get(k) is None for k in ("flood_zone", "rivers_sea", "recorded")):
        rows.append(("EA Product 4 (detailed flood risk data)", "CONFIRM",
                     "Part of the flood lookup failed — check the EA long-term flood risk service."))
    else:
        rows.append(("EA Product 4 (detailed flood risk data)", "NOT TRIGGERED",
                     "Flood Zone 1, low or very low rivers and sea risk, no recorded flooding."))
    if flood.get("surface_water") in ("high", "medium"):
        rows.append(("Surface water / insurance enquiry", "RECOMMENDED",
                     f"{_first_upper(flood['surface_water'])} surface water risk — buildings insurance terms and any "
                     "flood history should be confirmed (Product 4 does not cover surface water)."))
    if flood.get("reservoir_dry") or flood.get("reservoir_wet"):
        rows.append(("Reservoir flood extent", "CONFIRM",
                     "Within a reservoir flood extent (worst-case dam failure). Usually noted rather than "
                     "investigated; check insurance."))

    # LLC1 / CON29 — local authority search
    items = []
    if conservation_area:
        items.append(f"conservation area ({conservation_area})")
    if listed_building:
        items.append(f"Grade {listed_building.get('grade', '')} listing")
    if article4:
        items.append("Article 4 direction(s): " + ", ".join(a["name"] for a in article4))
    if tpo and (tpo.get("zones") or tpo.get("trees")):
        items.append("tree preservation order(s)")
    if article4 is None or tpo is None:
        items.append("Article 4 and TPO status (the desk lookup was unavailable)")
    if items:
        rows.append(("LLC1 / CON29 local search", "CONFIRM",
                     "Ensure the local search confirms: " + "; ".join(items) + "."))
    else:
        rows.append(("LLC1 / CON29 local search", "STANDARD",
                     "No designations found in the desk data — standard local search."))
    return rows

def fetch_epc(postcode, house_number):
    """Finds the EPC certificate matching house_number at postcode. Returns dict of EPC data."""
    try:
        url = f"https://find-energy-certificate.service.gov.uk/find-a-certificate/search-by-postcode?postcode={postcode.replace(' ', '+')}"
        r = requests.get(url, timeout=15, headers=HEADERS)
        soup = BeautifulSoup(r.text, "html.parser")
        # Certificate links contain the address as their text; search all of them
        cert_links = soup.find_all("a", href=re.compile(r"/energy-certificate/"))
        cert_id = None
        hn = house_number.strip().lower()
        for a in cert_links:
            addr_text = a.get_text(strip=True).lower()
            # Match if house number appears as a word at start or after "flat"/"apartment"
            if re.search(rf'(?:^|\bflat\b|\bapartment\b)\s*{re.escape(hn)}\b', addr_text):
                cert_id = a["href"].split("/")[-1]
                break
        # Broader fallback: any address that starts with the house number
        if not cert_id:
            for a in cert_links:
                addr_text = a.get_text(strip=True).lower()
                if addr_text.startswith(hn + " ") or addr_text.startswith(hn + ","):
                    cert_id = a["href"].split("/")[-1]
                    break
        if not cert_id:
            return None

        # Fetch the full certificate
        cert_url = f"https://find-energy-certificate.service.gov.uk/energy-certificate/{cert_id}"
        r2 = requests.get(cert_url, timeout=15, headers=HEADERS)
        soup2 = BeautifulSoup(r2.text, "html.parser")
        text = soup2.get_text(separator="\n")
        # Build clean line list for label-then-value parsing
        lines = [l.strip() for l in text.split("\n") if l.strip()]

        def after_label(label, default="N/A"):
            """Return the line immediately after the first line matching label (case-insensitive)."""
            lbl = label.lower()
            for i, ln in enumerate(lines):
                if ln.lower() == lbl and i + 1 < len(lines):
                    return lines[i + 1]
            return default

        def in_sentence(pattern, default="N/A"):
            m = re.search(pattern, text, re.IGNORECASE)
            return m.group(1).strip() if m else default

        # Rating/score: page shows "62 D" and "89 B" on consecutive lines after chart
        current_score, current_rating, pot_score, pot_rating = "N/A", "N/A", "N/A", "N/A"
        score_block = re.search(r"(\d+)\s+([A-G])\s*\n\s*(\d+)\s+([A-G])", text)
        if score_block:
            current_score, current_rating = score_block.group(1), score_block.group(2)
            pot_score,     pot_rating     = score_block.group(3), score_block.group(4)
        else:
            # Fallback: look for standalone rating line
            rm = re.search(r"^Energy rating\s*$\s*^([A-G])$", text, re.MULTILINE)
            if rm:
                current_rating = rm.group(1)

        # Building features: lines after "Feature / Description / Rating" header come in triplets
        FEATURE_LABELS = ["Wall", "Roof", "Window", "Main heating", "Main heating control",
                          "Hot water", "Lighting", "Floor", "Secondary heating"]
        features = []
        i = 0
        while i < len(lines) - 2:
            if lines[i] in FEATURE_LABELS:
                features.append({
                    "feature": lines[i],
                    "desc":    lines[i + 1],
                    "rating":  lines[i + 2] if lines[i + 2] in
                               ("Very good", "Good", "Average", "Poor", "Very poor", "N/A") else "N/A",
                })
                i += 3
            else:
                i += 1

        return {
            "cert_id":      cert_id,
            "cert_url":     cert_url,
            "rating":       current_rating,
            "score":        current_score,
            "pot_rating":   pot_rating,
            "pot_score":    pot_score,
            "valid_until":  after_label("Valid until"),
            "cert_date":    after_label("Date of certificate", after_label("Date of assessment")),
            "floor_area":   after_label("Total floor area"),
            "prop_type":    after_label("Property type"),
            "annual_cost":  in_sentence(r"spend\s*([\xc2\xa3\£]\S+\s+per year)", "N/A"),
            "co2":          in_sentence(r"This property produces\s*\n\s*(\S+\s+tonnes of CO2)", "N/A"),
            "primary_use":  in_sentence(r"primary energy use for this property per year is (.+?)\.", "N/A"),
            "features":     features,
        }
    except Exception as e:
        return None

_PPD_TYPES   = {"D": "Detached", "S": "Semi-detached", "T": "Terraced", "F": "Flat", "O": "Other"}
_PPD_TENURES = {"F": "Freehold", "L": "Leasehold"}

def _norm_words(text):
    return " " + re.sub(r"[^A-Z0-9 ]", " ", (text or "").upper()).replace("  ", " ") + " "

def _match_subject_sales(rows, address):
    """Pick the subject property's sales out of a postcode's Price Paid rows.
    Works for both the Land Registry CSV and the property-shared API, whose
    rows are normalised to keys: paon, saon, street, price, date (YYYY-MM-DD),
    property_type, estate_type, new_build (bool), transaction_category.
    Land Registry stores a flat's number in SAON (e.g. "93") and the building
    in PAON (e.g. "THE ASH BUILDING"), so both must appear in the address."""
    addr = _norm_words(address)
    sales, seen = [], set()
    for row in rows:
        if row.get("transaction_category") == "D":   # deleted/corrected records
            continue
        paon = _norm_words(row.get("paon")).strip()
        saon = _norm_words(row.get("saon")).strip()
        saon_core = re.sub(r"^(FLAT|APARTMENT|UNIT|APT)\s+", "", saon)
        if not paon or f" {paon} " not in addr:
            continue
        if saon and f" {saon_core} " not in addr:
            continue
        key = (row.get("date"), str(row.get("price")))
        if key in seen:
            continue
        seen.add(key)
        parts = [p.title() for p in (row.get("saon"), row.get("paon")) if p]
        street = (row.get("street") or "").title()
        # "197 High Street" for a numbered house; "93 The Ash Building, Rudduck Way" for a named building
        paon_txt = (row.get("paon") or "").strip()
        sep = " " if re.match(r"^\d+[A-Z]?(-\d+[A-Z]?)?$", paon_txt) else ", "
        label = " ".join(parts) + (f"{sep}{street}" if street else "")
        try:
            d = datetime.strptime(str(row["date"])[:10], "%Y-%m-%d")
            date_txt = d.strftime("%d %b %Y").lstrip("0")
        except Exception:
            d, date_txt = None, str(row.get("date", ""))
        try:
            price_txt = f"£{int(row['price']):,}"
        except Exception:
            price_txt = str(row.get("price", ""))
        sales.append({
            "address":   label,
            "date":      date_txt,
            "price":     price_txt,
            "type":      _PPD_TYPES.get(row.get("property_type"), "") +
                         (" (new build)" if row.get("new_build") else ""),
            "type_code": row.get("property_type"),
            "tenure":    _PPD_TENURES.get(row.get("estate_type"), ""),
            "_sort":     d or datetime.min,
        })
    sales.sort(key=lambda s: s["_sort"], reverse=True)
    return sales

def fetch_land_registry_sales(postcode, address):
    """Sold prices for the subject property from HM Land Registry Price Paid
    Data (official, free CSV endpoint). Much more reliable than scraping
    Rightmove. Returns None if the service could not be reached."""
    url = (f"https://landregistry.data.gov.uk/app/ppd/ppd_data.csv"
           f"?postcode={postcode.replace(' ', '+')}&header=true&limit=all")
    try:
        import csv, io
        r = requests.get(url, timeout=30, headers=HEADERS)
        if r.status_code != 200:
            return None
        rows = [{
            "paon": row.get("paon"), "saon": row.get("saon"), "street": row.get("street"),
            "price": row.get("price_paid"), "date": row.get("deed_date"),
            "property_type": row.get("property_type"), "estate_type": row.get("estate_type"),
            "new_build": row.get("new_build") == "Y",
            "transaction_category": row.get("transaction_category"),
        } for row in csv.DictReader(io.StringIO(r.text))]
        return _match_subject_sales(rows, address)
    except Exception:
        return None

# ── UK property connector (open-source property-shared API) ───────────────────
# The same open-source "UK property" connector Richard uses in Claude
# (github: paulieb89/property-shared, MIT licence), called over its public
# REST API — no key required. Supplies comparable sales (with EPC floor area /
# price per sq ft), rental listings and a Price Paid backup source.
PROPERTY_API = "https://property-shared.fly.dev"

def _property_api(path, **params):
    try:
        r = requests.get(PROPERTY_API + path, timeout=45, headers=HEADERS,
                         params={k: v for k, v in params.items() if v is not None})
        return r.json() if r.status_code == 200 else None
    except Exception:
        return None

def fetch_connector_sales(postcode, address):
    """Backup source for the subject's sales: the connector's Price Paid
    snapshot for the postcode, matched with the same rules as above."""
    data = _property_api("/v1/ppd/transactions", postcode=postcode, limit=200)
    if not data:
        return None
    return _match_subject_sales(data.get("results", []), address)

def _ppd_type_code(epc_prop_type, sales):
    """F/D/S/T for the subject, from its own Land Registry record if there is
    one, otherwise from the EPC property type text (e.g. 'Mid-terrace house')."""
    if sales and sales[0].get("type_code") in ("F", "D", "S", "T"):
        return sales[0]["type_code"]
    t = (epc_prop_type or "").lower()
    if "flat" in t or "maisonette" in t:
        return "F"
    if "semi" in t:
        return "S"
    if "terrace" in t:
        return "T"
    if "detached" in t:
        return "D"
    return None

def fetch_local_market(postcode, type_code):
    """Local market context from the connector: comparable sales of the same
    property type over the last 24 months (postcode sector, widening to the
    district if fewer than 3), EPC-matched price per sq ft, and Rightmove
    rental listings nearby. Returns None if the connector is unreachable."""
    level = "sector"
    comps = _property_api("/v1/ppd/comps", postcode=postcode, property_type=type_code, months=24,
                          limit=200, enrich_epc="true", search_level=level)
    if comps is not None and (comps.get("count") or 0) < 3:
        wider = _property_api("/v1/ppd/comps", postcode=postcode, property_type=type_code, months=24,
                              limit=200, enrich_epc="true", search_level="district")
        if wider and (wider.get("count") or 0) > (comps.get("count") or 0):
            comps, level = wider, "district"
    rental = _property_api("/v1/analysis/rental", postcode=postcode, building_type=type_code)
    if comps is None and rental is None:
        return None

    out = {"level": level, "type_code": type_code, "comps": [], "count": 0}
    if comps:
        out.update({
            "count":       comps.get("count") or 0,
            "median":      comps.get("median"),
            "p25":         comps.get("percentile_25"),
            "p75":         comps.get("percentile_75"),
            "median_ppsf": comps.get("median_price_per_sqft"),
            "coverage_to": (comps.get("provenance") or {}).get("coverage_to"),
        })
        for t in comps.get("transactions", []):
            epc_m = t.get("epc_match") or {}
            area_sqm = epc_m.get("floor_area") or t.get("epc_floor_area_sqm")
            parts = [p.title() for p in (t.get("saon"), t.get("paon")) if p]
            paon_txt = (t.get("paon") or "").strip()
            sep = " " if re.match(r"^\d+[A-Z]?$", paon_txt) else ", "
            street = (t.get("street") or "").title()
            try:
                date_txt = datetime.strptime(t["date"][:10], "%Y-%m-%d").strftime("%b %Y")
            except Exception:
                date_txt = t.get("date", "")
            price = t.get("price")
            out["comps"].append({
                "address": " ".join(parts) + (f"{sep}{street}" if street else ""),
                "postcode": t.get("postcode", ""),
                "date":    date_txt,
                "price":   price,
                "sqft":    round(area_sqm * 10.7639) if area_sqm else None,
                "ppsf":    t.get("price_per_sqft") or (round(price / (area_sqm * 10.7639))
                                                       if price and area_sqm else None),
                "rating":  epc_m.get("rating") or t.get("epc_rating"),
            })
        # Show the 6 most recent comparables, preferring ones matched to an EPC
        # (so floor area and price per sq ft are available) when there are enough.
        with_area = [c for c in out["comps"] if c["sqft"]]
        out["comps"] = (with_area if len(with_area) >= 4 else out["comps"])[:6]
    if rental and rental.get("median_rent_monthly"):
        out.update({
            "rent_median": rental.get("median_rent_monthly"),
            "rent_low":    rental.get("rent_range_low"),
            "rent_high":   rental.get("rent_range_high"),
            "rent_count":  rental.get("rental_listings_count"),
            "rent_radius": rental.get("search_radius_miles"),
        })
    if out.get("rent_median") and out.get("median"):
        out["gross_yield"] = round(out["rent_median"] * 12 / out["median"] * 100, 1)
    return out

def fetch_sales_history(postcode, house_number):
    """Scrapes Rightmove for the subject property's sale(s).
    Rightmove page structure: address in an <h3>/<h2> heading, then transaction
    rows (<tr>) immediately follow. Col 0 = date, col 1 = price, col 2 = type, col 3 = tenure.
    """
    pc_slug = postcode.replace(" ", "-").lower()
    url = f"https://www.rightmove.co.uk/house-prices/{pc_slug}.html"
    try:
        r = requests.get(url, timeout=15, headers=HEADERS)
        soup = BeautifulSoup(r.text, "html.parser")
        sales = []
        hn = house_number.strip().lower()

        # Each property block has a heading then transaction rows.
        # The heading and rows share a common ancestor — walk up until we find one with <tr>.
        for heading in soup.find_all(["h2", "h3", "h4", "dt", "strong"]):
            heading_text = heading.get_text(strip=True).lower()
            if not re.match(rf'^{re.escape(hn)}\b', heading_text):
                continue
            # Walk up ancestors until we find one that contains <tr> elements
            ancestor = heading.parent
            for _ in range(8):
                if ancestor.find("tr"):
                    break
                ancestor = ancestor.parent
            for row in ancestor.find_all("tr"):
                cells = row.find_all("td")
                if len(cells) >= 2:
                    price_text = cells[1].get_text(strip=True)
                    # Skip non-sale rows (e.g. "See what it's worth now")
                    if not re.search(r'[\£\$\€]\s*[\d,]+', price_text):
                        continue
                    sales.append({
                        "address": heading.get_text(strip=True),
                        "date":    cells[0].get_text(strip=True),
                        "price":   price_text,
                        "type":    cells[2].get_text(strip=True) if len(cells) > 2 else "",
                        "tenure":  cells[3].get_text(strip=True) if len(cells) > 3 else "",
                    })
            if sales:
                break

        # Wider fallback: scan all <tr> where any cell contains the house number
        if not sales:
            for row in soup.find_all("tr"):
                cells = row.find_all("td")
                row_text = row.get_text(" ", strip=True).lower()
                if (len(cells) >= 2 and
                        re.search(rf'\b{re.escape(hn)}\b', row_text) and
                        any(c for c in cells if "£" in c.get_text())):
                    sales.append({
                        "address": postcode,
                        "date":    cells[0].get_text(strip=True),
                        "price":   cells[1].get_text(strip=True),
                        "type":    cells[2].get_text(strip=True) if len(cells) > 2 else "",
                        "tenure":  cells[3].get_text(strip=True) if len(cells) > 3 else "",
                    })

        return sales, url
    except Exception:
        return [], url

def haversine_miles(lat1, lon1, lat2, lon2):
    R = 3958.8
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat/2)**2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon/2)**2
    return R * 2 * math.asin(math.sqrt(a))

OVERPASS_HEADERS = {
    "Content-Type": "application/x-www-form-urlencoded",
    "User-Agent": "PropertyReportEngine/1.0 (property survey tool)",
}
OVERPASS_MIRRORS = [
    "https://overpass-api.de/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
]

import threading
_OVERPASS_LOCK = threading.Lock()

def _overpass(query, timeout=40, retries=2):
    # The free Overpass servers limit concurrent requests per user, so when
    # generate_report fetches data in parallel the Overpass calls still take
    # turns (two simultaneous queries were getting rejected/timing out).
    with _OVERPASS_LOCK:
        return _overpass_unlocked(query, timeout, retries)

def _overpass_unlocked(query, timeout=40, retries=2):
    """POST an Overpass query, trying every mirror, and retrying the whole
    mirror list up to `retries` times if all of them fail first time round —
    the free Overpass mirrors intermittently time out or rate-limit, and a
    short retry clears most of those transient failures. If every attempt
    fails the result carries "_failed": True so the report can say the
    service was unavailable rather than implying nothing exists nearby."""
    for attempt in range(retries):
        for url in OVERPASS_MIRRORS:
            try:
                r = requests.post(url, data={"data": query},
                                  headers=OVERPASS_HEADERS, timeout=timeout)
                if r.status_code == 200 and r.text.strip():
                    return r.json()
            except Exception:
                continue
        if attempt < retries - 1:
            time.sleep(3)
    return {"elements": [], "_failed": True}

def _stations_from_elements(elements, lat, lng):
    """Nearest 4 National Rail stations from Overpass elements.
    Only stations with a CRS code (the 3-letter National Rail code, e.g. CBG)
    are kept, which excludes heritage/tourist railways, Underground/metro,
    tram and miniature railway stops."""
    nearest = {}
    for el in elements:
        tags = el.get("tags", {})
        if tags.get("railway") != "station" or "ref:crs" not in tags:
            continue
        name = tags.get("name", "")
        if not name or tags.get("usage") == "tourism" or tags.get("railway:preserved") == "yes":
            continue
        # Underground/metro stops can carry pseudo-CRS codes (e.g. ZOC) too
        if tags.get("station") in ("subway", "light_rail", "monorail", "miniature", "funicular"):
            continue
        plat = el.get("lat", el.get("center", {}).get("lat"))
        plon = el.get("lon", el.get("center", {}).get("lon"))
        if plat is None or plon is None:
            continue
        dist = haversine_miles(lat, lng, plat, plon)
        crs = tags["ref:crs"]
        if crs not in nearest or dist < nearest[crs][1]:
            nearest[crs] = (name, dist)
    return sorted(nearest.values(), key=lambda x: x[1])[:4]

def fetch_rail_stations(lat, lng):
    """Returns up to 4 nearest National Rail stations with distances."""
    try:
        query = (f'[out:json][timeout:30];nwr[railway=station]["ref:crs"]'
                 f'(around:20000,{lat},{lng});out center tags;')
        return _stations_from_elements(_overpass(query).get("elements", []), lat, lng)
    except Exception:
        return []

def _wgs84_to_osgb(lat, lon):
    """WGS84 lat/lon -> OS National Grid easting/northing (OSGB36).
    Uses the OS 7-parameter Helmert datum shift (accurate to c. 5 m). The
    earlier version projected WGS84 directly onto the grid without the datum
    shift, which put every point c. 120 m out (about 100 m west, 75 m north)."""
    # WGS84 geodetic -> cartesian (GRS80 ellipsoid)
    a1, b1 = 6378137.000, 6356752.3141
    la, lo = math.radians(lat), math.radians(lon)
    e2 = 1 - (b1 * b1) / (a1 * a1)
    nu = a1 / math.sqrt(1 - e2 * math.sin(la) ** 2)
    x = nu * math.cos(la) * math.cos(lo)
    y = nu * math.cos(la) * math.sin(lo)
    z = (1 - e2) * nu * math.sin(la)
    # Helmert transform WGS84 -> OSGB36
    tx, ty, tz, s = -446.448, 125.157, -542.060, 20.4894e-6
    rx, ry, rz = (math.radians(v / 3600) for v in (-0.1502, -0.2470, -0.8421))
    x, y, z = (tx + (1 + s) * x - rz * y + ry * z,
               ty + rz * x + (1 + s) * y - rx * z,
               tz - ry * x + rx * y + (1 + s) * z)
    # cartesian -> geodetic on the Airy 1830 ellipsoid
    a, b = 6377563.396, 6356256.909
    e2 = 1 - (b * b) / (a * a)
    p = math.hypot(x, y)
    phi = math.atan2(z, p * (1 - e2))
    for _ in range(10):
        nu = a / math.sqrt(1 - e2 * math.sin(phi) ** 2)
        phi = math.atan2(z + e2 * nu * math.sin(phi), p)
    lam = math.atan2(y, x)
    # Transverse Mercator projection (National Grid)
    F0 = 0.9996012717
    lat0, lon0 = math.radians(49), math.radians(-2)
    N0, E0 = -100000, 400000
    n = (a - b) / (a + b)
    sinp, cosp, tanp = math.sin(phi), math.cos(phi), math.tan(phi)
    nu  = a * F0 / math.sqrt(1 - e2 * sinp ** 2)
    rho = a * F0 * (1 - e2) / (1 - e2 * sinp ** 2) ** 1.5
    eta2 = nu / rho - 1
    M = b * F0 * (
        ((1 + n + 5/4*n**2 + 5/4*n**3) * (phi - lat0))
        - ((3*n + 3*n**2 + 21/8*n**3) * math.sin(phi - lat0) * math.cos(phi + lat0))
        + ((15/8*n**2 + 15/8*n**3) * math.sin(2*(phi - lat0)) * math.cos(2*(phi + lat0)))
        - (35/24*n**3 * math.sin(3*(phi - lat0)) * math.cos(3*(phi + lat0)))
    )
    I    = M + N0
    II   = nu / 2 * sinp * cosp
    III  = nu / 24 * sinp * cosp ** 3 * (5 - tanp ** 2 + 9 * eta2)
    IIIA = nu / 720 * sinp * cosp ** 5 * (61 - 58 * tanp ** 2 + tanp ** 4)
    IV   = nu * cosp
    V    = nu / 6 * cosp ** 3 * (nu / rho - tanp ** 2)
    VI   = nu / 120 * cosp ** 5 * (5 - 18*tanp**2 + tanp**4 + 14*eta2 - 58*tanp**2*eta2)
    dlon = lam - lon0
    N = I  + II * dlon ** 2 + III * dlon ** 4 + IIIA * dlon ** 6
    E = E0 + IV * dlon      + V   * dlon ** 3 + VI   * dlon ** 5
    return E, N

def fetch_soil(lat, lng):
    """Returns soil type info from LandIS Soilscapes (Cranfield University)."""
    try:
        E, N = _wgs84_to_osgb(lat, lng)
        url = f"https://www.landis.org.uk/soilscapes/get_data_json.php?latlong={E:.0f},{N:.0f}"
        r = requests.get(url, timeout=15, headers={
            **HEADERS,
            "Referer": "https://www.landis.org.uk/soilscapes/index.cfm",
        })
        d = r.json()
        ssid = d.get("ss_id", "")
        name = d.get("soilscape", "")
        if not name:
            return None, None
        return {
            "name":      name,
            "ssid":      ssid,
            "texture":   d.get("texture",          "N/A"),
            "drainage":  d.get("drainage",          "N/A"),
            "fertility": d.get("fertility",         "N/A"),
            "carbon":    d.get("carbon",            "N/A"),
            "landcover": d.get("landcover",         "N/A"),
            "water":     d.get("water_protection",  "N/A"),
        }, "https://www.landis.org.uk/soilscapes/"
    except Exception:
        return None, None

UKSO_BGS_WMS_URL = "https://map.bgs.ac.uk/arcgis/services/UKSO/UKSO_BGS/MapServer/WMSServer"

def fetch_uk_soil_texture(lat, lng):
    """Returns detailed 1:50,000-scale soil texture/parent material data from
    the BGS UK Soil Observatory (UKSO) — the site's ArcGIS REST endpoint
    blocks direct query/identify (capabilities locked to 'Map' only), but
    its WMS GetFeatureInfo interface is open and returns the same underlying
    Parent Material Model data the interactive map uses. Much finer-grained
    than the 625k bedrock/superficial geology above — this is what actually
    picks up localised clay pockets (e.g. clay-with-flints on chalk) that
    the coarser dataset misses."""
    try:
        d = 0.001
        bbox = f"{lng-d},{lat-d},{lng+d},{lat+d}"
        url = (
            f"{UKSO_BGS_WMS_URL}?service=WMS&version=1.1.1&request=GetFeatureInfo"
            f"&layers=Parent.Material.Soil.texture&query_layers=Parent.Material.Soil.texture"
            f"&srs=EPSG:4326&bbox={bbox}&width=101&height=101&x=50&y=50"
            f"&info_format=application/json"
        )
        r = requests.get(url, timeout=10, headers=HEADERS)
        root = ET.fromstring(r.text)
        fields = root.find("{http://www.esri.com/wms}FIELDS")
        if fields is None:
            fields = root.find("FIELDS")
        if fields is None or not fields.get("SIMPLE_TEX"):
            return None
        a = fields.attrib
        return {
            "texture":          a.get("SIMPLE_TEX", ""),
            "soil_group":       a.get("SOIL_GROUP", ""),
            "soil_group_desc":  a.get("SOIL_GROUP_DESC", ""),
            "depth":            a.get("SOIL_DEPTH", ""),
            "depth_desc":       a.get("SOIL_DEPTH_DESC", ""),
            "calcareous":       a.get("CACO3_RANK", ""),
            "parent_material":  a.get("ESB_DESC", ""),
        }
    except Exception:
        return None

BGS_GEOLOGY_URL = "https://services3.arcgis.com/7bJVHfju2RXdGZa4/arcgis/rest/services/BGS_625k_geology/FeatureServer"

def fetch_bedrock_geology(lat, lng):
    """Returns bedrock and superficial geology from the British Geological
    Survey's official 625k Geology dataset (Living Atlas). Distinct from
    Soilscapes above — this is the underlying geological substrate (bedrock
    lithology/age and any superficial/drift deposits), not agricultural soil
    classification."""
    result = {"bedrock": None, "superficial": None}
    for layer_id, key in ((1, "bedrock"), (2, "superficial")):
        try:
            url = (
                f"{BGS_GEOLOGY_URL}/{layer_id}/query"
                f"?geometry={lng},{lat}&geometryType=esriGeometryPoint&inSR=4326"
                f"&spatialRel=esriSpatialRelIntersects&outFields=*"
                f"&returnGeometry=false&f=json"
            )
            r = requests.get(url, timeout=10, headers=HEADERS)
            features = r.json().get("features", [])
            if features:
                a = features[0]["attributes"]
                result[key] = {
                    "lithology":   a.get("LITHOLOGY", ""),
                    "age":         a.get("AGE", ""),
                    "period":      a.get("PERIOD", ""),
                    "type":        a.get("TYPE", ""),
                    "environment": a.get("ENVIRONMENT", ""),
                }
        except Exception:
            continue
    return result

CLAY_KEYWORDS = ("clay", "till", "diamicton", "mudstone", "boulder clay")

def assess_clay_soil(geology, soil_texture=None):
    """Practical clay/no-clay indicator. Prefers the fine-grained (1:50,000)
    UKSO soil texture data (soil_texture, from fetch_uk_soil_texture) when
    available, since it catches localised clay pockets — e.g. clay-with-
    flints on chalk — that the coarser 1:625,000 bedrock/superficial geology
    dataset misses. Falls back to a keyword read of that coarser geology
    data only if the UKSO texture lookup failed."""
    if soil_texture and soil_texture.get("texture"):
        tex = soil_texture["texture"]
        tex_lower = tex.lower()
        if "clay" in tex_lower:
            return ("YES", f"UKSO soil texture (1:50,000) at this location is recorded as "
                            f"{_sentence_case(tex).lower()} — {soil_texture.get('soil_group_desc', '')}".rstrip(" —"))
        else:
            return ("NO", f"UKSO soil texture (1:50,000) at this location is recorded as "
                           f"{_sentence_case(tex).lower()}, not clay-bearing.")

    # Fallback: coarser 625k bedrock/superficial geology, if the UKSO lookup failed
    bedrock     = geology.get("bedrock") or {}
    superficial = geology.get("superficial") or {}
    b_lith = (bedrock.get("lithology") or "").lower()
    s_lith = (superficial.get("lithology") or "").lower()

    b_clay = any(kw in b_lith for kw in CLAY_KEYWORDS)
    s_clay = any(kw in s_lith for kw in CLAY_KEYWORDS)

    if s_clay and b_clay:
        return ("YES", f"Both the superficial deposits ({superficial.get('lithology')}) "
                        f"and bedrock ({bedrock.get('lithology')}) are clay-bearing. "
                        f"(1:625,000 regional data — UKSO detailed lookup was unavailable.)")
    elif s_clay:
        return ("YES", f"The superficial deposits at this location are recorded as "
                        f"{superficial.get('lithology')}, which is clay-bearing. "
                        f"(1:625,000 regional data — UKSO detailed lookup was unavailable.)")
    elif b_clay:
        return ("YES", f"The bedrock at this location is recorded as {bedrock.get('lithology')}, "
                        f"which is clay-bearing. "
                        f"(1:625,000 regional data — UKSO detailed lookup was unavailable.)")
    elif superficial or bedrock:
        basis = superficial.get('lithology') if superficial else bedrock.get('lithology')
        return ("NO", f"Neither the recorded superficial deposits nor bedrock indicate clay — "
                       f"nearest surface material is {basis}. "
                       f"(1:625,000 regional data — UKSO detailed lookup was unavailable.)")
    else:
        return ("UNKNOWN", "No soil texture, bedrock, or superficial geology record available at this location.")

SHOP_TYPES = {"supermarket", "convenience", "general", "department_store", "mall"}

def fetch_schools_and_amenities(lat, lng):
    """Single Overpass query for schools, shops, GPs, and pubs — avoids rate-limit issues.

    Shops are filtered to food/general shop types inside the query itself.
    Previously every shop of any kind within 3 km was requested, which in a
    city (e.g. central Cambridge) is thousands of results and made the query
    time out on every mirror, leaving the amenities section blank.
    Returns (schools, amenities, ok) — ok is False if the service failed."""
    shop_re = "|".join(sorted(SHOP_TYPES))
    query = (
        f"[out:json][timeout:40];"
        f"("
        f"nwr[amenity=school](around:3000,{lat},{lng});"
        f'nwr[shop~"^({shop_re})$"](around:3000,{lat},{lng});'
        f"nwr[amenity=doctors](around:6000,{lat},{lng});"
        f"nwr[amenity=pub](around:2000,{lat},{lng});"
        f");out tags center;"
    )
    schools = []
    amenities = {"shops": [], "doctors": [], "pubs": []}
    ok = True
    try:
        data = _overpass(query)
        ok = not data.get("_failed")
        seen_schools = set()
        for el in data.get("elements", []):
            tags = el.get("tags", {})
            name = tags.get("name", "")
            if not name:
                continue
            el_lat = el.get("lat") or (el.get("center") or {}).get("lat")
            el_lng = el.get("lon") or (el.get("center") or {}).get("lon")
            dist = haversine_miles(lat, lng, el_lat, el_lng) if el_lat else None
            amenity_tag = tags.get("amenity", "")
            shop_tag    = tags.get("shop", "")
            if amenity_tag == "school" and name not in seen_schools:
                seen_schools.add(name)
                schools.append({
                    "name": name,
                    "dist": dist,
                    "url":  f"https://reports.ofsted.gov.uk/search?q={requests.utils.quote(name)}",
                })
            elif shop_tag in SHOP_TYPES:
                amenities["shops"].append({"name": name, "dist": dist})
            elif amenity_tag == "doctors":
                amenities["doctors"].append({"name": name, "dist": dist})
            elif amenity_tag == "pub":
                amenities["pubs"].append({"name": name, "dist": dist})
    except Exception:
        ok = False
    schools.sort(key=lambda x: x["dist"] or 99)
    for key in ("shops", "doctors", "pubs"):
        amenities[key].sort(key=lambda x: x["dist"] or 99)
    return schools[:6], amenities, ok

# ── PDF BUILDER ────────────────────────────────────────────────────────────────
# Design tokens for the polished layout (Nov 2026 redesign)
NAVY      = DARK_BLUE
ACCENT    = MID_BLUE
LABEL_BG  = colors.HexColor("#F3F6FA")
TILE_BG   = colors.HexColor("#F7F9FC")
RULE      = colors.HexColor("#E1E6EE")
MUTED     = colors.HexColor("#6B7280")
INK       = colors.HexColor("#1F2937")
OK_GREEN  = colors.HexColor("#2E7D32")
NEUTRAL   = colors.HexColor("#9CA3AF")

LBL  = S("LBL2",  fontSize=8,   textColor=colors.HexColor("#4B5563"), fontName="Helvetica-Bold", leading=10)
VAL  = S("VAL2",  fontSize=9,   textColor=INK, fontName="Helvetica", leading=11.5)
NOTE = S("NOTE2", fontSize=7.3, textColor=MUTED, fontName="Helvetica-Oblique", leading=9.5)
DISC = S("DISC2", fontSize=6.8, textColor=MUTED, fontName="Helvetica", leading=9)

def _pill(text, color, width=22*mm):
    """Rounded coloured status badge."""
    p = Paragraph(f"<b>{text}</b>", S("PILL", fontSize=7.2, textColor=WHITE,
                                      fontName="Helvetica-Bold", alignment=1, leading=8.5))
    t = Table([[p]], colWidths=[width], cornerRadii=[2.5, 2.5, 2.5, 2.5])
    t.setStyle(TableStyle([
        ("BACKGROUND",    (0,0),(-1,-1), color),
        ("TOPPADDING",    (0,0),(-1,-1), 2.2),
        ("BOTTOMPADDING", (0,0),(-1,-1), 2.8),
        ("LEFTPADDING",   (0,0),(-1,-1), 2),
        ("RIGHTPADDING",  (0,0),(-1,-1), 2),
    ]))
    return t

def _heading(title, width=W):
    """Section heading: accent bar, navy title, small-caps source on the right."""
    main, _, src = title.partition("  (")
    src = src.rstrip(")")
    txt = f'<font name="Helvetica-Bold" size="11" color="#1B3A6B">{main.strip()}</font>'
    src_p = Paragraph(src.upper(), S("HSRC", fontSize=6.5, textColor=MUTED,
                                     fontName="Helvetica", alignment=2, leading=8)) if src else ""
    src_w = 62*mm if (src and width > 120*mm) else 0
    if src and not src_w:      # narrow (half-width) column: source under the title
        txt += f'<br/><font size="6.5" color="#6B7280">{src.upper()}</font>'
    cells = [["", Paragraph(txt, S("HT", leading=13)), src_p if src_w else ""]]
    t = Table(cells, colWidths=[1.3*mm, width - 1.3*mm - src_w, src_w])
    t.setStyle(TableStyle([
        ("BACKGROUND",    (0,0),(0,0), ACCENT),
        ("LEFTPADDING",   (0,0),(0,0), 0), ("RIGHTPADDING", (0,0),(0,0), 0),
        ("LEFTPADDING",   (1,0),(1,0), 2.5*mm),
        ("RIGHTPADDING",  (2,0),(2,0), 0),
        ("TOPPADDING",    (0,0),(-1,-1), 1),
        ("BOTTOMPADDING", (0,0),(-1,-1), 1.5),
        ("VALIGN",        (0,0),(-1,-1), "MIDDLE"),
    ]))
    return [t, Spacer(1, 2*mm)]

def _section_header(story, icon, title, width=W):
    story.extend(_heading(title, width))

def _rows_table(rows, col_widths=None, width=W):
    """Label / value / optional status-badge table.

    rows: (label, value, badge_text, badge_colour). The badge column is only
    created when at least one row has a badge, so tables without badges use
    the full width instead of showing an empty grey column."""
    has_badge = any(r[2] for r in rows)
    if col_widths:
        cw = list(col_widths)
        if len(cw) == 3 and not has_badge:
            cw = [cw[0], cw[1] + cw[2]]
    else:
        cw = [44*mm, width - 44*mm - 27*mm, 27*mm] if has_badge else [44*mm, width - 44*mm]
    data = []
    for label, value, badge, badge_color in rows:
        row = [Paragraph(label, LBL), Paragraph(value, VAL)]
        if len(cw) == 3:
            row.append(_pill(badge, badge_color or NEUTRAL, width=cw[2] - 4*mm) if badge else "")
        data.append(row)
    t = Table(data, colWidths=cw)
    cmds = [
        ("BACKGROUND",    (0,0),(0,-1), LABEL_BG),
        ("LEFTPADDING",   (0,0),(-1,-1), 3*mm),
        ("RIGHTPADDING",  (0,0),(-1,-1), 2.5*mm),
        ("TOPPADDING",    (0,0),(-1,-1), 2.1*mm),
        ("BOTTOMPADDING", (0,0),(-1,-1), 2.1*mm),
        ("VALIGN",        (0,0),(-1,-1), "MIDDLE"),
        ("LINEABOVE",     (0,0),(-1,0),  0.6, RULE),
        ("LINEBELOW",     (0,0),(-1,-1), 0.6, RULE),
    ]
    if len(cw) == 3:
        cmds += [("LEFTPADDING", (2,0),(2,-1), 2*mm), ("RIGHTPADDING", (2,0),(2,-1), 2*mm)]
    t.setStyle(TableStyle(cmds))
    return t

def _section(story, icon, title, rows, note=None, col_widths=None):
    # KeepTogether stops a section heading being stranded at the foot of a
    # page with its table starting on the next one.
    block = _heading(title)
    block.append(_rows_table(rows, col_widths))
    if note:
        block.append(Spacer(1, 1.2*mm))
        block.append(Paragraph(note, NOTE))
    story.append(KeepTogether(block))
    story.append(Spacer(1, 5*mm))

def _part(story, num, title, need=60*mm):
    """Numbered part divider (e.g. '02  FACILITIES & TRANSPORT'). Starts a new
    page if there isn't room for the divider plus its first section (need), so
    it never sits alone at the foot of a page."""
    story.append(CondPageBreak(need))
    story.extend(_part_flowables(num, title))

def _part_flowables(num, title):
    p = Paragraph(f'<font color="#2D6EAA">{num:02d}</font>&nbsp;&nbsp;&nbsp;{title.upper()}',
                  S("PART", fontSize=9.5, textColor=NAVY, fontName="Helvetica-Bold", leading=12))
    t = Table([[p]], colWidths=[W])
    t.setStyle(TableStyle([
        ("LEFTPADDING",   (0,0),(-1,-1), 0),
        ("TOPPADDING",    (0,0),(-1,-1), 1*mm),
        ("BOTTOMPADDING", (0,0),(-1,-1), 1.6*mm),
        ("LINEBELOW",     (0,0),(-1,-1), 1.4, NAVY),
    ]))
    return [t, Spacer(1, 3.5*mm)]

def _tile(label, value, color, sub="", width=43*mm):
    """'At a glance' summary tile with a coloured top edge."""
    content = [
        Paragraph(label.upper(), S("TL", fontSize=6.5, textColor=MUTED, fontName="Helvetica-Bold", leading=8)),
        Spacer(1, 1.2*mm),
        Paragraph(value, S("TV", fontSize=10.5, textColor=INK, fontName="Helvetica-Bold", leading=12.5)),
    ]
    content.append(Paragraph(sub or "&nbsp;", S("TS", fontSize=7, textColor=MUTED, fontName="Helvetica", leading=9)))
    t = Table([[content]], colWidths=[width], rowHeights=[19*mm])
    t.setStyle(TableStyle([
        ("BACKGROUND",    (0,0),(-1,-1), TILE_BG),
        ("LINEABOVE",     (0,0),(-1,0),  2.4, color),
        ("LEFTPADDING",   (0,0),(-1,-1), 3*mm),
        ("RIGHTPADDING",  (0,0),(-1,-1), 2*mm),
        ("TOPPADDING",    (0,0),(-1,-1), 2.4*mm),
        ("BOTTOMPADDING", (0,0),(-1,-1), 2*mm),
        ("VALIGN",        (0,0),(-1,-1), "TOP"),
    ]))
    return t

def _tile_grid(tiles, per_row=4, gap=3*mm):
    tw = (W - gap * (per_row - 1)) / per_row
    cells, widths = [], []
    rows = [tiles[i:i + per_row] for i in range(0, len(tiles), per_row)]
    data = []
    for r in rows:
        line = []
        for j, spec in enumerate(r):
            if j:
                line.append("")
            line.append(_tile(*spec, width=tw))
        data.append(line)
    widths = []
    for j in range(per_row):
        if j:
            widths.append(gap)
        widths.append(tw)
    t = Table(data, colWidths=widths)
    t.setStyle(TableStyle([
        ("LEFTPADDING",   (0,0),(-1,-1), 0), ("RIGHTPADDING", (0,0),(-1,-1), 0),
        ("TOPPADDING",    (0,0),(-1,-1), 0), ("BOTTOMPADDING", (0,0),(-1,-1), gap),
        ("VALIGN",        (0,0),(-1,-1), "TOP"),
    ]))
    return t

def _data_table(header, rows, col_widths, align_right_cols=()):
    """Header-row table used for EPC features and sales history."""
    hs = S("DTH", fontSize=7.5, textColor=WHITE, fontName="Helvetica-Bold", leading=9)
    data = [[Paragraph(h.upper(), hs) for h in header]] + rows
    t = Table(data, colWidths=col_widths, repeatRows=1)
    cmds = [
        ("BACKGROUND",    (0,0),(-1,0), NAVY),
        ("LEFTPADDING",   (0,0),(-1,-1), 3*mm),
        ("RIGHTPADDING",  (0,0),(-1,-1), 2.5*mm),
        ("TOPPADDING",    (0,0),(-1,-1), 1.9*mm),
        ("BOTTOMPADDING", (0,0),(-1,-1), 1.9*mm),
        ("VALIGN",        (0,0),(-1,-1), "MIDDLE"),
        ("LINEBELOW",     (0,1),(-1,-1), 0.6, RULE),
        ("ROWBACKGROUNDS",(0,1),(-1,-1), [WHITE, TILE_BG]),
    ]
    for c in align_right_cols:
        cmds.append(("ALIGN", (c,0),(c,-1), "RIGHT"))
    t.setStyle(TableStyle(cmds))
    return t

def _sentence_case(text):
    """BGS soil data comes back in capitals (e.g. 'CLAYEY LOAM TO SANDY LOAM')."""
    t = (text or "").strip()
    if not t or t == "N/A":
        return t
    t = re.sub(r"(?<=\w)\(", " (", t.lower())
    return t[0].upper() + t[1:]

def _footer_canvas(footer_text):
    """Canvas class that stamps a footer with 'Page X of Y' on every page."""
    from reportlab.pdfgen import canvas as _canvas

    class _NumberedCanvas(_canvas.Canvas):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._saved_pages = []

        def showPage(self):
            self._saved_pages.append(dict(self.__dict__))
            self._startPage()

        def save(self):
            total = len(self._saved_pages)
            for state in self._saved_pages:
                self.__dict__.update(state)
                self.saveState()
                self.setStrokeColor(RULE)
                self.setLineWidth(0.6)
                self.line(15*mm, 11.5*mm, 195*mm, 11.5*mm)
                self.setFont("Helvetica", 6.8)
                self.setFillColor(MUTED)
                self.drawString(15*mm, 7.5*mm, footer_text)
                self.drawRightString(195*mm, 7.5*mm, f"Page {self._pageNumber} of {total}")
                self.restoreState()
                super().showPage()
            super().save()

    return _NumberedCanvas

# ── MAIN ENTRY POINT ───────────────────────────────────────────────────────────

_SMALL_WORDS = {"and", "or", "of", "the", "a", "an", "in", "on", "at", "to",
                "for", "by", "with", "upon", "via", "near"}

def _cap_word(word, force=False):
    """Capitalise a single word, handling hyphenated parts."""
    if "-" in word:
        parts = word.split("-")
        return "-".join(_cap_word(p, force=(i == 0 or p.lower() not in _SMALL_WORDS))
                        for i, p in enumerate(parts))
    base = word.rstrip(",.;")
    suffix = word[len(base):]
    if not force and base.lower() in _SMALL_WORDS:
        return base.lower() + suffix
    return base.capitalize() + suffix

def _title_address(text):
    """Title-case an address: capitalise all words except prepositions mid-address."""
    words = text.strip().split()
    result = []
    for i, word in enumerate(words):
        # Always capitalise first word and any word after a digit-only token (e.g. "4 The Grove")
        prev_is_number = i > 0 and re.match(r'^\d+,?$', words[i - 1])
        force = (i == 0) or prev_is_number
        result.append(_cap_word(word, force=force))
    return " ".join(result)

_GENERIC_NAME_PREFIXES = {"the", "a", "an"}

def _extract_house_identifier(address):
    """Returns the identifier used to match this property against sold-price,
    EPC, and listed-building records. For numbered houses this is just the
    house number (e.g. '12', '3a'). For named properties — very common in
    rural UK addresses ('The Haybarn', 'The Old Vicarage', 'The Barn') — a
    bare first word like 'The' is a near-useless wildcard that matches
    almost any named property sharing the postcode (this caused a real bug:
    Rightmove sales-history matching on 'the' alone picked up an unrelated
    property, 'The Old Vicarage', for a search for 'The Haybarn'). Include
    the next word too when the first word is just a generic article."""
    words = address.strip().split()
    if not words:
        return ""
    first = words[0].rstrip(",")
    if first.lower() in _GENERIC_NAME_PREFIXES and len(words) > 1:
        second = words[1].rstrip(",")
        return f"{first} {second}"
    return first

def generate_report(address, postcode, output_path):
    """
    Fetch all data and generate a PDF report.
    address  : e.g. "197 High Street, Cottenham, Cambridge"
    postcode : e.g. "CB24 8RX"
    output_path : full path for the output PDF
    """
    address  = _title_address(address)
    postcode = postcode.strip().upper()
    print(f"  Fetching data for {address}, {postcode}...")

    # Extract house number/name from address
    house_number = _extract_house_identifier(address)

    # Step 1 — coordinates
    pc_data = fetch_postcode(postcode)
    lat     = pc_data["lat"]
    lng     = pc_data["lng"]
    la_name = pc_data["la"]
    county  = pc_data["county"]
    region  = pc_data["region"]
    if lat is None:
        print(f"  ERROR: Could not resolve postcode {postcode}")
        return None

    # Step 2 — fetch everything in parallel (each source is independent, and
    # running them side by side cuts generation time from minutes to roughly
    # the time of the slowest single lookup)
    from concurrent.futures import ThreadPoolExecutor

    def _get_sales():
        rm = f"https://www.rightmove.co.uk/house-prices/{postcode.replace(' ', '-').lower()}.html"
        lr = fetch_land_registry_sales(postcode, address)
        if lr:
            return lr, "HM Land Registry Price Paid Data", rm
        if lr is None:   # Land Registry unreachable — try the property connector's copy
            cs = fetch_connector_sales(postcode, address)
            if cs:
                return cs, "HM Land Registry Price Paid Data (via property-shared)", rm
        rm_sales, rm = fetch_sales_history(postcode, house_number)
        return rm_sales, ("Rightmove" if rm_sales else "HM Land Registry Price Paid Data"), rm

    with ThreadPoolExecutor(max_workers=16) as ex:
        f_flood  = ex.submit(fetch_flood_risk, lat, lng)
        f_mine   = ex.submit(fetch_mine_entries, lat, lng)
        f_a4     = ex.submit(fetch_article4, lat, lng)
        f_tpo    = ex.submit(fetch_tree_preservation, lat, lng)
        f_plan   = ex.submit(fetch_planning_history, lat, lng, address)
        f_ca     = ex.submit(fetch_conservation_area, lat, lng)
        f_lb     = ex.submit(fetch_listed_building, lat, lng, house_number)
        f_coal   = ex.submit(fetch_coal_mining_risk, lat, lng)
        f_epc    = ex.submit(fetch_epc, postcode, house_number)
        f_sales  = ex.submit(_get_sales)
        f_rail   = ex.submit(fetch_rail_stations, lat, lng)
        f_soil   = ex.submit(fetch_soil, lat, lng)
        f_tex    = ex.submit(fetch_uk_soil_texture, lat, lng)
        f_geo    = ex.submit(fetch_bedrock_geology, lat, lng)
        f_fac    = ex.submit(fetch_schools_and_amenities, lat, lng)
        f_radon  = ex.submit(fetch_radon_status, lat, lng)
        conservation_area = f_ca.result()
        listed_building   = f_lb.result()
        coal_risk         = f_coal.result()
        epc               = f_epc.result()
        sales, sales_source, rm_url = f_sales.result()
        stations          = f_rail.result()
        soil_data, soil_url = f_soil.result()
        soil_texture      = f_tex.result()
        geology           = f_geo.result()
        schools, amenities, amenities_ok = f_fac.result()
        radon_desc, (radon_hex, radon_badge) = f_radon.result()
        flood             = f_flood.result()
        mine_entries      = f_mine.result()
        article4          = f_a4.result()
        tpo               = f_tpo.result()
        planning          = f_plan.result()

    clay_verdict, clay_reason = assess_clay_soil(geology, soil_texture)
    formal_searches = assess_formal_searches(coal_risk, mine_entries, flood, conservation_area,
                                             listed_building, article4, tpo)
    # Local market needs the property type (from the sale record or EPC), so it runs second
    type_code = _ppd_type_code(epc.get("prop_type") if epc else None, sales)
    market    = fetch_local_market(postcode, type_code)
    print(f"  Data fetched. Building PDF...")

    # ── Build PDF ──────────────────────────────────────────────────────────────
    doc = SimpleDocTemplate(
        output_path, pagesize=A4,
        leftMargin=15*mm, rightMargin=15*mm,
        topMargin=13*mm, bottomMargin=18*mm,
        title=f"Property Environmental Report — {address}, {postcode}",
        author="CWH Surveyors LLP",
    )
    story = []
    try:
        today = datetime.now().strftime("%#d %B %Y")  # Windows strips leading zero
    except Exception:
        today = datetime.now().strftime("%d %B %Y")
    pc_enc = postcode.replace(" ", "+")

    # ── Masthead: logo on white, then navy address band ──────────────────────
    logo_cell = Paragraph("<b>CWH Surveyors LLP</b>", S("LGO", fontSize=12, textColor=NAVY))
    if os.path.exists(LOGO_PATH):
        try:
            logo_cell = Image(LOGO_PATH, height=12.5*mm, width=12.5*mm * 2484 / 451)
            logo_cell.hAlign = "LEFT"
        except Exception:
            pass
    masthead = Table([[
        logo_cell,
        Paragraph(f'<font name="Helvetica-Bold" size="8" color="#1B3A6B">PROPERTY ENVIRONMENTAL REPORT</font>'
                  f'<br/><font size="7.5" color="#6B7280">Prepared {today}</font>',
                  S("MR", alignment=2, leading=11)),
    ]], colWidths=[100*mm, 80*mm])
    masthead.setStyle(TableStyle([
        ("VALIGN",        (0,0),(-1,-1), "BOTTOM"),
        ("LEFTPADDING",   (0,0),(-1,-1), 0), ("RIGHTPADDING", (0,0),(-1,-1), 0),
        ("TOPPADDING",    (0,0),(-1,-1), 0), ("BOTTOMPADDING", (0,0),(-1,-1), 2.5*mm),
    ]))
    story.append(masthead)
    story.append(Spacer(1, 2*mm))

    band = Table([
        [Paragraph(address, S("ADDR", fontSize=17, textColor=WHITE, fontName="Helvetica-Bold", leading=21))],
        [Paragraph(f"{postcode}&nbsp;&nbsp;·&nbsp;&nbsp;{la_name}&nbsp;&nbsp;·&nbsp;&nbsp;{region or 'England'}",
                   S("ADDR2", fontSize=9.5, textColor=colors.HexColor("#C9DBF0"), fontName="Helvetica", leading=12))],
    ], colWidths=[W], cornerRadii=[3, 3, 3, 3])
    band.setStyle(TableStyle([
        ("BACKGROUND",    (0,0),(-1,-1), NAVY),
        ("LEFTPADDING",   (0,0),(-1,-1), 6*mm), ("RIGHTPADDING", (0,0),(-1,-1), 6*mm),
        ("TOPPADDING",    (0,0),(0,0),   5*mm), ("BOTTOMPADDING", (0,0),(0,0), 1.5*mm),
        ("TOPPADDING",    (0,1),(0,1),   0),    ("BOTTOMPADDING", (0,1),(0,1), 5*mm),
    ]))
    story.append(band)
    story.append(Spacer(1, 3*mm))

    # Property strip
    floor_area = epc.get("floor_area", "N/A") if epc else "N/A"
    prop_type  = epc.get("prop_type",  "N/A") if epc else "N/A"
    tenure     = sales[0]["tenure"] if sales and sales[0].get("tenure") else "Not recorded"
    strip_items = [("Property Type", prop_type), ("Floor Area", floor_area), ("Tenure", tenure),
                   ("Local Authority", la_name), ("Region", region or "England")]
    strip = Table([[
        [Paragraph(k.upper(), S(f"SK{j}", fontSize=6.5, textColor=MUTED, fontName="Helvetica-Bold", leading=8)),
         Spacer(1, 0.8*mm),
         Paragraph(v, S(f"SV{j}", fontSize=9, textColor=NAVY, fontName="Helvetica-Bold", leading=11))]
        for j, (k, v) in enumerate(strip_items)
    ]], colWidths=[W/5]*5)
    strip.setStyle(TableStyle([
        ("LEFTPADDING",   (0,0),(-1,-1), 3*mm),
        ("TOPPADDING",    (0,0),(-1,-1), 2.2*mm), ("BOTTOMPADDING", (0,0),(-1,-1), 2.4*mm),
        ("VALIGN",        (0,0),(-1,-1), "TOP"),
        ("LINEAFTER",     (0,0),(3,0),   0.6, RULE),
        ("LINEBELOW",     (0,0),(-1,0),  0.6, RULE),
    ]))
    story.append(strip)
    story.append(Spacer(1, 5*mm))

    # ── At a glance ───────────────────────────────────────────────────────────
    RATING_COLOURS = {"A": OK_GREEN, "B": OK_GREEN, "C": colors.HexColor("#689F38"),
                      "D": AMBER, "E": colors.HexColor("#E65100"), "F": RED, "G": RED}
    if epc:
        epc_rating = epc.get("rating", "N/A")
        t_epc = ("Energy Rating", f"{epc_rating}  <font size='8' color='#6B7280'>({epc.get('score','—')})</font>",
                 RATING_COLOURS.get(epc_rating, NEUTRAL),
                 f"Potential {epc.get('pot_rating','—')} ({epc.get('pot_score','—')})")
    else:
        t_epc = ("Energy Rating", "Not found", NEUTRAL, "No EPC on register")
    if conservation_area:
        t_ca = ("Conservation Area", "Within", PURPLE, _sentence_case(conservation_area)[:34])
    else:
        t_ca = ("Conservation Area", "None recorded", OK_GREEN, "Indicative — confirm with LPA")
    if listed_building:
        g = listed_building.get("grade", "")
        t_lb = ("Listed Building", f"Grade {g}", RED if g in ("I", "II*") else AMBER, "Historic England")
    else:
        t_lb = ("Listed Building", "Not listed", OK_GREEN, "Historic England")
    t_coal = {"high": ("Coal Mining", "High risk", RED, "CON29M recommended"),
              "low":  ("Coal Mining", "Coalfield", AMBER, "CON29M recommended")}.get(
              coal_risk, ("Coal Mining", "Not in coalfield", OK_GREEN, "Mining Remediation Authority"))
    if mine_entries and (mine_entries.get("count") or mine_entries.get("in_zone")):
        n = mine_entries["count"]
        t_coal = ("Coal Mining", t_coal[1] if coal_risk else "Mine entry", RED,
                  f"{n} mine entr{'y' if n == 1 else 'ies'} within {mine_entries['radius_m']} m" if n
                  else "Mine entry zone of influence")
    # Flood: the worse of rivers & sea and surface water
    FLOOD_STYLE = {"high": ("High", RED), "medium": ("Medium", AMBER),
                   "low": ("Low", colors.HexColor("#689F38")), "very low": ("Very low", OK_GREEN)}
    flood = flood or {}
    worst = None
    for src_key, src_label in (("rivers_sea", "Rivers & sea"), ("surface_water", "Surface water")):
        b = flood.get(src_key)
        if b in FLOOD_BAND_ORDER and (worst is None or FLOOD_BAND_ORDER.index(b) < FLOOD_BAND_ORDER.index(worst[0])):
            worst = (b, src_label)
    if worst:
        fz = flood.get("flood_zone")
        sub = worst[1] + (f"  ·  Flood Zone {fz}" if fz else "")
        if flood.get("rivers_sea") is None or flood.get("surface_water") is None:
            sub = "Partial data — check EA service"
        t_flood = ("Flood Risk", FLOOD_STYLE[worst[0]][0], FLOOD_STYLE[worst[0]][1], sub)
    else:
        t_flood = ("Flood Risk", "Check required", AMBER, "EA data unavailable")
    t_clay = {"YES": ("Clay Soils", "Clay indicated", RED, "See ground conditions"),
              "NO":  ("Clay Soils", "Not indicated", OK_GREEN, "See ground conditions")}.get(
              clay_verdict, ("Clay Soils", "Unknown", NEUTRAL, "No data at this location"))
    if sales:
        t_sale = ("Last Sale", sales[0]["price"], NAVY, sales[0]["date"])
    else:
        t_sale = ("Last Sale", "No record", NEUTRAL, "HM Land Registry")
    tiles = [
        t_epc,
        t_flood,
        ("Radon", radon_badge.title(), colors.HexColor(radon_hex), "UKHSA indicative"),
        t_clay,
        t_ca, t_lb, t_coal, t_sale,
    ]
    story.extend(_heading("At a Glance"))
    story.append(_tile_grid(tiles))
    story.append(Spacer(1, 4*mm))

    # ══ 1. ENERGY PERFORMANCE ══════════════════════════════════════════════════
    _part(story, 1, "Energy Performance")
    if epc:
        co2         = epc.get("co2", "N/A")
        primary_use = epc.get("primary_use", "N/A")
        primary_use = re.sub(r"^The primary energy use for this property per year is\s*", "", primary_use)
        epc_rows = [
            ("Current Rating",     f"<b>{epc_rating}</b> (score {epc.get('score','N/A')})  —  potential "
                                   f"{epc.get('pot_rating','N/A')} ({epc.get('pot_score','N/A')})",
             f"{epc_rating} RATED", RATING_COLOURS.get(epc_rating, AMBER)),
            ("Annual Energy Cost", epc.get("annual_cost", "N/A"), "", None),
            ("CO2 Emissions",      co2, "", None),
            ("Primary Energy Use", primary_use, "", None),
            ("Certificate Date",   f"{epc.get('cert_date','N/A')}  ·  valid until {epc.get('valid_until','N/A')}", "", None),
            ("Certificate No.",    link(f"https://find-energy-certificate.service.gov.uk/energy-certificate/{epc['cert_id']}",
                                        epc["cert_id"]), "", None),
        ]
        epc_note = None
        if re.search(r"(^|\s)-\d", f"{co2} {primary_use}"):
            epc_note = ("Negative CO2 / primary energy figures are as recorded on the certificate. They usually arise "
                        "where the property is credited for low-carbon community heating or on-site renewable "
                        "generation.")
        _section(story, "", "Energy Performance Certificate  (Gov.uk EPC Register)", epc_rows, note=epc_note)

        features = epc.get("features", [])
        if features:
            RATING_COL = {"Very good": OK_GREEN, "Good": OK_GREEN, "Average": AMBER,
                          "Poor": RED, "Very poor": RED, "N/A": NEUTRAL}
            frows = [[Paragraph(f["feature"], LBL), Paragraph(f["desc"], VAL),
                      _pill(f["rating"], RATING_COL.get(f["rating"], AMBER), width=22*mm)]
                     for f in features]
            feat_block = _heading("Building Features  (as assessed for the EPC)")
            feat_block.append(_data_table(["Feature", "Description", "Rating"], frows,
                                          [40*mm, 113*mm, 27*mm]))
            # Allowed to split across pages (header row repeats) rather than
            # being pushed whole onto the next page and leaving a gap.
            story.append(CondPageBreak(40*mm))   # heading + header row + a few rows
            story.extend(feat_block)
            story.append(Spacer(1, 5*mm))
    else:
        _section(story, "", "Energy Performance Certificate  (Gov.uk EPC Register)", [
            ("Status", f"No EPC found for {house_number} at postcode {postcode}", "", None),
            ("Search", link(f"https://find-energy-certificate.service.gov.uk/find-a-certificate/search-by-postcode?postcode={pc_enc}",
                            "Search the EPC register"), "", None),
        ])

    # ══ 2. FACILITIES & TRANSPORT ══════════════════════════════════════════════
    _part(story, 2, "Facilities & Transport")
    COL = 88*mm
    schools_block = _heading("Local Schools  (Ofsted)", width=COL)
    ofsted_search = link(f"https://reports.ofsted.gov.uk/search?q={postcode}&tab=schools", "reports.ofsted.gov.uk")
    if schools:
        sch_rows = [(link(s["url"], s["name"][:70]),
                     f"{s['dist']:.1f} mi" if s.get("dist") is not None else "", "", None)
                    for s in schools[:5]]
        schools_block.append(_rows_table(sch_rows, (70*mm, 18*mm)))
        schools_block.append(Spacer(1, 1.2*mm))
        schools_block.append(Paragraph("Select a school name to view its Ofsted reports.", NOTE))
    elif not amenities_ok:
        schools_block.append(Paragraph(f"School data temporarily unavailable — search {ofsted_search}.", NOTE))
    else:
        schools_block.append(Paragraph(f"No schools found within 2 miles — search {ofsted_search}.", NOTE))

    amenities_block = _heading("Local Amenities  (OpenStreetMap)", width=COL)
    amenity_rows = []
    for key, tag, colr in (("shops", "SHOP", ACCENT), ("doctors", "GP", OK_GREEN), ("pubs", "PUB", AMBER)):
        for a in amenities[key][:2]:
            d = f"{a['dist']:.1f} mi" if a.get("dist") is not None else ""
            amenity_rows.append((a["name"][:60], d, tag, colr))
    if amenity_rows:
        amenities_block.append(_rows_table(amenity_rows, (52*mm, 18*mm, 18*mm)))
        amenities_block.append(Spacer(1, 1.2*mm))
        amenities_block.append(Paragraph("Verify current trading status locally.", NOTE))
    elif not amenities_ok:
        amenities_block.append(Paragraph("Amenity data temporarily unavailable (OpenStreetMap did not respond) — "
                                         "re-run the report or check locally.", NOTE))
    else:
        amenities_block.append(Paragraph("No shops, GP surgeries or pubs recorded nearby.", NOTE))

    two_col = Table([[schools_block, "", amenities_block]], colWidths=[COL, W - 2*COL, COL])
    two_col.setStyle(TableStyle([
        ("VALIGN",(0,0),(-1,-1),"TOP"),
        ("LEFTPADDING",(0,0),(-1,-1),0), ("RIGHTPADDING",(0,0),(-1,-1),0),
        ("TOPPADDING",(0,0),(-1,-1),0),  ("BOTTOMPADDING",(0,0),(-1,-1),0),
    ]))
    story.append(two_col)
    story.append(Spacer(1, 5*mm))

    if stations:
        rail_rows = [(name, f"{dist:.1f} miles", "NEAREST" if i == 0 else "", TEAL if i == 0 else None)
                     for i, (name, dist) in enumerate(stations)]
        rail_rows.append(("Journey Planner", link("www.nationalrail.co.uk"), "", None))
    else:
        rail_rows = [("Status", "Station data temporarily unavailable — check nationalrail.co.uk", "", None),
                     ("Journey Planner", link("www.nationalrail.co.uk"), "", None)]
    _section(story, "", "Nearest Railway Stations  (National Rail)", rail_rows,
             note="Straight-line distances. Driving distances will be greater.")

    # ══ 3. PLANNING & DESIGNATIONS ═════════════════════════════════════════════
    _part(story, 3, "Planning & Designations")
    if conservation_area:
        ca_rows = [
            ("Status",            "Within a designated conservation area", "DESIGNATED", PURPLE),
            ("Conservation Area", conservation_area, "", None),
            ("Planning Data Map", link("www.planning.data.gov.uk/map/?dataset=conservation-area"), "", None),
        ]
        ca_note = "Conservation area designation restricts permitted development rights. Confirm boundary with the LPA."
    else:
        ca_rows = [
            ("Status",            "No conservation area recorded at this location (indicative)", "NONE", OK_GREEN),
            ("Planning Data Map", link("www.planning.data.gov.uk/map/?dataset=conservation-area"), "", None),
        ]
        ca_note = "National dataset is not exhaustive — confirm with the LPA for definitive status."
    _section(story, "", "Conservation Area  (Historic England / Planning Data)", ca_rows, note=ca_note)

    if listed_building:
        grade = listed_building.get("grade", "")
        grade_color = {"I": RED, "II*": RED, "II": AMBER}.get(grade, PURPLE)
        lb_rows = [
            ("Status",  f"Listed building — Grade {grade}", f"GRADE {grade}", grade_color),
            ("Name",    listed_building.get("name", ""), "", None),
        ]
        if listed_building.get("url"):
            lb_rows.append(("Historic England", link(listed_building["url"], "View listing"), "", None))
        lb_note = "Listed building status imposes restrictions on alterations. Consent required from LPA for most works."
    else:
        lb_rows = [("Status", "No listed building recorded at this location (indicative)", "NOT LISTED", OK_GREEN),
                   ("Source", link("https://historicengland.org.uk/listing/the-list/", "Historic England — The List"), "", None)]
        lb_note = "Confirm with Historic England if listing status is critical to the survey."
    _section(story, "", "Listed Building Status  (Historic England)", lb_rows, note=lb_note)

    # Article 4 directions and tree preservation orders
    def _d(iso, fmt="%d %b %Y"):
        try:
            return datetime.strptime(iso[:10], "%Y-%m-%d").strftime(fmt).lstrip("0")
        except Exception:
            return iso or ""
    des_rows = []
    if article4 is None:
        des_rows.append(("Article 4", "Lookup unavailable — check with the LPA", "CHECK", AMBER))
    elif article4:
        names = "; ".join(_esc(a["name"]) + (f" (from {_d(a['start'])})" if a.get("start") else "")
                          for a in article4)
        des_rows.append(("Article 4", f"Within an Article 4 direction area: {names}", "ARTICLE 4", PURPLE))
    else:
        des_rows.append(("Article 4", "No Article 4 direction recorded at this location (indicative)", "NONE", OK_GREEN))
    if tpo is None:
        des_rows.append(("Tree Preservation", "Lookup unavailable — check with the LPA", "CHECK", AMBER))
    elif tpo["zones"] or tpo["trees"]:
        bits = []
        if tpo["zones"]:
            bits.append("Within a TPO area (" + ", ".join(_esc(z) for z in tpo["zones"][:3]) + ")")
        if tpo["trees"]:
            n = tpo["tree_count"]
            bits.append(f"{n} individually protected tree{'s' if n != 1 else ''} within c. 50 m ("
                        + ", ".join(_esc(t) for t in tpo["trees"][:3]) + ")")
        des_rows.append(("Tree Preservation", "; ".join(bits), "TPO", PURPLE))
    else:
        des_rows.append(("Tree Preservation", "No tree preservation order recorded nearby (indicative)", "NONE", OK_GREEN))
    des_rows.append(("Planning Data Map", link("https://www.planning.data.gov.uk/map/?dataset=article-4-direction-area"
                                               "&dataset=tree-preservation-zone&dataset=tree",
                                               "View on the Planning Data map"), "", None))
    _section(story, "", "Article 4 Directions & Tree Preservation  (Planning Data)", des_rows,
             note="Article 4 directions remove permitted development rights; works to protected trees need council "
                  "consent. Not every council has published this data nationally yet, so 'none recorded' is not "
                  "confirmation — the local authority search (LLC1) is definitive.")

    # Planning history — PlanIt aggregates council planning registers
    register = link("https://www.gov.uk/search-register-planning-decisions", "gov.uk planning register finder")
    plan_block = _heading("Planning History  (PlanIt / Local Planning Authority)")
    if planning is None:
        plan_block.append(_rows_table([
            ("Status", "Planning application lookup unavailable — search the council's register", "CHECK", AMBER),
            ("Planning Authority", la_name, "", None),
            ("Planning Register", register, "", None),
        ]))
        nearby_block = []
    else:
        def _plan_rows(apps, with_address):
            out = []
            limit = 140 if with_address else 220
            for a in apps:
                ref = link(a["url"], _esc(a["ref"])) if a.get("url") else _esc(a["ref"])
                desc = _esc(a["description"][:limit] + ("…" if len(a["description"]) > limit else ""))
                if with_address:
                    desc = f"<font color='#6B7280'>{_esc(a['address'][:70])}</font><br/>{desc}"
                out.append([Paragraph(_d(a["date"], "%b %Y"), VAL), Paragraph(ref, VAL),
                            Paragraph(desc, VAL), Paragraph(_esc(a["decision"] or "—"), VAL)])
            return out
        sub_style = S("PLS", fontSize=8.5, textColor=INK, fontName="Helvetica-Bold", leading=11)
        cols = [21*mm, 33*mm, 96*mm, 30*mm]
        subject = planning["subject"]
        if subject:
            plan_block.append(Paragraph(f"Applications at this address ({len(subject)})", sub_style))
            plan_block.append(Spacer(1, 1.5*mm))
            plan_block.append(_data_table(["Date", "Reference", "Proposal", "Decision"],
                                          _plan_rows(subject[:10], False), cols))
        else:
            plan_block.append(Paragraph(f"No applications found matching this address within "
                                        f"{planning['search_m']} m of the postcode centre.", VAL))
        plan_block.append(Spacer(1, 1.2*mm))
        plan_block.append(Paragraph(
            f"From the PlanIt aggregator of council planning registers (planit.org.uk), searched within "
            f"{planning['search_m']} m of the postcode centre and matched to this address by house number/name and "
            f"street. Older applications "
            f"(often pre-2000) and some councils' records may be missing. Planning authority: {_esc(la_name)} — "
            f"see the {register}.", NOTE))
        nearby = planning["nearby"]
        nearby_block = []
        if nearby:
            shown = min(len(nearby), 5)
            nearby_block.append(Spacer(1, 3*mm))
            nearby_block.append(Paragraph(f"Other applications within {planning['nearby_m']} m "
                                          f"(latest {shown} of {len(nearby)})", sub_style))
            nearby_block.append(Spacer(1, 1.5*mm))
            nearby_block.append(_data_table(["Date", "Reference", "Address / proposal", "Decision"],
                                            _plan_rows(nearby[:5], True), cols))
    story.append(CondPageBreak(55*mm))
    story.extend(plan_block)
    if nearby_block:
        # heading plus the first rows stay together; the table may then run onto the next page
        story.append(CondPageBreak(50*mm))
        story.extend(nearby_block)
    story.append(Spacer(1, 5*mm))

    # ══ 4. ENVIRONMENT & GROUND CONDITIONS ═════════════════════════════════════
    # (the part divider is kept on the same page as the flood table, below)
    FLOOD_DESC = {"high":     "3.3% (1 in 30) or greater chance of flooding each year",
                  "medium":   "between 1% (1 in 100) and 3.3% (1 in 30) chance each year",
                  "low":      "between 0.1% (1 in 1,000) and 1% (1 in 100) chance each year",
                  "very low": "less than 0.1% (1 in 1,000) chance each year"}
    def _band_row(label, b, extra=""):
        if b is None:
            return (label, "Lookup unavailable — check the EA service (link below)", "CHECK", AMBER)
        name, col = FLOOD_STYLE[b]
        return (label, f"<b>{name}</b> — {FLOOD_DESC[b]}{extra}", name.upper(), col)
    fl_rows = [_band_row("Rivers & Sea", flood.get("rivers_sea"), ", allowing for flood defences"),
               _band_row("Surface Water", flood.get("surface_water"))]
    FZ_TEXT = {"1": ("Flood Zone 1 — less than 0.1% (1 in 1,000) annual chance from rivers or the sea",
                     "ZONE 1", OK_GREEN),
               "2": ("Flood Zone 2 — 0.1% to 1% annual chance from rivers (0.1% to 0.5% from the sea), "
                     "ignoring defences", "ZONE 2", AMBER),
               "3": ("Flood Zone 3 — 1% (1 in 100) or greater annual chance from rivers, or 0.5% (1 in 200) "
                     "or greater from the sea, ignoring defences", "ZONE 3", RED)}
    fz = flood.get("flood_zone")
    fl_rows.append(("Planning Flood Zone", *FZ_TEXT[fz]) if fz else
                   ("Planning Flood Zone", "Lookup unavailable — check the EA service", "CHECK", AMBER))
    dry, wet = flood.get("reservoir_dry"), flood.get("reservoir_wet")
    if dry is None and wet is None:
        fl_rows.append(("Reservoirs", "Lookup unavailable — check the EA service", "CHECK", AMBER))
    elif dry or wet:
        def _names(lst):
            more = f" and {len(lst) - 3} other{'s' if len(lst) - 3 != 1 else ''}" if len(lst) > 3 else ""
            return _esc(", ".join(lst[:3])) + more
        wet_only = sorted(set(wet or []) - set(dry or []))
        parts = []
        if dry:
            parts.append(f"Within the flood extent if {_names(dry)} failed")
        if wet_only:
            parts.append(("if a failure coincided with river flooding, also " if dry else
                          "Within the flood extent only if a reservoir failed while rivers were already in flood: ")
                         + _names(wet_only))
        fl_rows.append(("Reservoirs", "; ".join(parts), "IN EXTENT", AMBER))
    else:
        fl_rows.append(("Reservoirs", "Outside all reservoir flood extents", "OUTSIDE", OK_GREEN))
    rec = flood.get("recorded")
    if rec is None:
        fl_rows.append(("Recorded Flooding", "Lookup unavailable — check the EA service", "CHECK", AMBER))
    elif rec:
        listed = "; ".join(_esc(e["name"]) for e in rec[:4]) + (f"; and {len(rec) - 4} more" if len(rec) > 4 else "")
        fl_rows.append(("Recorded Flooding",
                        f"{len(rec)} recorded flood event{'s' if len(rec) != 1 else ''} cover this point: {listed}",
                        "RECORDED", RED))
    else:
        fl_rows.append(("Recorded Flooding", "No recorded flood outline at this location", "NONE", OK_GREEN))
    fl_rows.append(("Groundwater", "Not assessed — national groundwater flood data is licensed (BGS), not open data",
                    "", None))
    fl_rows.append(("EA Flood Service", link(f"https://check-long-term-flood-risk.service.gov.uk/postcode?postcode={pc_enc}",
                                             "check-long-term-flood-risk.service.gov.uk"), "", None))
    flood_block = _part_flowables(4, "Environment & Ground Conditions") + _heading("Flood Risk  (Environment Agency)")
    flood_block.append(_rows_table(fl_rows))
    flood_block.append(Spacer(1, 1.2*mm))
    flood_block.append(Paragraph("Environment Agency open data (Risk of Flooding from Rivers and Sea and from Surface Water, Flood "
                  "Map for Planning, Reservoir Flood Extents, Recorded Flood Outlines) checked at the postcode centre. "
                  "Flood risk can change within a few metres, so confirm for this address on the EA service. "
                  "Reservoir extents show a worst-case dam failure, which is extremely unlikely.", NOTE))
    story.append(KeepTogether(flood_block))
    story.append(Spacer(1, 5*mm))

    _section(story, "", "Radon  (UKHSA)", [
        ("Indicative Status",  radon_desc, radon_badge, colors.HexColor(radon_hex)),
        ("UKHSA Action Level", "200 Bq/m<super>3</super> for homes", "", None),
        ("Interactive Map",    link("www.ukradon.org/information/ukmaps"), "", None),
    ], note="For a definitive address-level result use the UKHSA paid address search at ukradon.org (£3.90).")

    coal_gov_link = link("https://www.gov.uk/government/publications/coal-mining-data-development-high-risk-areas",
                         "gov.uk — coal mining data")
    mra_map = link("https://datamine-cauk.hub.arcgis.com/", "Mining Remediation Authority map")
    if coal_risk == "high":
        cm_rows = [("Status", "Within a Coal Mining Development High Risk Area", "HIGH RISK", RED)]
    elif coal_risk == "low":
        cm_rows = [("Status", "Within the coalfield (Development Low Risk Area)", "COALFIELD", AMBER)]
    else:
        cm_rows = [("Status", "Outside the recorded coalfield (indicative)", "NOT IN AREA", OK_GREEN)]
    if mine_entries is None:
        cm_rows.append(("Mine Entries", "Lookup unavailable — check the Mining Remediation Authority map", "CHECK", AMBER))
    elif mine_entries["count"] or mine_entries.get("in_zone"):
        n = mine_entries["count"]
        txt = (f"{n} recorded mine entr{'y' if n == 1 else 'ies'} (shafts or adits) within c. "
               f"{mine_entries['radius_m']} m of the postcode centre — nearest c. {mine_entries['nearest_m']} m"
               if n else "Recorded mine entries nearby")
        if mine_entries.get("in_zone"):
            txt += ". The postcode centre falls on a mine entry's zone of influence"
        cm_rows.append(("Mine Entries", txt, "PRESENT", RED))
    else:
        cm_rows.append(("Mine Entries", f"No recorded mine entry within c. {mine_entries['radius_m']} m of the "
                                        "postcode centre", "NONE", OK_GREEN))
    cm_rows += [("Source", coal_gov_link, "", None), ("Interactive Map", mra_map, "", None)]
    if coal_risk or (mine_entries and (mine_entries["count"] or mine_entries.get("in_zone"))):
        cm_note = ("The coalfield (the coal mining reporting area) is what decides whether a coal mining report is "
                   "needed on a purchase: a CON29M Coal Mining Report is recommended — instruct via the legal "
                   "advisers or the Mining Remediation Authority. ")
    else:
        cm_note = "Based on Mining Remediation Authority data — confirm via a CON29M search if in doubt. "
    cm_note += ("Mine entries are read from the MRA's published zone-of-influence map to within c. 10 m and show "
                "recorded entries only; many older shafts are unrecorded.")
    _section(story, "", "Coal Mining Risk  (Mining Remediation Authority)", cm_rows, note=cm_note)

    if soil_texture:
        soil_rows = [
            ("Texture",         _sentence_case(soil_texture.get("texture", "N/A")),         "", None),
            ("Soil Group",      _sentence_case(soil_texture.get("soil_group", "N/A")),      "", None),
            ("Depth",           _sentence_case(soil_texture.get("depth", "N/A")),           "", None),
            ("Calcareous",      _sentence_case(soil_texture.get("calcareous", "N/A")),      "", None),
            ("Parent Material", _sentence_case(soil_texture.get("parent_material", "N/A")), "", None),
        ]
    elif soil_data:
        soil_rows = [
            ("Classification", soil_data.get("name", "N/A"),      f"TYPE {soil_data.get('ssid','')}", BROWN),
            ("Texture",        soil_data.get("texture",  "N/A"),  "", None),
            ("Drainage",       soil_data.get("drainage", "N/A"),  "", None),
            ("Fertility",      soil_data.get("fertility","N/A"),  "", None),
            ("Land Cover",     soil_data.get("landcover","N/A"),  "", None),
        ]
    else:
        soil_rows = [("Status", "Soil texture data unavailable for this location.", "", None)]
    _section(story, "", "Soil Texture  (BGS UK Soil Observatory)", soil_rows,
             note="BGS UK Soil Observatory, 1:50,000 Parent Material Model.")

    bedrock     = geology.get("bedrock")
    superficial = geology.get("superficial")
    geo_rows = []
    if bedrock:
        type_suffix = f", {bedrock['type'].lower()}" if bedrock.get("type") else ""
        geo_rows.append(("Bedrock",
                         f"{bedrock.get('lithology','N/A')} — {bedrock.get('age','N/A')} "
                         f"({bedrock.get('period','N/A')}{type_suffix})", "", None))
    else:
        geo_rows.append(("Bedrock", "No bedrock record found at this location", "", None))
    if superficial and (superficial.get("lithology") or "").strip():
        geo_rows.append(("Superficial Deposits",
                         f"{superficial.get('lithology')} — {superficial.get('age','N/A')}", "", None))
    else:
        geo_rows.append(("Superficial Deposits", "None recorded — bedrock at or near surface", "", None))
    clay_badge_color = {"YES": RED, "NO": OK_GREEN, "UNKNOWN": NEUTRAL}[clay_verdict]
    geo_rows.append(("Clay Soil Indicator", clay_reason, clay_verdict, clay_badge_color))
    geo_rows.append(("BGS Geology Viewer", link("https://www.bgs.ac.uk/map-viewers/bgs-geology-viewer/",
                                                "View on BGS Geology Viewer"), "", None))
    _section(story, "", "Bedrock & Superficial Geology  (British Geological Survey)", geo_rows,
             note="Bedrock/superficial data is 1:625,000 scale (regional, not site-specific). The Clay Soil "
                  "Indicator uses the finer 1:50,000 soil texture data above where available. For "
                  "foundation-critical decisions a site-specific trial pit or geotechnical survey is recommended.")

    # ══ 5. FORMAL SEARCHES ═════════════════════════════════════════════════════
    _part(story, 5, "Formal Searches & Legal Enquiries")
    FS_COL = {"RECOMMENDED": RED, "CONFIRM": AMBER, "STANDARD": NEUTRAL, "NOT TRIGGERED": OK_GREEN}
    _section(story, "", "Searches Triggered by the Desk Data  (CWH)",
             [(name, _esc(reason), status, FS_COL.get(status, NEUTRAL)) for name, status, reason in formal_searches],
             note="Worked out from the data in this report, to inform the Section H enquiries for the legal "
                  "advisers. Not a substitute for the conveyancer's own search strategy.",
             col_widths=(44*mm, 106*mm, 30*mm))

    # ══ 6. SALES HISTORY (last) ════════════════════════════════════════════════
    _part(story, 6, "Sales History & Local Market")
    rm_link_text = postcode.replace(" ", "-").lower()
    sales_block = _heading("Recorded Sales  (HM Land Registry)")
    if sales:
        srows = [[Paragraph(f"<b>{s['address']}</b>", VAL),
                  Paragraph(f"<b>{s['price']}</b>", S("SP", fontSize=9, textColor=INK, fontName="Helvetica-Bold", alignment=2)),
                  Paragraph(s["date"], VAL), Paragraph(s["type"], VAL), Paragraph(s["tenure"], VAL)]
                 for s in sales]
        sales_block.append(_data_table(["Address", "Price", "Date", "Type", "Tenure"], srows,
                                       [64*mm, 26*mm, 26*mm, 38*mm, 26*mm], align_right_cols=(1,)))
    else:
        sales_block.append(Paragraph("No recorded sales found for this property — it may not have changed hands "
                                     "since 1995, or the address may be recorded differently.", VAL))
    sales_block.append(Spacer(1, 1.2*mm))
    sales_block.append(Paragraph(
        f'Source: {sales_source}. Full street history: '
        f'{link(rm_url, f"rightmove.co.uk/house-prices/{rm_link_text}.html")}', NOTE))
    story.append(KeepTogether(sales_block))
    story.append(Spacer(1, 5*mm))

    # Local market — from the open-source UK property connector (property-shared)
    type_word = {"F": "flat", "D": "detached house", "S": "semi-detached house",
                 "T": "terraced house"}.get(type_code, "residential")
    pc_parts = postcode.split()
    if market and market.get("level") == "sector" and len(pc_parts) == 2:
        area_label = f"the {pc_parts[0]} {pc_parts[1][0]} postcode sector"
    else:
        area_label = f"the {pc_parts[0]} postcode district"
    mkt_block = _heading("Local Market  (UK property connector)")
    mkt_note = None
    if market and (market.get("count") or market.get("rent_median")):
        def gbp(v):
            return f"£{int(v):,}" if v else "—"
        mrows = []
        if market.get("count"):
            n = market["count"]
            mrows.append(("Comparable Sales",
                          f"{n} {type_word} sale{'s' if n != 1 else ''} in {area_label} in the last 24 months",
                          "", None))
            mrows.append(("Median Sale Price",
                          f"<b>{gbp(market.get('median'))}</b>  (middle half {gbp(market.get('p25'))} – "
                          f"{gbp(market.get('p75'))})", "", None))
            if market.get("median_ppsf"):
                mrows.append(("Median Price / sq ft",
                              f"<b>£{int(market['median_ppsf']):,}</b> per sq ft  (floor areas from EPC records)",
                              "", None))
        if market.get("rent_median"):
            listing_word = f"{type_word} listings" if type_code else "listings"
            mrows.append(("Median Asking Rent",
                          f"<b>{gbp(market['rent_median'])} pcm</b>  (range {gbp(market.get('rent_low'))} – "
                          f"{gbp(market.get('rent_high'))}; {market.get('rent_count', 0)} {listing_word} "
                          f"within {market.get('rent_radius', 0.5):g} miles)", "", None))
        if market.get("gross_yield"):
            mrows.append(("Indicative Gross Yield",
                          f"{market['gross_yield']:.1f}%  (median rent × 12 ÷ median sale price)", "", None))
        mkt_block.append(_rows_table(mrows))
        if market.get("comps"):
            mkt_block.append(Spacer(1, 3*mm))
            crow = []
            for c in market["comps"]:
                crow.append([
                    Paragraph(f"{c['address']}, <font size='7.5' color='#6B7280'>{c['postcode']}</font>", VAL),
                    Paragraph(c["date"], VAL),
                    Paragraph(f"<b>{gbp(c['price'])}</b>",
                              S("CP", fontSize=9, textColor=INK, fontName="Helvetica-Bold", alignment=2)),
                    Paragraph(f"{c['sqft']:,} sq ft" if c.get("sqft") else "—",
                              S("CA", fontSize=9, textColor=INK, alignment=2)),
                    Paragraph(f"£{int(c['ppsf']):,}" if c.get("ppsf") else "—",
                              S("CF", fontSize=9, textColor=INK, alignment=2)),
                    Paragraph(c.get("rating") or "—", S("CR", fontSize=9, textColor=INK, alignment=1)),
                ])
            mkt_block.append(_data_table(
                ["Recent comparable", "Sold", "Price", "Floor area", "£ / sq ft", "EPC"], crow,
                [70*mm, 22*mm, 26*mm, 24*mm, 22*mm, 16*mm], align_right_cols=(2, 3, 4)))
        cov = market.get("coverage_to")
        try:
            cov_txt = datetime.strptime(cov, "%Y-%m-%d").strftime("%B %Y") if cov else None
        except Exception:
            cov_txt = cov
        mkt_note = ("Market context only — not a valuation. Comparable sales are standard-price Land Registry "
                    "transactions" + (f" recorded up to {cov_txt}" if cov_txt else "") +
                    "; recent months are provisional. " +
                    ("Rents are current Rightmove asking rents. " if market.get("rent_median") else
                     "Rent is omitted where there were too few listings of this property type nearby. ") +
                    f"Source: open-source property-shared API ({link(PROPERTY_API, 'property-shared.fly.dev')}).")
    else:
        mkt_block.append(Paragraph("Local market data temporarily unavailable — the property data connector did "
                                   "not respond. Re-run the report to include it.", VAL))
    if mkt_note:
        mkt_block.append(Spacer(1, 1.2*mm))
        mkt_block.append(Paragraph(mkt_note, NOTE))
    story.append(CondPageBreak(70*mm))
    story.extend(mkt_block)
    story.append(Spacer(1, 7*mm))

    # Disclaimer
    disc = Table([[Paragraph(
        "<b>Disclaimer.</b> This report is indicative only and has been compiled from publicly available data "
        "sources (Gov.uk EPC Register, OpenStreetMap, Ofsted, National Rail, Historic England, Planning Data, "
        "Environment Agency, UKHSA, Mining Remediation Authority, British Geological Survey, HM Land Registry, "
        "PlanIt and Rightmove, with market data via the open-source property-shared API). It does not constitute a "
        f"formal environmental search or a valuation. Data correct as at {today}. Contains HM Land Registry data "
        "© Crown copyright and database right; Environment Agency data © Environment Agency copyright and/or "
        "database right; Mining Remediation Authority data © Mining Remediation Authority; and Planning Data "
        "© Crown copyright — all licensed under the Open Government Licence v3.0.", DISC)]],
        colWidths=[W], cornerRadii=[3, 3, 3, 3])
    disc.setStyle(TableStyle([
        ("BACKGROUND",  (0,0),(-1,-1), LABEL_BG),
        ("LEFTPADDING", (0,0),(-1,-1), 4*mm), ("RIGHTPADDING", (0,0),(-1,-1), 4*mm),
        ("TOPPADDING",  (0,0),(-1,-1), 3*mm), ("BOTTOMPADDING", (0,0),(-1,-1), 3*mm),
    ]))
    story.append(disc)

    doc.build(story, canvasmaker=_footer_canvas(
        f"CWH Surveyors LLP  ·  Property Environmental Report  ·  {address}, {postcode}"))
    print(f"  PDF saved: {output_path}")
    return output_path


if __name__ == "__main__":
    # Quick test
    generate_report(
        address="197 High Street, Cottenham, Cambridge",
        postcode="CB24 8RX",
        output_path=r"C:\Users\Richard Girdwood\Desktop\Property Information Report\TEST_CB24_8RX.pdf"
    )
