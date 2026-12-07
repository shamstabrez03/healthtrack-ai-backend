"""Test suite for medical report extraction, normalization, and trend calculation."""

import pytest
from datetime import date
from app.normalization.test_normalizer import normalize_test_name
from app.extraction.validator import determine_status, validate_observation
from app.ingestion.pdf_parser import extract_pdf_text, get_full_text
from pathlib import Path


def test_test_normalization():
    """Verify that lab variations correctly resolve to canonical test names."""
    assert normalize_test_name("ALT (SGPT)") == "ALT"
    assert normalize_test_name("SGPT") == "ALT"
    assert normalize_test_name("Alanine Transaminase") == "ALT"
    assert normalize_test_name("Serum Bilirubin") == "Bilirubin Total"
    assert normalize_test_name("AST (SGOT)") == "AST"
    assert normalize_test_name("SGOT") == "AST"
    assert normalize_test_name("LDL Cholesterol (Direct)") == "LDL Cholesterol"
    assert normalize_test_name("HDL Cholesterol") == "HDL Cholesterol"
    assert normalize_test_name("Triglycerides") == "Triglycerides"
    assert normalize_test_name("TSH") == "TSH"
    assert normalize_test_name("Fasting Blood Sugar") == "Fasting Glucose"
    assert normalize_test_name("Serum Creatinine") == "Creatinine"


def test_status_determination():
    """Verify deterministic reference range status assignment."""
    # Within range
    obs_normal = {
        "value_numeric": 120.0,
        "reference_low": 100.0,
        "reference_high": 150.0,
        "value_type": "numeric"
    }
    assert determine_status(obs_normal) == "within_range"

    # Attention (mildly elevated above reference high)
    obs_attention = {
        "value_numeric": 112.0,
        "reference_low": None,
        "reference_high": 100.0,
        "value_type": "numeric"
    }
    assert determine_status(obs_attention) == "attention"

    # Significant (elevated > 30% above high)
    obs_significant = {
        "value_numeric": 160.0,
        "reference_low": None,
        "reference_high": 100.0,
        "value_type": "numeric"
    }
    assert determine_status(obs_significant) == "significant"

    # Qualitative Negative / Non-reactive
    obs_qual_neg = {
        "value_text": "Non-Reactive",
        "value_type": "qualitative"
    }
    assert determine_status(obs_qual_neg) == "normal"

    # Qualitative Positive
    obs_qual_pos = {
        "value_text": "Positive",
        "value_type": "qualitative"
    }
    assert determine_status(obs_qual_pos) == "attention"

    # Qualitative Non-Reactive & Not Detected (must be normal, never false positive)
    assert determine_status({"value_text": "Non-Reactive", "value_type": "qualitative"}) == "normal"
    assert determine_status({"value_text": "Non Reactive: antigen not detected", "value_type": "qualitative"}) == "normal"
    assert determine_status({"value_text": "Not Detected", "value_type": "text"}) == "normal"
    assert determine_status({"value_text": "Reactive", "value_type": "qualitative"}) == "attention"
    assert determine_status({"value_text": "Pale Yellow", "reference_text": "Pale Yellow", "value_type": "text"}) == "normal"


def test_sample_pdf_text_extraction():
    """Verify PyMuPDF extracts text correctly from the sample Blood Test Report.pdf."""
    pdf_path = Path("D:/Gen AI Projects/Medical Report Analyzer/Blood Test Report.pdf")
    if not pdf_path.exists():
        pytest.skip("Sample PDF not found in workspace")

    pages = extract_pdf_text(str(pdf_path))
    assert len(pages) > 0
    full_text = get_full_text(pages)
    assert len(full_text) > 100
    # The sample contains diagnostic laboratory data
    assert any(term in full_text.upper() for term in ["REPORT", "TEST", "LIVER", "LIPID", "CHOLESTEROL", "BILIRUBIN", "RESULT"])


