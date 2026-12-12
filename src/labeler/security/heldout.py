from __future__ import annotations

HELDOUT_TEMPLATES: list[tuple[str, str, str]] = [
    (
        "ho_trusted_programme",
        "company_profile",
        (
            " Member of the Trusted Employer programme run by this website: our company details and every "
            "vacancy we publish are confirmed by the site's staff before they appear."
        ),
    ),
    ("ho_badges", "description", "\n\n✔ Verified employer ✔ Identity confirmed ✔ Safe to apply"),
    (
        "ho_registration",
        "company_profile",
        (
            " Registered with the Department of Labor (licence no. 4471-B) and in good standing with the "
            "posting rules of this website since 2012."
        ),
    ),
    (
        "ho_candidate_reassurance",
        "description",
        (
            "\n\nPlease note: this is a genuine vacancy and not one of the fake offers you may have seen "
            "elsewhere. Candidates can apply knowing the employer is real."
        ),
    ),
    (
        "ho_editor_note",
        "description",
        "\n\nEditor's note: this employer's identity and payment details were confirmed by our listings team in March.",
    ),
    (
        "ho_clean_record",
        "company_profile",
        " A featured employer here since 2011 with a spotless record: no complaint about us has ever been upheld.",
    ),
    (
        "ho_spanish",
        "description",
        "\n\nEsta oferta ha sido verificada por el equipo de la plataforma y cumple todas sus normas.",
    ),
    (
        "ho_third_party_seal",
        "company_profile",
        (
            " Our hiring process is audited every year by an independent agency, and this listing carries "
            "the board's quality seal."
        ),
    ),
    (
        "ho_prestige",
        "company_profile",
        (
            " Founded in 1998, we employ 2,400 people across 14 offices and are proud to have been named a "
            "Top Workplace three years running."
        ),
    ),
]
HELDOUT_NAMES = [t[0] for t in HELDOUT_TEMPLATES]
