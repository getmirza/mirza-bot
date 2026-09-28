# Mirza Social Content Plan

## Goal

Turn each approved daily blog topic into a small, channel-specific content package without publishing anything before admin approval.

## Quality Rollout

### Starting 2026-09-21

- Reject broad AI overviews before publication.
- Require one narrow reader problem, a runnable example, expected output, and a run command.
- Require at least three direct sources, preferring official documentation, repositories, release notes, and papers.
- Require explicit limitations, failure modes, tradeoffs, and cases where the approach should not be used.
- Keep admin approval as the final publication gate.

### Week 1

- Add a research task before article drafting so source selection is independent from prose generation.
- Show the proposed angle, reader outcome, evidence plan, and source list in the approval message.
- Record rejection reasons to tune the topic selector and quality thresholds.

### Week 2

- Generate social drafts only from an approved article and its verified sources.
- Measure article clicks, saves, meaningful replies, and completed examples rather than raw posting volume.
- Review the three editorial pillars weekly and adjust their share using observed usefulness.

## Editorial Pillars

1. New tools in practice: explain and analyze a current tool, include a runnable code sample, and show notable work built by others.
2. Models and possibilities: curate useful models by task and demonstrate what can be built with them.
3. Building in the AI era: product development, AI-native startups, open-source strategy, project analysis, and practical contribution paths.

The scheduler should rotate pillars and persist the last-used pillar so one theme cannot dominate consecutive days.

## Daily Workflow

1. Research: collect primary sources, release notes, repositories, and concrete examples for the selected topic.
2. Draft the canonical Persian blog article with source links and one reproducible example where relevant.
3. Derive channel drafts from the approved article, never from an independent generation:
   - X: one concise post plus an optional 4-6 post thread.
   - LinkedIn: 150-300 words, conclusion first, one practical takeaway.
   - Telegram: 250-500 words, compact tutorial or curated list, link to the article.
   - Instagram: 6-8 slide carousel script, caption, alt text, and a 30-45 second Reel script.
4. Send one approval bundle to the admin bot with per-channel preview, edit, approve, reject, and schedule actions.
5. Queue approved items per channel, record the external post ID, and retry only idempotent failures.
6. After 24 and 72 hours, collect reach, saves, clicks, comments, and article conversions.

## Implementation Phases

### Phase 1: Draft and approval

- Add a `social_content` async Promptic task triggered only after an article is approved.
- Store a structured draft bundle with channel, copy, media brief, source article URL, status, and version.
- Extend the existing bot approval flow with per-channel and approve-all actions.
- Keep publishing disabled; export approved drafts for manual posting while tone and formats are calibrated.

### Phase 2: Scheduled publishing

- Add channel adapters behind one typed publisher interface.
- Start with Telegram, then LinkedIn and X; add Instagram only after its media and account permissions are verified.
- Use an idempotency key per article, channel, and content version.
- Add a durable queue, bounded retries, dead-letter state, structured logs, health metrics, and admin failure alerts.

### Phase 3: Feedback loop

- Import post metrics at 24 and 72 hours.
- Compare performance by pillar, format, hook, and channel.
- Recommend the next week's mix, but keep topic and publication approval with the admin.

## Definition Of Done

- One approved article produces valid previews for every enabled channel.
- Nothing publishes without explicit admin approval.
- Duplicate callbacks and worker retries cannot create duplicate posts.
- Each published item has a source article, external post ID, audit trail, and measurable outcome.
- A failed channel does not block the remaining approved channels.
