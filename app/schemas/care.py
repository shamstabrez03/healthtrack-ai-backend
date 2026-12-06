"""Pydantic schemas for Specialist Triage and Nearby Care Recommendations."""

from pydantic import BaseModel, Field
from typing import Optional, List


class SpecialtyRecommendation(BaseModel):
    specialty: str
    reason: str
    matched_tests: List[str] = []
    urgency: str = "routine"  # "urgent" | "routine" | "preventive"
    search_terms: List[str] = []
    maps_search_url: Optional[str] = None


class CareTriageResponse(BaseModel):
    report_id: Optional[str] = None
    report_type: Optional[str] = None
    report_date: Optional[str] = None
    urgency_level: str = "preventive"  # "urgent" | "routine" | "preventive"
    triage_source: str = "rules"  # "ai+rules" | "rules"
    summary: str
    visit_prep_tips: List[str] = []
    recommended_specialties: List[SpecialtyRecommendation] = []
    disclaimer: str = (
        "Care navigation and directory links are informational only and do not constitute "
        "a medical diagnosis or endorsement. Always verify specialist credentials and "
        "seek emergency care immediately for severe symptoms."
    )


class NearbyCareRequest(BaseModel):
    patient_id: str
    report_id: Optional[str] = None
    lat: Optional[float] = Field(default=None, ge=-90.0, le=90.0)
    lng: Optional[float] = Field(default=None, ge=-180.0, le=180.0)
    location_query: Optional[str] = None
    radius_km: float = Field(default=10.0, ge=1.0, le=50.0)
    facility_filter: str = "all"  # "all" | "hospital" | "clinic" | "doctor"


class NearbyFacility(BaseModel):
    id: str
    name: str
    facility_type: str  # "hospital" | "clinic" | "doctor"
    specialties: List[str] = []
    distance_km: float
    address: Optional[str] = None
    phone: Optional[str] = None
    website: Optional[str] = None
    opening_hours: Optional[str] = None
    is_emergency: bool = False
    lat: float
    lng: float
    directions_url: str
    reviews_search_url: str


class NearbyCareResponse(BaseModel):
    triage: CareTriageResponse
    resolved_location: str
    lat: float
    lng: float
    radius_km: float
    facilities: List[NearbyFacility] = []
    total_count: int = 0
    osm_status: str = "ok"  # "ok" | "fallback"
    source_note: str = (
        "Nearby clinics, doctors, and hospitals are retrieved live from OpenStreetMap. "
        "Use 'Check Reviews' on each card or specialty button to view public Google Maps ratings."
    )

