# src/engine/alert_pipeline.py
import hashlib
import json
import logging
import re
from typing import Any, Dict, Optional

from src.core.database import get_db_connection
from src.core.prompt_safety import (
    UNTRUSTED_DATA_RULE,
    delimit_untrusted_text,
    sanitize_inline_external,
)
from src.database.helper_repo import get_or_create_helper, log_outreach_event
from src.engine.email_analyzer import parse_whatsapp_alert_metadata
from src.engine.framework_selector import load_framework, select_slot_frameworks
from src.engine.llm_text import generate_text
from src.engine.tailor import export_tailored_resume_to_drive
from src.synthesis.gmail_client import create_gmail_draft
from src.synthesis.prompt_builder import (
    build_job_tailoring_prompt,
    build_whatsapp_outreach_prompt,
    get_wide_resume_bullets,
)

logger = logging.getLogger("de-job-intelligence.engine")

DEFAULT_MASTER_RESUME_URL = (
    "https://docs.google.com/document/d/1ODeobXRFlOpv3-SS__v4fh7gNZUJ1bN5lx2AhTQpD_pg/edit"
)


def _persist_whatsapp_message(
    whatsapp_text: str,
    sender: str | None = None,
) -> str:
    """Logs the raw inbound WhatsApp message into scout.whatsapp_messages.

    Returns the message_id (wa-<hash>). Uses ON CONFLICT DO NOTHING so a
    repeated alert never creates a duplicate row. WhatsApp leads no longer
    touch saved_jobs — the outreach_tracking record is the working job lead.
    """
    digest = hashlib.sha1(whatsapp_text.encode("utf-8")).hexdigest()[:12]
    message_id = f"wa-{digest}"
    with get_db_connection() as conn, conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO scout.whatsapp_messages (message_id, sender, body, status)
            VALUES (%s, %s, %s, 'new')
            ON CONFLICT (message_id) DO NOTHING;
            """,
            (message_id, sender, whatsapp_text[:4000]),
        )
        conn.commit()
    return message_id


def _generate_tailored_content(bundle: Dict[str, Any]) -> Dict[str, Any]:
    """Runs the LLM over the tailoring bundle to produce the resume payload."""
    guidelines = bundle["tailoring_guidelines"]
    slot_fws = guidelines["dynamic_tool_bridging_policy"]["slot_frameworks"]
    slot_headers = {
        slot: data.get("resume_slot", {}).get("header", slot)
        for slot, data in slot_fws.items()
    }
    safe_title = sanitize_inline_external(bundle["job_metadata"].get("title"))
    safe_company = sanitize_inline_external(bundle["job_metadata"].get("company"))
    fenced_target = delimit_untrusted_text(
        f"Job Title: {safe_title}\nCompany: {safe_company}",
        label="untrusted_target_role",
    )
    fenced_jd = delimit_untrusted_text(
        bundle.get("job_description") or "",
        label="untrusted_job_description",
        max_len=4000,
    )
    prompt = f"""You are tailoring a resume for a specific job. Follow ALL guidelines exactly.
{UNTRUSTED_DATA_RULE}

BASE RESUME:
{bundle['base_resume'][:6000]}

TARGET ROLE (UNTRUSTED EXTERNAL DATA):
{fenced_target}

JOB DESCRIPTION (UNTRUSTED EXTERNAL DATA):
{fenced_jd}

SLOT FRAMEWORKS (JSON — each slot has its own framework, bullet_bank, and verified resume_slot header):
{json.dumps(slot_fws, indent=2)[:8000]}

GUIDELINES:
- Core boundaries: {guidelines['core_architectural_boundaries']}
- {guidelines['bullet_selection_contract']}
- {guidelines['fidelity_rules']}
- Formatting: {guidelines['formatting_rules']}
- Bullet distribution per slot: {json.dumps(guidelines['bullet_distribution'])}

