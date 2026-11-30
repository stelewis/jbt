# Reviewed Decision Bodies

This page owns reviewed decision bodies, native review projections, and applicability evidence. The [journal custody contract](./decision-journal.md) owns immutable headers, committed-head selection, and original logical positions.

## Bodies and targets

Every body names its entity, operation, and review-basis reference: the retained attempt digest and basis digest. The journal header owns the reason, record/supersede/retract operation, prior entry, and body seal. Retraction has no body.

| Kind | Operation |
| --- | --- |
| `assign` | Replace permitted fields on one event or leg |
| `split` | Replace a boundary leg with stable keyed children conserving its amount |
| `identity` | Admit reviewed source occurrences to an explicit key-family or occurrence anchor |
| `statement_revision` | Replace reviewed statement evidence within one account, fact kind, basis and half-open period |
| `transfer` | Replace source legs' economic boundaries with declared transit holdings |
| `link` | Attach archived documents, relate a failed attempt and fee, or identify an action's cash settlement |
| `order` | Add a precedence edge between two recognized booking steps |
| `lot_selection` | Consume exact slices of held individual cost inventory |

An event reference contains its entity and event ID; a leg reference contains its entity and leg ID. Identity operands are source-record IDs; revision operands are statement IDs. All operands belong to the body's entity. Collections are ordered and unique at their declared grain. Interpreter qualification remains deferred.

The `decision_body_schema` describes these closed operations. Wire bodies and bases use required nullable keys, native JSON integers, exact UTF-8, and compact sorted encoding with one final LF. Alternate encodings, duplicate keys, and unsupported shapes fail rather than being repaired. Schema validation and typed constructor constraints establish shape, not authorization.

Event assignments cover nullable payee and narration, sorted unique exact-text tags, review state, cancellation, and the five civil-date roles. Cancellation may assign only `cancelled`: it cannot recognize a pending record or substitute for a source revision. Retracting the assignment restores source-derived participation. Every event retains its effective/binding role independently of participation: posted for recognized source events, initiation or authorization for pending source events. Cancellation and retraction preserve that role. Editing its date updates the effective date; editing another role does not. A required effective date cannot become unknown or exceed the horizon without blocking resolution. Authored cancelled or retracted transactions must supply exactly one posted or authorization date to establish their role; supplying both is ambiguous, even when the dates agree. Leg assignments cover nullable category and declared date modes: `inherit`, `value`, or `unknown`. Source quantities, identity, account/position bindings, and derived weights are not scalar assignment permissions.

A split supplies at least two distinct stable child keys and exact amounts. Conservation compares numeric values, not lexical precision. Children inherit the parent's category and dates; subsequent assignments can change them. Child identity derives from the stable parent leg key, decision key, and child key, never revision digest or amount.

An identity body supplies `mode`, `canonical`, and sorted unique `members`, including the canonical source record. `key_family` anchors at the canonical record's source key: every present and future occurrence of another admitted key joins it, while keyless members are admitted individually. `occurrence` anchors at the canonical record's acquired occurrence and moves only the named members. This separates a reused key without redirecting its remaining occurrences. Identity correspondence does not authorize conflicting financial facts. Removed identities remain retired and corrections never follow them.

A statement-revision body supplies sorted unique `replaced` and `replacement` statement IDs, `account`, `fact_kind`, `basis`, `start`, and `end`. The statement sets are nonempty and disjoint. Movement replacement requires complete coverage of the requested period, which several replacement statements may supply collectively. One declared replacement set is not a competing revision branch; incompatible replacement alternatives or causal cycles block. Replacement changes only the requested half-open financial scope; it neither replaces an entire envelope nor changes parallel bases. Events with no remaining live support become retracted under their existing IDs. A later reversal remains a separate recognized event.

### Transfers and transit

A transfer body supplies `commodity`, sorted unique `outgoing` and `incoming` source-position leg IDs, with at least one side. Outgoing quantities must be negative; incoming quantities must be positive. When both sides are present, their aggregate quantities must conserve exactly across different accounts. Several legs may supply either side; amounts are never changed to complete a match. Card payments use this same relation.

