# Projects and Sharing

`jbt` software, private financial records and household analysis are separate. You can build a record without an analysis project, shared configuration or access to anyone else's files.

## Start with one independent record

Create a [private workspace](../user/quickstart.md#1-initialize-a-workspace) outside the software checkout for each natural or legal person whose record you manage. Keep its declarations, rules, manual entries and reviewed decisions together. Protect and back up its vault separately from Git.

Choose a distinct, stable `entity` in each workspace's `jbt.toml`. It appears as `entity_id` in the [published tables](../developer/outputs.md#analytical-tables). Keep it independent of directory names, household roles and filing status. Two workspaces can both call an account `checking`; the name alone neither connects the accounts nor distinguishes their owners.

## Add a private analysis project when needed

Identify the participating workspaces and the published tables each contributes. Read completed builds from those locations only. If a required member is missing, report the gap rather than silently shrinking the household.

Keep cross-project mappings and reporting decisions here, not in either person's workspace. The [household reporting guide](./analysis-boundary.md) explains how to count a joint account once without assigning ownership to the person supplying the data.

## Share declarations, not live state

Start with local files. If a second project needs the same merchant rules or instrument definitions, consider a shared declaration pack. This is a design for future reuse, not a prerequisite for household reporting.

A pack should contain only declaration files, pinned or copied into each project before the build. Validate the contents and schema before combining sources in declared order. A build must not fetch packs, run pack code or depend on another project's mutable files.

Use explicit namespaces and conflict rules:

| Kind | Composition rule |
| --- | --- |
| Shared instrument identities and aliases | Conflicting meanings fail; do not silently override identity |
| Rules and presentation conventions | Explicit ordered precedence, with local policy able to override shared policy |
| Account lifecycle, openings and coverage | Local to each financial record; never pack defaults |

## Add artifacts when there is a consumer

| Artifact | Initial home | Trigger for separation |
| --- | --- | --- |
| Pipeline and built-in importers | `jbt` | Already the software product |
| External importer | Independently pinned package when distribution or privacy requires it | A reviewed adapter has consumers outside the core release |
| Ledger project | Private input repository plus protected evidence storage | A record requiring independent custody |
| Shared declarations | Local declarations | A second consumer needs the same data |
| Analysis models | Private analysis project | A concrete question cannot be answered by existing outputs |
| Reference models and declaration resolver | A reference package alongside `jbt` | Independent consumers need a separate release or dependency boundary |
| Jurisdiction models | Private marts | The jurisdiction-package release gate below |

The reference package owns canonical staging, question-neutral intermediates, declaration resolution, and their conformance tests. Private analysis projects own declaration values and personal marts. Jurisdiction packages own jurisdiction/year-specific rules, declaration schemas, and policy tests.

Keep public mechanisms free of private data. Public importers require synthetic conformance fixtures; a private importer follows the same interface without disclosing institution-specific private details.

### Jurisdiction-package release gate

Develop and validate jurisdiction/year-specific marts privately before extracting `pta_tax_<jurisdiction>`. Independent reusable release requires all of:

- Validation against identified authoritative requirements and representative cases for the advertised scope, including failures and taxpayer elections.
- One completed filing cycle whose calculations, declarations, reconciliation to filed outputs, and limitations have received suitable jurisdictional review. Submission or authority acceptance alone is not proof of correctness.
- A demonstrated second independent use with materially different inputs, establishing that the shared model is not merely one taxpayer's incidental layout. Another run of the same filing is not second use.
- Versioned policy and declaration schemas, synthetic public conformance cases, documented supported years and exclusions, and an identified review/maintenance owner.

These are release gates, not prerequisites for implementing private models or full-system schemas. The filing cycle tests end-to-end fitness; the second use justifies abstraction. Neither replaces authoritative rule validation. Until all pass, models remain private marts rather than a generally reusable jurisdiction package.