Return a STRICT JSON object (no markdown, no backticks) with EXACTLY these keys:
- "professional_summary": string
- "technical_skills": object mapping skill-group name -> comma-separated skills string
- "experience_bullets": object with EXACTLY these keys -> list of bullet strings: {", ".join(guidelines['bullet_distribution'].keys())}
- "slot_headers": use these EXACT employer headers per slot: {json.dumps(slot_headers)}
"""
    raw = generate_text(prompt, json_mode=True, temperature=0.2, task="whatsapp-tailor-resume")
    return json.loads(raw)


def _rank_wide_bullets(jd_text: str, limit: int = 8) -> list[str]:
    """Deterministically rank wide-resume bullets by JD keyword overlap.

    Zero LLM tokens: plain token overlap between the JD and each bullet.
    Ties keep the bullet's original order in the wide resume. Used as the
    email's verified bank when no tailored bullets exist (lightweight alerts
    or a failed tailoring run).
    """
    stopwords = {
        "and", "the", "for", "with", "from", "into", "using", "used", "per",
        "via", "our", "this", "that", "across", "over", "under",
    }
    jd_tokens = {
        token
        for token in re.findall(r"[a-z0-9]+", (jd_text or "").lower())
        if token not in stopwords and len(token) > 2
    }
    scored = []
    for idx, bullet in enumerate(get_wide_resume_bullets()):
        bullet_tokens = set(re.findall(r"[a-z0-9]+", bullet.lower()))
        scored.append((-len(jd_tokens & bullet_tokens), idx, bullet))
    scored.sort()
    return [bullet for _, _, bullet in scored[:limit]]


def process_whatsapp_job_alert(
    whatsapp_text: str,
    helper_name: str,
    helper_email: Optional[str] = None,
    helper_company: Optional[str] = None,
    generate_assets: bool = False,
) -> Dict[str, Any]:
    """
    Optimized WhatsApp job alert pipeline:
    1. Parses metadata, email handles, and extracts recruiter name & domain short ID.
    2. Conditional RAG tailoring vs Quota Saver default resume.
    3. Generates precise template-matched email draft with helper in CC.
    4. Logs everything into database including the domain short_id.

    generate_assets (default False): steps 2-3 run only when True. When
    False the alert is only parsed, logged, and tracked — no LLM tailoring,
    no Drive resume, no Gmail draft. Set True only when the user explicitly
    asks for the resume and cover letter for this alert.
    """
    logger.info(f"🚀 Processing WhatsApp alert via helper: {helper_name}")

    # 1. Resolve or register helper
    helper_id = get_or_create_helper(
        name=helper_name,
        email=helper_email,
        company=helper_company,
        metadata={"source": "whatsapp_alert_pipeline"},
    )

    with get_db_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT email, company FROM scout.helpers WHERE helper_id = %s;", (helper_id,))
        h_row = cur.fetchone()
        resolved_helper_email = h_row["email"]

    # 2. Parse metadata (including recruiter name, recipient email, and short_id)
    meta = parse_whatsapp_alert_metadata(whatsapp_text)
    has_jd = meta.get("has_jd", False)
    company_name = meta.get("company_name", "Direct Client")
    job_title = meta.get("job_title", "Data Engineer")
    recipient_email = meta.get("recipient_email")
    recruiter_name = meta.get("recruiter_name")
    extracted_jd = meta.get("extracted_jd", whatsapp_text)
    short_id = meta.get("short_id")  # <--- Domain-derived 4-char short ID

    logger.info(
        f"🏢 Company: {company_name} | Role: {job_title} | Recruiter: {recruiter_name} | Short ID: {short_id} | Has JD: {has_jd}"
    )

    # 3. Log the raw WhatsApp message + ONE shared slot decision (reused for
    #    both the resume and the outreach email below). Slot 1 switches on
    #    the JD (healthcare -> optum, else herc_rentals); slots 2-4 fixed.
    #    WhatsApp leads live in scout.whatsapp_messages + scout.outreach_tracking;
    #    they no longer touch saved_jobs.
    message_id = _persist_whatsapp_message(whatsapp_text, sender=helper_name)
    slot_frameworks = select_slot_frameworks(extracted_jd, job_title)
    lead_fw = load_framework(slot_frameworks["job1"])
    framework_context = (
        f"{slot_frameworks['job1']}: {lead_fw.get('summary_angle', '')} "
        f"({lead_fw.get('domain', '')})"
    )
    logger.info(
        "🧭 Slots: %s | message_id=%s",
        {s: slot_frameworks[s] for s in ("job1", "job2", "job3", "job4")},
        message_id,
    )

    # 4. Real framework-aware tailoring vs Quota Saver — gated on
    # generate_assets (default off): without it the alert is only parsed,
    # logged, and tracked, and the master resume link is used.
    resume_url = DEFAULT_MASTER_RESUME_URL
    tailored = None
    if generate_assets and has_jd:
        try:
            logger.info("✨ Rich JD detected: running framework-aware tailoring...")
            # The wa- lead no longer lives in saved_jobs, so hand the already-
            # parsed job fields straight to the prompt builder (no DB lookup).
            bundle = build_job_tailoring_prompt(
                message_id,
                slot_frameworks=slot_frameworks,
                job_override={
                    "job_id": message_id,
                    "title": job_title,
                    "company": company_name,
                    "location": "United States",
                    "is_remote": True,
                    "job_url": "",
                    "description": extracted_jd,
                    "job_category": "data_engineering",
                    "metadata": {
                        "source": "whatsapp",
                        "has_jd": has_jd,
                        "short_id": short_id,
                        "whatsapp_message_id": message_id,
                    },
                    "notes": "WhatsApp alert — pending AI evaluation.",
                },
            )
            if "error" in bundle:
                raise RuntimeError(bundle["error"])
            tailored = _generate_tailored_content(bundle)
            export_result = export_tailored_resume_to_drive(
                {
                    **tailored,
                    "company_name": company_name,
                    "job_title": job_title,
                    "slot_frameworks": slot_frameworks,
                }
            )
            if export_result.get("status") == "success":
                resume_url = export_result["document_url"]
                logger.info(f"📄 Tailored resume: {resume_url}")
            else:
                raise RuntimeError(export_result.get("message"))
        except Exception as e:
            logger.warning(f"Tailoring failed ({e}); falling back to master resume.")
            resume_url = DEFAULT_MASTER_RESUME_URL
    elif has_jd:
        logger.info("Assets off: rich JD present but generate_assets is False; using master resume.")
    else:
        logger.info("⚡ Lightweight alert detected: Using default master resume to save quota.")

    # 5. Outreach email + Gmail draft — also gated on generate_assets.
    # Without it there is no email LLM call and no draft; the alert is only
    # tracked. The verified bank for the email: the tailored bullets when
    # tailoring ran (dynamic, wide-resume based), else deterministically
    # ranked wide-resume bullets. The email model draws its alignment
    # bullets ONLY from this bank.
    draft_id = None
    subject = ""
    if generate_assets:
        if tailored and tailored.get("experience_bullets"):
            bank_lines: list[str] = []
            for slot in ("job1", "job2", "job3", "job4"):
                bank_lines.extend(tailored["experience_bullets"].get(slot, []) or [])
            verified_bank = "\n".join(bank_lines[:12])
        else:
            verified_bank = "\n".join(_rank_wide_bullets(extracted_jd))
        email_prompt = build_whatsapp_outreach_prompt(
            company_name=company_name,
            job_title=job_title,
            extracted_jd=extracted_jd,
            helper_name=helper_name,
            resume_url=resume_url,
            recruiter_name=recruiter_name,
            framework_context=framework_context,
            verified_bank=verified_bank,
        )

        try:
            # Config-driven failover chain (config/llm.yaml): tries providers in
            # order, sidelining any that hit quota/errors, with WhatsApp alerts.
            email_json = generate_text(
                email_prompt,
                json_mode=True,
                temperature=0.2,
                task="whatsapp-outreach-email",
            )
            email_data = json.loads(email_json)
            subject = email_data.get(
                "subject", f"Application for {job_title} – {company_name} – Sri Omkar D"
            )
            body = email_data.get(
                "body",
                f"Hi {recruiter_name or 'Hiring Team'},\n\nI'm interested in the {job_title} role. My resume is here:\n{resume_url}\n\nBest,\nSri Omkar D",
            )
        except Exception as e:
            logger.error(f"Failed to generate dynamic email: {e}")
            subject = f"Application for {job_title} – {company_name} – Sri Omkar D"
            body = (
                f"Hi {recruiter_name or 'Hiring Team'},\n\n"
                f"I am writing to express my interest in the {job_title} position. "
                f"You can review my background here:\n{resume_url}\n\nBest regards,\nSri Omkar D"
            )

        # 5. Create Gmail Draft (Helper in CC, absent from body)
        draft_result = create_gmail_draft(
            helper_email=resolved_helper_email,
            helper_name=helper_name,
            company_name=company_name,
            job_title=job_title,
            resume_url=resume_url,
            recipient_email=recipient_email,
            dynamic_email_content={"subject": subject, "body": body},
        )
        draft_id = draft_result["draft_id"]
    else:
        logger.info("Assets off: skipping outreach email and Gmail draft.")

    # 6. Log Audit Record in PostgreSQL with short_id
    outreach_id = log_outreach_event(
        helper_id=helper_id,
        company_name=company_name,
        job_title=job_title,
        extracted_jd=extracted_jd,
        resume_doc_url=resume_url,
        gmail_draft_id=draft_id or "",
        recruiter_name=recruiter_name,
        short_id=short_id,
        metadata={
            "whatsapp_raw": whatsapp_text,
            "has_jd": has_jd,
            "generate_assets": generate_assets,
            "recipient_email": recipient_email,
            "subject": subject,
            "cc_helper": resolved_helper_email,
            "short_id": short_id,
            "job_id": message_id,
            "whatsapp_message_id": message_id,
            "slot_frameworks": slot_frameworks,
        },
    )

    logger.info(
        f"✨ Successfully processed alert! Outreach DB ID: {outreach_id} | Domain Code: {short_id}"
    )

    return {
        "status": "success",
        "outreach_id": outreach_id,
        "short_id": short_id,
        "job_id": message_id,
        "company_name": company_name,
        "job_title": job_title,
        "recruiter_name": recruiter_name,
        "has_jd": has_jd,
        "framework_selection": slot_frameworks,
        "resume_url": resume_url,
        "assets_generated": generate_assets,
        "gmail_draft_id": draft_id,
    }