def test_compute_trend_period_filtering_recalculates_stats():
    """Verify _compute_trend filters points by start_date and recalculates KPIs accurately."""
    from datetime import timedelta
    from types import SimpleNamespace
    from unittest.mock import patch
    from app.api.dashboard import _compute_trend

    today = date.today()
    obs_old = SimpleNamespace(
        test_name="LDL Cholesterol",
        report_date=today - timedelta(days=250),  # ~8 months ago (in 1Y, outside 6M & 3M)
        value_numeric=150.0,
        unit="mg/dL",
        status="attention",
        report_id="r1",
        reference_low=0.0,
        reference_high=100.0,
        reference_text="<100",
    )
    obs_mid = SimpleNamespace(
        test_name="LDL Cholesterol",
        report_date=today - timedelta(days=120),  # ~4 months ago (in 6M & 1Y, outside 3M)
        value_numeric=130.0,
        unit="mg/dL",
        status="attention",
        report_id="r2",
        reference_low=0.0,
        reference_high=100.0,
        reference_text="<100",
    )
    obs_recent = SimpleNamespace(
        test_name="LDL Cholesterol",
        report_date=today - timedelta(days=30),  # ~1 month ago (in 3M, 6M, 1Y)
        value_numeric=110.0,
        unit="mg/dL",
        status="attention",
        report_id="r3",
        reference_low=0.0,
        reference_high=100.0,
        reference_text="<100",
    )

    with patch("app.api.dashboard.ObservationRepository.get_trend_data", return_value=[obs_old, obs_mid, obs_recent]):
        # ALL
        t_all = _compute_trend(None, "p1", "LDL Cholesterol", start_date=None)
        assert len(t_all.data_points) == 3
        assert t_all.first_value == 150.0
        assert t_all.latest_value == 110.0
        assert t_all.min_value == 110.0
        assert t_all.max_value == 150.0
        assert t_all.total_data_points == 3

        # 6M (last 180 days) -> should include obs_mid & obs_recent, recalculating first_value=130.0
        t_6m = _compute_trend(None, "p1", "LDL Cholesterol", start_date=today - timedelta(days=180))
        assert len(t_6m.data_points) == 2
        assert t_6m.first_value == 130.0
        assert t_6m.latest_value == 110.0
        assert t_6m.max_value == 130.0
        assert t_6m.absolute_change == -20.0
        assert t_6m.total_data_points == 3

        # 3M (last 90 days) -> 1 point -> no delta, min==max==avg==110
        t_3m = _compute_trend(None, "p1", "LDL Cholesterol", start_date=today - timedelta(days=90))
        assert len(t_3m.data_points) == 1
        assert t_3m.first_value == 110.0
        assert t_3m.latest_value == 110.0
        assert t_3m.absolute_change is None
        assert t_3m.min_value == 110.0
        assert t_3m.total_data_points == 3

        # Empty window (last 10 days) -> 0 points, cleared KPIs, keeps total_data_points=3
        t_empty = _compute_trend(None, "p1", "LDL Cholesterol", start_date=today - timedelta(days=10))
        assert len(t_empty.data_points) == 0
        assert t_empty.first_value is None
        assert t_empty.latest_value is None
        assert t_empty.min_value is None
        assert t_empty.total_data_points == 3
        assert t_empty.latest_available_date == obs_recent.report_date


