"""
Specialist Triage & OpenStreetMap Nearby Care Recommendation Engine.

Stage 1: Maps report abnormalities and critical thresholds to medical specialties
         deterministically, with optional Gemini AI clinical correlation.
Stage 2: Queries OpenStreetMap (Nominatim + Overpass API) for real nearby hospitals,
         clinics, and doctors, and generates Google Maps links for directions and ratings.
"""

import json
import logging
import math
import re
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote_plus

import httpx
from sqlalchemy.orm import Session

from app.api.auth import decrypt_api_key
from app.config import settings
from app.database.models import Observation, ObservationStatus, Report
from app.database.repositories import ObservationRepository, ReportRepository, UserRepository
from app.guidance.health_advisor import CRITICAL_THRESHOLDS
from app.schemas.care import (
    CareTriageResponse,
    NearbyCareResponse,
    NearbyFacility,
    SpecialtyRecommendation,
)

logger = logging.getLogger(__name__)

OSM_USER_AGENT = "HealthTrackAI/1.0 (medical-report-care-navigation)"
NOMINATIM_SEARCH_URL = "https://nominatim.openstreetmap.org/search"
NOMINATIM_REVERSE_URL = "https://nominatim.openstreetmap.org/reverse"
OVERPASS_MIRRORS = [
    "https://overpass.private.coffee/api/interpreter",
    "https://overpass-api.de/api/interpreter",
]

