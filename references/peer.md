# Peer Collaboration & Co-Review

Reference for equal-footing collaboration with Codex: joint architectural design, doc/spec/rule co-review, trade-off debates, and open-ended second opinions. Uses `codex_run.py` purely as a reliable transport (`--mode read-only`, freeform Markdown, **no `--receipt`**).

## 1. Unanchored Framing

Form Antigravity's own initial assessment independently before reading Codex's reply, and keep that draft out of Codex's prompt to prevent anchoring or sycophancy bias.

Write the prompt file with:
- The user's raw goal, context, and stated constraints.
- **Sparse pointers** to every file in scope (use exact absolute paths when files span directories or live outside a Git repo).
- An explicit invitation to analyze independently from Codex's own strengths, challenge premises, call out blind spots, and name concrete trade-offs.

**Done when** the prompt conveys the full problem and source pointers with zero leakage of Antigravity's draft conclusions.

## 2. Dispatch as Freeform Transport

Start a **fresh thread** in `--mode read-only` without `--receipt` (leaving output as freeform Markdown):

```bash
~/.gemini/config/skills/codex-pair/scripts/codex_run.py start \
  --cwd /abs/project/or/common/dir \
  --mode read-only \
  --skip-git-repo-check \
  --prompt-file /abs/path/to/peer_prompt.md
```

- On Windows, invoke via `python <skill_dir>/scripts/codex_run.py ...` instead of relying on `+x` shebang.
- Omit `--skip-git-repo-check` when `--cwd` is already inside a Git repository.
- Keep default thread persistence so a `resume` rebuttal round remains available if needed; add `--ephemeral` only for quick one-shot questions that will never need follow-up.

## 3. Optional Cross-Examination (1 Round Max)

Compare Codex's independent analysis against Antigravity's own assessment:

- **Aligned or purely complementary**: skip straight to synthesis — do not spend an extra turn.
- **Substantive disagreement or tension**: run **at most one** `resume` turn on the same `thread_id` sharing Antigravity's contrasting position and rationale, asking Codex to steelman/rebut or refine where it genuinely disagrees (explicitly discouraging polite capitulation).

## 4. Fact-Check & Dual-Perspective Synthesis

1. Verify every concrete file, line, config, or behavior claim Codex made against the actual source files; drop or correct ungrounded claims before reporting.
2. Discard the `task -> thread_id` mapping and deliver an **outcome-only reply** in the user's language structured around:
   - **Consensus**: points both models independently converged on.
   - **Divergences & trade-offs**: genuine disagreements preserved intact with each side's rationale (never silently flattened into a single voice).
   - **Recommendation & decisions**: concrete next options requiring the user's call.

**Done when** factual claims are verified against source files, any substantive divergence was tested (at most 1 `resume` round) and preserved transparently, and the user receives clear options to decide.
