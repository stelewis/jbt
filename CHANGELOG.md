# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Reconcile overlapping bank and card records, review source revisions, and record corrections and transfers without editing generated output.
- Book individual lots, pooled cost, cost transfers, and corporate actions. Ambiguous order or missing basis blocks publication.
- Publish reconciled Parquet tables, a summary, and a Beancount projection for supported records. Verify a pinned build from retained inputs with the recorded `jbt` and importer versions.