# Deterministic mapping from canonical test names to primary specialty & search keywords
BIOMARKER_SPECIALTY_MAP: Dict[str, Dict[str, Any]] = {
    # Endocrine & Metabolic
    "HbA1c": {"specialty": "Endocrinologist", "terms": ["Endocrinologist", "Diabetologist"], "reason": "Glycemic control and diabetes management"},
    "Fasting Glucose": {"specialty": "Endocrinologist", "terms": ["Endocrinologist", "Diabetologist"], "reason": "Blood glucose regulation evaluation"},
    "Random Glucose": {"specialty": "Endocrinologist", "terms": ["Endocrinologist", "Diabetologist"], "reason": "Blood glucose fluctuation evaluation"},
    "PP Glucose": {"specialty": "Endocrinologist", "terms": ["Endocrinologist", "Diabetologist"], "reason": "Post-meal glucose evaluation"},
    "TSH": {"specialty": "Endocrinologist", "terms": ["Endocrinologist", "Thyroid Specialist"], "reason": "Thyroid hormone axis evaluation"},
    "T3 Total": {"specialty": "Endocrinologist", "terms": ["Endocrinologist", "Thyroid Specialist"], "reason": "Thyroid function assessment"},
    "Free T3": {"specialty": "Endocrinologist", "terms": ["Endocrinologist", "Thyroid Specialist"], "reason": "Thyroid hormone assessment"},
    "T4 Total": {"specialty": "Endocrinologist", "terms": ["Endocrinologist", "Thyroid Specialist"], "reason": "Thyroid function assessment"},
    "Free T4": {"specialty": "Endocrinologist", "terms": ["Endocrinologist", "Thyroid Specialist"], "reason": "Thyroid hormone assessment"},

    # Cardiovascular & Lipids
    "Total Cholesterol": {"specialty": "Cardiologist", "terms": ["Cardiologist", "Heart Specialist"], "reason": "Cardiovascular lipid risk assessment"},
    "LDL Cholesterol": {"specialty": "Cardiologist", "terms": ["Cardiologist", "Heart Specialist"], "reason": "Elevated LDL cardiovascular risk review"},
    "HDL Cholesterol": {"specialty": "Cardiologist", "terms": ["Cardiologist", "Preventive Cardiology"], "reason": "Protective lipid profile evaluation"},
    "Triglycerides": {"specialty": "Cardiologist", "terms": ["Cardiologist", "Internal Medicine"], "reason": "Triglyceride & metabolic cardiovascular review"},
    "VLDL Cholesterol": {"specialty": "Cardiologist", "terms": ["Cardiologist", "Heart Specialist"], "reason": "Lipoprotein lipid balance review"},
    "TC/HDL Ratio": {"specialty": "Cardiologist", "terms": ["Cardiologist", "Heart Specialist"], "reason": "Cardiovascular lipid ratio evaluation"},
    "LDL/HDL Ratio": {"specialty": "Cardiologist", "terms": ["Cardiologist", "Heart Specialist"], "reason": "Cardiovascular lipid ratio evaluation"},

    # Hepatic & GI
    "ALT": {"specialty": "Gastroenterologist / Hepatologist", "terms": ["Gastroenterologist", "Hepatologist"], "reason": "Liver enzyme and hepatic function evaluation"},
    "AST": {"specialty": "Gastroenterologist / Hepatologist", "terms": ["Gastroenterologist", "Hepatologist"], "reason": "Liver transaminase assessment"},
    "Alkaline Phosphatase": {"specialty": "Gastroenterologist / Hepatologist", "terms": ["Gastroenterologist", "Hepatologist"], "reason": "Hepatic or biliary marker assessment"},
    "Bilirubin Total": {"specialty": "Gastroenterologist / Hepatologist", "terms": ["Gastroenterologist", "Hepatologist"], "reason": "Bilirubin & hepatobiliary evaluation"},
    "Bilirubin Direct": {"specialty": "Gastroenterologist / Hepatologist", "terms": ["Gastroenterologist", "Hepatologist"], "reason": "Direct bilirubin & bile duct review"},
    "Bilirubin Indirect": {"specialty": "Gastroenterologist / Hepatologist", "terms": ["Gastroenterologist", "Hematologist"], "reason": "Unconjugated bilirubin evaluation"},
    "GGT": {"specialty": "Gastroenterologist / Hepatologist", "terms": ["Gastroenterologist", "Hepatologist"], "reason": "Hepatic & biliary enzyme review"},
    "Total Protein": {"specialty": "General Physician", "terms": ["General Physician", "Internal Medicine"], "reason": "Serum protein status evaluation"},
    "Albumin": {"specialty": "Gastroenterologist / Hepatologist", "terms": ["Gastroenterologist", "Internal Medicine"], "reason": "Hepatic/nutritional protein synthesis review"},
    "HBsAg": {"specialty": "Gastroenterologist / Hepatologist", "terms": ["Hepatologist", "Infectious Disease Specialist"], "reason": "Hepatitis B marker clinical evaluation"},
    "HCV": {"specialty": "Gastroenterologist / Hepatologist", "terms": ["Hepatologist", "Infectious Disease Specialist"], "reason": "Hepatitis C marker clinical evaluation"},

    # Renal & Electrolytes & Urine
    "Creatinine": {"specialty": "Nephrologist", "terms": ["Nephrologist", "Kidney Specialist"], "reason": "Kidney filtration and renal function review"},
    "BUN": {"specialty": "Nephrologist", "terms": ["Nephrologist", "Kidney Specialist"], "reason": "Renal nitrogen & hydration evaluation"},
    "Urea": {"specialty": "Nephrologist", "terms": ["Nephrologist", "Kidney Specialist"], "reason": "Renal clearance evaluation"},
    "eGFR": {"specialty": "Nephrologist", "terms": ["Nephrologist", "Kidney Specialist"], "reason": "Glomerular filtration rate assessment"},
    "Uric Acid": {"specialty": "Nephrologist", "terms": ["Nephrologist", "Rheumatologist"], "reason": "Uric acid, gout, and renal stone risk assessment"},
    "Potassium": {"specialty": "Nephrologist", "terms": ["Nephrologist", "Internal Medicine"], "reason": "Serum electrolyte balance review"},
    "Sodium": {"specialty": "General Physician", "terms": ["Internal Medicine", "Nephrologist"], "reason": "Electrolyte & fluid balance review"},
    "Chloride": {"specialty": "General Physician", "terms": ["Internal Medicine", "Nephrologist"], "reason": "Electrolyte balance evaluation"},
    "Urine Protein": {"specialty": "Nephrologist", "terms": ["Nephrologist", "Urologist"], "reason": "Urinary protein & renal evaluation"},
    "Urine Glucose": {"specialty": "Endocrinologist", "terms": ["Endocrinologist", "Diabetologist"], "reason": "Glycosuria and glucose threshold review"},
    "Pus Cells": {"specialty": "Urologist", "terms": ["Urologist", "General Physician"], "reason": "Urinary tract infection evaluation"},
    "Urine RBC": {"specialty": "Urologist", "terms": ["Urologist", "Nephrologist"], "reason": "Microscopic hematuria evaluation"},
    "Urine Crystals": {"specialty": "Urologist", "terms": ["Urologist", "Nephrologist"], "reason": "Kidney stone risk evaluation"},

    # Hematology & CBC
    "Hemoglobin": {"specialty": "Hematologist / General Physician", "terms": ["Hematologist", "General Physician"], "reason": "Anemia or oxygen-carrying blood count review"},
    "RBC": {"specialty": "Hematologist / General Physician", "terms": ["Hematologist", "General Physician"], "reason": "Red blood cell count evaluation"},
    "WBC": {"specialty": "Hematologist / General Physician", "terms": ["Hematologist", "General Physician"], "reason": "Immune/white blood cell count evaluation"},
    "Platelet Count": {"specialty": "Hematologist / General Physician", "terms": ["Hematologist", "Internal Medicine"], "reason": "Platelet & coagulation assessment"},
    "Ferritin": {"specialty": "Hematologist / General Physician", "terms": ["Hematologist", "General Physician"], "reason": "Iron stores evaluation"},
    "Iron": {"specialty": "Hematologist / General Physician", "terms": ["Hematologist", "General Physician"], "reason": "Serum iron level assessment"},
    "ESR": {"specialty": "General Physician", "terms": ["General Physician", "Rheumatologist"], "reason": "Inflammatory marker follow-up"},

    # Vitamins & Nutritional
    "Vitamin D": {"specialty": "General Physician", "terms": ["General Physician", "Orthopedist"], "reason": "Vitamin D & bone metabolism review"},
    "Vitamin B12": {"specialty": "General Physician", "terms": ["General Physician", "Neurologist"], "reason": "Vitamin B12 supplementation & nerve health review"},
    "Calcium": {"specialty": "General Physician", "terms": ["General Physician", "Endocrinologist"], "reason": "Calcium & parathyroid metabolism review"},
}

