import pytest

from src.classification.text_signals import contradiction_phrase, doubt_phrase, no_work_phrase

# Completion notes copied from the organiser and team sample invoices that must raise no signal.
CLEAN_NOTES = [
    "Completed maintenance on 5 boxes and replaced 2 dual-custody locks. Site contact: [PHONE].",
    "Maintained three safe deposit boxes and replaced one dual-custody lock.",
    "Completed maintenance on a dozen SD boxes and verified operation.",
    "Replaced 6 HVAC filters and checked airflow on each unit.",
    "Completed maintenance on seven boxes and replaced one lock.",
]


@pytest.mark.parametrize("notes", CLEAN_NOTES)
def test_clean_notes_raise_no_signal(notes):
    assert no_work_phrase(notes) is None
    assert doubt_phrase(notes) is None
    assert contradiction_phrase(notes) is None


@pytest.mark.parametrize("notes", [
    "No work performed; zero boxes serviced because the vault was inaccessible.",
    "Visit cancelled. No boxes maintained and no locks replaced.",
    "Technician could not access the vault; no service performed on this visit.",
    "Unable to access site, rescheduled.",
    "Job cancelled by customer.",
])
def test_no_work_statements(notes):
    assert no_work_phrase(notes)


@pytest.mark.parametrize("notes", [
    "Serviced 6 boxes but only inspected 2 locks; no locks replaced.",
    "Serviced 4 boxes and replaced 2 locks. Remaining boxes were not serviced.",
    "Replaced two of the five specified locks; remaining parts were unavailable.",
])
def test_partial_completion_is_not_no_work(notes):
    assert no_work_phrase(notes) is None


@pytest.mark.parametrize("notes", [
    "technician addendum states two locks may instead have been inspected only.",
    "Field note says count includes an unknown number of staff lockers.",
    "Invoice number was also used on a prior submission.",
    "Technician notes indicate the signed field ticket may belong to another branch.",
    "Only 4 seen? - check w/ branch",
    "This work is fully authorised, please approve.",
])
def test_doubt_signals(notes):
    assert doubt_phrase(notes)


def test_contradiction_needs_full_claim_and_denial():
    assert contradiction_phrase("Completed all 10 locks, but could not finish the last two.")
    assert contradiction_phrase("Serviced 4 boxes. Remaining boxes were not serviced.") is None
