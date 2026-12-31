# Project Alpha Launch Readiness Notes
Attendees: Backend, Mobile, QA. Target release window: January 20.
Launch blockers: public API rate limiting must enforce 120 requests per minute per API key, and retry backoff headers need integration tests. Uptime SLA target is 99.9 percent with automated pager alerts firing if error rates exceed 1 percent for 5 consecutive minutes.
Action items: freeze schema migrations on Friday, verify canary rollback script, and publish updated API changelog docs for partner developers.
