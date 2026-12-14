import enum

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Enum,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    event,
    func,
)
from sqlalchemy.orm import relationship

from app.database import Base


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------

class CandidateType(str, enum.Enum):
    """Which Document Collection variant applies to this candidate."""
    EXPERIENCED = "EXPERIENCED"
    FRESHER = "FRESHER"
    ONDEMAND = "ONDEMAND"    # On-Demand Consultant: one form, no BGV / documents flow


# Consultant sub-types (form_definitions.CONSULTANT_TYPES) that fill the CIF
# and Document Collection before their Consultant form.
CIF_CONSULTANT_TYPES = {"FULLTIME"}


class CandidateStage(str, enum.Enum):
    INVITED = "INVITED"                    # credentials sent, CIF pending
    CIF_SUBMITTED = "CIF_SUBMITTED"        # candidate filled CIF, awaiting HR review
    APPROVED_FOR_BGV = "APPROVED_FOR_BGV"  # HR approved after final interview -> BGV + Doc forms unlocked
    REJECTED = "REJECTED"                  # HR rejected at any gate - terminal
    ONBOARDING_COMPLETE = "ONBOARDING_COMPLETE"  # HR marked BGV + Doc review complete


class FormType(str, enum.Enum):
    CIF = "CIF"
    BGV = "BGV"                             # Background Verification Form
    DOCUMENT_COLLECTION = "DOCUMENT_COLLECTION"
    REFERENCE_CHECK = "REFERENCE_CHECK"     # after Document Collection, before BGV
    # Retired, like EXPERIENCE_DECLARATION: its questions moved into Document
    # Collection (answers still in declaration_details). Kept for existing rows
    # and the Postgres enum.
    DECLARATION = "DECLARATION"
    # Retired: no longer created or shown. Kept because existing rows and the
    # Postgres enum still carry it.
    EXPERIENCE_DECLARATION = "EXPERIENCE_DECLARATION"
    ONDEMAND = "ONDEMAND"                 # On-Demand Candidate form (On-Demand Consultants only)


class FormStatus(str, enum.Enum):
    LOCKED = "LOCKED"          # not yet assigned to candidate
    PENDING = "PENDING"        # assigned, candidate has not submitted
    SUBMITTED = "SUBMITTED"    # candidate submitted, awaiting HR review
    UNDER_REVIEW = "UNDER_REVIEW"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"


class StaffRole(str, enum.Enum):
    """Staff hierarchy. Stored as a plain VARCHAR (not a Postgres enum) so
    init_db's column sync can add it to an existing table."""
    MASTER_ADMIN = "MASTER_ADMIN"  # developer account, seeded from .env only: everything below,
                                   # plus create/manage Super Admins and read every staff password
    SUPER_ADMIN = "SUPER_ADMIN"   # the seeded account: manages everyone, sees everything,
                                  # and creates/manages Admins
    ADMIN = "ADMIN"               # created by a Super Admin: every Super Admin feature over
                                  # Managers, HR Executives and candidates, but not over admins
    MANAGER = "MANAGER"           # leads a team of HR executives; sees the team's candidates
    HR = "HR"                     # invites and reviews their own candidates


# ---------------------------------------------------------------------------
# HR users
# ---------------------------------------------------------------------------

class HRUser(Base):
    """Every staff login: Super Admin, Manager and HR Executive share this
    table (and the same auth code); `role` says which, and `manager_id` puts
    an HR Executive under exactly one Manager."""
    __tablename__ = "hr_users"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(150), nullable=False)
    email = Column(String(255), unique=True, nullable=False, index=True)
    # Company employee ID. Required on new accounts; NULL for accounts
    # created before the field existed.
    employee_id = Column(String(50), unique=True, nullable=True, index=True)
    # The staff user's own Zoho connection (app/services/zoho_oauth.py).
    # Pushes run on this token, and the employee record id fills the
    # Pushed By / Assigned_HR lookup. NULL refresh token = not connected.
    zoho_refresh_token_enc = Column(Text, nullable=True)
    zoho_email = Column(String(255), nullable=True)
    zoho_employee_record_id = Column(String(50), nullable=True)   # P_Employee record id
    zoho_employee_id = Column(String(50), nullable=True)          # visible Employee ID
    zoho_connected_at = Column(DateTime(timezone=True), nullable=True)
    # Nonce of the Connect Zoho attempt in flight; the callback must match it.
    zoho_oauth_nonce = Column(String(64), nullable=True)
    password_hash = Column(String(255), nullable=False)
    is_active = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    role = Column(String(20), nullable=False, default=StaffRole.HR.value)
    # HR Executives only: the Manager whose team they belong to. NULL for
    # Managers and the Super Admin — and for HRs created before teams existed,
    # who are then visible only to the Super Admin until moved under a Manager.
    manager_id = Column(Integer, ForeignKey("hr_users.id"), nullable=True)
    created_by_id = Column(Integer, ForeignKey("hr_users.id"), nullable=True)
    # System-generated first password, kept encrypted (same scheme as the
    # candidate password) until the user replaces it on first login.
    temp_password_enc = Column(Text, nullable=True)
    must_reset_password = Column(Boolean, default=False, nullable=False)
    # The password currently in force, encrypted with the same key as the
    # candidate passwords, so the Master Admin can look it up. Written on
    # every create, reset and self-service change; NULL for accounts whose
    # password was last set before this column existed.
    password_enc = Column(Text, nullable=True)

    manager = relationship("HRUser", remote_side=[id], foreign_keys=[manager_id],
                           post_update=True)

    @property
    def role_enum(self) -> "StaffRole":
        return StaffRole(self.role or StaffRole.HR.value)


