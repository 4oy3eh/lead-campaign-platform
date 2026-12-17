# Create Session Handoff Document

Create a handoff document before ending this session.

Analyze everything we've worked on and write `.claude/HANDOFF.md` with:

1. **Goal** — what we're building overall
2. **Current State** — what's done, what's in progress, what's blocked
3. **Next Steps** — exact numbered actions for the next session
4. **What Didn't Work** — approaches tried that failed (most important!)
5. **Files Modified** — list of changed files and what changed
6. **Important Context** — anything non-obvious the next agent must know
7. **Verification** — command to confirm current state works

Keep it under 200 lines. Be specific — vague handoffs waste time.

After writing, confirm the file path and tell me to start next session with:
`claude .claude/HANDOFF.md`
