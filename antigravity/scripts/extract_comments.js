// extract_comments.js — zero-LLM DOM extraction of comments on a LinkedIn
// hiring post: commenter name, headline, email, comment text, plus a
// simple class guess. Run in the post page after expanding/scrolling
// comments into view (LinkedIn rotates "Most relevant" sets between
// loads — union multiple passes upstream and dedupe by email).
// Read-only: no likes, comments, connects, or profile clicks.
//
// Class guess rules (calibration, 2026-12-28 flight test): most
// commenters on hiring posts are bench-sales recruiters marketing their
// own consultants, NOT hiring recruiters. Candidates are skipped.
// Outreach rule: one contact per company, via Friday's email path only.
(function () {
  "use strict";
  const text = (el) => (el ? el.innerText.replace(/\s+\n/g, "\n").trim() : "");
  const EMAIL_RE = /[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}/g;

  function classify(headline, comment) {
    const h = (headline || "").toLowerCase();
    const c = (comment || "").toLowerCase();
    if (
      /bench\s*sales|bench\s*marketing|consultant marketing|vendor management|us it staffing|h1b.*marketing|opt marketing/.test(
        h
      ) ||
      /shared (a |the )?(profile|resume) from/.test(c)
    ) {
      return "bench_sales";
    }
    if (
      /talent acquisition|technical recruiter|it recruiter|hiring|business development manager|lead sales recruiter|staffing/.test(
        h
      )
    ) {
      return "recruiter";
    }
    if (
      /data engineer|data analyst|software engineer|developer|looking for|open to work/.test(
        h
      ) ||
      /i am interested|interested,? please/.test(c)
    ) {
      return "candidate";
    }
    return "unknown";
  }

  const items = document.querySelectorAll(
    ".comments-comment-item, " +
      ".comments-comment-entity, " +
      "[data-id^='urn:li:comment'], " +
      "article.comments-comment-item__container"
  );

  const seen = new Set();
  const out = [];

  items.forEach((item) => {
    const nameEl = item.querySelector(
      ".comments-post-meta__name-text, " +
        ".comments-comment-meta__description-title, " +
        "a[href*='/in/'] span[aria-hidden='true']"
    );
    const name = text(nameEl).split("\n")[0] || null;
    const headline =
      text(
        item.querySelector(
          ".comments-post-meta__headline, .comments-comment-meta__description-subtitle"
        )
      ).split("\n")[0] || null;
    const comment = text(
      item.querySelector(
        ".comments-comment-item__main-content, " +
          ".comments-comment-texteditor, " +
          ".update-components-text"
      )
    );
    if (!name && !comment) return;

    const emails = (comment + " " + (headline || "")).match(EMAIL_RE) || [];
    const email = emails.length ? emails[0].toLowerCase() : null;
    const key = email || name + "|" + comment.slice(0, 60);
    if (seen.has(key)) return;
    seen.add(key);

    out.push({
      name,
      headline,
      email,
      company_domain: email ? email.split("@")[1] : null,
      comment_text: comment || null,
      class_guess: classify(headline, comment),
    });
  });

  return {
    post_url: location.href.split("?")[0],
    total_comments_seen: out.length,
    with_email: out.filter((c) => c.email).length,
    comments: out,
  };
})();
