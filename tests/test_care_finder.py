"""Unit tests for specialist triage and OpenStreetMap nearby care discovery."""

from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import patch

from app.database.models import ObservationStatus
from app.guidance.care_finder import (
    _build_deterministic_triage,
    _parse_overpass_elements,
    haversine_km,
    search_nearby_osm,
)


def _mock_report(report_type="blood_test"):
    return SimpleNamespace(
        id="rep-1",
        report_type=report_type,
        report_date=date(2026, 11, 1),
        upload_timestamp=datetime(2026, 11, 1, 10, 0),
        summary="Lipid and glycemic screen.",
    )


def _mock_obs(name, canonical, val_num, status, ref_low=None, ref_high=None, val_type="numeric", val_text=None):
    return SimpleNamespace(
        test_name=name,
        canonical_test_name=canonical,
        value_numeric=val_num,
        value_text=val_text or (str(val_num) if val_num is not None else ""),
        value_type=val_type,
        unit="mg/dL",
        reference_low=ref_low,
        reference_high=ref_high,
        reference_text=None,
        status=status,
        interpretation=None,
    )


def test_deterministic_triage_routine_specialties():
    report = _mock_report()
    observations = [
        _mock_obs("HbA1c", "HbA1c", 7.4, ObservationStatus.ATTENTION.value, 4.0, 5.6),
        _mock_obs("LDL Cholesterol", "LDL Cholesterol", 165.0, ObservationStatus.SIGNIFICANT.value, 0.0, 100.0),
        _mock_obs("Hemoglobin", "Hemoglobin", 14.0, ObservationStatus.WITHIN_RANGE.value, 13.0, 17.0),
    ]

    triage = _build_deterministic_triage(report, observations, lat=12.9716, lng=77.5946)
    specialties = [s.specialty for s in triage.recommended_specialties]

    assert triage.urgency_level == "routine"
    assert triage.triage_source == "rules"
    assert "Endocrinologist" in specialties
    assert "Cardiologist" in specialties
    assert all(s.maps_search_url and "12.97160" in s.maps_search_url for s in triage.recommended_specialties)


def test_deterministic_triage_urgent_escalation():
    report = _mock_report()
    observations = [
        _mock_obs("Serum Potassium", "Potassium", 6.4, ObservationStatus.POTENTIALLY_URGENT.value, 3.5, 5.1),
    ]

    triage = _build_deterministic_triage(report, observations)
    assert triage.urgency_level == "urgent"
    assert triage.recommended_specialties[0].specialty == "Emergency / Multi-Specialty Hospital"
    assert triage.recommended_specialties[0].urgency == "urgent"


def test_deterministic_triage_normal_preventive():
    report = _mock_report()
    observations = [
        _mock_obs("Hemoglobin", "Hemoglobin", 14.2, ObservationStatus.WITHIN_RANGE.value, 13.0, 17.0),
    ]

    triage = _build_deterministic_triage(report, observations)
    assert triage.urgency_level == "preventive"
    assert triage.recommended_specialties[0].urgency == "preventive"


def test_haversine_distance():
    # Approx distance between Bengaluru (12.9716, 77.5946) and nearby point (~1.5-2km away)
    dist = haversine_km(12.9716, 77.5946, 12.9850, 77.6050)
    assert 1.5 < dist < 2.5


def test_parse_overpass_elements_dedup_and_sorting():
    elements = [
        {
            "type": "node",
            "id": 1,
            "lat": 12.9800,
            "lon": 77.6000,
            "tags": {
                "name": "City Heart Clinic",
                "amenity": "clinic",
                "healthcare:speciality": "cardiology",
                "addr:street": "MG Road",
            },
        },
        # Duplicate node/way same name and close coords
        {
            "type": "way",
            "id": 2,
            "center": {"lat": 12.9801, "lon": 77.6001},
            "tags": {
                "name": "City Heart Clinic",
                "amenity": "clinic",
            },
        },
        {
            "type": "node",
            "id": 3,
            "lat": 12.9750,
            "lon": 77.5960,
            "tags": {
                "name": "Apex Multi-Specialty Hospital",
                "amenity": "hospital",
                "emergency": "yes",
                "phone": "+91-80-12345678",
            },
        },
        # Entry without name should be skipped
        {
            "type": "node",
            "id": 4,
            "lat": 12.9720,
            "lon": 77.5950,
            "tags": {"amenity": "doctors"},
        },
    ]

    parsed = _parse_overpass_elements(
        elements,
        user_lat=12.9716,
        user_lng=77.5946,
        recommended_terms=["Cardiologist", "cardiology"],
        facility_filter="all",
    )

    assert len(parsed) == 2
    assert parsed[0].name == "City Heart Clinic"  # matches cardiology specialty term
    assert parsed[1].name == "Apex Multi-Specialty Hospital"
    assert parsed[1].is_emergency is True
    assert "google.com/maps/dir/" in parsed[1].directions_url

    hospitals_only = _parse_overpass_elements(
        elements,
        user_lat=12.9716,
        user_lng=77.5946,
        recommended_terms=[],
        facility_filter="hospital",
    )
    assert len(hospitals_only) == 1
    assert hospitals_only[0].facility_type == "hospital"