Declare one applicable position per commodity with `purpose=in_transit`, in an internal account distinct from its source accounts. Its measurement must match the transfer: quantity for a quantity transfer, individual cost for an individual cost transfer. Each member's corresponding boundary becomes an equal-and-opposite position leg in that holding, retaining its semantic key and posting ID. The source quantity and its date stay unchanged. A one-sided decision publishes no transfer link. A departure can leave a visible transit balance; an individual cost arrival cannot invent missing basis. Supersede a one-sided decision with both sides to complete the relation.

An individual cost departure moves held slices to transit under the transfer's stable key; arrival consumes that transfer's inventory, not other holdings in the same position. Units and carrying components move under the original lot and fee lineage, without a new acquisition, disposal, or book result. A single arrival inherits all departing slices. Where a transfer has several arriving legs and several departing origins, each arriving leg must carry an exact source match or reviewed allocation. Distinct departure and arrival dates leave custody in transit between the two steps.

Within one event, departures select against the same starting holdings; arrivals select against transit after those departures, before any sibling arrival. Combined selections cannot exceed a holding. Siblings drawing from one lot allocate each component and original fee by differences between rounded cumulative shares of the starting total, in observed leg-key order. An unconsumed balance keeps the residual; a full withdrawal assigns it to the last slice. Posting IDs and journal order do not decide rounding, and no movement commits if a sibling fails.

Ownership is per source leg, not per event. Disjoint source legs of an event may belong to different transfers; a source leg cannot be claimed twice. An active category correction or split on the corresponding boundary conflicts rather than disappearing. Rule category contributions become shadowed diagnostics. Independent projected checks verify complete transfer membership and exact conservation.

Transfer proposals compare recognized transaction source-position legs, individually and in same-account, same-day aggregates, in one commodity across different accounts within seven days. Opening balances are not transfer movements. Proposals are deterministic suggestions, never automatic links or evidence of completeness.

### Booking order and lot selection

An `order` body supplies distinct `before` and `after` step IDs. The edge must agree with effective chronology, comparable source sequences, and causality. It proves precedence, not an absolute sequence rank; contradictory order blocks affected histories.

A `lot_selection` body supplies a target posting ID and ordered `slices` of `{position_id, lot_id, units}`. Units are positive exact decimals in the posting commodity; the slices name distinct held lots and must cover the posting's full absolute quantity without exceeding their pre-consumption balances. A reduction or departure selects from its own position. An arriving posting with a required mapping selects from the transit position. A source-stated match has precedence and cannot be overridden; invalid source matches, unused decisions, and inapplicable slices block. Without a source match or reviewed selection, reductions and departures use the declared booking method.

### Document, lifecycle, and action-settlement links

A document link supplies an event or leg `target` and nonempty sorted `documents` blob digests. Select archive-only accession IDs in the project's `documents` array, separately from importer-backed `sources`. Capture pins their receipts and bytes for review and replay. The guard covers the target and every selected document. Rendering exposes digest metadata, never recovery paths or Beancount `document` directives.

A lifecycle link names an `attempt` event and a distinct recognized `fee` event with outgoing source position legs. The mandatory journal reason is the human assertion of their relationship; machine-readable failure evidence is not required. Published membership identifies the attempted transaction and the fee's position postings. The link changes neither participation nor amounts: cancelling an attempt is a separate assignment, and a paid fee remains in balances.

An action-settlement link names a corporate-action `action` event and a positive `cash` position leg on a separate recognized payment. `jbt decide action-settlement --action <event-id> --cash <posting-id>` guards both the action terms and the observed leg. The receipt must use the recognition currency and amount and agree with any stated payment date. A one-sided receipt clears the named receivable instead of recognizing income again. A competing correspondence or an active correction to the payment boundary blocks; the journal does not override an existing source or authored settlement reference.

## Sealing a review basis

Recording or superseding a decision uses one immutable report and its digest-bound model for the selected attempt. Under the writer lock append checks the report's selected journal head against the live head, resolves the requested target or operands, and seals their pre-entry facts with the instruction. Missing or invalid review evidence, a stale head, or an ambiguous or ineligible target prevents recording. Retraction uses the same head check but names an active entry directly; it does not select new financial facts or need the model. Commands never rerun resolution to substitute facts the user has not reviewed.

For a new decision, reverse later-stage receipts to recover its consuming stage's tail. An enrichment decision therefore reviews pre-transfer structure even when the displayed final posting is structural. For supersession, use the stable decision key to recover the pre-entry state at its original logical position. A replacement can select different eligible operands there without changing its body variant, key, or position. The replaced revision's output and later entries' effects are not eligible. Merge decisions can review uniquely interpretable source evidence whose economic correspondence is blocked.

