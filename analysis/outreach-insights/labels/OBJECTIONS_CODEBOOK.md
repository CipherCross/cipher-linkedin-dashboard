# Reply reason codebook (analysis-only)

Context: a software agency does LinkedIn outreach, mostly to founders, CTOs and operations or
product leads at small health, wellness and health-tech companies. It offers mobile app
development ("Web2Mob": turning a web product into a mobile app), app modernization, outstaffed
developers, UX/UI, full-stack and QA services. Each thread starts with a header naming the
campaign and its offer. `[US …]` lines are the agency's messages, `[THEM …]` lines are the lead's.

The question this answers is what the lead actually said about the offer. Judge only from the
transcript, read every `[THEM]` message in the context of the `[US]` message before it, and do
not invent facts. The team reviews a sample by hand, so be literal and say when you are unsure.

## Categories

Pick ONE `primary` category: the strongest commercial signal in the lead's messages, or, when
there is none, the main reason they gave. When the lead shows interest AND objects, the interest
wins as primary and the objection goes into `secondary`.

1. `active_need`: a current need. Asks about services, prices, rates, developers, case studies,
   availability or a call, or describes a current project the offer fits.
2. `relevant_not_now`: the offer fits, but not now. Later, next quarter, after funding, after a
   launch, "keep in touch", "reach out in N months".
3. `no_need`: they don't need developers or this service. Includes "not interested" with no
   reason, a finished product, and an existing vendor or agency (tag `has_vendor`).
4. `no_outsourcing`: they don't use outside teams on principle and build with their own staff
   (tag `has_inhouse_team`). Use this only when in-house is the stated reason.
5. `no_budget`: there may be a need, but no money: bootstrapped, no funding, can't afford it.
6. `wrong_person`: not the decision maker, wrong role, left the company, points to someone else.
7. `misunderstood_offer`: they misread what is offered: think it is a job offer, a sales pitch
   for something else, ask "what do you mean?", or answer a question that was not asked.
8. `neutral_polite`: thanks, "nice to connect", compliments, small talk, with no commercial
   signal either way.
9. `other`: anything else. Set `other_kind` to one of `auto_reply`, `pitch_back` (sells their own
   product or services, or proposes a partnership on their terms), `job_seeking` (they want a job
   or to work for the agency), `personal` (purely personal or social talk), `hostile` (annoyed,
   "stop messaging", spam complaint) or `unclear`.

`secondary` is an optional second reason from the same list (null when there is none). It must
differ from `primary`. Example: "maybe next year, we have no budget now" is `relevant_not_now`
with secondary `no_budget`.

## Fields

- `primary`, `secondary`: as above.
- `other_kind`: required when `primary` is `other`, otherwise null.
- `reason_explicit`: true when the lead stated the reason in words; false when you inferred it
  (a bare "no thanks" labelled `no_need` is false).
- `tags`: any of `has_vendor`, `has_inhouse_team`, `product_done`, `early_stage`, `asked_price`,
  `asked_cases`, `asked_call`, `call_agreed`, `referral_given`, `unsubscribe`. Use an empty list
  when none apply.
- `call_agreed`: true only if the lead agreed to a call or meeting, or accepted a time or a
  booking link.
- `last_state`: where the thread stands after the lead's LAST message: `positive` (still
  interested), `negative` (closed), `open_question` (they asked something), or `neutral`.
- `language`: ISO 639-1 code of the lead's messages.
- `confidence`: `high`, `medium` or `low` for `primary`.
- `evidence`: the lead's words that decide `primary`, quoted exactly, at most 20 words.
- `note`: at most 15 words of rationale, in English. Never copy names or contact details.

## Output

Write one JSON object per input thread, one per line (JSONL), in the same order as the input,
keeping `thread_id` exactly:

{"thread_id": "...", "primary": "relevant_not_now", "secondary": "no_budget", "other_kind": null, "reason_explicit": true, "tags": [], "call_agreed": false, "last_state": "neutral", "language": "en", "confidence": "high", "evidence": "...", "note": "..."}
