"""Stage badge text for staff pages: names the form the candidate last
submitted ("Consultant Form Submitted", "Document Collection Approved")
instead of the coarse stage, which reads "CIF Submitted" even for
consultants who never fill a CIF."""
from app.models import CandidateStage, FormStatus, FormType

FORM_NAMES = {
    FormType.CIF: "CIF",
    FormType.BGV: "BGV Form",
    FormType.DOCUMENT_COLLECTION: "Document Collection",
    FormType.REFERENCE_CHECK: "Reference Check",
    FormType.DECLARATION: "Declaration",
    FormType.ONDEMAND: "Consultant Form",
}
STATUS_WORDS = {
    FormStatus.SUBMITTED: "Submitted",
    FormStatus.UNDER_REVIEW: "Under Review",
    FormStatus.APPROVED: "Approved",
    FormStatus.REJECTED: "Rejected",
}
# Stages that already say everything: no form name needed.
FIXED = {CandidateStage.INVITED: "Invited", CandidateStage.REJECTED: "Rejected",
         CandidateStage.ONBOARDING_COMPLETE: "Onboarding Complete"}


def stage_label(stage: CandidateStage, submissions) -> str:
    """submissions: (form_type, status, submitted_at) for one candidate."""
    if stage in FIXED:
        return FIXED[stage]
    done = [s for s in submissions if s[2] is not None and s[1] in STATUS_WORDS
            and s[0] in FORM_NAMES]   # retired Experience Declaration rows are skipped
    if not done:
        return stage.value.replace("_", " ").title()
    form_type, status, _ = max(done, key=lambda s: s[2])
    return f"{FORM_NAMES[form_type]} {STATUS_WORDS[status]}"
