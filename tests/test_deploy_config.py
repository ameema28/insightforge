"""The container's Streamlit flags (dockerfile CMD) exist in the installed Streamlit."""

import re
from pathlib import Path

import pytest
from streamlit import config

DOCKERFILE = Path(__file__).parent.parent / "dockerfile"

EXPECTED = {
    "client.toolbarMode": "minimal",         # no app menu: no Deploy button, no theme picker
    "client.showErrorDetails": "none",       # no tracebacks shown to visitors
    "server.fileWatcherType": "none",
    "logger.hideWelcomeMessage": "true",     # no URL banner / public-IP lookup
    "server.headless": "true",
    "browser.gatherUsageStats": "false",
}


def _cmd_flags() -> dict[str, str]:
    cmd = next(line for line in DOCKERFILE.read_text().splitlines() if line.startswith("CMD"))
    return dict(re.findall(r"--([a-zA-Z]+\.[a-zA-Z]+)=([^\s\"]+)", cmd))


@pytest.mark.parametrize("option,value", EXPECTED.items())
def test_dockerfile_sets_flag(option, value):
    assert _cmd_flags().get(option) == value


def test_every_flag_is_a_known_streamlit_option():
    known = config._config_options_template  # same table `streamlit run` validates against
    unknown = [o for o in _cmd_flags() if o not in known]
    assert not unknown
