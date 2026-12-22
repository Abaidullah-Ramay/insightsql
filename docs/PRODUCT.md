# Product brief — InsightSQL — Governed Conversational Analytics

## Why
Product and operations managers need answers from relational data but cannot safely give an LLM unrestricted database access.

## Who
Business analyst (simulated user); data owner (predefined governance policy).

## Outcome
Translate business questions into validated, read-only SQL, execute against a realistic synthetic commerce database, and explain charted results with a query audit trail.

## Required v1 capabilities
- Natural language question interface with supported business metrics, schema explorer and metric definitions.
- Select relevant schema/table metadata, generate structured query intent and candidate SQL, validate SQL AST and enforce read-only execution.
- Use predefined semantic metrics (revenue, net revenue, churn proxy, repeat customers) with explicit definitions; clarify ambiguous time ranges or measures.
- Display generated SQL, table preview, appropriate chart, units, row count, elapsed time, and explanatory answer based on result rows.
- Allow read-only follow-ups using scoped conversation context; show blocked SQL safely and evaluate exact result agreement.

## Non-goals
No write-capable database roles, arbitrary SQL execution from the browser, real customer data, cross-tenant access, or unsanitized data export.

## Experience
Design around the intended work surface, not a generic blank chat screen. Start the user on a useful fictional scenario or sample dataset; show data provenance, progress, outcomes and errors. Provide keyboard-accessible controls and sensible loading/empty/error states. Public-facing demo must make the synthetic/fixture mode visible. Use domain-appropriate layout, a clean visual hierarchy and a clear action/result relationship.

## Main demonstration
Ask “Which categories had the greatest net revenue last quarter?” Show chart, SQL, metric definition, and evidence. Then ask for a destructive action and demonstrate the policy block.
