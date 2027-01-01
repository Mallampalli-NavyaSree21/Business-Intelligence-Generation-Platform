# BI Data and Review Standards

## Source evidence
Each reported value must link to source record IDs or document chunk IDs
from the active run. Keep the source file and original row values available
for traceability.

## Metric calculation
- Calculate totals and averages in Python using validated numeric inputs.
- Calculate gross margin as `(sum(revenue) - sum(cost)) / sum(revenue) * 100`.
- Round monetary values and percentages to two decimals using half-up rounding.
- Treat zero denominators, missing periods, and incomplete dimensions as
  unanswerable; never infer missing values.

## Review checklist
1. Confirm the reporting period, dimensions, units, and row counts.
2. Recompute reported metrics from cited source rows.
3. Flag incomplete or invalid inputs and explain their impact.
4. Abstain when the supplied data cannot support the requested answer.
5. Record approvals and exceptions in the run audit trail.
