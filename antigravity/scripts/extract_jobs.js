// extract_jobs.js — zero-LLM DOM extraction for a LinkedIn formal job page.
// Run in the page (DevTools console / Antigravity JS execution) with the
// job detail pane open. Returns ONE ops_ingest_batch item (kind:"posting").
// Read-only: no clicks, no network calls. Selectors have fallbacks because
// LinkedIn rotates class names; calibrate on 10 jobs before trusting.
(function () {
  "use strict";
  const text = (el) => (el ? el.innerText.replace(/\s+\n/g, "\n").trim() : "");
  const first = (selectors, root) => {
    for (const s of selectors) {
      const el = (root || document).querySelector(s);
      if (el && text(el)) return el;
    }
    return null;
  };
  const EMAIL_RE = /[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}/;

  const url = location.href;
  const idMatch =
    url.match(/\/jobs\/view\/(\d+)/) ||
    url.match(/[?&]currentJobId=(\d+)/) ||
    document.body.innerHTML.match(/jobPosting:(\d+)/);
  const sourceJobId = idMatch ? idMatch[1] : null;

  const pane =
    first([".jobs-search__job-details", ".job-view-layout", "main"]) ||
    document.body;

  const title = text(
    first(
      [
        ".job-details-jobs-unified-top-card__job-title",
        ".jobs-unified-top-card__job-title",
        "h1.t-24",
        "h1",
      ],
      pane
    )
  );
  const companyEl = first(
    [
      ".job-details-jobs-unified-top-card__company-name a",
      ".jobs-unified-top-card__company-name a",
      ".job-details-jobs-unified-top-card__company-name",
      ".jobs-unified-top-card__company-name",
    ],
    pane
  );
  const company = text(companyEl);
  const companyUrl =
    companyEl && companyEl.href ? companyEl.href.split("?")[0] : null;

  const metaLine = text(
    first(
      [
        ".job-details-jobs-unified-top-card__primary-description-container",
        ".jobs-unified-top-card__primary-description",
        ".job-details-jobs-unified-top-card__tertiary-description-container",
      ],
      pane
    )
  );
  // Meta line looks like: "Dallas, TX · 2 days ago · 87 applicants"
  const metaParts = metaLine.split("·").map((p) => p.trim()).filter(Boolean);
  const locationRaw = metaParts.length ? metaParts[0] : null;
  const postedText =
    metaParts.find((p) => /ago|reposted/i.test(p)) || null;
  const applicantPart = metaParts.find((p) => /applicant/i.test(p)) || "";
  const applicantCount = applicantPart
    ? parseInt(applicantPart.replace(/[^0-9]/g, ""), 10) || null
    : null;

  const pills = Array.from(
    pane.querySelectorAll(
      ".job-details-jobs-unified-top-card__job-insight, " +
        ".jobs-unified-top-card__job-insight, " +
        ".job-details-fit-level-preferences li"
    )
  ).map(text);
  const pillText = pills.join(" | ");
  const workplace = /remote/i.test(pillText)
    ? "remote"
    : /hybrid/i.test(pillText)
      ? "hybrid"
      : /on-?site/i.test(pillText)
        ? "onsite"
        : null;
  const employment =
    (pillText.match(/full-?time|part-?time|contract|temporary|internship/i) ||
      [])[0] || null;

  const salaryMatch = pillText.match(
    /\$\s?([\d,]+(?:\.\d+)?)\s*(K)?\s*(?:-|–|to)\s*\$\s?([\d,]+(?:\.\d+)?)\s*(K)?\s*\/?\s*(hr|hour|yr|year)?/i
  );
  const money = (v, k) =>
    v ? parseFloat(v.replace(/,/g, "")) * (k ? 1000 : 1) : null;

  const description = text(
    first(
      [
        ".jobs-description__content",
        ".jobs-box__html-content",
        "#job-details",
        ".jobs-description",
      ],
      pane
    )
  );

  const applyEl = first(
    [
      ".jobs-apply-button--top-card a",
      "a.jobs-apply-button",
      ".jobs-s-apply a",
    ],
    pane
  );
  const easyApply = /easy apply/i.test(
    text(first([".jobs-apply-button", ".jobs-s-apply"], pane))
  );
  const applyUrl =
    applyEl && applyEl.href && !/linkedin\.com/.test(applyEl.href)
      ? applyEl.href
      : null;

  const recruiterEmail = (description.match(EMAIL_RE) || [])[0] || null;

  return {
    kind: "posting",
    source: "linkedin_job",
    source_job_id: sourceJobId,
    source_url: sourceJobId
      ? "https://www.linkedin.com/jobs/view/" + sourceJobId + "/"
      : url.split("?")[0],
    apply_url: applyUrl,
    ats_platform: easyApply ? "linkedin_easy_apply" : null,
    title: title || null,
    company: company || null,
    company_linkedin_url: companyUrl,
    location_raw: locationRaw,
    workplace_type: workplace,
    employment_type: employment ? employment.toLowerCase() : null,
    salary_min: salaryMatch ? money(salaryMatch[1], salaryMatch[2]) : null,
    salary_max: salaryMatch ? money(salaryMatch[3], salaryMatch[4]) : null,
    salary_currency: salaryMatch ? "USD" : null,
    salary_period: salaryMatch
      ? /hr|hour/i.test(salaryMatch[5] || "")
        ? "hour"
        : "year"
      : null,
    description_raw: description || null,
    applicant_count: applicantCount,
    // Server parses timestamps; keep the page text for calibration.
    raw_metadata: { posted_text: postedText, meta_line: metaLine, pills },
    recruiter_email: recruiterEmail,
  };
})();
