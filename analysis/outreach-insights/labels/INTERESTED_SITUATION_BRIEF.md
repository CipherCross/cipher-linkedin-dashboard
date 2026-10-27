# Interested-company situation check (analysis-only)

A software agency (mobile apps, Web2Mob = turning a web product into a mobile app, app
modernization, UX/UI, full-stack, QA, outstaffing) did LinkedIn outreach to small health,
wellness and health-tech companies. Each input line is one lead who replied (some showed interest,
some did not; judge each on its own and never assume interest). The goal is
to describe the company's product situation **at the time of the conversation**: did they have
an app, how old or current was it, did they have only a web product, were they building
something new, and what did they say they needed.

## Sources, in this order

1. The transcript (`[US …]` = agency, `[THEM …]` = lead). What the lead said about their product
   outranks everything else. Note the conversation date.
2. The Airtable fields in the line (`website`, `web_app_link`, `company_summary`, `site_info`,
   `our_hook`, `employees`, `founded`).
3. Public web checks of the COMPANY (never research the person): the company website, the
   Apple App Store and Google Play listings (app name, platforms, last update date, release date
   if shown, rating count). Use WebSearch / WebFetch. Spend at most ~4 lookups per company.
   If a lookup fails or the company cannot be identified, say so — never guess.

## Fields (one JSON object per input line, same order, `thread_id` copied exactly)

- `company`: company name as best identified.
- `product_type`: `mobile_app` (has a live native or cross-platform app), `web_app_only` (a
  logged-in web product, no app), `website_only` (marketing site, no product found),
  `in_development` (product not launched yet), `service_business` (clinic, coaching, consulting;
  no software product), `unknown`.
- `app_platforms`: e.g. `ios+android`, `ios`, `android`, `none`, `unknown`.
- `app_last_update`: `YYYY-MM` from the store listing, or null.
- `app_status`: `none`, `new` (first released within 12 months before the conversation),
  `maintained` (updated within 12 months before the conversation), `outdated` (no update for
  12+ months, or the lead/our message calls it old or legacy), `removed` (listing gone), `unknown`.
- `design_signal`: `dated`, `modern`, `redesign_wanted`, `unknown`. Only from text evidence: the
  lead or the agency's message about the design, a store listing saying "new design", website
  copyright year, an obvious template builder, screenshots descriptions. You cannot see pages, so
  default to `unknown` and never invent a visual judgement.
- `need_stated`: what the lead said they need or asked for, in at most 15 words (English).
- `situation`: one sentence (max 30 words, English) describing their product situation and why
  the offer touched it.
- `offer_fit`: which agency service matches: `web2mob`, `modernization`, `new_app_build`,
  `ux_ui`, `dev_capacity` (more developers / backend / full-stack), `qa`, `other`, `unclear`.
- `sources`: short list of what you used, e.g. `["transcript", "apps.apple.com", "site"]`.
- `confidence`: `high`, `medium`, `low`.

Write JSONL. Never copy personal names or contact details into any field.
