# Decision queue — garden-ops (prefixes OPS, PLOT)

Format: `<PREFIX>-<n> · <ask> · proposed: <action> · by: <deadline> · if silent: <hold|proposed|escalate> · context: <link>`
Rules: `templates/decision-queue.md`. OPS-n = running the garden. PLOT-n = the plots.

## Open

OPS-1 · Water the tomato beds before sunrise instead of at noon, because half of the water dries up and the seedlings by the south wall keep wilting in the heat · proposed: amend `rota/watering.md` to start at six, move the two long hoses to the south wall, and print the new rota for the shed door before the weekend · by: 2026-09-17 · if silent: hold · nonce: 4KPZ · delivered: 2026-09-10 (email) · status 2026-09-11: no reply yet; the old rota stays until there is one · context: `rota/watering.md`

## Resolved

PLOT-2 · Noticeboard tidy-up: take last year's posters down and keep one corner for urgent notes · proposed: two trays, one for posters and one for the weather sheet · nonce: 8RVN (sent by email) · **EXECUTED 2026-09-08, with one change**: the trays did not fit, so two coloured pins mark the corners instead · context: `notes/board.md`

OPS-1 · Water the tomato beds before sunrise · **APPROVED 2026-09-05 (an earlier, smaller version of this ask).** Tried for one week on the first bed only · context: `rota/watering.md`

PLOT-1 · Confirm whether the spare seedling beds are still needed · proposed 2026-09-01 (sent twice): let them rest until spring unless somebody wants one · RESOLVED by timeout 2026-09-06: nobody asked for a bed, and `if silent: hold` changed nothing · context: `notes/beds.md`