class StaffAuditLog(Base):
    """Who did what to the staff hierarchy and to candidate ownership: create,
    deactivate, delete, reset password, move HR, assign candidate. Actor and
    target names are stored as text as well as by id so the trail survives
    the row being deleted later."""
    __tablename__ = "staff_audit_log"

    id = Column(Integer, primary_key=True, index=True)
    actor_id = Column(Integer, nullable=True)
    actor_name = Column(String(150), nullable=True)
    actor_role = Column(String(20), nullable=True)
    action = Column(String(40), nullable=False)
    target_type = Column(String(20), nullable=False)   # STAFF | CANDIDATE
    target_id = Column(Integer, nullable=True)
    target_name = Column(String(150), nullable=True)
    detail = Column(Text, nullable=True)
    # Which Manager's team the action belongs to, so a Manager's audit page
    # can be filtered without joins. NULL for actions outside any team.
    team_manager_id = Column(Integer, nullable=True, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)


class AgentControl(Base):
    """Pause switch for one AI agent (app/agent_control). One row per agent
    that has ever been paused; no row means running. Only the Master Admin
    changes it, or the rate limit when it trips; every change also goes to
    staff_audit_log (target_type AGENT)."""
    __tablename__ = "agent_controls"

    agent_id = Column(String(40), primary_key=True)
    paused = Column(Boolean, nullable=False, default=False)
    reason = Column(String(300), nullable=True)
    changed_by = Column(String(150), nullable=True)   # name, or "System (rate limit)"
    changed_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


# ---------------------------------------------------------------------------
# Candidates
# ---------------------------------------------------------------------------

