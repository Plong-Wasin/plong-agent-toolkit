---
name: peer-compare
description: Research how comparable products, open-source projects or standards solve the same problem, compare that with what the user's own system does today, and recommend what to do. Use when the user asks "how do others do this", "what do Linear/Jira/Notion/GitHub do", "compare with competitors", "what is the best practice here", or before choosing a design for a feature users see; also on /peer-compare.
---

# Peer compare

Answer one question: given how comparable systems solve this, what should we do, and why. Findings come from sources you read, not from memory.

## 1. Pin the question and the own system

- Write the question in one sentence and the decision it feeds ("how should the history dialog show a past version").
- Read the user's own code or docs first and record what it does today, each fact with `file:line`. A claim about "mine" without a line is inferred; label it so.
- Check the repo's glossary and ADRs: a question they settle is not researched again.

## 2. Pick the peers

- 3 to 6 systems a user of this product would compare it with: direct competitors, the open-source project closest in design, and a standard if one applies.
- Say in one line why each is a peer. Drop a peer that does a different job.

## 3. Gather, read-only and cheap

- Give each peer (or group) to a fact-finding subagent on the cheapest model that can read a web page; read-only; no edits.
- Tell it: primary sources only (official docs, help center, release notes, source code); return a table row per peer with the source URL; mark every claim `verified` (it read the page) or `inferred` (snippet, forum, memory) or `not found`; a 404 or a search snippet alone is `not found`, never a fact.
- Privacy: queries and briefs carry no names, project, email, customer or code of the user's system. Describe the problem generically.
- Several searches go out in one turn.

## 4. The table

One table, columns chosen for the question (for a UI: what the screen shows, how many steps, error and empty states; for a model: shape, limits, permissions). Each cell is `verified`, `inferred` or `not found` with its URL. A peer with no verified row stays in the table as "not found"; do not fill it in.

Add one line: what nobody does is a finding ("no peer does X"), not a reason to skip.

## 5. Compare with the own system

For each row that matters: same, better, worse, or missing, with the own `file:line`. Look for what the user's system should cut as well as what it lacks. Check that the capability set a user would compare is covered, not only the data model.

## 6. Recommend

- One recommendation first, then at most two alternatives, ranked.
- Each carries the reason (which verified rows support it), the cost, and what it leaves out.
- Say what is still unverified and could change the answer.
- If peers disagree, say which one the user's product should follow and why (audience, constraints), instead of listing all.

## Output

Lead with the recommendation, then the table, then the comparison, then open gaps. Keep it short; the reader acts on it. Write in the language the user writes in. When the result is for other people, offer to save it as a document in the repo's usual place for such notes; do not write it elsewhere unasked.
