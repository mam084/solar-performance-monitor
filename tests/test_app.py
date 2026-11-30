"""Smoke test for the Streamlit app against the committed data in data/processed/.

Clicks through every site, date range, tour step and ticket filter and fails on any
exception the app raises. Read-only: it never approves, rejects or clears anything.
"""

from pathlib import Path

import pytest

pytest.importorskip("streamlit")
from streamlit.testing.v1 import AppTest  # noqa: E402

APP = Path(__file__).resolve().parents[1] / "streamlit_app.py"
PROCESSED = APP.parent / "data" / "processed"
SITES = sorted(int(p.name) for p in PROCESSED.glob("*") if (p / "meta.json").exists())

pytestmark = pytest.mark.skipif(not SITES, reason="no processed data to render")


def _ok(at: AppTest, where: str) -> None:
    assert not at.exception, f"{where}: {[e.value for e in at.exception]}"


@pytest.fixture(scope="module")
def app():
    at = AppTest.from_file(str(APP), default_timeout=180).run()
    _ok(at, "first load")
    return at


def test_every_site_and_range_renders(app):
    for sid in SITES:
        app.selectbox(key="site_pick").set_value(sid).run()
        _ok(app, f"site {sid}")
        for label in ("Last 3 months", "Last year", "Everything"):
            app.segmented_control(key="range_pick").set_value(label).run()
            _ok(app, f"site {sid}, {label}")


def test_tour_runs_start_to_finish(app):
    if not any(b.key == "offer_tour" for b in app.button):
        pytest.skip("tour site not built")
    app.button(key="offer_tour").click().run()
    for step in range(6):
        _ok(app, f"tour step {step + 1}")
        nxt = [b for b in app.button if b.key == f"tour_next_{step}"]
        if nxt:
            nxt[0].click().run()
    app.button(key="tour_end_5").click().run()
    _ok(app, "tour finish")


def test_ticket_queue_filters_render(app):
    for site in ("all", *SITES):
        app.selectbox(key="tk_site").set_value(site).run()
        for status in ("pending_review", "approved", "rejected", "historical", "all"):
            app.segmented_control(key="tk_status").set_value(status).run()
            _ok(app, f"tickets for {site}, {status}")