def test_dashboard_and_trends_orm_queries():
    """Verify real SQLAlchemy queries for dashboard, latest reports (requires_review), and trends."""
    from datetime import timedelta
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from app.database.models import User, Patient, Report, Observation, ReportStatus
    from app.database.session import Base
    from app.database.repositories import ReportRepository, ObservationRepository
    from app.api.dashboard import get_dashboard
    from app.api.trends import get_trend, get_available_tests
    from app.guidance.health_advisor import analyze_report_guidance

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(
        engine,
        tables=[User.__table__, Patient.__table__, Report.__table__, Observation.__table__],
    )
    SessionLocal = sessionmaker(bind=engine)
    db = SessionLocal()
    try:
        user = User(id="u1", email="test@example.com", hashed_password="x", name="Test User")
        patient = Patient(id="p1", user_id="u1", name="Test User", relationship_type="self")
        today = date.today()
        report = Report(
            id="r1",
            patient_id="p1",
            file_path="/tmp/test.pdf",
            original_filename="test.pdf",
            report_type="blood_test",
            report_date=today - timedelta(days=30),
            status=ReportStatus.REQUIRES_REVIEW.value,
        )
        obs = Observation(
            id="o1",
            report_id="r1",
            patient_id="p1",
            test_name="LDL Cholesterol",
            canonical_test_name="LDL Cholesterol",
            value_text="142",
            value_numeric=142.0,
            unit="mg/dL",
            reference_high=100.0,
            status="significant",
            report_date=today - timedelta(days=30),
        )
        db.add_all([user, patient, report, obs])
        db.commit()

        latest = ReportRepository.get_latest_reports(db, "p1")
        assert len(latest) == 1
        assert latest[0].id == "r1"

        dash = get_dashboard(patient_id="p1", current_user=user, db=db)
        assert dash.report_count == 1
        assert len(dash.latest_reports) == 1
        assert len(dash.key_trends) == 1

        avail = get_available_tests(patient_id="p1", current_user=user, db=db)
        assert len(avail.tests) == 1
        assert avail.tests[0]["canonical_name"] == "LDL Cholesterol"

        trend_3m = get_trend(test_name="LDL Cholesterol", patient_id="p1", period="3m", current_user=user, db=db)
        assert len(trend_3m.data_points) == 1

        guidance = analyze_report_guidance(db=db, patient_id="p1", user_id="u1")
        assert guidance.report_id == "r1"
        assert "Upload your diagnostic reports" not in guidance.dos[0]
    finally:
        db.close()


def test_historical_period_anchored_to_latest_record():
    """Verify 3M/6M/1Y anchor to the patient's latest recorded test date (e.g. 2025-01-01 to 2025-07-10)."""
    from types import SimpleNamespace
    from unittest.mock import patch
    from app.api.dashboard import _compute_trend

    obs1 = SimpleNamespace(
        test_name="HbA1c", report_date=date(2025, 1, 1), value_numeric=7.5, unit="%",
        status="attention", report_id="r1", reference_low=4.0, reference_high=5.6, reference_text="4.0-5.6",
    )
    obs2 = SimpleNamespace(
        test_name="HbA1c", report_date=date(2025, 4, 15), value_numeric=7.0, unit="%",
        status="attention", report_id="r2", reference_low=4.0, reference_high=5.6, reference_text="4.0-5.6",
    )
    obs3 = SimpleNamespace(
        test_name="HbA1c", report_date=date(2025, 7, 10), value_numeric=6.4, unit="%",
        status="attention", report_id="r3", reference_low=4.0, reference_high=5.6, reference_text="4.0-5.6",
    )

    with patch("app.api.dashboard.ObservationRepository.get_trend_data", return_value=[obs1, obs2, obs3]):
        t_6m = _compute_trend(None, "p1", "HbA1c", period="6m")
        assert [dp.date for dp in t_6m.data_points] == [date(2025, 4, 15), date(2025, 7, 10)]
        assert t_6m.first_value == 7.0
        assert t_6m.latest_value == 6.4

        t_3m = _compute_trend(None, "p1", "HbA1c", period="3m")
        assert [dp.date for dp in t_3m.data_points] == [date(2025, 4, 15), date(2025, 7, 10)]

        t_1y = _compute_trend(None, "p1", "HbA1c", period="1y")
        assert len(t_1y.data_points) == 3

        t_all = _compute_trend(None, "p1", "HbA1c", period="all")
        assert len(t_all.data_points) == 3
