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