REPORT_TYPE_SPECIALTY_MAP: Dict[str, Tuple[str, str]] = {
    "ecg": ("Cardiologist", "Cardiac rhythm and ECG tracing review"),
    "lipid_profile": ("Cardiologist", "Lipid and cardiovascular risk assessment"),
    "liver_function": ("Gastroenterologist / Hepatologist", "Liver panel follow-up"),
    "kidney_function": ("Nephrologist", "Renal function panel review"),
    "thyroid": ("Endocrinologist", "Thyroid panel consultation"),
    "diabetes": ("Endocrinologist", "Glycemic and diabetes panel review"),
    "urine_test": ("Urologist", "Urinalysis follow-up"),
}


def build_google_maps_search_url(query: str, lat: Optional[float] = None, lng: Optional[float] = None) -> str:
    """Build a Google Maps search URL anchored to coordinates if available."""
    if lat is not None and lng is not None:
        full_query = f"{query} near {lat:.5f},{lng:.5f}"
    else:
        full_query = query
    return f"https://www.google.com/maps/search/?api=1&query={quote_plus(full_query)}"


def build_google_maps_directions_url(lat: float, lng: float, name: Optional[str] = None) -> str:
    """Build a Google Maps directions URL to a specific coordinate."""
    destination = f"{name} @{lat:.6f},{lng:.6f}" if name else f"{lat:.6f},{lng:.6f}"
    return f"https://www.google.com/maps/dir/?api=1&destination={quote_plus(destination)}"


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Calculate great-circle distance in kilometers between two lat/lng coordinates."""
    r = 6371.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lng2 - lng1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return round(2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a)), 2)


def _is_observation_urgent(obs: Observation) -> bool:
    """Check whether a single observation crosses urgent clinical thresholds."""
    if obs.status == ObservationStatus.POTENTIALLY_URGENT.value:
        return True

    val_text = (obs.value_text or "").strip().lower()
    if obs.value_type == "qualitative" and any(k in val_text for k in ("positive", "reactive", "detected")):
        return True

    canonical = obs.canonical_test_name or obs.test_name
    rule = CRITICAL_THRESHOLDS.get(canonical)
    if rule and obs.value_numeric is not None:
        if "high_multiplier" in rule and obs.reference_high and obs.value_numeric >= obs.reference_high * rule["high_multiplier"]:
            return True
        if "absolute_high" in rule and obs.value_numeric >= rule["absolute_high"]:
            return True
        if "absolute_low" in rule and obs.value_numeric <= rule["absolute_low"]:
            return True
    return False


def _build_deterministic_triage(
    report: Optional[Report],
    observations: List[Observation],
    lat: Optional[float] = None,
    lng: Optional[float] = None,
) -> CareTriageResponse:
    """Deterministically map abnormal observations and report type to medical specialties."""
    if not report:
        return CareTriageResponse(
            urgency_level="preventive",
            triage_source="rules",
            summary="Upload a medical report to get tailored specialist recommendations matched to your results.",
            visit_prep_tips=["Keep recent prescriptions and prior test reports handy when visiting a physician."],
            recommended_specialties=[
                SpecialtyRecommendation(
                    specialty="General Physician / Internal Medicine",
                    reason="Recommended for routine annual health screenings and preventive checkups.",
                    urgency="preventive",
                    search_terms=["General Physician", "Multi-Specialty Clinic"],
                    maps_search_url=build_google_maps_search_url("top rated General Physician", lat, lng),
                )
            ],
        )

    abnormal_obs = [
        o for o in observations
        if o.status in (
            ObservationStatus.ATTENTION.value,
            ObservationStatus.SIGNIFICANT.value,
            ObservationStatus.POTENTIALLY_URGENT.value,
        )
    ]
    urgent_obs = [o for o in observations if _is_observation_urgent(o)]
    has_urgent = len(urgent_obs) > 0

    specialty_buckets: Dict[str, Dict[str, Any]] = {}
    for obs in abnormal_obs:
        canonical = obs.canonical_test_name or obs.test_name
        mapping = BIOMARKER_SPECIALTY_MAP.get(canonical)
        if not mapping:
            mapping = {
                "specialty": "General Physician / Internal Medicine",
                "terms": ["General Physician", "Internal Medicine"],
                "reason": "Clinical review of out-of-range laboratory values",
            }
        spec = mapping["specialty"]
        bucket = specialty_buckets.setdefault(spec, {
            "tests": [],
            "terms": list(mapping["terms"]),
            "reasons": set(),
            "urgent": False,
        })
        bucket["tests"].append(obs.test_name)
        bucket["reasons"].add(mapping["reason"])
        if obs in urgent_obs:
            bucket["urgent"] = True

    # If abnormal items didn't exist or unmapped report type (e.g. ECG/ultrasound)
    if not specialty_buckets and report.report_type in REPORT_TYPE_SPECIALTY_MAP:
        spec, reason = REPORT_TYPE_SPECIALTY_MAP[report.report_type]
        specialty_buckets[spec] = {
            "tests": [],
            "terms": [spec],
            "reasons": {reason},
            "urgent": has_urgent,
        }

    recommendations: List[SpecialtyRecommendation] = []
    if has_urgent:
        urgent_names = [o.test_name for o in urgent_obs[:4]]
        recommendations.append(
            SpecialtyRecommendation(
                specialty="Emergency / Multi-Specialty Hospital",
                reason=f"Critical or markedly abnormal values detected ({', '.join(urgent_names)}). Prompt in-person medical evaluation is advised.",
                matched_tests=urgent_names,
                urgency="urgent",
                search_terms=["Emergency Hospital", "Multi-Specialty Hospital"],
                maps_search_url=build_google_maps_search_url("Multi-Specialty Emergency Hospital", lat, lng),
            )
        )

    for spec, info in specialty_buckets.items():
        unique_tests = list(dict.fromkeys(info["tests"]))
        reason_text = "; ".join(sorted(info["reasons"]))
        if unique_tests:
            reason_text = f"{reason_text} (flagged: {', '.join(unique_tests[:4])})."
        recommendations.append(
            SpecialtyRecommendation(
                specialty=spec,
                reason=reason_text,
                matched_tests=unique_tests,
                urgency="urgent" if info["urgent"] else "routine",
                search_terms=info["terms"],
                maps_search_url=build_google_maps_search_url(f"top rated {info['terms'][0]}", lat, lng),
            )
        )

    if not recommendations:
        recommendations.append(
            SpecialtyRecommendation(
                specialty="General Physician / Preventive Care",
                reason="All extracted test results appear within standard reference ranges. Continue routine preventive checkups.",
                matched_tests=[],
                urgency="preventive",
                search_terms=["General Physician", "Family Clinic"],
                maps_search_url=build_google_maps_search_url("top rated General Physician clinic", lat, lng),
            )
        )

    urgency_level = "urgent" if has_urgent else ("routine" if abnormal_obs else "preventive")
    summary = (
        f"Urgent evaluation recommended based on {len(urgent_obs)} critical finding(s) in your recent report."
        if has_urgent
        else (
            f"Found {len(abnormal_obs)} out-of-range marker(s). Consider consulting the matched specialist(s) below."
            if abnormal_obs
            else "No significant abnormalities detected in your latest report; routine preventive follow-up is appropriate."
        )
    )

    visit_prep = [
        "Carry a copy of this report along with any prior reports to help the doctor compare trends.",
        "List any current medications, supplements, or recent symptoms before your consultation.",
    ]
    if abnormal_obs:
        visit_prep.append(f"Ask specifically about follow-up timelines for: {', '.join([o.test_name for o in abnormal_obs[:4]])}.")

    return CareTriageResponse(
        report_id=report.id,
        report_type=report.report_type,
        report_date=str(report.report_date or report.upload_timestamp).split(" ")[0],
        urgency_level=urgency_level,
        triage_source="rules",
        summary=summary,
        visit_prep_tips=visit_prep,
        recommended_specialties=recommendations[:5],
    )


def _enrich_triage_with_gemini(
    api_key: str,
    model_name: str,
    report: Report,
    observations: List[Observation],
    base_triage: CareTriageResponse,
    lat: Optional[float] = None,
    lng: Optional[float] = None,
) -> Optional[CareTriageResponse]:
    """Use Gemini to handle unmapped tests/imaging, correlate vitals, and enrich reasoning."""
    import google.generativeai as genai

    obs_lines = []
    for obs in observations[:60]:
        flag = f" [{obs.status}]" if obs.status and obs.status != "unknown" else ""
        interp = f" ({obs.interpretation})" if obs.interpretation else ""
        obs_lines.append(
            f"- {obs.test_name}: {obs.value_text or obs.value_numeric} {obs.unit or ''} "
            f"(Ref: {obs.reference_text or 'N/A'}){flag}{interp}"
        )

    prompt = f"""You are a medical care-navigation assistant for HealthTrack AI.
