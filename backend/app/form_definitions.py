"""
Declares which submitted field goes to which table/column.

- PROFILE_FIELDS      -> candidate_profiles (shared across all forms)
- CIF_FIELDS          -> cif_details        (one row per candidate)
- BGV_FIELDS          -> bgv_details        (one row per candidate)
- DOC_FIELDS          -> doc_collection_details
- EDUCATION_COLUMNS / EMPLOYMENT_COLUMNS / REFERENCE_COLUMNS
                      -> row tables (one row per entry the candidate adds)
- DECLARATION_FIELDS  -> declaration_details
- ONDEMAND_FIELDS     -> ondemand_details (On-Demand Consultants)
- <FORM>_FILE_FIELDS  -> documents table + file on disk
"""

PROFILE_FIELDS = [
    "full_name", "email", "contact_number", "alternate_number", "date_of_birth",
    "gender", "current_address", "permanent_address", "aadhaar_number", "pan_number",
    "highest_qualification", "university_name", "graduation_year",
    "bank_account_number", "bank_ifsc_code",
    "emergency_contact_name", "emergency_contact_number",
]

CIF_FIELDS = [
    "position_applied_for", "skills_technologies",
    "alternate_email", "blood_group", "linkedin_link", "marital_status",
    "any_backlogs", "source", "worked_in_levelshift_before",
    "levelshift_employee_id", "levelshift_experience_yrs",
    "total_experience_yrs", "relevant_skill_exp_yrs",
    "current_ctc_lpa", "expected_ctc_lpa", "additional_allowance",
    "variable_comp", "notice_period_days", "other_offers",
    "technical_certifications", "understanding_of_levelshift", "aspirations",
    "declaration_accepted", "declaration_place", "declaration_date",
    "hr_candidate_id", "hr_candidate_email",
]
CIF_FILE_FIELDS = ["profile_picture", "signature"]

EDUCATION_COLUMNS = ["qualification", "college_name", "specialization", "cgpa_percent",
                      "year_of_passing", "has_marksheet", "gaps"]
EDUCATION_SECTIONS = {"education_ug_pg": "UG_PG", "education_12th": "12TH", "education_10th": "10TH"}

EMPLOYMENT_COLUMNS = ["company_name", "position_held", "from_date", "to_date",
                       "currently_working", "reason_for_leaving", "offer_letter",
                       "relieving_letter_status", "experience_certificate", "gaps"]

REFERENCE_COLUMNS = ["employee_name", "email_id", "technology", "experience", "contact_number"]

# --- Background Verification -----------------------------------------------
# BGV asks what the CIF did NOT: who can verify each claim. Identity/contact
# details are pulled from CandidateProfile, never re-asked.
BGV_FIELDS = [
    "consent_bgv",
    "consent_criminal_check",
    "may_contact_current_employer",
    "name_as_per_records",
    "other_names_used",
    "passport_number",
    "passport_expiry",
    "driving_licence_number",
    "father_guardian_name",
    "uan_number",
    "has_gaps",
    "ever_convicted",
    "conviction_details",
    "pending_case",
    "pending_case_details",
    "ever_terminated",
    "termination_details",
    "disciplinary_action",
    "disciplinary_details",
    "has_bond_noncompete",
    "bond_details",
    "dual_employment",
    "dual_employment_details",
    "declaration_accepted",
    "declaration_place",
    "declaration_date",
]

BGV_FILE_FIELDS = [
    "signed_consent_form",
    "passport_copy_bgv",
    "form16_last_year",
    "form16_previous_year",
    "bank_statement_salary",
    "police_clearance_certificate",
    "bgv_signature",
]

# Repeating sections, one DB row per entry (same pattern as the CIF tables).
BGV_ADDRESS_COLUMNS = [
    "address_type",
    "full_address",
    "city",
    "state",
    "pin_code",
    "from_date",
    "to_date",
    "residence_type",
    "verifier_name",
    "verifier_contact",
    "nearest_police_station",
]

BGV_EDUCATION_COLUMNS = [
    "qualification",
    "institution",
    "university_board",
    "roll_number",
    "registration_number",
    "year_of_passing",
    "course_name",
    "field_of_study",
    "grade_percentage",
    "course_length",
    "study_mode",
    "verification_contact",
]

