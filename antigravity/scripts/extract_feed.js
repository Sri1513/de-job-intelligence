// extract_feed.js — zero-LLM DOM extraction for LinkedIn feed / content
// search results: individuals announcing openings. Run in the page after
// scrolling the desired posts into view. Returns an ARRAY of
// ops_ingest_batch items (kind:"feed_post"). Read-only, no network calls.
// Formal jobs and feed posts stay separate sources — never merge them.
(function () {
  "use strict";
  const text = (el) => (el ? el.innerText.replace(/\s+\n/g, "\n").trim() : "");
  const EMAIL_RE = /[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}/g;

  const cards = document.querySelectorAll(
    ".feed-shared-update-v2, " +
      "[data-urn^='urn:li:activity'], " +
      ".occludable-update, " +
      "div[data-id^='urn:li:activity']"
  );

  const seen = new Set();
  const out = [];

  cards.forEach((card) => {
    const urn =
      card.getAttribute("data-urn") || card.getAttribute("data-id") || null;
    if (urn && seen.has(urn)) return;
    if (urn) seen.add(urn);

    const authorEl = card.querySelector(
      ".update-components-actor__title, " +
        ".feed-shared-actor__name, " +
        "span[dir='ltr'] > span[aria-hidden='true']"
    );
    const authorName = text(authorEl).split("\n")[0] || null;
    const headline = text(
      card.querySelector(
        ".update-components-actor__description, .feed-shared-actor__description"
      )
    ).split("\n")[0] || null;
    const profileLink = card.querySelector(
      ".update-components-actor__meta-link, .feed-shared-actor__container-link, a[href*='/in/']"
    );

    const bodyEl = card.querySelector(
      ".feed-shared-update-v2__description, " +
        ".update-components-text, " +
        ".feed-shared-text"
    );
    const postText = text(bodyEl);
    if (!authorName || !postText) return;

    const emails = postText.match(EMAIL_RE) || [];
    const externalLinks = Array.from(card.querySelectorAll("a[href]"))
      .map((a) => a.href)
      .filter(
        (h) =>
          /^https?:/.test(h) &&
          !/linkedin\.com/.test(h) &&
          !/lnkd\.in/.test(h)
      );

    const timeEl = card.querySelector(
      ".update-components-actor__sub-description, .feed-shared-actor__sub-description, time"
    );
    const counts = text(
      card.querySelector(".social-details-social-counts")
    );
    const likes = counts.match(/([\d,]+)\s*(?:reactions?|likes?)/i);
    const comments = counts.match(/([\d,]+)\s*comments?/i);

    const activityId = urn ? (urn.match(/(\d{10,})/) || [])[1] : null;
    const postUrl = activityId
      ? "https://www.linkedin.com/feed/update/urn:li:activity:" +
        activityId +
        "/"
      : location.href.split("?")[0];

    out.push({
      kind: "feed_post",
      post_urn: urn,
      post_url: postUrl,
      author_name: authorName,
      author_headline: headline,
      author_profile_url:
        profileLink && profileLink.href
          ? profileLink.href.split("?")[0]
          : null,
      post_text_raw: postText,
      contact_email: emails.length ? emails[0].toLowerCase() : null,
      has_email: emails.length > 0,
      external_apply_url: externalLinks.length ? externalLinks[0] : null,
      engagement_likes: likes
        ? parseInt(likes[1].replace(/,/g, ""), 10)
        : null,
      engagement_comments: comments
        ? parseInt(comments[1].replace(/,/g, ""), 10)
        : null,
      raw_metadata: {
        posted_text: text(timeEl).split("·")[0].trim() || null,
        all_emails: emails.map((e) => e.toLowerCase()),
      },
    });
  });

  return out;
})();