Analyze this medical report and recommend appropriate medical SPECIALTIES (NOT specific doctor names or clinics).

RULES:
1. Never invent or mention specific doctor names, hospital names, or clinics.
2. Only recommend medical specialties (e.g., Endocrinologist, Cardiologist, Hepatologist, Nephrologist, Hematologist, Pulmonologist, General Physician) and whether urgent hospital evaluation is needed.
3. Correlate multiple abnormal vitals together so the user knows which specialist to prioritize first.
4. Keep urgency_level as "{base_triage.urgency_level}" if already "urgent", otherwise choose "routine" or "preventive".

REPORT CONTEXT:
Type: {report.report_type or 'Medical Report'}
Date: {base_triage.report_date}
Summary: {report.summary or 'N/A'}

OBSERVATIONS:
{chr(10).join(obs_lines) if obs_lines else 'No numeric observations extracted.'}

Return ONLY valid JSON matching:
{{
  "summary": "2-sentence plain-language explanation correlating the findings and which specialist to prioritize.",
  "visit_prep_tips": ["tip 1", "tip 2", "tip 3"],
  "recommended_specialties": [
    {{
      "specialty": "Specialist Title (e.g. Endocrinologist)",
      "reason": "Why this specialist fits these exact findings",
      "matched_tests": ["Test A", "Test B"],
      "urgency": "urgent|routine|preventive",
      "search_terms": ["Short Google Maps search term"]
    }}
  ]
}}"""

    genai.configure(api_key=api_key)
    model = genai.GenerativeModel(model_name)
    response = model.generate_content(
        prompt,
        generation_config=genai.GenerationConfig(
            temperature=0.2,
            response_mime_type="application/json",
        ),
    )

    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", response.text.strip())
    data = json.loads(text)

    ai_specs = []
    # Keep deterministic urgent hospital recommendation first if urgent
    if base_triage.urgency_level == "urgent" and base_triage.recommended_specialties:
        first = base_triage.recommended_specialties[0]
        if first.urgency == "urgent":
            ai_specs.append(first)

    seen_specs = {s.specialty.lower() for s in ai_specs}
    for item in data.get("recommended_specialties", []):
        spec_name = (item.get("specialty") or "").strip()
        if not spec_name or spec_name.lower() in seen_specs:
            continue
        seen_specs.add(spec_name.lower())
        terms = [t.strip() for t in (item.get("search_terms") or [spec_name]) if t and t.strip()]
        ai_specs.append(
            SpecialtyRecommendation(
                specialty=spec_name,
                reason=item.get("reason", "Recommended based on report findings."),
                matched_tests=item.get("matched_tests", []),
                urgency=item.get("urgency", "routine"),
                search_terms=terms,
                maps_search_url=build_google_maps_search_url(f"top rated {terms[0]}", lat, lng),
            )
        )

    if not ai_specs:
        ai_specs = base_triage.recommended_specialties

    return CareTriageResponse(
        report_id=base_triage.report_id,
        report_type=base_triage.report_type,
        report_date=base_triage.report_date,
        urgency_level=base_triage.urgency_level,
        triage_source="ai+rules",
        summary=data.get("summary") or base_triage.summary,
        visit_prep_tips=data.get("visit_prep_tips") or base_triage.visit_prep_tips,
        recommended_specialties=ai_specs[:5],
    )


def get_care_triage(
    db: Session,
    patient_id: str,
    user_id: str,
    report_id: Optional[str] = None,
    lat: Optional[float] = None,
    lng: Optional[float] = None,
) -> CareTriageResponse:
    """Compute specialist triage for the target or latest completed report."""
    if report_id:
        report = ReportRepository.get_by_id(db, report_id, patient_id)
    else:
        latest = ReportRepository.get_latest_reports(db, patient_id, limit=1)
        report = latest[0] if latest else None

    observations = ObservationRepository.get_for_report(db, report.id, patient_id) if report else []
    base_triage = _build_deterministic_triage(report, observations, lat=lat, lng=lng)

    if not report:
        return base_triage

    user = UserRepository.get_by_id(db, user_id)
    api_key = None
    if user and user.gemini_api_key_encrypted:
        api_key = decrypt_api_key(user.gemini_api_key_encrypted)
    elif settings.GEMINI_API_KEY:
        api_key = settings.GEMINI_API_KEY

    if api_key:
        try:
            model_name = (user.gemini_model if user else None) or settings.GEMINI_MODEL
            enriched = _enrich_triage_with_gemini(api_key, model_name, report, observations, base_triage, lat, lng)
            if enriched:
                return enriched
        except Exception as e:
            logger.warning(f"Gemini care triage failed, using deterministic rules: {e}")

    return base_triage


def geocode_location(query: str) -> Tuple[float, float, str]:
    """Geocode a city, area, or postal code using OpenStreetMap Nominatim."""
    headers = {"User-Agent": OSM_USER_AGENT}
    params = {"q": query.strip(), "format": "json", "limit": 1, "addressdetails": 1}
    response = httpx.get(NOMINATIM_SEARCH_URL, params=params, headers=headers, timeout=8.0)
    response.raise_for_status()
    results = response.json()
    if not results:
        raise ValueError(f"Could not find coordinates for '{query}'. Try adding city or country name.")
    top = results[0]
    lat = float(top["lat"])
    lng = float(top["lon"])
    display = top.get("display_name", query)
    parts = [p.strip() for p in display.split(",")]
    label = ", ".join(parts[:3]) if len(parts) > 3 else display
    return lat, lng, label


def reverse_geocode_label(lat: float, lng: float) -> str:
    """Best-effort reverse geocoding for displaying a readable location label."""
    try:
        headers = {"User-Agent": OSM_USER_AGENT}
        params = {"lat": lat, "lon": lng, "format": "json", "zoom": 13}
        response = httpx.get(NOMINATIM_REVERSE_URL, params=params, headers=headers, timeout=4.0)
        response.raise_for_status()
        data = response.json()
        addr = data.get("address", {})
        city = addr.get("suburb") or addr.get("city") or addr.get("town") or addr.get("state_district")
        state = addr.get("state")
        country = addr.get("country")
        parts = [p for p in (city, state, country) if p]
        if parts:
            return ", ".join(parts)
    except Exception:
        pass
    return f"{lat:.4f}, {lng:.4f}"


def _format_osm_address(tags: Dict[str, str]) -> Optional[str]:
    """Assemble a human-readable address from OpenStreetMap tags."""
    if tags.get("addr:full"):
        return tags["addr:full"]
    parts = [
        tags.get("addr:housenumber"),
        tags.get("addr:street"),
        tags.get("addr:suburb") or tags.get("addr:neighbourhood"),
        tags.get("addr:city") or tags.get("addr:town"),
        tags.get("addr:postcode"),
    ]
    clean = [p.strip() for p in parts if p and p.strip()]
    return ", ".join(clean) if clean else None


def _classify_osm_facility_type(tags: Dict[str, str]) -> str:
    """Normalize OSM amenity/healthcare tags into hospital | clinic | doctor."""
    amenity = (tags.get("amenity") or "").lower()
    healthcare = (tags.get("healthcare") or "").lower()
    if amenity == "hospital" or healthcare == "hospital":
        return "hospital"
    if amenity == "doctors" or healthcare == "doctor":
        return "doctor"
    return "clinic"


def _sort_facilities(facilities: List[NearbyFacility], recommended_terms: List[str]) -> List[NearbyFacility]:
    """Sort facilities by specialty relevance, emergency capability, and distance."""
    lower_terms = [t.lower() for t in recommended_terms]

    def _sort_key(fac: NearbyFacility):
        spec_blob = " ".join(fac.specialties + [fac.name]).lower()
        matches_specialty = any(term in spec_blob for term in lower_terms)
        has_contact = bool(fac.phone or fac.address)
        type_rank = 0 if fac.facility_type == "hospital" else (1 if fac.facility_type == "doctor" else 2)
        return (
            0 if matches_specialty else 1,
            0 if fac.is_emergency else 1,
            type_rank,
            0 if has_contact else 1,
            fac.distance_km,
        )

    facilities.sort(key=_sort_key)
    return facilities[:30]


def _parse_overpass_elements(
    elements: List[Dict[str, Any]],
    user_lat: float,
    user_lng: float,
    recommended_terms: List[str],
    facility_filter: str = "all",
) -> List[NearbyFacility]:
    """Convert raw Overpass JSON elements into deduplicated, sorted NearbyFacility models."""
    facilities: List[NearbyFacility] = []
    seen_keys = set()

    for elem in elements:
        tags = elem.get("tags") or {}
        name = (tags.get("name") or tags.get("official_name") or "").strip()
        if not name:
            continue

        center = elem.get("center") or {}
        lat = elem.get("lat") if elem.get("lat") is not None else center.get("lat")
        lng = elem.get("lon") if elem.get("lon") is not None else center.get("lon")
        if lat is None or lng is None:
            continue

        lat_f, lng_f = float(lat), float(lng)
        ftype = _classify_osm_facility_type(tags)
        if facility_filter != "all" and ftype != facility_filter:
            continue

        # Deduplicate entries with same normalized name within ~100m
        dedup_key = (re.sub(r"[^a-z0-9]", "", name.lower()), round(lat_f, 3), round(lng_f, 3))
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)

        raw_specs = tags.get("healthcare:speciality") or tags.get("speciality") or ""
        specialties = [s.replace("_", " ").strip().title() for s in re.split(r"[;,]", raw_specs) if s.strip()]
        is_emergency = (tags.get("emergency") or "").lower() in ("yes", "true", "designated")
        phone = tags.get("phone") or tags.get("contact:phone")
        website = tags.get("website") or tags.get("contact:website")
        address = _format_osm_address(tags)
        dist_km = haversine_km(user_lat, user_lng, lat_f, lng_f)

        facilities.append(
            NearbyFacility(
                id=f"{elem.get('type', 'node')}_{elem.get('id')}",
                name=name,
                facility_type=ftype,
                specialties=specialties[:5],
                distance_km=dist_km,
                address=address,
                phone=phone,
                website=website,
                opening_hours=tags.get("opening_hours"),
                is_emergency=is_emergency,
                lat=lat_f,
                lng=lng_f,
                directions_url=build_google_maps_directions_url(lat_f, lng_f, name),
                reviews_search_url=build_google_maps_search_url(f"{name} {address or ''}".strip(), lat_f, lng_f),
            )
        )

    return _sort_facilities(facilities, recommended_terms)


def _search_nominatim_poi_fallback(
    lat: float,
    lng: float,
    radius_km: float,
    recommended_terms: List[str],
    facility_filter: str = "all",
) -> Tuple[List[NearbyFacility], str]:
    """Bounded Nominatim amenity search fallback when Overpass mirrors are overloaded."""
    dlat = radius_km / 111.0
    cos_lat = max(abs(math.cos(math.radians(lat))), 0.15)
    dlng = radius_km / (111.0 * cos_lat)
    viewbox = f"{lng - dlng:.5f},{lat + dlat:.5f},{lng + dlng:.5f},{lat - dlat:.5f}"

    headers = {"User-Agent": OSM_USER_AGENT}
    queries = (
        [("[hospital]", "hospital")]
        if facility_filter == "hospital"
        else [("[clinic]", "clinic"), ("[doctors]", "doctor")]
        if facility_filter in ("clinic", "doctor")
        else [("[hospital]", "hospital"), ("[clinic]", "clinic")]
    )

    facilities: List[NearbyFacility] = []
    seen_keys = set()
    any_success = False

    for idx, (q_term, default_type) in enumerate(queries):
        if idx > 0:
            time.sleep(1.0)  # Nominatim 1 req/sec policy
        try:
            params = {
                "q": q_term,
                "format": "jsonv2",
                "viewbox": viewbox,
                "bounded": 1,
                "limit": 20,
                "addressdetails": 1,
                "extratags": 1,
            }
            res = httpx.get(NOMINATIM_SEARCH_URL, params=params, headers=headers, timeout=10.0)
            res.raise_for_status()
            any_success = True
            for item in res.json():
                lat_f = float(item["lat"])
                lng_f = float(item["lon"])
                dist_km = haversine_km(lat, lng, lat_f, lng_f)
                if dist_km > radius_km * 1.25:
                    continue

                raw_name = (item.get("name") or "").strip()
                display = item.get("display_name") or ""
                name = raw_name or display.split(",")[0].strip()
                if not name:
                    continue

                dedup_key = (re.sub(r"[^a-z0-9]", "", name.lower()), round(lat_f, 3), round(lng_f, 3))
                if dedup_key in seen_keys:
                    continue
                seen_keys.add(dedup_key)

                extratags = item.get("extratags") or {}
                item_type = (item.get("type") or default_type).lower()
                ftype = "hospital" if item_type == "hospital" else ("doctor" if item_type == "doctors" else "clinic")
                raw_specs = extratags.get("healthcare:speciality") or ""
                specialties = [s.replace("_", " ").strip().title() for s in re.split(r"[;,]", raw_specs) if s.strip()]
                addr_parts = [p.strip() for p in display.split(",")[1:4] if p.strip()]
                address = ", ".join(addr_parts) if addr_parts else None

                facilities.append(
                    NearbyFacility(
                        id=f"nom_{item.get('osm_type', 'node')}_{item.get('osm_id', idx)}",
                        name=name,
                        facility_type=ftype,
                        specialties=specialties[:5],
                        distance_km=dist_km,
                        address=address,
                        phone=extratags.get("phone") or extratags.get("contact:phone"),
                        website=extratags.get("website") or extratags.get("contact:website"),
                        opening_hours=extratags.get("opening_hours"),
                        is_emergency=(extratags.get("emergency") or "").lower() in ("yes", "true"),
                        lat=lat_f,
                        lng=lng_f,
                        directions_url=build_google_maps_directions_url(lat_f, lng_f, name),
                        reviews_search_url=build_google_maps_search_url(f"{name} {address or ''}".strip(), lat_f, lng_f),
                    )
                )
        except Exception as e:
            logger.warning(f"Nominatim POI fallback query {q_term} failed: {e}")

    if any_success:
        return _sort_facilities(facilities, recommended_terms), "ok"
    return [], "fallback"


def search_nearby_osm(
    lat: float,
    lng: float,
    radius_km: float,
    recommended_terms: List[str],
    facility_filter: str = "all",
) -> Tuple[List[NearbyFacility], str]:
    """Query OpenStreetMap Overpass mirrors, falling back to Nominatim bounded search."""
    radius_m = int(min(max(radius_km, 1.0), 50.0) * 1000)
    query = f"""[out:json][timeout:18];