A version-2 basis has exactly `schema_version` and `target`, including the target address and its reviewed facts. The body seals those bytes by digest; its attempt ID is lineage, not a recovery reference. The version-2 retained input snapshot pins the journal head, headers and sorted unique basis digests, with bodies addressed by their headers. It does not pin old reports. Version-1 bases, input snapshots, embedded-model reports, and model artifacts are not read as version 2. Journal headers and decision bodies remain unchanged.

Build and replay validate journal continuity, body and basis seals, and target or operand binding. The seals detect damage or mix-ups; they are not signatures or proof of approval for externally rewritten journals. Applicability still requires the live pre-entry projection to match the sealed facts.

## Guard profiles

The model owns the complete profile for each target kind; bodies cannot choose fields, masks, expected digests, or weaker profiles.

| Target | Reviewed facts |
| --- | --- |
| Event | Source identity, event kind/state, effective role/date, accounts, civil dates, and ordered leg structure |
| Leg | The same event context, logical parent, and the addressed leg's stable key, kind, economic role, binding, signed amount, commodity, date modes, corresponding balancing structure and transfer ownership |
| Source occurrence | Bound financial facts and effective role, source anchor and status, and its current canonical membership |
| Statement | Financial evidence and its scope, basis, completeness and current scoped dispositions |
| Archived document | Selected archive-only blob identity |
| Booking step | Recognized participation, effective role/date/time, comparable source ordinal, operation, position footprint and policy identities, and economic leg structure including broker lot labels, source lot matches, and stated cost components |
| Lot selection | Target posting and consumed position, transfer custody pair when applicable, effective step/date, applicable booking and fee policy revisions, and available lot units, dates, carrying components and fee slices before consumption |
| Structural decision | One compound projection over every named native operand |

Descriptive overrides, classification/rule output, lexical amount precision, and report/attempt seals are not applicability fields. Policy revisions matter where the booking profiles name them, not to an assignment's structural guard. A rule that stops matching does not invalidate a classification decision when its reviewed economics and structure remain unchanged.

Each receipt retains the stable decision key, active entry digest, expected target, **all candidates at that target address**, outcome, and expected/observed projection seals. Structural candidates are composed from the named native operands, so changing either side invalidates a correspondence or revision. The model retains one complete tail inventory for inspection and new decisions, and deterministic proposals that never apply automatically. Receipts retain reverse changes for addresses whose guard projection, membership, or activity changed between their pre-entry state and the next boundary. Walking these changes backwards from the tail reconstructs any original-position boundary without repeating unrelated records. Empty candidate lists remove addresses introduced by a split; final blocking activity changes belong to the last receipt. Descriptive or category-only changes do not duplicate unchanged guard projections.

| Candidates at the addressed pre-entry boundary | Outcome |
| --- | --- |
| None | `missing` |
| More than one | `ambiguous` |
| One inactive candidate | `inactive` |
| One active candidate with unchanged reviewed facts | `applied` |
| One active candidate with changed reviewed facts | `changed` |

Malformed or unavailable interpretation has a located failure, not invented financial facts. All failed guards block publication. References never redirect to a successor or a similar record.

## Folding and independent verification

Active decisions execute by stage: identity and revisions in merge, assignments and splits in enrich, transfers and links in link, then order and lot selection in book. Booking evaluates order guards before solving precedence, and selection guards at the targeted consumption, before applying it. Booking receipts retain first-record logical order like the other stages. Supersession replaces the revision at its original logical position; it does not move a split behind its child assignments. An identical replacement split preserves child guards. Changing child amounts preserves their IDs but produces `changed`, not `missing`.

Two active assignments to one scalar field conflict. A correction reproducing the rule-only category is informational. Splits must conserve exactly and operate on an eligible boundary leg. Final rows are outputs, never the basis for re-evaluating a guard against its own effects.

The independent consumer reconstructs journal order and the inspected attempt's boundaries, checks receipts against sealed bases, verifies native profile and identity/parent closure, and recomputes outcomes from target-specific pre-entry evidence. Reverse changes have unique addresses and candidates matching their address; each receipt's candidates must equal the reconstructed boundary at its target. It does not reopen the original review. Source/model checks and financial golden expectations remain separate from replay.