def test_search_nearby_osm_uses_nominatim_fallback_when_overpass_fails():
    mock_nominatim_response = SimpleNamespace(
        raise_for_status=lambda: None,
        json=lambda: [
            {
                "osm_type": "node",
                "osm_id": 999,
                "name": "St. Martha Hospital",
                "display_name": "St. Martha Hospital, Nrupathunga Road, Bengaluru, India",
                "type": "hospital",
                "lat": "12.9730",
                "lon": "77.5900",
                "extratags": {"emergency": "yes", "phone": "+91-80-22275081"},
            }
        ],
    )

    with patch("app.guidance.care_finder.httpx.post", side_effect=RuntimeError("overpass down")), \
         patch("app.guidance.care_finder.httpx.get", return_value=mock_nominatim_response), \
         patch("app.guidance.care_finder.time.sleep", return_value=None):
        facilities, status = search_nearby_osm(12.9716, 77.5946, 10.0, ["Cardiologist"])
        assert status == "ok"
        assert len(facilities) == 1
        assert facilities[0].name == "St. Martha Hospital"
        assert facilities[0].facility_type == "hospital"
        assert facilities[0].is_emergency is True


def test_search_nearby_osm_fallback_on_network_error():
    with patch("app.guidance.care_finder.httpx.post", side_effect=RuntimeError("network down")), \
         patch("app.guidance.care_finder.httpx.get", side_effect=RuntimeError("network down")), \
         patch("app.guidance.care_finder.time.sleep", return_value=None):
        facilities, status = search_nearby_osm(12.97, 77.59, 10.0, ["Cardiologist"])
        assert facilities == []
        assert status == "fallback"


def test_non_reactive_viral_markers_do_not_trigger_urgent_hospital():
    """Verify Non-Reactive HBsAg/HCV never trigger urgent Emergency Hospital alerts."""
    from app.guidance.health_advisor import assess_observation_urgency

    report = _mock_report()
    observations = [
        _mock_obs(
            "Hepatitis B Surface Antigen (HBsAg), rapid screening",
            "HBsAg",
            None,
            ObservationStatus.NORMAL.value,
            val_type="qualitative",
            val_text="Non-Reactive",
        ),
        _mock_obs(
            "Hepatitis C Virus (HCV), rapid screening",
            "HCV",
            None,
            ObservationStatus.NORMAL.value,
            val_type="qualitative",
            val_text="Non-Reactive",
        ),
        _mock_obs("LDL Cholesterol", "LDL Cholesterol", 104.4, ObservationStatus.ATTENTION.value, None, 100.0),
    ]

    for obs in observations:
        assert assess_observation_urgency(obs) is None

    triage = _build_deterministic_triage(report, observations)
    assert triage.urgency_level == "routine"
    specialties = [s.specialty for s in triage.recommended_specialties]
    assert "Emergency / Multi-Specialty Hospital" not in specialties
    assert "Cardiologist" in specialties

    # Now confirm a truly Reactive HBsAg DOES trigger urgent evaluation
    reactive_hbsag = _mock_obs(
        "Hepatitis B Surface Antigen (HBsAg)",
        "HBsAg",
        None,
        ObservationStatus.ATTENTION.value,
        val_type="qualitative",
        val_text="Reactive",
    )
    assert assess_observation_urgency(reactive_hbsag) is not None