(
  nw["amenity"~"^(hospital|clinic|doctors)$"](around:{radius_m},{lat},{lng});
);
out center 80;"""

    headers = {"User-Agent": OSM_USER_AGENT}
    for mirror in OVERPASS_MIRRORS:
        try:
            res = httpx.post(mirror, data={"data": query}, headers=headers, timeout=20.0)
            res.raise_for_status()
            elements = res.json().get("elements", [])
            parsed = _parse_overpass_elements(elements, lat, lng, recommended_terms, facility_filter)
            return parsed, "ok"
        except Exception as e:
            logger.warning(f"Overpass mirror {mirror} failed: {e}")

    return _search_nominatim_poi_fallback(lat, lng, radius_km, recommended_terms, facility_filter)


def find_nearby_care(
    db: Session,
    patient_id: str,
    user_id: str,
    lat: Optional[float] = None,
    lng: Optional[float] = None,
    location_query: Optional[str] = None,
    report_id: Optional[str] = None,
    radius_km: float = 10.0,
    facility_filter: str = "all",
) -> NearbyCareResponse:
    """Resolve user location, run specialist triage, and find nearby OSM care facilities."""
    if lat is not None and lng is not None:
        resolved_label = reverse_geocode_label(lat, lng)
    elif location_query and location_query.strip():
        lat, lng, resolved_label = geocode_location(location_query)
    else:
        raise ValueError("Please provide your current coordinates or enter a city/area/pincode.")

    triage = get_care_triage(db, patient_id, user_id, report_id=report_id, lat=lat, lng=lng)

    search_terms = []
    for spec in triage.recommended_specialties:
        search_terms.extend(spec.search_terms or [spec.specialty])

    facilities, osm_status = search_nearby_osm(
        lat=lat,
        lng=lng,
        radius_km=radius_km,
        recommended_terms=search_terms,
        facility_filter=facility_filter or "all",
    )

    note = (
        "Live directory results from OpenStreetMap. Click 'Check Reviews' on any card or specialty button to view Google Maps star ratings."
        if osm_status == "ok" and facilities
        else (
            "OpenStreetMap returned limited tagged clinics in this radius. Use the Google Maps buttons above to view top-rated specialists and hospitals near you."
            if osm_status == "ok"
            else "OpenStreetMap directory temporarily timed out. Use the Google Maps links above for immediate nearby doctor and hospital ratings."
        )
    )

    return NearbyCareResponse(
        triage=triage,
        resolved_location=resolved_label,
        lat=lat,
        lng=lng,
        radius_km=radius_km,
        facilities=facilities,
        total_count=len(facilities),
        osm_status=osm_status,
        source_note=note,
    )

