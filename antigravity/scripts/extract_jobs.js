// extract_jobs.js — zero-LLM DOM extraction for a LinkedIn formal job page.
// Run in the page (DevTools console / Antigravity JS execution) with the
// job detail pane open. Returns ONE ops_ingest_batch item (kind:"posting").
// Read-only: no clicks, no network calls. Selectors have fallbacks because
// LinkedIn rotates class names; calibrate on 10 jobs before trusting.
// SDUI-2026-12-28: LinkedIn AI-search (/jobs/search-results/) replaced
// legacy .jobs-* classes with obfuscated utility classes. Semantic
// selectors (href patterns, aria-labels, data-testid) come FIRST below;
// legacy class selectors remain as fallback for the classic layout.
// DOM clues from Antigravity calibration run 3dc5ef5a (2026-12-28):
// title = <p><a href='/jobs/view/<id>/'>, company =
// <a href='/company/<slug>/life/' aria-label='Company, <Name>.'>,
// meta = <p><span>Location</span><span> · </span><span>Posted</span>…,
// pills = sibling <a> under meta, Easy Apply =
// <button aria-label='Easy Apply to this job'>, external apply =
// <a aria-label='Apply on company website' href='…/safety/go/?url=…'>,
// description = <span data-testid='expandable-text-box'> under
// <h2>About the job</h2>.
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
  const all = (selector, root) =>
    Array.from((root || document).querySelectorAll(selector));
  // Unwrap LinkedIn's external-link redirect:
  // https://www.linkedin.com/safety/go/?url=<encoded_external_url>
  const unwrapApplyUrl = (href) => {
    if (!href) return null;
    try {
      const u = new URL(href, location.href);
      if (/linkedin\.com$/.test(u.hostname) && u.pathname.startsWith("/safety/go")) {
        const target = u.searchParams.get("url");
        if (target) return target;
      }
      return /linkedin\.com$/.test(u.hostname) ? null : u.href;
    } catch (e) {
      return null;
    }
  };
  const EMAIL_RE = /[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}/;

  const url = location.href;
  const idMatch =
    url.match(/\/jobs\/view\/(\d+)/) ||
    url.match(/[?&]currentJobId=(\d+)/) ||
    document.body.innerHTML.match(/jobPosting:(\d+)/);
  const sourceJobId = idMatch ? idMatch[1] : null;

  // SDUI: detail pane is the container holding the /jobs/view/ title
  // link and the "About the job" heading; scope to <main> and rely on
  // the semantic selectors below (left-list cards are div[role=button]
  // with a Dismiss button and carry no /jobs/view/ title link).
  const pane =
    first([".jobs-search__job-details", ".job-view-layout", "main"]) ||
    document.body;

  const title = text(
    first(
      [
        "p > a[href*='/jobs/view/']",
        "a[href*='/jobs/view/']",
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
      "a[href*='/company/'][aria-label^='Company,']",
      "a[href*='/company/']",
      ".job-details-jobs-unified-top-card__company-name a",
      ".jobs-unified-top-card__company-name a",
      ".job-details-jobs-unified-top-card__company-name",
      ".jobs-unified-top-card__company-name",
    ],
    pane
  );
  // SDUI aria-label is "Company, <Name>." — prefer it, it is unambiguous
  // even when the visible name sits in a nested span[role=link].
  const companyAria =
    companyEl && companyEl.getAttribute
      ? (companyEl.getAttribute("aria-label") || "").match(
          /^Company,\s*(.+?)\.?$/
        )
      : null;
  const company = companyAria ? companyAria[1].trim() : text(companyEl);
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
  // SDUI meta is a bare <p> of spans; find the shortest <p> that looks
  // like "Location · Posted · Applicants" when legacy classes miss.
  const metaLineFinal =
    metaLine ||
    all("p", pane)
      .map(text)
      .filter(
        (t) =>
          t.includes("·") &&
          /ago|reposted/i.test(t) &&
          t.length < 200
      )
      .sort((a, b) => a.length - b.length)[0] ||
    "";
  // Meta line looks like: "Dallas, TX · 2 days ago · 87 applicants"
  // or SDUI: "Denver, CO · 6 minutes ago · 16 people clicked apply"
  const metaParts = metaLineFinal.split("·").map((p) => p.trim()).filter(Boolean);
  const locationRaw = metaParts.length ? metaParts[0] : null;
  const postedText =
    metaParts.find((p) => /ago|reposted/i.test(p)) || null;
  const applicantPart = metaParts.find((p) => /applicant|people clicked apply/i.test(p)) || "";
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
  if (!pills.length) {
    // SDUI pills are sibling <a> elements under the meta <p> whose href
    // points back at the search-results URL; match by pill-shaped text.
    for (const a of all("a", pane)) {
      const t = text(a);
      if (
        t &&
        t.length < 60 &&
        /^(\$|remote$|hybrid$|on-?site$|full-?time$|part-?time$|contract$|temporary$|internship$)/i.test(t)
      ) {
        pills.push(t);
      }
    }
  }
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

  // Handles "$160K/yr - $200K/yr" (SDUI pill) and "$120,000 - $150,000/yr".
  const salaryMatch = pillText.match(
    /\$\s?([\d,]+(?:\.\d+)?)\s*(K)?\s*(?:\/\s*(?:hr|hour|yr|year))?\s*(?:-|–|to)\s*\$\s?([\d,]+(?:\.\d+)?)\s*(K)?\s*\/?\s*(hr|hour|yr|year)?/i
  );
  const money = (v, k) =>
    v ? parseFloat(v.replace(/,/g, "")) * (k ? 1000 : 1) : null;

  const description = text(
    first(
      [
        "span[data-testid='expandable-text-box']",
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
      "a[aria-label='Apply on company website']",
      ".jobs-apply-button--top-card a",
      "a.jobs-apply-button",
      ".jobs-s-apply a",
    ],
    pane
  );
  const easyApply =
    !!pane.querySelector("button[aria-label='Easy Apply to this job']") ||
    /easy apply/i.test(
      text(first([".jobs-apply-button", ".jobs-s-apply"], pane))
    );
  const applyUrl = applyEl ? unwrapApplyUrl(applyEl.href) : null;

  const recruiterEmail = (description.match(EMAIL_RE) || [])[0] || null;

  // Column-completeness audit (Omkar, 2026-12-28): every requested
  // column must land or be named missing — never silent nulls. The
  // runner aggregates field_audit.missing across the batch and must
  // fix extraction instead of ingesting when a required field
  // (title/company) is missing batch-wide.
  const fieldAudit = (() => {
    const fields = {
      source_job_id: sourceJobId,
      title: title || null,
      company: company || null,
      company_linkedin_url: companyUrl,
      location_raw: locationRaw,
      workplace_type: workplace,
      employment_type: employment || null,
      description_raw: description || null,
      applicant_count: applicantCount,
      apply_url: applyUrl,
      posted_text: postedText,
    };
    const missing = Object.keys(fields).filter(
      (k) => fields[k] === null || fields[k] === ""
    );
    return {
      missing,
      required_missing: missing.filter((k) =>
        ["source_job_id", "title", "company"].includes(k)
      ),
      layout: pane.querySelector("span[data-testid='expandable-text-box']")
        ? "sdui"
        : "legacy",
    };
  })();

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
    raw_metadata: { posted_text: postedText, meta_line: metaLineFinal, pills, field_audit: fieldAudit },
    recruiter_email: recruiterEmail,
  };
})();
