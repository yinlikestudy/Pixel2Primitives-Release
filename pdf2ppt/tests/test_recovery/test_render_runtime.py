from unittest.mock import patch

from pdf2pptx_harness.libreoffice import libreoffice_executable


def test_local_25_8_takes_precedence_over_path(monkeypatch, tmp_path):
    monkeypatch.delenv("PDF2PPTX_LIBREOFFICE", raising=False)
    monkeypatch.setattr("pdf2pptx_harness.libreoffice.__file__", str(tmp_path / "src/pkg/libreoffice.py"))
    local = tmp_path / ".local/libreoffice/opt/libreoffice25.8/program/soffice"
    local.parent.mkdir(parents=True)
    local.touch(mode=0o755)
    with patch("pdf2pptx_harness.libreoffice.shutil.which", return_value="other"):
        assert libreoffice_executable() == str(local)


def test_system_fallback(monkeypatch):
    monkeypatch.delenv("PDF2PPTX_LIBREOFFICE", raising=False)
    with patch("pathlib.Path.is_file", return_value=False), patch(
        "pdf2pptx_harness.libreoffice.shutil.which", side_effect=[None, "/bin/libreoffice"]
    ):
        assert libreoffice_executable() == "/bin/libreoffice"


def test_explicit_runtime_override(monkeypatch):
    monkeypatch.setenv('PDF2PPTX_LIBREOFFICE', '/custom/soffice')
    with patch('pdf2pptx_harness.libreoffice.shutil.which', return_value='/custom/soffice') as which:
        assert libreoffice_executable() == '/custom/soffice'
        which.assert_called_once_with('/custom/soffice')


def test_invalid_override_does_not_silently_use_system(monkeypatch):
    monkeypatch.setenv('PDF2PPTX_LIBREOFFICE', '/missing/soffice')
    with patch('pdf2pptx_harness.libreoffice.shutil.which', return_value=None) as which:
        assert libreoffice_executable() is None
        which.assert_called_once_with('/missing/soffice')
