"""Uploads (item 4) and the tool path allowlist (L4)."""

import os
import time
from pathlib import Path

import pytest

from agents.settings import allowed_extensions, data_roots, upload_dir
from agents.tools import _validate_file_path, analyze_csv, data_quality_report
from agents.uploads import (
    UploadError,
    remove_session_files,
    save_upload,
    sweep_old_uploads,
)

REPO = Path(__file__).parent.parent
CSV = b"a,b\n1,2\n3,4\n"


def test_upload_saved_in_session_temp_dir_not_repo():
    path = Path(save_upload("sess1", "../../evil name.csv", CSV))
    assert path.parent == upload_dir() / "sess1"
    assert path.suffix == ".csv" and "evil" not in path.name
    assert REPO not in path.parents
    assert path.read_bytes() == CSV


def test_new_upload_replaces_previous():
    first = Path(save_upload("sess2", "a.csv", CSV))
    second = Path(save_upload("sess2", "b.csv", CSV))
    assert not first.exists() and second.exists()
    assert list((upload_dir() / "sess2").iterdir()) == [second]


@pytest.mark.parametrize("name", ["x.exe", "x.xls", "x", "x.json"])
def test_rejects_unsupported_types(name):
    with pytest.raises(UploadError, match="isn't supported"):
        save_upload("sess3", name, CSV)


def test_rejects_empty_and_oversize(monkeypatch):
    with pytest.raises(UploadError, match="empty"):
        save_upload("sess4", "a.csv", b"")
    monkeypatch.setenv("MAX_UPLOAD_MB", "1")
    with pytest.raises(UploadError, match="limit is 1 MB"):
        save_upload("sess4", "a.csv", b"a\n" + b"1\n" * (600 * 1024))


def test_rejects_too_many_rows(monkeypatch):
    monkeypatch.setenv("MAX_ROWS", "2")
    with pytest.raises(UploadError, match="3 rows; the limit is 2 rows"):
        save_upload("sess5", "a.csv", b"a\n1\n2\n3\n")
    assert list((upload_dir() / "sess5").iterdir()) == []


def test_rejects_unreadable_table():
    with pytest.raises(UploadError, match="Couldn't read"):
        save_upload("sess6", "a.xlsx", b"not really excel")


def test_rejects_bad_session_id():
    with pytest.raises(UploadError):
        save_upload("../x", "a.csv", CSV)


def test_remove_and_sweep():
    save_upload("old", "a.csv", CSV)
    save_upload("new", "a.csv", CSV)
    past = time.time() - 7200
    os.utime(upload_dir() / "old", (past, past))
    assert sweep_old_uploads(3600) == 1
    assert not (upload_dir() / "old").exists() and (upload_dir() / "new").exists()
    remove_session_files("new")
    assert not (upload_dir() / "new").exists()


def test_allowed_extensions_never_include_unsupported(monkeypatch):
    monkeypatch.setenv("ALLOWED_EXTENSIONS", "csv, .XLS, exe, tsv")
    assert allowed_extensions() == ["csv", "tsv"]
    monkeypatch.setenv("ALLOWED_EXTENSIONS", "exe")
    assert allowed_extensions() == ["csv", "xlsx"]


def test_default_data_roots(monkeypatch):
    monkeypatch.delenv("INSIGHTFORGE_DATA_ROOTS")
    assert data_roots() == [REPO.resolve() / "sample_sales.csv",
                            REPO.resolve() / "demo_messy_sales.csv", upload_dir()]


def test_default_roots_allow_samples_and_uploads_only(monkeypatch, tmp_path):
    monkeypatch.delenv("INSIGHTFORGE_DATA_ROOTS")
    monkeypatch.setenv("UPLOAD_DIR", str(tmp_path))
    up = tmp_path / "sess" / "a.csv"
    up.parent.mkdir()
    up.write_bytes(CSV)
    assert _validate_file_path(str(REPO / "demo_messy_sales.csv"))[0]
    assert _validate_file_path(str(up))[0]
    # other files in the app folder are not readable by the tools
    assert data_quality_report(str(REPO / "requirements.txt")).startswith("SECURITY_ERROR")


def test_errors_show_file_name_not_server_path(tmp_path):
    missing = tmp_path / "secret_dir" / "gone.csv"
    for out in (analyze_csv(str(missing)), data_quality_report(str(missing))):
        assert "gone.csv" in out and "secret_dir" not in out and str(tmp_path) not in out


def test_tools_refuse_paths_outside_roots(tmp_path, monkeypatch):
    outside = tmp_path / "secret.csv"
    outside.write_bytes(CSV)
    monkeypatch.setenv("INSIGHTFORGE_DATA_ROOTS", str(REPO))
    ok, msg = _validate_file_path(str(outside))
    assert not ok and "outside the allowed data folders" in msg
    assert analyze_csv(str(outside)).startswith("SECURITY_ERROR")
    assert data_quality_report(str(outside)).startswith("SECURITY_ERROR")
    assert _validate_file_path(str(REPO / "sample_sales.csv")) == (True, "")


def test_symlink_out_of_root_is_refused(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    target = tmp_path / "target.csv"
    target.write_bytes(CSV)
    link = root / "link.csv"
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("symlinks not available")
    monkeypatch.setenv("INSIGHTFORGE_DATA_ROOTS", str(root))
    assert not _validate_file_path(str(link))[0]


def test_tsv_outside_roots_no_longer_bypasses_check(tmp_path, monkeypatch):
    p = tmp_path / "x.tsv"
    p.write_text("a\tb\n1\t2\n")
    monkeypatch.setenv("INSIGHTFORGE_DATA_ROOTS", str(REPO))
    assert data_quality_report(str(p)).startswith("SECURITY_ERROR")
