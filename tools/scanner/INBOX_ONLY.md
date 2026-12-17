# Inbox-only deployment

The opt-in configuration `inbox_only: true` never calls native terminal read or terminal show. Terminal identity is rechecked through the metadata inventory. Screen/stream content and catch-up are disabled; coverage is explicitly `inbox_only`, not full terminal coverage.

Both `content_handles` (permitted senders) and `inbox_handles` (permitted recipients) must be explicit nonempty arrays. Every recipient must also be in content_handles. The expected_incarnations map must pin every permitted handle to its current incarnation; mismatches are rejected before inbox access, including across ticks. Only inbox recipients are polled. Configure verified current runtime, incarnation and Run/generation bindings before launch; the historical config-v3.json is not a production allowlist. An identity or generation mismatch fails closed.

This mode does not install a response host, active consumer, sender identity, or assistant wake route. stdout_reader remains a durable manual-consumer helper. Service health and an enqueued notification do not prove a question was answered. Keep detection, actual read/claim, enqueue, consumption, and first action as separate evidence. Do not read prohibited terminal content through alternate routes.

Deployment must retain a pre-install archive and its hash. Install from the exact reviewed commit into a versioned release; use separate scanner and reader state. A rollback restores the previous executable and its matching scanner-state snapshot, while retaining reader claims/response receipts and post-deployment evidence. Reverting an unrelated merge from main does not revert the scanner patch.
