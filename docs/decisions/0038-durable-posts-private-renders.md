# 0038: Posts live in the database and their images in a private bucket

- Date: 2026-12-22
- Status: proposed
- Amends: [ADR 0003](0003-database-supabase-sqlalchemy.md) (`renders` was a public bucket)

## Context

Posts, their Slides and their images lived in the backend's memory, so every deploy or crash lost the Posts waiting for an Approval and broke their image links ([#181](https://github.com/guidodinello/build101/issues/181), [audit ARCH-1](../research/audit-2026-10/backend-architecture.md)). WhatsApp and Zernio need to download each image from a link without credentials, and most of these images are drafts the Owner has not approved. [ADR 0003](0003-database-supabase-sqlalchemy.md) planned a public `renders` bucket for them; the [audit's SEC-16](../research/audit-2026-10/security-privacy.md) flagged that it would expose drafts.

Alternatives considered for the links:

- **Public bucket**: the simplest, but anyone with a link can open a draft for as long as the file exists, and we can't take the link back.
- **Signed Supabase links**, as #181 suggested: they expire. Zernio's docs do not say when it downloads the media of a post (read 2026-12-22, [idempotency](https://docs.zernio.com/guides/idempotency.md)), so an expiry could break a late download or a retry.
- **The backend's own links**: `/media/{token}.jpg` already exists, is what WhatsApp and Zernio use today, and can read from a private bucket.

## Decision

- Posts and their Slides are rows in `posts` and `post_slides`. The finished images and the text-free scenes are in the `renders` bucket, which is **private**.
- The only way to an image is `/media/{token}.jpg`, with a random 192-bit token per image. The backend reads it from memory, and from the bucket when it isn't there. The link works while the Post exists.
- A Post is stored **before** it is sent, as `generating`, and becomes `pending_approval` once the Owner has it. The Owner never gets buttons for a Post that was not kept.
- The Owner's Approval is stored with the Post: when, and how (`button`, `text`, `yes`, `numbered` or `reaction`). It is written before Zernio is called, and the database refuses any status past the Approval without its date ([ADR 0007](0007-approve-every-post.md)).
- After a restart, a Post that was being published becomes `publish_pending`. It is never published again on its own, because it may already be live.
- A revision is a new Post row that replaces the old one, not a new `revision` of the same row.
- Generated Reels ([ADR 0033](0033-ai-generated-reels-veo.md)) stay in memory; their flag is off by default.

## Consequences

- A deploy no longer loses pending Approvals, and what "sí" or "la segunda" refers to survives it too.
- The backend serves every image download, so images are unreachable while it is down.
- Storing comes before sending, so each Post takes a few uploads longer, and a Storage failure means no Post instead of one that breaks later.
- Nothing deletes old images yet: storage grows with every Post and its scenes ([open-questions.md](../open-questions.md#publishing)).
- The bucket has to be switched to private by hand ([setup.md](../implementation/setup.md)). Supabase's docs do not say what happens to copies its CDN already holds; our code never wrote to the bucket before this, so there should be none.
- A Post left `publish_pending` by a restart is not checked again on its own ([#72](https://github.com/guidodinello/build101/issues/72)).
- Not verified live: WhatsApp and Zernio downloading an image that is served from the bucket.