BGV_EMPLOYMENT_COLUMNS = [
    "company_name",
    "company_address",
    "last_working_city",
    "employee_id",
    "name_as_per_company_records",
    "designation_joining",
    "designation_leaving",
    "job_description",
    "from_date",
    "to_date",
    "employment_type",
    "payroll_company",
    "last_drawn_ctc",
    "manager_name",
    "manager_designation",
    "manager_email",
    "manager_phone",
    "hr_name",
    "hr_email",
    "hr_phone",
    "reason_for_leaving",
    "eligible_for_rehire",
    "may_contact_now",
]

BGV_REFERENCE_COLUMNS = [
    "name",
    "designation",
    "company",
    "relationship",
    "email",
    "phone",
    "years_known",
]

BGV_GAP_COLUMNS = [
    "gap_type",
    "from_date",
    "to_date",
    "duration",
    "reason",
]

# form key -> (model attr on Candidate, columns)
BGV_TABLE_SECTIONS = {
    "bgv_address_history": ("bgv_addresses", BGV_ADDRESS_COLUMNS),
    "bgv_education_checks": ("bgv_education", BGV_EDUCATION_COLUMNS),
    "bgv_employment_checks": ("bgv_employment", BGV_EMPLOYMENT_COLUMNS),
    "bgv_reference_checks": ("bgv_references", BGV_REFERENCE_COLUMNS),
    "bgv_gaps": ("bgv_gaps", BGV_GAP_COLUMNS),
}

DOC_FIELDS = []  # the Document Collection form is uploads only — no text fields

# --- Reference Check (after Document Collection, before BGV) ---------------
REF_CHECK_FIELDS = [
    "candidate_name", "reference_check_date", "position_applied_for",
    "ref1_name", "ref1_title", "ref1_email", "ref1_phone",
    "ref2_name", "ref2_title", "ref2_email", "ref2_phone",
    "message_to_hiring_team",
    "declaration_accepted",
]
REF_CHECK_OPTIONAL = {"message_to_hiring_team"}
REF_CHECK_FILE_FIELDS: list[str] = []   # no uploads (signature removed)

# --- Declaration (pending documents) ----------------------------------------
# The standalone Declaration form is retired: these five documents are now
# asked on the Document Collection form (see DOC_PENDING_DOCS). The answers
# still live in declaration_details, which the Declaration PDF and the Zoho
# "New Joiner Documents Track" push read. A "_pending" column is "Yes" when
# the candidate will submit it later, "No" when they uploaded it.
DECLARATION_DOCS = [
    ("semester_marksheets_pending", "Individual semester mark statements"),
    ("consolidated_provisional_pending", "Consolidated mark statement and Provisional certificate"),
    ("degree_certificate_pending", "Degree Certificate"),
    ("pan_card_pending", "PAN Card"),
    ("relieving_experience_pending", "Relieving Letter and Experience Letter"),
]
# Each ticked document carries its own expected submission date.
DECLARATION_EXPECTED_DATES = {key: key.replace("_pending", "_expected_date")
                              for key, _ in DECLARATION_DOCS}
DECLARATION_FIELDS = [
    "candidate_name",
    *[key for key, _ in DECLARATION_DOCS],
    *DECLARATION_EXPECTED_DATES.values(),
    "pending_semesters",
    "declaration_accepted", "declaration_date",
]
# Required only in context: pending_semesters and a document's expected date
# when that document is ticked; the ticks themselves are checked as "at least one".
DECLARATION_OPTIONAL = ({key for key, _ in DECLARATION_DOCS} | {"pending_semesters"}
                        | set(DECLARATION_EXPECTED_DATES.values()))
DECLARATION_FILE_FIELDS = ["declaration_signature"]

