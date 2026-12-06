"""Care Recommendation API routes — specialist triage and nearby OSM facilities."""

from typing import Optional
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.api.auth import get_current_user
from app.database.models import User
from app.database.repositories import PatientRepository
from app.database.session import get_db
from app.guidance.care_finder import find_nearby_care, get_care_triage
from app.schemas.care import CareTriageResponse, NearbyCareRequest, NearbyCareResponse

router = APIRouter(prefix="/api/care", tags=["care"])


@router.get("/triage", response_model=CareTriageResponse)
def get_specialist_triage(
    patient_id: str,
    report_id: Optional[str] = None,
    lat: Optional[float] = None,
    lng: Optional[float] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Analyze the latest (or specified) report to recommend medical specialties."""
    patient = PatientRepository.get_by_id(db, patient_id, current_user.id)
    if not patient:
        raise HTTPException(status_code=404, detail="Patient profile not found")

    return get_care_triage(
        db=db,
        patient_id=patient_id,
        user_id=current_user.id,
        report_id=report_id,
        lat=lat,
        lng=lng,
    )


@router.post("/nearby", response_model=NearbyCareResponse)
def search_nearby_care(
    payload: NearbyCareRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Find nearby hospitals, clinics, and doctors via OpenStreetMap based on user location."""
    patient = PatientRepository.get_by_id(db, payload.patient_id, current_user.id)
    if not patient:
        raise HTTPException(status_code=404, detail="Patient profile not found")

    try:
        return find_nearby_care(
            db=db,
            patient_id=payload.patient_id,
            user_id=current_user.id,
            lat=payload.lat,
            lng=payload.lng,
            location_query=payload.location_query,
            report_id=payload.report_id,
            radius_km=payload.radius_km,
            facility_filter=payload.facility_filter,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Unable to query location directory: {str(e)}")