class Candidate(Base):
    __tablename__ = "candidates"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(150), nullable=False)
    email = Column(String(255), unique=True, nullable=False, index=True)
    password_hash = Column(String(255), nullable=False)
    # The candidate's permanent password, encrypted with a key derived from
    # JWT_SECRET_KEY (see security.encrypt_password) so HR can view it at any
    # time without the DB ever holding it in plaintext.
    temp_password_enc = Column(Text, nullable=True)
    must_reset_password = Column(Boolean, default=False, nullable=False)

    # One-click invite link. The token authenticates this candidate on its own,
    # so treat it as a credential: it is revocable (regenerate) and expires.
    invite_token = Column(String(64), unique=True, index=True, nullable=True)
    invite_token_expires_at = Column(DateTime(timezone=True), nullable=True)
    # The Declaration link's own secret and expiry, set the first time either
    # link is renewed, so renewing one never retires the other. Until then the
    # Declaration link rode on the invite token. Unused since the Declaration
    # moved into Document Collection; kept for existing rows.
    declaration_link_secret = Column(String(255), nullable=True)
    declaration_link_expires_at = Column(DateTime(timezone=True), nullable=True)
    # Same, for the relieving / experience letter Declaration.
    exp_declaration_link_secret = Column(String(255), nullable=True)
    exp_declaration_link_expires_at = Column(DateTime(timezone=True), nullable=True)

    stage = Column(Enum(CandidateStage), default=CandidateStage.INVITED, nullable=False)
    candidate_type = Column(Enum(CandidateType), default=CandidateType.EXPERIENCED, nullable=False)
    rejection_reason = Column(Text, nullable=True)

    # Who invited the candidate (never changes) vs who owns them now (moves
    # on reassignment). Visibility is decided by the owner.
    created_by_hr_id = Column(Integer, ForeignKey("hr_users.id"), nullable=True)
    assigned_hr_id = Column(Integer, ForeignKey("hr_users.id"), nullable=True, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
    # Stamped by the stage listener at the bottom of this file, for the
    # Master Admin dashboard. NULL on candidates that got there before the
    # columns existed (the dashboard falls back to updated_at).
    completed_at = Column(DateTime(timezone=True), nullable=True)
    rejected_at = Column(DateTime(timezone=True), nullable=True)

    # Zoho People sync (HR portal "Publish to Zoho People" button; see
    # app/services/zoho_push.py). record_id is set on first successful push —
    # every push after that updates the same record instead of inserting a
    # second one. status is DRAFT (first push, isDraft=true) or SYNCED (a
    # later push updated it) — Zoho's own draft flag is not tracked here, so
    # a DRAFT record still needs reviewing in Zoho itself.
    zoho_record_id = Column(String(50), nullable=True)
    zoho_status = Column(String(20), nullable=True)
    zoho_synced_at = Column(DateTime(timezone=True), nullable=True)
    zoho_last_error = Column(Text, nullable=True)
    # Same four, for the separate push to Zoho's "Candidate" form (the
    # "Publish to Zoho Candidate Form" button) — its own record, own state.
    zoho_cand_record_id = Column(String(50), nullable=True)
    zoho_cand_status = Column(String(20), nullable=True)
    zoho_cand_synced_at = Column(DateTime(timezone=True), nullable=True)
    zoho_cand_last_error = Column(Text, nullable=True)
    # Same four, for the Reference Check PDF upload into Zoho's "Documents
    # Collection - Trainee" form (the "Publish Referee Check" button).
    zoho_ref_record_id = Column(String(50), nullable=True)
    zoho_ref_status = Column(String(20), nullable=True)
    zoho_ref_synced_at = Column(DateTime(timezone=True), nullable=True)
    zoho_ref_last_error = Column(Text, nullable=True)
    # Same four, for the Declaration push into Zoho's "New Joiner Documents
    # Track" form (written by the "Publish Documents" push).
    zoho_decl_record_id = Column(String(50), nullable=True)
    zoho_decl_status = Column(String(20), nullable=True)
    zoho_decl_synced_at = Column(DateTime(timezone=True), nullable=True)
    zoho_decl_last_error = Column(Text, nullable=True)
    # Consultant sub-type (form_definitions.CONSULTANT_TYPES); NULL = ONDEMAND.
    consultant_type = Column(String(20), nullable=True)
    zoho_od_record_id = Column(String(50), nullable=True)
    zoho_od_status = Column(String(20), nullable=True)
    zoho_od_synced_at = Column(DateTime(timezone=True), nullable=True)
    zoho_od_last_error = Column(Text, nullable=True)
    # Full Time / Corp to Corp (Full Time) consultants: the Pre-Induction
    # record created first (record id, and its PRECND... Pre-Induction ID),
    # which the Consultant Tracker push then links through pre_induction_id.
    zoho_od_pre_record_id = Column(String(50), nullable=True)
    zoho_od_pre_induction_id = Column(String(50), nullable=True)
    # Same four, for the Document Collection uploads into Zoho's "Documents
    # Collection" (Experienced) or "Documents Collection - Trainee" (Fresher)
    # form; zoho_doc_form records which one the record id belongs to.
    zoho_doc_record_id = Column(String(50), nullable=True)
    # JSON {zoho_field: file signature} already uploaded to that record, so a
    # re-sync sends only new or replaced files.
    zoho_doc_sent = Column(Text, nullable=True)
    zoho_doc_form = Column(String(100), nullable=True)
    zoho_doc_status = Column(String(20), nullable=True)
    zoho_doc_synced_at = Column(DateTime(timezone=True), nullable=True)
    zoho_doc_last_error = Column(Text, nullable=True)

    profile = relationship("CandidateProfile", uselist=False, back_populates="candidate", cascade="all, delete-orphan")
    submissions = relationship("FormSubmission", back_populates="candidate", cascade="all, delete-orphan")
    documents = relationship("Document", back_populates="candidate", cascade="all, delete-orphan")
    cif_details = relationship("CIFDetails", uselist=False, cascade="all, delete-orphan")
    bgv_details = relationship("BGVDetails", uselist=False, cascade="all, delete-orphan")
    doc_details = relationship("DocCollectionDetails", uselist=False, cascade="all, delete-orphan")
    ref_check_details = relationship("ReferenceCheckDetails", uselist=False, cascade="all, delete-orphan")
    declaration_details = relationship("DeclarationDetails", uselist=False, cascade="all, delete-orphan")
    exp_declaration_details = relationship("ExperienceDeclarationDetails", uselist=False,
                                           cascade="all, delete-orphan")
    ondemand_details = relationship("OnDemandDetails", uselist=False, cascade="all, delete-orphan")
    referee_feedback = relationship("RefereeFeedback", cascade="all, delete-orphan")
    education = relationship("EducationDetail", cascade="all, delete-orphan")
    employment = relationship("EmploymentDetail", cascade="all, delete-orphan")
    references = relationship("ReferenceDetail", cascade="all, delete-orphan")
    bgv_addresses = relationship("BGVAddressHistory", cascade="all, delete-orphan")
    bgv_education = relationship("BGVEducationCheck", cascade="all, delete-orphan")
    bgv_employment = relationship("BGVEmploymentCheck", cascade="all, delete-orphan")
    bgv_references = relationship("BGVReferenceCheck", cascade="all, delete-orphan")
    bgv_gaps = relationship("BGVGap", cascade="all, delete-orphan")

    # The Reference Check is a Fresher / Trainee form only; experienced
    # candidates go straight from Document Collection to BGV.
    @property
    def uses_reference_check(self) -> bool:
        return self.candidate_type == CandidateType.FRESHER

    # Full Time Consultants run CIF -> Document Collection -> Consultant form;
    # every other consultant type fills only the Consultant form. The CIF row
    # is created when HR picks Full Time (hr.set_consultant_type), so Full
    # Time consultants from before this flow, with no CIF, keep the old one.
    @property
    def consultant_with_cif(self) -> bool:
        return (self.candidate_type == CandidateType.ONDEMAND
                and self.consultant_type in CIF_CONSULTANT_TYPES
                and any(s.form_type == FormType.CIF for s in self.submissions))

    @property
    def fills_cif(self) -> bool:
        return self.candidate_type != CandidateType.ONDEMAND or self.consultant_with_cif

    # Which Document Collection variant applies (required uploads, Zoho form).
    # Full Time Consultants use the experienced one.
    @property
    def doc_variant(self) -> str:
        return "FRESHER" if self.candidate_type == CandidateType.FRESHER else "EXPERIENCED"

    @property
    def visible_submissions(self) -> list:
        return [s for s in self.submissions
                if s.form_type not in (FormType.EXPERIENCE_DECLARATION, FormType.DECLARATION)
                and (self.uses_reference_check or s.form_type != FormType.REFERENCE_CHECK)
                and (self.fills_cif or s.form_type not in (FormType.CIF,
                                                           FormType.DOCUMENT_COLLECTION))]


class CandidateProfile(Base):
    """
    Common fields captured once on the CIF form and auto-mapped into every
    later form (BGV, Document Collection, ...). HR can edit/delete any value.
    """
    __tablename__ = "candidate_profiles"

    id = Column(Integer, primary_key=True, index=True)
    candidate_id = Column(Integer, ForeignKey("candidates.id"), unique=True, nullable=False)

    full_name = Column(String(150))
    email = Column(String(255))
    contact_number = Column(String(20))
    alternate_number = Column(String(20))
    date_of_birth = Column(String(20))
    gender = Column(String(20))
    current_address = Column(Text)
    permanent_address = Column(Text)

    aadhaar_number = Column(String(20))
    pan_number = Column(String(20))

    highest_qualification = Column(String(150))
    university_name = Column(String(150))
    graduation_year = Column(String(10))

    bank_account_number = Column(String(30))
    bank_ifsc_code = Column(String(20))

    emergency_contact_name = Column(String(150))
    emergency_contact_number = Column(String(20))

    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    candidate = relationship("Candidate", back_populates="profile")


class FormSubmission(Base):
    """Tracks lifecycle status of each form. Actual answers live in the
    relational detail tables below (cif_details, bgv_details, ...)."""
    __tablename__ = "form_submissions"

    id = Column(Integer, primary_key=True, index=True)
    candidate_id = Column(Integer, ForeignKey("candidates.id"), nullable=False)
    form_type = Column(Enum(FormType), nullable=False)
    status = Column(Enum(FormStatus), default=FormStatus.LOCKED, nullable=False)

    # When the form last opened for the candidate (status became PENDING),
    # stamped by the status listener at the bottom of this file. NULL on rows
    # sent before the column existed.
    sent_at = Column(DateTime(timezone=True), nullable=True)
    submitted_at = Column(DateTime(timezone=True), nullable=True)
    reviewed_at = Column(DateTime(timezone=True), nullable=True)
    reviewed_by_hr_id = Column(Integer, ForeignKey("hr_users.id"), nullable=True)
    review_notes = Column(Text, nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now())

    candidate = relationship("Candidate", back_populates="submissions")


# ---------------------------------------------------------------------------
# Form answer tables (one column per field — no JSON)
# ---------------------------------------------------------------------------

class CIFDetails(Base):
    """CIF fields that are not shared profile fields. One row per candidate."""
    __tablename__ = "cif_details"

    id = Column(Integer, primary_key=True, index=True)
    candidate_id = Column(Integer, ForeignKey("candidates.id"), unique=True, nullable=False)

    # Position Details
    position_applied_for = Column(String(150))
    skills_technologies = Column(Text)
    # Candidate Details
    alternate_email = Column(String(255))
    blood_group = Column(String(10))
    linkedin_link = Column(Text)
    marital_status = Column(String(20))
    any_backlogs = Column(String(10))
    source = Column(String(50))
    worked_in_levelshift_before = Column(String(10))
    # Only asked when worked_in_levelshift_before is "Yes".
    levelshift_employee_id = Column(String(50))
    levelshift_experience_yrs = Column(String(10))
    total_experience_yrs = Column(String(10))
    relevant_skill_exp_yrs = Column(String(10))
    current_ctc_lpa = Column(String(30))
    expected_ctc_lpa = Column(String(30))
    additional_allowance = Column(String(30))
    variable_comp = Column(String(30))
    notice_period_days = Column(String(10))
    other_offers = Column(String(10))
    # Certifications / describe
    technical_certifications = Column(Text)
    understanding_of_levelshift = Column(Text)
    aspirations = Column(Text)
    # Declaration
    declaration_accepted = Column(String(10))
    declaration_place = Column(String(100))
    declaration_date = Column(String(20))
    # HR Team Purpose
    hr_candidate_id = Column(String(50))
    hr_candidate_email = Column(String(255))


class EducationDetail(Base):
    """One row per education entry; section = UG_PG | 12TH | 10TH."""
    __tablename__ = "education_details"

    id = Column(Integer, primary_key=True, index=True)
    candidate_id = Column(Integer, ForeignKey("candidates.id"), nullable=False)
    section = Column(String(10), nullable=False)
    qualification = Column(String(150))
    # Split out of the old single "Course Name / Specialization and College"
    # column; course_college is kept only so migrate_split_course_college.py
    # can read what was there before.
    college_name = Column(String(255))
    specialization = Column(String(255))
    course_college = Column(String(255))
    cgpa_percent = Column(String(20))
    year_of_passing = Column(String(10))
    has_marksheet = Column(String(10))
    gaps = Column(String(255))


class EmploymentDetail(Base):
    __tablename__ = "employment_details"

    id = Column(Integer, primary_key=True, index=True)
    candidate_id = Column(Integer, ForeignKey("candidates.id"), nullable=False)
    company_name = Column(String(150))
    position_held = Column(String(150))
    from_date = Column(String(20))
    to_date = Column(String(20))
    currently_working = Column(String(10))
    reason_for_leaving = Column(String(255))
    offer_letter = Column(String(10))
    relieving_letter_status = Column(String(10))
    experience_certificate = Column(String(10))
    gaps = Column(String(255))


class ReferenceDetail(Base):
    __tablename__ = "reference_details"

    id = Column(Integer, primary_key=True, index=True)
    candidate_id = Column(Integer, ForeignKey("candidates.id"), nullable=False)
    employee_name = Column(String(150))
    email_id = Column(String(255))
    technology = Column(String(150))
    experience = Column(String(20))
    contact_number = Column(String(20))


class BGVDetails(Base):
    """Background Verification answers. One row per candidate.
    Identity/contact details are NOT duplicated here — they live on
    CandidateProfile and are shown to the candidate read-only."""
    __tablename__ = "bgv_details"

    id = Column(Integer, primary_key=True, index=True)
    candidate_id = Column(Integer, ForeignKey("candidates.id"), unique=True, nullable=False)

    consent_bgv = Column(String(255))
    consent_criminal_check = Column(String(255))
    may_contact_current_employer = Column(String(255))
    name_as_per_records = Column(String(255))
    other_names_used = Column(Text)
    passport_number = Column(String(255))
    passport_expiry = Column(String(255))
    driving_licence_number = Column(String(255))
    father_guardian_name = Column(String(255))
    uan_number = Column(String(255))
    has_gaps = Column(String(255))
    ever_convicted = Column(String(255))
    conviction_details = Column(Text)
    pending_case = Column(String(255))
    pending_case_details = Column(Text)
    ever_terminated = Column(String(255))
    termination_details = Column(Text)
    disciplinary_action = Column(String(255))
    disciplinary_details = Column(Text)
    has_bond_noncompete = Column(String(255))
    bond_details = Column(Text)
    dual_employment = Column(String(255))
    dual_employment_details = Column(Text)
    declaration_accepted = Column(String(255))
    declaration_place = Column(String(255))
    declaration_date = Column(String(255))


class DocCollectionDetails(Base):
    """Document Collection form answers. One row per candidate."""
    __tablename__ = "doc_collection_details"

    id = Column(Integer, primary_key=True, index=True)
    candidate_id = Column(Integer, ForeignKey("candidates.id"), unique=True, nullable=False)
    # The form is uploads-only (DOC_FIELDS is empty); no text columns yet.


class ReferenceCheckDetails(Base):
    """Reference Check form answers: two references. One row per candidate."""
    __tablename__ = "reference_check_details"

    id = Column(Integer, primary_key=True, index=True)
    candidate_id = Column(Integer, ForeignKey("candidates.id"), unique=True, nullable=False)

    candidate_name = Column(String(150))
    reference_check_date = Column(String(20))
    position_applied_for = Column(String(150))
    ref1_name = Column(String(150))
    ref1_title = Column(String(150))
    ref1_email = Column(String(255))
    ref1_phone = Column(String(20))
    ref2_name = Column(String(150))
    ref2_title = Column(String(150))
    ref2_email = Column(String(255))
    ref2_phone = Column(String(20))
    message_to_hiring_team = Column(Text)
    declaration_accepted = Column(String(10))


class DeclarationDetails(Base):
    """Declaration Form for the submission of educational documents: which
    documents the candidate still owes, and the expected date for each. One row per candidate; Experienced and Fresher alike."""
    __tablename__ = "declaration_details"

    id = Column(Integer, primary_key=True, index=True)
    candidate_id = Column(Integer, ForeignKey("candidates.id"), unique=True, nullable=False)

    candidate_name = Column(String(150))
    submission_within_days = Column(String(10))   # retired: replaced by per-document dates
    # "Yes" when the document is still to be submitted, blank otherwise.
    semester_marksheets_pending = Column(String(10))
    pending_semesters = Column(String(255))
    consolidated_provisional_pending = Column(String(10))
    degree_certificate_pending = Column(String(10))
    pan_card_pending = Column(String(10))
    relieving_experience_pending = Column(String(10))
    # Expected submission date (DD/MM/YYYY) for each ticked document.
    semester_marksheets_expected_date = Column(String(20))
    consolidated_provisional_expected_date = Column(String(20))
    degree_certificate_expected_date = Column(String(20))
    pan_card_expected_date = Column(String(20))
    relieving_experience_expected_date = Column(String(20))
    declaration_accepted = Column(String(10))
    declaration_date = Column(String(20))


class ExperienceDeclarationDetails(Base):
    """Declaration Form for the submission of pending documents: the relieving
    and experience letters an Experienced hire will produce within 45 days of
    joining. One row per candidate."""
    __tablename__ = "experience_declaration_details"

    id = Column(Integer, primary_key=True, index=True)
    candidate_id = Column(Integer, ForeignKey("candidates.id"), unique=True, nullable=False)

    candidate_name = Column(String(150))
    submission_within_days = Column(String(10))
    relieving_experience_pending = Column(String(10))   # "Yes" when still owed
    declaration_accepted = Column(String(10))
    declaration_date = Column(String(20))


class OnDemandDetails(Base):
    """On-Demand Candidate form: contact, LinkedIn and bank details of an
    On-Demand Consultant. Aadhaar, PAN and photo are Document rows."""
    __tablename__ = "ondemand_details"

    id = Column(Integer, primary_key=True, index=True)
    candidate_id = Column(Integer, ForeignKey("candidates.id"), unique=True, nullable=False)

    full_name = Column(String(150))
    email = Column(String(255))
    alternate_email = Column(String(255))
    contact_number = Column(String(20))
    alternate_number = Column(String(20))
    linkedin_link = Column(String(500))
    date_of_birth = Column(String(20))
    blood_group = Column(String(10))          # Full Time / C2C Full Time only
    bank_account_name = Column(String(150))
    bank_name = Column(String(150))
    bank_account_number = Column(String(30))
    bank_ifsc_code = Column(String(20))
    bank_account_type = Column(String(20))   # Savings | Current
    bank_branch = Column(String(150))


class RefereeFeedback(Base):
    """Answers a reference gives on the public referee form. One row per
    (candidate, reference 1 or 2); the link is signed, see app/referee_links.py."""
    __tablename__ = "referee_feedback"
    __table_args__ = (UniqueConstraint("candidate_id", "ref_index", name="uq_referee_feedback_ref"),)

    id = Column(Integer, primary_key=True, index=True)
    candidate_id = Column(Integer, ForeignKey("candidates.id"), nullable=False, index=True)
    ref_index = Column(Integer, nullable=False)   # 1 or 2

    referee_name = Column(String(150))
    referee_email = Column(String(255))
    relationship_with_candidate = Column(Text)
    candidate_strengths = Column(Text)
    candidate_development_areas = Column(Text)
    rating_reliability = Column(Integer)
    rating_punctuality = Column(Integer)
    rating_attendance = Column(Integer)
    rating_professionalism = Column(Integer)
    additional_comments = Column(Text)
    submitted_at = Column(DateTime(timezone=True), server_default=func.now())


class Document(Base):
    """Any uploaded file: Aadhaar/PAN scan, mark sheets, resume, photos, etc."""
    __tablename__ = "documents"

    id = Column(Integer, primary_key=True, index=True)
    candidate_id = Column(Integer, ForeignKey("candidates.id"), nullable=False)
    form_type = Column(Enum(FormType), nullable=False)
    field_key = Column(String(100), nullable=False)   # e.g. "aadhaar_file", "marksheet_10"
    original_filename = Column(String(255), nullable=False)
    stored_filename = Column(String(255), nullable=False)
    content_type = Column(String(100), nullable=True)
    uploaded_at = Column(DateTime(timezone=True), server_default=func.now())

    # What the document-validation agent made of the file (see
    # app/agents/doc_validator.py). Null on rows from before the check existed
    # and on fields the agent does not cover.
    ai_status = Column(String(20), nullable=True)      # MATCH | MISMATCH | UNCERTAIN | UNVERIFIED
    ai_doc_type = Column(String(40), nullable=True)    # e.g. "PAN", "MARKSHEET_10"
    ai_confidence = Column(Integer, nullable=True)     # 0-100
    ai_id_match = Column(Boolean, nullable=True)       # number on the card vs. the profile
    ai_note = Column(Text, nullable=True)              # the one-line message shown to people
    ai_checked_at = Column(DateTime(timezone=True), nullable=True)

    candidate = relationship("Candidate", back_populates="documents")


class DocumentSnapshot(Base):
    """A file as it existed at one moment, so the audit trail can still open
    what a replaced (or removed) document actually contained.

    Replacing a document no longer deletes the old file from disk: the row
    here keeps a handle on it, and `field_edit_log` points at both sides of
    the change. One row per stored file — a file that is snapshotted as the
    "new" side of one change is the same row referenced as the "old" side of
    the next.
    """
    __tablename__ = "document_snapshots"

    id = Column(Integer, primary_key=True, index=True)
    candidate_id = Column(Integer, ForeignKey("candidates.id"), nullable=False, index=True)
    form_type = Column(String(50), nullable=False)
    field_key = Column(String(100), nullable=False)
    original_filename = Column(String(255), nullable=False)
    stored_filename = Column(String(255), nullable=False, unique=True, index=True)
    content_type = Column(String(100), nullable=True)
    captured_at = Column(DateTime(timezone=True), server_default=func.now())


class FormDraft(Base):
    """A candidate's unsubmitted work on one form.

    Drafts are stored server-side so a candidate can start on one device and
    finish on another. They are deliberately invisible to HR: nothing here is
    ever read by the HR routes, and the draft is deleted the moment the form
    is actually submitted.
    """
    __tablename__ = "form_drafts"

    id = Column(Integer, primary_key=True, index=True)
    candidate_id = Column(Integer, ForeignKey("candidates.id"), nullable=False, index=True)
    form_type = Column(Enum(FormType), nullable=False)
    payload = Column(Text, nullable=False)   # JSON: {"fields": {...}, "tables": {...}}
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    __table_args__ = (UniqueConstraint("candidate_id", "form_type", name="uq_draft_candidate_form"),)


class FormDraftDocument(Base):
    """A file attached to a draft. Kept apart from `documents` so a drafted
    file can never show up in HR's review checklist; on submit the ones the
    candidate did not replace are promoted into real Document rows."""
    __tablename__ = "form_draft_documents"

    id = Column(Integer, primary_key=True, index=True)
    candidate_id = Column(Integer, ForeignKey("candidates.id"), nullable=False, index=True)
    form_type = Column(Enum(FormType), nullable=False)
    field_key = Column(String(100), nullable=False)
    original_filename = Column(String(255), nullable=False)
    stored_filename = Column(String(255), nullable=False)
    content_type = Column(String(100), nullable=True)
    uploaded_at = Column(DateTime(timezone=True), server_default=func.now())

    # Same verdict columns as Document; carried across when the draft is
    # promoted so the file is not sent to the model a second time.
    ai_status = Column(String(20), nullable=True)
    ai_doc_type = Column(String(40), nullable=True)
    ai_confidence = Column(Integer, nullable=True)
    ai_id_match = Column(Boolean, nullable=True)
    ai_note = Column(Text, nullable=True)
    ai_checked_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (UniqueConstraint("candidate_id", "form_type", "field_key",
                                        name="uq_draft_doc_candidate_form_field"),)


class EditPermissionStatus(str, enum.Enum):
    ACTIVE = "ACTIVE"    # candidate may change this one field right now
    USED = "USED"        # candidate submitted the change; access closed again
    REVOKED = "REVOKED"  # HR withdrew it before the candidate used it


class FieldEditPermission(Base):
    """One field HR has unlocked for a candidate on an already-submitted form.

    A submitted form is read-only to the candidate. This table is the only way
    a value can be changed by them afterwards, and it is deliberately narrow:
    one row unlocks exactly one value once. The candidate's change closes it
    (USED) and is written to `field_edit_log` together with the reason they
    gave.
    """
    __tablename__ = "field_edit_permissions"

    id = Column(Integer, primary_key=True, index=True)
    candidate_id = Column(Integer, ForeignKey("candidates.id"), nullable=False, index=True)
    # Where the value lives. For FIELD, the detail table: PROFILE / CIF / BGV /
    # DOCUMENT_COLLECTION. For DOCUMENT and ROW_FIELD, the form it belongs to.
    form_type = Column(String(50), nullable=False)
    # FIELD (a detail-table column) | DOCUMENT (an upload) | ROW_FIELD (one
    # column of one entry in a repeating section).
    field_kind = Column(String(20), nullable=False, default="FIELD")
    field_name = Column(String(100), nullable=False)
    # ROW_FIELD only: which repeating section, and which entry in it.
    row_table = Column(String(50), nullable=True)
    row_id = Column(Integer, nullable=True)

    status = Column(String(20), nullable=False, default=EditPermissionStatus.ACTIVE.value)
    hr_note = Column(Text, nullable=True)          # why HR opened it, shown to the candidate

    granted_by_hr_id = Column(Integer, ForeignKey("hr_users.id"), nullable=True)
    granted_at = Column(DateTime(timezone=True), server_default=func.now())
    # When the candidate used it, or HR revoked it.
    resolved_at = Column(DateTime(timezone=True), nullable=True)


class FieldEditLog(Base):
    """Audit trail for every change to a submitted value — by HR or, through a
    granted permission, by the candidate themselves.

    Each row answers: what changed, from what to what, why, when, and who."""
    __tablename__ = "field_edit_log"

    id = Column(Integer, primary_key=True, index=True)
    candidate_id = Column(Integer, ForeignKey("candidates.id"), nullable=False)
    form_type = Column(String(50), nullable=True)
    field_name = Column(String(100), nullable=False)
    old_value = Column(Text, nullable=True)
    new_value = Column(Text, nullable=True)
    action = Column(String(20), nullable=False)  # EDIT | DELETE | REVOKE
    reason = Column(Text, nullable=True)         # mandatory for candidate edits

    # Everything saved in one action (one HR "Save Changes", one candidate
    # submission) shares an id, so the trail reads as one entry with several
    # changes rather than a run of unrelated ones. Null on rows written before
    # change sets existed; each of those stands alone.
    change_set_id = Column(String(32), nullable=True, index=True)

    # Exactly one of these is set; actor_role says which.
    actor_role = Column(String(20), nullable=False, default="HR")   # HR | CANDIDATE
    edited_by_hr_id = Column(Integer, ForeignKey("hr_users.id"), nullable=True)
    edited_by_candidate_id = Column(Integer, ForeignKey("candidates.id"), nullable=True)
    # The grant the candidate acted under, so an edit can be traced to its approval.
    permission_id = Column(Integer, ForeignKey("field_edit_permissions.id"), nullable=True)

    # For a document change: the file before and the file after, both still on
    # disk, so HR can open either from the trail.
    old_file_id = Column(Integer, ForeignKey("document_snapshots.id"), nullable=True)
    new_file_id = Column(Integer, ForeignKey("document_snapshots.id"), nullable=True)

    edited_at = Column(DateTime(timezone=True), server_default=func.now())


class BGVAddressHistory(Base):
    """One row per address the candidate has lived at."""
    __tablename__ = "bgv_address_history"

    id = Column(Integer, primary_key=True, index=True)
    candidate_id = Column(Integer, ForeignKey("candidates.id"), nullable=False)
    address_type = Column(String(255))
    full_address = Column(Text)
    city = Column(String(255))
    state = Column(String(255))
    pin_code = Column(String(255))
    from_date = Column(String(255))
    to_date = Column(String(255))
    residence_type = Column(String(255))
    verifier_name = Column(String(255))
    verifier_contact = Column(String(255))
    nearest_police_station = Column(String(255))


class BGVEducationCheck(Base):
    """One row per qualification to be verified."""
    __tablename__ = "bgv_education_checks"

    id = Column(Integer, primary_key=True, index=True)
    candidate_id = Column(Integer, ForeignKey("candidates.id"), nullable=False)
    qualification = Column(String(255))
    institution = Column(String(255))
    university_board = Column(String(255))
    roll_number = Column(String(255))
    registration_number = Column(String(255))
    year_of_passing = Column(String(255))
    course_name = Column(String(255))
    field_of_study = Column(String(255))
    grade_percentage = Column(String(255))
    course_length = Column(String(255))
    study_mode = Column(String(255))
    verification_contact = Column(String(255))


class BGVEmploymentCheck(Base):
    """One row per employer, with who can verify it."""
    __tablename__ = "bgv_employment_checks"

    id = Column(Integer, primary_key=True, index=True)
    candidate_id = Column(Integer, ForeignKey("candidates.id"), nullable=False)
    company_name = Column(String(255))
    company_address = Column(Text)
    last_working_city = Column(String(255))
    employee_id = Column(String(255))
    name_as_per_company_records = Column(String(255))
    designation_joining = Column(String(255))
    designation_leaving = Column(String(255))
    job_description = Column(Text)
    from_date = Column(String(255))
    to_date = Column(String(255))
    employment_type = Column(String(255))
    payroll_company = Column(String(255))
    last_drawn_ctc = Column(String(255))
    manager_name = Column(String(255))
    manager_designation = Column(String(255))
    manager_email = Column(String(255))
    manager_phone = Column(String(255))
    hr_name = Column(String(255))
    hr_email = Column(String(255))
    hr_phone = Column(String(255))
    reason_for_leaving = Column(Text)
    eligible_for_rehire = Column(String(255))
    may_contact_now = Column(String(255))


class BGVReferenceCheck(Base):
    """Professional references (not relatives)."""
    __tablename__ = "bgv_reference_checks"

    id = Column(Integer, primary_key=True, index=True)
    candidate_id = Column(Integer, ForeignKey("candidates.id"), nullable=False)
    name = Column(String(255))
    designation = Column(String(255))
    company = Column(String(255))
    relationship = Column(String(255))
    email = Column(String(255))
    phone = Column(String(255))
    years_known = Column(String(255))


class BGVGap(Base):
    """Any gap over 60 days, with the candidate's explanation."""
    __tablename__ = "bgv_gaps"

    id = Column(Integer, primary_key=True, index=True)
    candidate_id = Column(Integer, ForeignKey("candidates.id"), nullable=False)
    gap_type = Column(String(255))
    from_date = Column(String(255))
    to_date = Column(String(255))
    duration = Column(String(255))
    reason = Column(Text)



class ZohoPushRecord(Base):
    """One row per successful push to Zoho: which record it wrote, who pushed
    it, whose token it ran on and the employee put in Pushed By / Assigned_HR.
    added_by is Zoho's own Added By, read back after the push, kept to check
    it names the pushing HR."""
    __tablename__ = "zoho_push_records"

    id = Column(Integer, primary_key=True, index=True)
    candidate_id = Column(Integer, ForeignKey("candidates.id"), nullable=False, index=True)
    target = Column(String(20), nullable=False)      # confirmation | candidate | reference | declaration | ondemand
    form = Column(String(100), nullable=False)
    record_id = Column(String(50), nullable=False)
    created = Column(Boolean, nullable=False, default=False)
    pushed_by_hr_id = Column(Integer, ForeignKey("hr_users.id"), nullable=False)
    auth_mode = Column(String(10), nullable=False)   # user | admin
    assigned_employee_record_id = Column(String(50), nullable=True)
    pushed_by_status = Column(String(20), nullable=True)   # linked | no_field | no_employee_id
    added_by = Column(String(255), nullable=True)
    pushed_at = Column(DateTime(timezone=True), server_default=func.now())


class AIHiringReport(Base):
    """A saved AI hiring report (agent INDUCTA-AG-05), so the Master Admin can
    reopen and compare past reports. Holds only group totals, never a single
    candidate: `facts` is the aggregate pack the report was written from."""
    __tablename__ = "ai_hiring_reports"

    id = Column(Integer, primary_key=True, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)
    created_by_id = Column(Integer, ForeignKey("hr_users.id", ondelete="SET NULL"), nullable=True)
    created_by_name = Column(String(150), nullable=True)
    period_days = Column(Integer, nullable=False, default=0)
    generated_by = Column(String(20), nullable=False)   # llm | rules | paused
    model = Column(String(100), nullable=True)
    facts = Column(Text, nullable=False)                # JSON
    report = Column(Text, nullable=False)               # JSON


# ---------------------------------------------------------------------------
# Timestamps for the Master Admin dashboard. Attribute listeners catch every
# code path that changes a status (invite, send, re-send, consultant switch,
# approve, reject, mark complete) without each one having to remember.
# They do not fire on rows loaded from the database.
# ---------------------------------------------------------------------------

def _now():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc)


@event.listens_for(FormSubmission.status, "set")
def _stamp_sent(target, value, oldvalue, initiator):
    if value == FormStatus.PENDING and oldvalue != FormStatus.PENDING:
        target.sent_at = _now()


@event.listens_for(Candidate.stage, "set")
def _stamp_stage(target, value, oldvalue, initiator):
    if value == oldvalue:
        return
    if value == CandidateStage.ONBOARDING_COMPLETE:
        target.completed_at = _now()
    elif value == CandidateStage.REJECTED:
        target.rejected_at = _now()
