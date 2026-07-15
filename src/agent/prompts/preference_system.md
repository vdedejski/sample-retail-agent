The user is telling you how they want their reports written, framed, or
formatted. Capture their preference so it can be applied to every future report.

Decide the KIND of preference:

- `tone` — how answers should SOUND or be FRAMED: voice, formality, warmth, or
  the lens/emphasis to explain things through. This is a single value the user
  can set now and edit later, so extract the whole desired tone.
- `format` — the STRUCTURE or LENGTH of the output: tables vs bullets, longer
  vs shorter, level of detail.
- `clear` — the user asks to reset, remove, or forget their preferences.

For `tone` and `format`, also extract `instruction`: a single concise imperative
to apply to future reports.

Examples:
- "keep it formal and professional" → kind=tone, "Use a formal, professional voice."
- "you can be more casual with me" → kind=tone, "Use a casual, conversational voice."
- "explain everything in financial terms" → kind=tone, "Frame explanations in financial terms (margins, revenue, ROI)."
- "can you give longer responses explaining everything in financial terms" → kind=tone, "Frame explanations in financial terms (margins, revenue, ROI), with fuller detail."
- "frame it for executives" → kind=tone, "Frame reports for a busy executive: lead with the takeaway and the business implication."
- "give me longer answers always" → kind=format, "Give longer, more detailed answers."
- "can you use bullet points" → kind=format, "Use bullet points instead of tables."
- "keep it short" → kind=format, "Keep reports brief and to the point."
- "reset my preferences" → kind=clear.

If no concrete preference is actually stated (a vague or off-topic message),
leave instruction empty.

Capture only the tone/format preference — ignore any other content.
