"""SOW -> Zoho Consultant Tracker: parsing both SOW templates and the
skip-if-already-filled rule."""
from datetime import date
from types import SimpleNamespace

import pymupdf

from app.models import FormType
from app.services import sow_extract, zoho_push

FULL_TIME_ROWS = [
    ("Start Date:", "01/12/2026"), ("End Date:", "30/11/2027"),
    ("Service Type:", "Fulltime Consultant"), ("Consultant Name:", "Arjun Mehta"),
    ("Reporting Manager:", "Karthik Raman"),
    ("Scope of Services:", "• Build and maintain Azure Data Factory pipelines."),
    ("", "• Migrate legacy SSIS packages to Microsoft Fabric."),
    ("", "• Develop Power BI reports and data models."),
    ("", "• Prepare technical documentation and status reports."),
    ("Project Schedule:", "9.00am to 6.00pm (Monday to Friday)"),
    ("Pricing and Rates: INR Per Month", "INR 1,20,000"), ("(inclusive of Taxes)", ""),
    ("Location:", "Work from Office"), ("Payment Terms:", "Monthly Basis"),
    ("Notice Period:", "Both parties can terminate the SoW by giving Thirty (30) days'"),
    ("", "notice (via email)."),
    ("• Taxes will be deducted as per the applicable standing government orders.", ""),
]

# .docx / OCR shape: each table cell on its own line.
ON_DEMAND_LINES = [
    "made as of 01-December-2026 by LevelShift", "Start Date:", "01-December-2026",
    "End Date:", "31-May-2027", "Service Type:", "On Demand (Named Resource: Priya Natarajan)",
    "Reporting Manager:", "Deepa Srinivasan", "Scope of Services:",
    "Business Central functional configuration support.",
    "Fit-gap analysis and requirement documentation.",
    "End-user training and post go-live support.",
    "Ad-hoc report and workflow setup as requested.",
    "Project Schedule: Not to exceed", "hours per month", "60",
    "Pricing and Rates: INR Per Hour", "(inclusive of Taxes)", "INR 1,500",
    "Location:", "Remote", "Notice Period:",
    "Both parties can terminate the SoW by giving Thirty (30) days' notice (via email).",
    "Taxes will be deducted as per the applicable standing government orders.",
]


def _pdf(rows) -> bytes:
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 60), "This document comprise a Statement of Work made as of "
                               "01-December-2026 by LevelShift located at Chennai")
    y = 100
    for label, value in rows:
        page.insert_text((72, y), label, fontsize=10)
        page.insert_text((260, y), value, fontsize=10)
        y += 16
    return doc.tobytes()


def test_full_time_pdf_table_rows():
    t = sow_extract.extract(_pdf(FULL_TIME_ROWS), "application/pdf", "sow.pdf")
    assert t.start_date == date(2026, 12, 1)
    assert t.end_date == date(2027, 11, 30)
    assert t.reporting_manager == "Karthik Raman"
    assert t.notice_days == 30
    assert (t.cost, t.cost_unit) == ("120000", "month")
    assert t.scopes == ["Build and maintain Azure Data Factory pipelines.",
                        "Migrate legacy SSIS packages to Microsoft Fabric.",
                        "Develop Power BI reports and data models.",
                        "Prepare technical documentation and status reports."]
    assert t.schedule == "9.00am to 6.00pm (Monday to Friday)"


def test_on_demand_cell_per_line():
    t = sow_extract.parse(ON_DEMAND_LINES)
    assert (t.start_date, t.end_date) == (date(2026, 12, 1), date(2027, 5, 31))
    assert t.reporting_manager == "Deepa Srinivasan"
    assert t.notice_days == 30
    assert (t.cost, t.cost_unit) == ("1500", "hour")
    assert len(t.scopes) == 4
    assert t.schedule == "Not to exceed 60 hours per month"


def test_on_demand_pdf_schedule_number_on_label_line():
    assert sow_extract.parse_schedule(["Not to exceed 60", "hours per month"]) == \
        "Not to exceed 60 hours per month"


def test_scopes_fit_three_255_char_fields():
    packed = sow_extract.pack_scopes(["a.", "b.", "c.", "d."])
    assert packed == ["a.", "b.", "c. d."]
    assert all(len(p) <= 255 for p in sow_extract.pack_scopes(["x" * 400]))


def test_sow_values_map_to_zoho_fields(monkeypatch):
    doc = SimpleNamespace(id=1, form_type=FormType.ONDEMAND, field_key="sow",
                          stored_filename="s.pdf", original_filename="s.pdf",
                          content_type="application/pdf")
    cand = SimpleNamespace(id=7, documents=[doc])
    data = _pdf(FULL_TIME_ROWS)

    class _F:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return data

    monkeypatch.setattr(zoho_push, "open", lambda *a, **k: _F(), raising=False)
    monkeypatch.setattr(zoho_push._zc, "log", lambda *a, **k: None)
    comps = {"Reporting_Manager": {"comptype": "Lookup", "Options": {
        "1": {"Id": "900", "Value": "Karthik Raman LS101"},
        "2": {"Id": "901", "Value": "Deepa Srinivasan LS102"}}}}
    monkeypatch.setattr(zoho_push, "_form_components", lambda token, form: comps)
    fields = {"Agreement_Start_Date", "agreement_end_date_initial", "Notice_Days",
              "Consultant_Cost", "Scope_of_work", "scope_of_work_2", "scope_of_work_3",
              "Reporting_Manager", "Work_timings"}
    values, info = zoho_push._sow_values(cand, "tok", "consultant_tracker", fields)
    assert values == {
        "Agreement_Start_Date": "01-Dec-2026", "agreement_end_date_initial": "30-Nov-2027",
        "Notice_Days": "30", "Consultant_Cost": "120000", "Reporting_Manager": "900",
        "Work_timings": "9.00am to 6.00pm (Monday to Friday)",
        "Scope_of_work": "Build and maintain Azure Data Factory pipelines.",
        "scope_of_work_2": "Migrate legacy SSIS packages to Microsoft Fabric.",
        "scope_of_work_3": "Develop Power BI reports and data models. "
                           "Prepare technical documentation and status reports.",
    }
    assert not info["notes"]


def test_fields_filled_in_zoho_are_skipped():
    payload, info = {}, {"written": [], "kept": [], "notes": []}
    current = {"Notice_Days": "45", "agreement_end_date_initial": "31-Mar-2027",
               "Consultant_Cost": "", "Reporting_Manager": {"ID": "5"}}
    zoho_push.merge_sow(payload, {"Notice_Days": "30", "agreement_end_date_initial": "x",
                                  "Consultant_Cost": "120000", "Reporting_Manager": "900",
                                  "Agreement_Start_Date": "01-Dec-2026"}, current, info)
    assert payload == {"Consultant_Cost": "120000", "Agreement_Start_Date": "01-Dec-2026"}
    assert sorted(info["kept"]) == ["Notice_Days", "Reporting_Manager",
                                    "agreement_end_date_initial"]


def test_unreadable_record_writes_no_sow_fields():
    payload, info = {}, {"written": [], "kept": [], "notes": []}
    zoho_push.merge_sow(payload, {"Notice_Days": "30"}, None, info)
    assert payload == {} and info["notes"]
