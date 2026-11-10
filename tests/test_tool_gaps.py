"""Tests for tool paths the original suite never exercised."""

from agents.tools import analyze_csv, data_quality_report
from mcp_server.server import data_quality_report_tool


def test_data_quality_report_on_bundled_sample(sample_csv):
    report = data_quality_report(sample_csv)
    assert "DATA QUALITY SCORE" in report
    assert "Rows: 10 | Columns: 5" in report


def test_data_quality_report_rejects_bad_extension(tmp_path):
    p = tmp_path / "x.exe"
    p.write_bytes(b"MZ")
    assert data_quality_report(str(p)).startswith("SECURITY_ERROR")


def test_data_quality_report_accepts_tsv(tmp_path):
    p = tmp_path / "t.tsv"
    p.write_text("a\tb\n1\t2\n3\t4\n", encoding="utf-8")
    report = data_quality_report(str(p))
    assert "Rows: 2 | Columns: 2" in report


def test_mcp_data_quality_tool_matches_python_tool(sample_csv):
    assert data_quality_report_tool(sample_csv) == data_quality_report(sample_csv)


def test_analyze_csv_region_breakdown(sample_csv):
    report = analyze_csv(sample_csv)
    assert "REGION-LEVEL BREAKDOWN" in report
    assert "PRODUCT-LEVEL BREAKDOWN" in report
