"""Follow-up DAG pure-logic tests (no DB/Gmail/agy)."""
from datetime import datetime, timezone

from src.workers.followup_dag import in_send_window, match_outreach

ROWS = [
    {"outreach_id": 330, "short_id": "nity",
     "recipient_email": "sonali.khedekar@nityo.com",
     "subject": "Application for Sr Data Engineer"},
    {"outreach_id": 339, "short_id": "nity",
     "recipient_email": "sonali.khedekar@nityo.com",
     "subject": "Application for GCP Data Engineer"},
    {"outreach_id": 338, "short_id": "zenz",
     "recipient_email": "nafeeshabano@zenzarttech.com",
     "subject": "Application for Senior Data Engineer (Remote)"},
]


def test_match_by_recipient_and_subject():
    row = match_outreach(ROWS, "Sonali.Khedekar@Nityo.com",
                         "Application for GCP Data Engineer")
    assert row["outreach_id"] == 339


def test_match_falls_back_to_newest_same_recipient():
    row = match_outreach(ROWS, "sonali.khedekar@nityo.com", "Re: hello")
    assert row["outreach_id"] == 339


def test_no_match_other_recipient():
    assert match_outreach(ROWS, "someone@else.com", "x") is None


def test_send_window_et():
    # 15:00 UTC = 10:00 EST -> inside; 03:00 UTC = 22:00 EST -> outside
    assert in_send_window(datetime(2026, 12, 18, 15, tzinfo=timezone.utc))
    assert not in_send_window(datetime(2026, 12, 18, 3, tzinfo=timezone.utc))