# --- On-Demand Candidate form (On-Demand Consultants only) ------------------
# The only form an On-Demand Consultant fills. Uploads reuse the Document
# Collection keys so the same document checks apply.
ONDEMAND_FIELDS = [
    "full_name", "email", "alternate_email", "contact_number", "alternate_number",
    "linkedin_link", "date_of_birth", "blood_group",
    "bank_account_name", "bank_name", "bank_account_number", "bank_ifsc_code",
    "bank_account_type", "bank_branch",
]
ONDEMAND_BLOOD_GROUPS = ("A+", "A-", "B+", "B-", "AB+", "AB-", "O+", "O-")
ONDEMAND_OPTIONAL = {"alternate_email", "alternate_number", "linkedin_link",
                     "bank_account_name", "bank_name", "bank_account_number",
                     "bank_ifsc_code", "bank_account_type", "bank_branch"}
ONDEMAND_ACCOUNT_TYPES = ("Savings", "Current")
# Consultant sub-type HR picks on the candidate page; it is shown on the
# Consultant form, decides its layout (CONSULTANT_LAYOUTS) and goes to Zoho.
CONSULTANT_TYPES = {
    "C2C_FULLTIME": "Corp to Corp (Full Time)",
    "C2C_ONDEMAND": "Corp to Corp (On Demand)",
    "FULLTIME": "Full Time Consultant",
    "ONDEMAND": "On Demand Consultant",
}
DEFAULT_CONSULTANT_TYPE = "ONDEMAND"
# Every upload any consultant type can have (storage, edit access, HR view).
ONDEMAND_FILE_FIELDS = ["aadhar_card", "pan_card", "passport_size_photo",
                        "resume", "sow", "nda", "msa", "approval_mail", "other_documents"]
ONDEMAND_OPTIONAL_FILES = {"pan_card", "resume", "sow", "nda", "msa", "approval_mail",
                           "other_documents"}

# Per consultant type: which uploads the form shows, which are mandatory,
# whether it has the Bank Details section (bank_required: every bank field
# mandatory, else optional) and the Blood Group field (mandatory when shown),
# and per-type upload labels. Types not listed use the default.
_OFFER_APPROVAL = {"approval_mail": "Offer Approval Mail"}
_DEFAULT_LAYOUT = {
    "docs": ["aadhar_card", "pan_card", "passport_size_photo",
             "resume", "sow", "nda", "msa", "approval_mail", "other_documents"],
    "required_docs": ["aadhar_card", "passport_size_photo"],
    "bank": True,
    "bank_required": False,
    "blood_group": False,
    "doc_labels": _OFFER_APPROVAL,
}
CONSULTANT_LAYOUTS = {
    "C2C_FULLTIME": {
        "docs": ["resume", "aadhar_card", "pan_card", "sow", "nda", "msa",
                 "passport_size_photo", "approval_mail", "other_documents"],
        "required_docs": ["resume", "aadhar_card", "passport_size_photo"],
        "bank": False,   # paid to the vendor company
        "bank_required": False,
        "blood_group": True,
        "doc_labels": {},
    },
    "C2C_ONDEMAND": {
        "docs": ["resume", "aadhar_card", "pan_card", "sow", "nda", "msa",
                 "passport_size_photo", "approval_mail", "other_documents"],
        "required_docs": ["resume", "aadhar_card", "passport_size_photo"],
        "bank": False,   # paid to the vendor company
        "bank_required": False,
        "blood_group": False,
        "doc_labels": {},
    },
    "FULLTIME": {
        "docs": ["resume", "aadhar_card", "pan_card", "passport_size_photo",
                 "sow", "msa", "nda", "approval_mail", "other_documents"],
        "required_docs": ["resume", "aadhar_card", "passport_size_photo"],
        "bank": True,
        "bank_required": True,   # paid directly: every bank field mandatory
        "blood_group": True,
        "doc_labels": _OFFER_APPROVAL,
    },
}
BANK_FIELDS = ["bank_account_name", "bank_name", "bank_account_number",
               "bank_ifsc_code", "bank_account_type", "bank_branch"]


def consultant_layout(consultant_type) -> dict:
    return CONSULTANT_LAYOUTS.get(consultant_type or DEFAULT_CONSULTANT_TYPE, _DEFAULT_LAYOUT)


