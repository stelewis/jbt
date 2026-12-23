# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Start private checking, card, savings and brokerage records from local evidence. Reuse confirmed bindings for overlapping downloads, then build Parquet tables and a summary through an explicit reporting date.
- Intake supported Interactive Brokers Activity Flex XML from the Client Portal. Reconcile trade-date cash and units separately, and book cost-tracked holdings from independently evidenced lots. Missing required comparisons or unsupported revisions block publication.
- Review retained attempts and record guarded corrections without editing generated output. Verify a pinned generation without the inbox or working documents.

### Fixed

- A crash during a journal append no longer blocks later builds and decisions on an abandoned staging file.
