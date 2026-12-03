# src/protocols/schemas.py
MCP_TOOLS = [
    {
        "name": "prepare_job_tailoring_prompt",
        "description": "Fetches job specifications from PostgreSQL, applies 5-phase company architectural RAG frameworks, and returns tailoring prompt guidelines with dynamic phase weighting.",
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {
                    "type": "string",
                    "description": "Unique identifier of the target job record in PostgreSQL.",
                }
            },
            "required": ["job_id"],
        },
    },
    {
        "name": "run_tailoring_graph",
        "description": "Runs the LangGraph tailoring graph for one job (retrieve, rank, draft, verify) and returns the verified draft with its selected bullets and verification result. Gated on TAILORING_GRAPH_ENABLED.",
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": True,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {
                    "type": "string",
                    "description": "Unique identifier of the target job record in PostgreSQL.",
                }
            },
            "required": ["job_id"],
        },
    },
    {
        "name": "export_tailored_resume",
        "description": "Synthesizes tailored resume content into a standardized Google Document using OAuth 2.0, enforcing the 66-token template and Google XYZ formatting.",
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": True,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "llm_payload": {
                    "type": "object",
                    "description": "Structured JSON containing professional_summary, technical_skills, and experience bullets.",
                },
                "document_title": {
                    "type": "string",
                    "description": "Title for the exported Google Doc.",
                },
            },
            "required": ["llm_payload"],
        },
    },
    {
        "name": "get_job_details",
        "description": "Retrieves full metadata and description for a specific job from PostgreSQL.",
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {
                    "type": "string",
                    "description": "Primary key of the job in saved_jobs.",
                }
            },
            "required": ["job_id"],
        },
    },
    {
        "name": "search_saved_jobs",
        "description": "Searches stored jobs in PostgreSQL by category, minimum match score, or status.",
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "category": {
                    "type": "string",
                    "description": "e.g., data_engineering, devops",
                    "default": "data_engineering",
                },
                "min_score": {
                    "type": "integer",
                    "description": "Minimum heuristic or AI fit score",
                    "default": 0,
                },
                "status": {
                    "type": "string",
                    "description": "PENDING, PROCESSED, or FAILED",
                    "default": "ALL",
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum records to return",
                    "default": 10,
                },
                "offset": {
                    "type": "integer",
                    "description": "Pagination offset (0-10000)",
                    "default": 0,
                },
            },
        },
    },
    {
        "name": "retry_job_evaluations",
        "description": "Triggers background evaluation for jobs marked as PENDING or FAILED using rate-paced Gemini evaluation batches.",
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": True,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "description": "Maximum number of records to evaluate in this batch.",
                    "default": 5,
                }
            },
        },
    },
    {
        "name": "run_batch_ingestion",
        "description": "Scrapes and stages new jobs from LinkedIn/Indeed/Glassdoor, prevents duplicates, computes zero-cost local TF-IDF match scores, and saves to PostgreSQL.",
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": True,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                # Defaults match the handler (what actually runs). They used
                # to advertise "Data Engineer Spark" / "Remote", which no
                # caller ever received — the handler defaults to these.
                "search_term": {"type": "string", "default": "Data Engineer"},
                "location": {"type": "string", "default": "United States"},
                "results_wanted": {"type": "integer", "default": 15},
                "hours_old": {"type": "integer", "default": 48},
                "job_category": {"type": "string", "default": "data_engineering"},
                "c2c_only": {
                    "type": "boolean",
                    "default": False,
                    "description": "When true, restrict to Corp-to-Corp arrangements: JobSpy requests contract roles only, and after description enrichment only rows whose title/description confirms C2C are staged.",
                },
            },
        },
    },
    {
        "name": "stage_agent_jobs",
        "description": (
            "Stage jobs found by browsing a job portal as the user into the main dashboard feed. "
            "Use AFTER you have read the full posting pages yourself (LinkedIn, Indeed, Dice, or a "
            "company career page) at human pace in a logged-in session, so the portal's own filters "
            "actually apply. Pass one object per posting with its title, company, posting URL, "
            "location, portal, and full description text. Rows are deduplicated against existing "
            "jobs (same LinkedIn ID, or same company+title+URL), scored locally at zero API cost, "
            "and appear in the main dashboard feed under the given job category — there is no "
            "separate board. Any extra detail fields you captured (workplace, duration, rate text, "
            "poster/recruiter, apply method) are preserved into the row's metadata. "
            "Rows that already exist are refreshed in place instead of duplicated: their "
            "job_category moves to the given category, your detail fields merge into metadata "
            "(pipeline-computed locations, source, and fit scores are never overwritten), and "
            "the sponsorship column updates when you supplied one. "
            "Set run_evaluation=true (default) to also run the Groq-primary AI evaluation on the "
            "newly staged, refreshed, and already-present jobs still pending evaluation; for batches over ~25 jobs, pass run_evaluation=false and call "
            "retry_job_evaluations afterwards to stay inside client stream timeouts. "
            "Do NOT use this tool for scraped/JobSpy rows — that path is run_batch_ingestion, "
            "unchanged. Do not run two staging calls at once for the same jobs."
        ),
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": True,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "jobs": {
                    "type": "array",
                    "description": (
                        "Postings you read yourself, at most 100 per call. Each needs title, "
                        "company, and job_url (the full posting URL — required for dedupe and the "
                        "dashboard link); location, source (portal name, e.g. linkedin, indeed, "
                        "dice), and the full description text are strongly recommended."
                    ),
                    "items": {
                        "type": "object",
                        "properties": {
                            "title": {"type": "string"},
                            "company": {"type": "string"},
                            "job_url": {"type": "string"},
                            "location": {"type": "string"},
                            "source": {"type": "string"},
                            "description": {"type": "string"},
                            "employment_type": {"type": "string"},
                            "sponsorship": {"type": "string"},
                            "date_posted": {"type": "string"},
                        },
                        "required": ["title", "company", "job_url"],
                    },
                },
                "job_category": {
                    "type": "string",
                    "description": "Dashboard category the rows appear under (e.g. data_engineering).",
                    "default": "data_engineering",
                },
                "run_evaluation": {
                    "type": "boolean",
                    "description": "Also AI-evaluate just the newly staged jobs (Groq primary, Gemini fallback).",
                    "default": True,
                },
                "default_source": {
                    "type": "string",
                    "description": "Source label for postings that name no portal.",
                    "default": "Agent",
                },
            },
            "required": ["jobs"],
        },
    },
    {
        "name": "process_job_alert_draft",
        "description": "Parses a WhatsApp job alert snippet, registers or looks up the helper, and logs everything to PostgreSQL. By default it does NOT generate the tailored resume or the outreach email draft — pass generate_assets=true only when the user explicitly asks for them, in which case it tailors the resume into 'Resumes and Cover Letters/<Company>/Sri Omkar - Data Engineer' and creates a dynamic Gmail draft with the helper in CC.",
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": True,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "whatsapp_text": {
                    "type": "string",
                    "description": "The raw text snippet copied from WhatsApp.",
                },
                "helper_name": {
                    "type": "string",
                    "description": "The name of the helper or referrer.",
                },
                "helper_email": {
                    "type": "string",
                    "description": "Email of the helper (required if new helper).",
                },
                "helper_company": {
                    "type": "string",
                    "description": "Company where the helper works.",
                },
                "generate_assets": {
                    "type": "boolean",
                    "description": "Generate the tailored resume and outreach email draft for this alert. Default false: the alert is only parsed, logged, and tracked. Set true only when the user explicitly asks for the resume and cover letter for this alert.",
                    "default": False,
                },
            },
            "required": ["whatsapp_text", "helper_name"],
        },
    },
    # src/protocols/schemas.py (Add this entry to MCP_TOOLS)
    {
        "name": "run_email_pipeline",
        "description": "Pulls recent LinkedIn job alerts from Gmail, widens metadata via JobSpy scraper, stages raw jobs with deduplication, and triggers Gemini AI evaluation.",
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": True,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "description": "Maximum number of email alerts to fetch from inbox.",
                    "default": 5,
                },
                "job_category": {
                    "type": "string",
                    "description": "Target job category (e.g., data_engineering, devops).",
                    "default": "data_engineering",
                },
            },
        },
    },
    # Add to the tools manifest list in src/protocols/schemas.py:
    {
        "name": "queue_job_for_application",
        "description": "Flags a saved job as QUEUED for autonomous browser-based autofill.",
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {
                    "type": "string",
                    "description": "The unique identifier of the job in saved_jobs.",
                }
            },
            "required": ["job_id"],
        },
    },
    {
        "name": "run_application_worker",
        "description": "Executes the browser agent to autofill queued job applications and gate them for human review.",
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": False,
            "openWorldHint": True,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "description": "Maximum number of queued jobs to process in this batch (default: 3).",
                },
                "headless": {
                    "type": "boolean",
                    "description": "Whether to run browser in headless mode (default: true).",
                },
            },
        },
    },
    {
        "name": "pin_lockscreen_job",
        "description": "Pins one saved job as the lock-screen dream job: GET /api/lockscreen/current returns it first until it closes, is rejected, or is applied, then falls back to the automatic pick. The job must exist, be IDLE, have a known posted date with its 7-day deadline still live, and not be verified closed/rejected/applied. Replaces any previous pin (one job on the lock screen at a time).",
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {
                    "type": "string",
                    "description": "The unique identifier of the job in saved_jobs.",
                },
                "pinned_via": {
                    "type": "string",
                    "description": "Who pinned it, e.g. 'gemini'.",
                    "default": "gemini",
                },
            },
            "required": ["job_id"],
        },
    },
    {
        "name": "clear_lockscreen_pin",
        "description": "Removes the pinned lock-screen job, if any; the next /api/lockscreen/current call falls back to the automatic pick.",
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "mark_job_milestone",
        "description": "Marks one lock-screen milestone done (or re-opens it) for a saved job: the lock-screen page reads scout.job_milestones, so this is how the owner or Gemini drives the check-offs. The seven milestones, in page order: saved, fit_check, package_built, package_assets (the 'Resume · Cover letter · Outreach' sub-line), submitted, follow_up, reply_expected. Returns the job's full milestone board.",
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {
                    "type": "string",
                    "description": "The unique identifier of the job in saved_jobs.",
                },
                "milestone": {
                    "type": "string",
                    "description": "Which milestone to mark: saved, fit_check, package_built, package_assets, submitted, follow_up, or reply_expected.",
                },
                "done": {
                    "type": "boolean",
                    "description": "True to mark it done, false to re-open it (default: true).",
                    "default": True,
                },
                "marked_by": {
                    "type": "string",
                    "description": "Who marked it, e.g. 'gemini'.",
                    "default": "gemini",
                },
            },
            "required": ["job_id", "milestone"],
        },
    },
    {
        "name": "list_job_milestones",
        "description": "Returns all seven lock-screen milestones for a saved job with their done-states, in page order, as the page renders them. Missing rows read as not done, except 'saved', which is done by definition.",
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {
                    "type": "string",
                    "description": "The unique identifier of the job in saved_jobs.",
                },
            },
            "required": ["job_id"],
        },
    },
]