def consultant_fields(layout: dict) -> list[str]:
    """ONDEMAND_FIELDS this layout's form shows."""
    return [f for f in ONDEMAND_FIELDS
            if (layout["bank"] or f not in BANK_FIELDS)
            and (layout["blood_group"] or f != "blood_group")]

# --- Document Collection: the real LevelShift form (40 uploads) -------------
# Two variants share the same fields; only which ones are mandatory differs.
#   EXPERIENCED -> "Experienced Candidate Document collection"
#   FRESHER     -> "Candidate Document collection - Fresher/trainee"
_EMPLOYMENT_BLOCKS = [("cc", "Current company")] + [
    (f"pc{i}", f"Previous company {i}") for i in (1, 2, 3, 4)
]
_EMPLOYMENT_DOCS = ["offer_letter", "role_change_letter", "experience_letter",
                     "relieving_letter", "pay_slips"]

DOC_FILE_FIELDS = (
    [f"{prefix}_{doc}" for prefix, _ in _EMPLOYMENT_BLOCKS for doc in _EMPLOYMENT_DOCS]
    + ["marksheet_10", "marksheet_12_diploma"]
    + ["semester_marksheets", "ug_consolidated_marksheet", "ug_certificate"]
    + ["pg_consolidated_marksheet", "pg_certificate"]
    + ["other_edu_marksheet", "other_edu_certificate"]
    + ["additional_certifications"]
    + ["passport_size_photo", "pan_card", "aadhar_card", "passport_copy",
        "address_proof", "id_proof"]
)

# Mandatory: proof of identity only. Everything else on the form — education
# marksheets, employment evidence, address and passport copies — is collected
# but not enforced, so a missing certificate can't block the whole submission.
# The two variants are kept separate so either can be tightened on its own.
# PAN is not here: it is one of the pending documents below, so "No, I'll
# submit it by <date>" is a valid answer.
_DOC_REQUIRED_COMMON = [
    "passport_size_photo", "aadhar_card",
]
DOC_REQUIRED_BY_TYPE = {
    "EXPERIENCED": list(_DOC_REQUIRED_COMMON),
    "FRESHER": list(_DOC_REQUIRED_COMMON),
}

# The documents a joiner often does not have yet. For each, the Document
# Collection form asks "Do you have it now?": Yes -> upload (any one of
# `uploads`); No -> the expected date (and, for semesters, which ones), which
# becomes the Declaration. `variants`: which doc_variant gets the question.
DOC_PENDING_DOCS = [
    {"key": "semester_marksheets_pending", "label": "Individual semester mark statements",
     "uploads": ["semester_marksheets"], "variants": ("EXPERIENCED", "FRESHER")},
    {"key": "consolidated_provisional_pending",
     "label": "Consolidated mark statement & Provisional certificate",
     "uploads": ["ug_consolidated_marksheet"], "variants": ("EXPERIENCED", "FRESHER")},
    {"key": "degree_certificate_pending", "label": "Degree Certificate",
     "uploads": ["ug_certificate"], "variants": ("EXPERIENCED", "FRESHER")},
    {"key": "pan_card_pending", "label": "PAN Card",
     "uploads": ["pan_card"], "variants": ("EXPERIENCED", "FRESHER")},
    {"key": "relieving_experience_pending", "label": "Relieving Letter & Experience Letter",
     "uploads": ["cc_relieving_letter", "cc_experience_letter"], "variants": ("EXPERIENCED", "FRESHER")},
]
for _d in DOC_PENDING_DOCS:
    # Form input: "have_pan_card" = Yes (uploaded now) / No (submit later).
    _d["have"] = "have_" + _d["key"].removesuffix("_pending")
    _d["date"] = _d["key"].replace("_pending", "_expected_date")
# declaration_details columns the Document Collection form now fills.
DOC_PENDING_FIELDS = [
    *[d["key"] for d in DOC_PENDING_DOCS],
    *[d["key"].replace("_pending", "_expected_date") for d in DOC_PENDING_DOCS],
    "pending_semesters", "declaration_accepted",
]


def doc_pending_docs(variant: str) -> list[dict]:
    return [d for d in DOC_PENDING_DOCS if variant in d["variants"]]
