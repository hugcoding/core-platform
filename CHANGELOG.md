# NAS Metadata Platform Changelog

## Unreleased

- SCRUM-218 stores versioned event assessments separately from corrections. Pulse separates assessed observations from pending investigations. Only confirmed changes supply an additional lifecycle signal.

- SCRUM-216 adds event categories and raw versus effective counts in PostgreSQL and CORE Pulse.

- SCRUM-216 distinguishes index maintenance from file changes and exposes correction history and review signals in CORE Pulse.

- SCRUM-215 adds optional daily NAS and OneDrive metadata checks with history in CORE Pulse.

## CORE 2.1.0 - Foundation

### Added
- CORE directory structure
- core/core.yaml manifest
- database/ structure
- docs/rfc structure
- docs/standards structure
- Integrity Engine view file

### Notes
Existing scanner and metadata worker remain in place.
No pipeline behavior changed in this release.
