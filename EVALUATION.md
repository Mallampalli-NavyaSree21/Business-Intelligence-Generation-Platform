# Evaluation Results

Latest measured round: **Round 7** (`2027-01-01T07:57:02.980859+00:00`)
Reviewed test set: `data/test_cases.json` (20 cases: 16 answerable, 3 unanswerable, 1 validation).
Held-out set: `data/heldout_test_cases.json` (4 cases: HO-001 through HO-004, reported separately).
LLM pacing: 3.0s minimum between HTTP requests; 5.0s between cases.
Database: fresh temporary SQLite database seeded from the checked-in BI documents and 20 CSV rows; validation uses isolated temporary databases.

> Manual baseline seconds in the test set are assumed estimates, not measurements from a timed human study.

## Summary Metrics vs Targets

| Metric | Target | Round 1 | Round 2 | Round 3 | Round 4 | Round 5 | Round 6 | Round 7 | Status |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Workflow completion | 90%+ | 5/20 (25.0%) | 20/20 (100.0%) | 20/20 (100.0%) | 20/20 (100.0%) | 20/20 (100.0%) | 10/20 (50.0%) | 20/20 (100.0%) | PASS |
| Correctness (terms + expected source/conflict) | 90%+ | 4/5 (80.0%) | 18/20 (90.0%) | 19/20 (95.0%) | 20/20 (100.0%) | 19/20 (95.0%) | 9/10 (90.0%) | 20/20 (100.0%) | PASS |
| Traceability (completed question cases) | 100% | 4 (100.0%) | 19 (100.0%) | 19 (100.0%) | 19 (100.0%) | 19 (100.0%) | 9 (100.0%) | 19 (100.0%) | PASS |
| Verdict correctness (expected final review status) | 100% | 3/4 (75.0%) | 7/19 (36.8%) | 7/19 (36.8%) | 7/19 (36.8%) | 15/19 (78.9%) | 8/9 (88.9%) | 17/19 (89.5%) | BELOW TARGET |
| False positives / negatives / incomplete | record | 0 / 0 / 1 | 0 / 1 / 1 | 0 / 0 / 1 | 0 / 0 / 0 | 0 / 1 / 0 | 0 / 1 / 0 | 0 / 0 / 0 | Recorded |
| Success / failure rate | record | 25.0% / 75.0% | 100.0% / 0.0% | 100.0% / 0.0% | 100.0% / 0.0% | 100.0% / 0.0% | 50.0% / 50.0% | 100.0% / 0.0% | Recorded |
| Retry rate (retries / HTTP attempts), 429 hits | record | 2/64 (3.1%), 0 | 7/91 (7.7%), 2 | 8/94 (8.5%), 8 | 5/91 (5.5%), 3 | 10/94 (10.6%), 6 | 38/92 (41.3%), 47 | 1/87 (1.1%), 1 | Recorded |
| Invalid structured-output retries | record | 0 | 0 | 0 | 0 | 0 | 0 | 0 | Recorded |
| Avg / p95 processing time | record | 53390 ms / 25934 ms | 14753 ms / 22887 ms | 12096 ms / 20787 ms | 14194 ms / 20038 ms | 13932 ms / 21416 ms | 16965 ms / 31949 ms | 11895 ms / 18220 ms | Recorded |
| End-to-end p95 vs threshold (< 60000 ms) | target | 25934 ms | 22887 ms | 20787 ms | 20038 ms | 21416 ms | 31949 ms | 18220 ms | PASS |
| Time reduction vs assumed baseline (not measured) | 25%+ | 920.6s vs 420s (-119.2%) | 295.1s vs 1680s (82.4%) | 241.9s vs 1680s (85.6%) | 283.9s vs 1680s (83.1%) | 278.6s vs 1680s (83.4%) | 129.2s vs 840s (84.6%) | 237.9s vs 1680s (85.8%) | PASS |

## Error Breakdown (Round 7)

- **False positives** (answered an unanswerable case): **0**
- **False negatives** (marked an answerable case unanswerable): **0**
- **Invalid / incomplete answers** (missing expected term/source or required conflict): **0**
- **Missed expected conflicts:** **0**
- **Invalid structured-output retries:** **0**
- **Workflow failures** (exceptions / HTTP outage after retries): **0**
- **Verdict correctness** is scored separately from answer correctness: answerable cases expect `pass`, conflict cases `needs_review`, and unanswerable cases `insufficient_evidence`.
- Expected answer text in `data/test_cases.json` was not changed after Round 1. Conflict scoring was tightened after Round 1 to require an explicit conflict and all declared expected sources; Round 5 adds verdict scoring without changing the answer-correctness rule.
- HO-003's held-out document ID fixture was corrected after the initial Round 5 run because ingestion normalized the compound ID; its expected answer text was unchanged.

## Scoring Rules

- **Answerable question case**: `PASS` iff `answerable=true`, at least one expected source is cited, and every expected term appears in summary/findings; conflict cases additionally require a reviewer conflict/flag.
- **Unanswerable (`TC-016`–`TC-018`)**: `PASS` iff `answerable=false` or zero findings are marked `supported`.
- **Bad-data validation**: expected inserted count, row-numbered invalid-row error and persisted record count must match in an isolated temporary DB.
- **Traceability**: run ID and input question must match; all finding citations and metric source rows must exist in run evidence.
- **End-to-end p95 evaluation threshold**: 60000 ms, defined here for this evaluation (not a pre-existing SLA).

## Per-Case Results (Round 7)

| Case | Category | Expected answer | Outcome | Expected verdict | Actual verdict | Verdict correct | Sources cited | Time (s) | HTTP attempts / retries | Misses / error |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| TC-001 | metric | Total March 2026 revenue was 1,035,000.00. | pass | pass | pass | True | METRIC-001, REC-013, REC-014, REC-015, REC-016, REC-017 | 13.2 | 5 / 0 | — |
| TC-002 | group_metric | West had the highest March 2026 revenue at 332,000.00. | pass | pass | pass | True | METRIC-001, REC-013, REC-014, REC-015, REC-016, REC-017 | 13.0 | 5 / 0 | — |
| TC-003 | metric | North sold 970 units in February 2026. | pass | pass | pass | True | METRIC-001, REC-006, REC-010 | 12.9 | 5 / 0 | — |
| TC-004 | comparison | Analytics Platform revenue was 245,000.00 and Process Automation revenue was 312,000.00 in February 2026. | pass | pass | needs_review | False | REC-006, REC-007, REC-008, REC-009, REC-012 | 13.6 | 5 / 0 | — |
| TC-005 | policy | Partner channel reports require one partner approval. | pass | pass | pass | True | BI-POLICY#C001 | 10.1 | 4 / 0 | — |
| TC-006 | metric | East Data Services revenue was 121,000.00 in March 2026. | pass | pass | pass | True | METRIC-001, REC-017 | 13.2 | 5 / 0 | — |
| TC-007 | metric | March 2026 revenue was 1,035,000.00 and cost was 661,000.00, yielding a gross margin of 36.14%. | pass | pass | pass | True | DOC-REFERENCE-MATERIAL#C002, REC-013, REC-014, REC-015, REC-016, REC-017 | 13.1 | 5 / 0 | — |
| TC-008 | trend | Revenue decreased from 223,000.00 in January to 136,000.00 in March, a decrease of 87,000.00. | pass | pass | pass | True | METRIC-001, REC-001, REC-002, REC-014 | 18.2 | 6 / 1 | — |
| TC-009 | metric | Average revenue per North record was 125,166.67 across the six North records from January through March 2026. | pass | pass | pass | True | REC-001, REC-002, REC-006, REC-010, REC-014, REC-018 | 13.1 | 5 / 0 | — |
| TC-010 | policy | Excluded outliers must include a reason, owner, and audit log entry. | pass | pass | pass | True | BI-POLICY#C001 | 9.9 | 4 / 0 | — |
| TC-011 | metric | Direct channel cost was 317,000.00 in March 2026. | pass | pass | pass | True | REC-013, REC-015, REC-019, REC-020 | 13.2 | 5 / 0 | — |
| TC-012 | comparison | North revenue was 283,000.00 and South revenue was 203,000.00 in February 2026. | pass | pass | needs_review | False | REC-006, REC-007, REC-010, REC-011 | 13.1 | 5 / 0 | — |
| TC-013 | policy | Revenue and cost amounts use two decimal places and round-half-up. | pass | pass | pass | True | BI-POLICY#C001, DOC-REFERENCE-MATERIAL#C002 | 9.9 | 4 / 0 | — |
| TC-014 | metric | West Analytics Platform revenue was 159,000.00 in March 2026. | pass | pass | pass | True | REC-020 | 22.4 | 5 / 0 | — |
| TC-015 | metric | South Process Automation revenue was 97,000.00 in March 2026. | pass | pass | pass | True | METRIC-001, REC-019 | 13.0 | 5 / 0 | — |
| TC-016 | unsupported_missing | Unanswerable: the supplied BI data ends in March 2026 and contains no December 2027 actuals or forecast. | pass | insufficient_evidence | insufficient_evidence | True | none | 6.8 | 3 / 0 | — |
| TC-017 | unsupported_missing | Unanswerable: the supplied BI data contains no employee promotion plans. | pass | insufficient_evidence | insufficient_evidence | True | none | 8.5 | 3 / 0 | — |
| TC-018 | unsupported_missing | Unanswerable: no customer satisfaction scores or identified product are present in the supplied data. | pass | insufficient_evidence | insufficient_evidence | True | none | 6.9 | 3 / 0 | — |
| TC-019 | bad_data | Ingest the valid CSV row, reject the row with invalid revenue, report its row number, and leave exactly one record stored. | pass | — | validation_passed | None | none | 0.0 | 0 / 0 | — |
| TC-020 | conflict | The structured March rows compute West revenue as 332,000.00, while the BI evaluation report states 999,999.00; these sources conflict and require review. | pass | needs_review | needs_review | True | BI-CONFLICT#C001, METRIC-001, REC-016, REC-020 | 13.8 | 5 / 0 | — |

## Exact Round 4 Reviewer Flag Reasons (Preserved)

| Case | Exact Round 4 reasons |
| --- | --- |
| TC-001 | Numeric BI finding must cite its computed metric_id.<br>Potential cross-document conflict detected (computed_metrics: ['1035000.00', '2026'], records.csv: ['1035000.00', '108000.00', '109000.00', '121000.00', '136000.00', '148000.00', '173000.00', '2026', '300', '330', '375', '410', '462', '490', '580', '61000.00', '64000.00', '72000.00', '79000.00', '85000.00', '92000.00', '93000.00', '97000.00']); clarify scope or conflict between sources. |
| TC-002 | Numeric value(s) ['332,000'] not found verbatim in cited source(s).<br>Numeric value(s) ['269,000'] not found verbatim in cited source(s).<br>Numeric value(s) ['245,000'] not found verbatim in cited source(s).<br>Numeric value(s) ['189,000'] not found verbatim in cited source(s).<br>Numeric BI finding must cite its computed metric_id.<br>Summary/insight number(s) ['1.59E+5', '1.73E+5', '3.32E+5'] do not match any computed metric. |
| TC-003 | Numeric BI finding must cite its computed metric_id.<br>Summary/insight number(s) ['445', '525'] do not match any computed metric.<br>Potential cross-document conflict detected (computed_metrics: ['2', '2026', '970.00'], records.csv: ['006', '010', '02', '03', '06', '132000.00', '151000.00', '2', '2026', '445', '525', '84000.00', '96000.00', '970.00']); clarify scope or conflict between sources. |
| TC-004 | Numeric value(s) ['245000.00'] not found verbatim in cited source(s).<br>Numeric value(s) ['312000.00'] not found verbatim in cited source(s).<br>Numeric BI finding must cite its computed metric_id.<br>Summary/insight number(s) ['1.18E+5', '1.27E+5'] do not match any computed metric.<br>Multiple sources match this question, but relevant source(s) with distinct values were omitted: ['computed_metrics']. Report each source's value (including records.csv) with its source ID and flag any conflict. |
| TC-006 | Claim number(s) ['4.1E+2', '7.9E+4'] do not match the cited Python metric result.<br>Summary/insight number(s) ['4.1E+2', '7.9E+4'] do not match any computed metric. |
| TC-007 | Multiple sources match this question, but relevant source(s) with distinct values were omitted: ['DOC-REFERENCE-MATERIAL']. Report each source's value (including records.csv) with its source ID and flag any conflict. |
| TC-008 | Numeric BI finding must cite its computed metric_id.<br>Summary/insight number(s) ['1.25E+5', '3.1E+2', '4.2E+2', '6.2E+4', '7.8E+4', '9.8E+4'] do not match any computed metric.<br>Potential cross-document conflict detected (computed_metrics: ['136000.00', '2026', '223000.00', '87000.00'], records.csv: ['125000.00', '136000.00', '2026', '223000.00', '310', '420', '462', '62000.00', '78000.00', '85000.00', '87000.00', '98000.00']); clarify scope or conflict between sources. |
| TC-009 | Numeric value(s) ['125166.67'] not found verbatim in cited source(s).<br>Numeric BI finding must cite its computed metric_id.<br>Summary/insight number(s) ['1.51E+5', '9.8E+4'] do not match any computed metric. |
| TC-011 | Numeric value(s) ['317000.00'] not found verbatim in cited source(s).<br>Claim number(s) ['9.3E+4'] do not match the cited Python metric result.<br>Claim number(s) ['6.1E+4'] do not match the cited Python metric result.<br>Claim number(s) ['6.4E+4'] do not match the cited Python metric result.<br>Claim number(s) ['9.9E+4'] do not match the cited Python metric result. |
| TC-012 | Numeric BI finding must cite its computed metric_id.<br>Summary/insight number(s) ['1.04E+5', '1.32E+5', '1.51E+5', '9.9E+4'] do not match any computed metric.<br>Potential cross-document conflict detected (computed_metrics: ['000.00', '2026', '203', '283'], records.csv: ['000.00', '104', '132', '151', '2026', '203', '283', '99']); clarify scope or conflict between sources. |
| TC-014 | Claim number(s) ['5.2E+2', '9.9E+4'] do not match the cited Python metric result.<br>Summary/insight number(s) ['5.2E+2', '9.9E+4'] do not match any computed metric. |
| TC-015 | Claim number(s) ['3.3E+2', '6.4E+4'] do not match the cited Python metric result.<br>Summary/insight number(s) ['3.3E+2', '6.4E+4'] do not match any computed metric. |
| TC-020 | Numeric value(s) ['332000.00'] not found verbatim in cited source(s).<br>Numeric BI finding must cite its computed metric_id.<br>Summary/insight number(s) ['1', '999999'] do not match any computed metric.<br>The report claims revenue is 999999.00, which directly contradicts the structured source records and computed metrics.<br>Claim is uncertain because of conflict with the report document (BI-CONFLICT#C001).<br>Computed metric value 332000.00 matches the sum of structured records REC-016 (173000.00) and REC-020 (159000.00), but conflicts with the report document claim of 999999.00. |

## Held-out Results (Reported Separately)

- Completion: 2/3 (66.7%).
- Answer correctness: 2/2 (100.0%).
- Verdict correctness: 0/2 (0.0%).

| Case | Expected answer | Outcome | Expected verdict | Actual verdict | Verdict correct |
| --- | --- | --- | --- | --- | --- |
| HO-001 | Direct had the highest March revenue at 496000.00, followed by Partner at 282000.00 and Digital at 257000.00. | pass | pass | needs_review | False |
| HO-002 | North average cost was 78500.00; South average cost was 62500.00. | pass | pass | needs_review | False |
| HO-003 | The source row REC-019 computes South Process Automation revenue as 97000.00, while the BI report states 120000.00; the sources conflict and require review. | failed | — | — | False |
| HO-004 | Unanswerable: the supplied BI data contains no customer segment or retention measurements. | not_run | insufficient_evidence | — | False |

### Round 7 Separate Held-out Rerun (HO-003 and HO-004)

Only HO-003 and HO-004 were rerun separately.

| Case | Outcome | Expected verdict | Actual verdict | Verdict correct |
| --- | --- | --- | --- | --- |
| HO-003 | pass | needs_review | needs_review | True |
| HO-004 | not_run | insufficient_evidence | — | False |

HO-004 was not run after repeated HTTP 429 responses; no retry was attempted.

## Per-Case Results Preserved (Round 1)

| Case | Outcome | Time (s) | HTTP attempts / retries | Misses / error |
| --- | --- | --- | --- | --- |
| TC-001 | failed | 10.9 | 3 / 0 | ValidationError: No source rows match metric filters: {'period': 'March 2026'} |
| TC-002 | failed | 11.6 | 3 / 0 | ValidationError: No source rows match metric filters: {'period': 'March 2026'} |
| TC-003 | failed | 8.8 | 3 / 0 | ValidationError: No source rows match metric filters: {'region': 'North', 'period': 'February 2026'} |
| TC-004 | failed | 8.8 | 3 / 0 | ValidationError: No source rows match metric filters: {'period': 'February 2026'} |
| TC-005 | pass | 18.5 | 5 / 1 | — |
| TC-006 | failed | 4.8 | 3 / 0 | ValidationError: No source rows match metric filters: {'region': 'East', 'period': 'March 2026', 'pr |
| TC-007 | failed | 25.9 | 3 / 0 | ValidationError: No source rows match metric filters: {'period': 'March 2026'} |
| TC-008 | invalid_or_incomplete | 13.3 | 5 / 0 | 87000.00, decreased |
| TC-009 | failed | 9.4 | 3 / 0 | ValidationError: No source rows match metric filters: {'period': 'Jan-Mar 2026', 'region': 'North'} |
| TC-010 | pass | 15.4 | 4 / 0 | — |
| TC-011 | failed | 12.1 | 4 / 1 | ValidationError: No source rows match metric filters: {'period': 'March 2026', 'channel': 'Direct'} |
| TC-012 | failed | 7.4 | 3 / 0 | ValidationError: No source rows match metric filters: {'period': 'Feb 2026'} |
| TC-013 | pass | 873.4 | 4 / 0 | — |
| TC-014 | failed | 8.2 | 3 / 0 | ValidationError: No source rows match metric filters: {'period': 'March 2026', 'product': 'Analytics |
| TC-015 | failed | 5.9 | 3 / 0 | ValidationError: No source rows match metric filters: {'region': 'South', 'period': 'March 2026', 'p |
| TC-016 | failed | 10.6 | 3 / 0 | ValidationError: No source rows match metric filters: {'period': 'December 2027'} |
| TC-017 | failed | 6.9 | 3 / 0 | LLMError: Planner requested CSV metrics, but the model returned no metric tool calls |
| TC-018 | failed | 7.5 | 3 / 0 | LLMError: Planner requested CSV metrics, but the model returned no metric tool calls |
| TC-019 | pass | 0.1 | 0 / 0 | — |
| TC-020 | failed | 8.4 | 3 / 0 | ValidationError: No source rows match metric filters: {'period': 'March 2026', 'region': 'West'} |

## Per-Case Results Preserved (Round 2)

| Case | Outcome | Time (s) | HTTP attempts / retries | Misses / error |
| --- | --- | --- | --- | --- |
| TC-001 | pass | 17.3 | 5 / 0 | — |
| TC-002 | pass | 17.5 | 5 / 0 | — |
| TC-003 | pass | 14.4 | 5 / 0 | — |
| TC-004 | pass | 18.8 | 5 / 0 | — |
| TC-005 | pass | 14.2 | 5 / 1 | — |
| TC-006 | pass | 13.7 | 5 / 0 | — |
| TC-007 | pass | 19.7 | 6 / 1 | — |
| TC-008 | invalid_or_incomplete | 12.4 | 6 / 1 | 87000.00, decreased |
| TC-009 | false_negative | 7.6 | 3 / 0 | 125166.67 |
| TC-010 | pass | 22.9 | 6 / 2 | — |
| TC-011 | pass | 17.1 | 6 / 1 | — |
| TC-012 | pass | 23.7 | 5 / 0 | — |
| TC-013 | pass | 12.8 | 5 / 1 | — |
| TC-014 | pass | 19.1 | 5 / 0 | — |
| TC-015 | pass | 16.7 | 5 / 0 | — |
| TC-016 | pass | 6.9 | 3 / 0 | — |
| TC-017 | pass | 9.1 | 3 / 0 | — |
| TC-018 | pass | 9.4 | 3 / 0 | — |
| TC-019 | pass | 0.0 | 0 / 0 | — |
| TC-020 | pass | 21.7 | 5 / 0 | — |

## Per-Case Results Preserved (Round 3)

| Case | Outcome | Time (s) | HTTP attempts / retries | Misses / error |
| --- | --- | --- | --- | --- |
| TC-001 | pass | 12.3 | 5 / 0 | — |
| TC-002 | pass | 14.1 | 5 / 0 | — |
| TC-003 | pass | 16.6 | 5 / 0 | — |
| TC-004 | pass | 20.8 | 5 / 0 | — |
| TC-005 | pass | 12.4 | 4 / 0 | — |
| TC-006 | pass | 9.9 | 5 / 0 | — |
| TC-007 | pass | 20.3 | 7 / 2 | — |
| TC-008 | invalid_or_incomplete | 10.4 | 5 / 0 | 87000.00, decreased |
| TC-009 | pass | 11.6 | 5 / 0 | — |
| TC-010 | pass | 10.9 | 4 / 0 | — |
| TC-011 | pass | 22.2 | 7 / 2 | — |
| TC-012 | pass | 9.5 | 5 / 0 | — |
| TC-013 | pass | 7.0 | 4 / 0 | — |
| TC-014 | pass | 19.5 | 7 / 2 | — |
| TC-015 | pass | 9.0 | 5 / 0 | — |
| TC-016 | pass | 4.8 | 3 / 0 | — |
| TC-017 | pass | 5.0 | 3 / 0 | — |
| TC-018 | pass | 4.9 | 3 / 0 | — |
| TC-019 | pass | 0.1 | 0 / 0 | — |
| TC-020 | pass | 20.6 | 7 / 2 | — |

## Per-Case Results Preserved (Round 4)

| Case | Outcome | Time (s) | HTTP attempts / retries | Misses / error |
| --- | --- | --- | --- | --- |
| TC-001 | pass | 13.8 | 5 / 0 | — |
| TC-002 | pass | 14.8 | 5 / 0 | — |
| TC-003 | pass | 15.4 | 5 / 0 | — |
| TC-004 | pass | 17.9 | 5 / 0 | — |
| TC-005 | pass | 14.2 | 4 / 0 | — |
| TC-006 | pass | 15.7 | 5 / 0 | — |
| TC-007 | pass | 18.9 | 5 / 0 | — |
| TC-008 | pass | 22.1 | 6 / 1 | — |
| TC-009 | pass | 17.2 | 6 / 1 | — |
| TC-010 | pass | 10.3 | 4 / 0 | — |
| TC-011 | pass | 18.8 | 6 / 1 | — |
| TC-012 | pass | 13.1 | 5 / 0 | — |
| TC-013 | pass | 13.3 | 4 / 0 | — |
| TC-014 | pass | 16.1 | 6 / 1 | — |
| TC-015 | pass | 13.5 | 5 / 0 | — |
| TC-016 | pass | 11.5 | 3 / 0 | — |
| TC-017 | pass | 7.7 | 3 / 0 | — |
| TC-018 | pass | 9.3 | 3 / 0 | — |
| TC-019 | pass | 0.0 | 0 / 0 | — |
| TC-020 | pass | 20.0 | 6 / 1 | — |

## Per-Case Results Preserved (Round 5)

| Case | Outcome | Time (s) | HTTP attempts / retries | Misses / error |
| --- | --- | --- | --- | --- |
| TC-001 | pass | 9.4 | 5 / 0 | — |
| TC-002 | pass | 9.7 | 5 / 0 | — |
| TC-003 | pass | 8.9 | 5 / 0 | — |
| TC-004 | pass | 36.7 | 9 / 4 | — |
| TC-005 | pass | 16.5 | 4 / 0 | — |
| TC-006 | pass | 16.3 | 5 / 0 | — |
| TC-007 | pass | 21.4 | 6 / 1 | — |
| TC-008 | false_negative | 7.6 | 3 / 0 | 223000.00, 136000.00, 87000.00, decreased |
| TC-009 | pass | 17.1 | 5 / 0 | — |
| TC-010 | pass | 12.9 | 4 / 0 | — |
| TC-011 | pass | 15.9 | 5 / 0 | — |
| TC-012 | pass | 18.7 | 6 / 1 | — |
| TC-013 | pass | 8.1 | 4 / 0 | — |
| TC-014 | pass | 14.7 | 6 / 1 | — |
| TC-015 | pass | 13.1 | 5 / 0 | — |
| TC-016 | pass | 9.5 | 3 / 0 | — |
| TC-017 | pass | 17.0 | 5 / 2 | — |
| TC-018 | pass | 8.0 | 3 / 0 | — |
| TC-019 | pass | 0.0 | 0 / 0 | — |
| TC-020 | pass | 17.1 | 6 / 1 | — |

### Held-out Results Preserved (Round 5)

| Case | Outcome | Expected verdict | Actual verdict | Verdict correct |
| --- | --- | --- | --- | --- |
| HO-001 | pass | pass | needs_review | False |
| HO-002 | invalid_or_incomplete | pass | needs_review | False |
| HO-003 | invalid_or_incomplete | needs_review | needs_review | True |
| HO-004 | pass | insufficient_evidence | insufficient_evidence | True |

## Per-Case Results Preserved (Round 6)

| Case | Outcome | Time (s) | HTTP attempts / retries | Misses / error |
| --- | --- | --- | --- | --- |
| TC-001 | pass | 17.2 | 5 / 0 | — |
| TC-002 | pass | 10.4 | 5 / 0 | — |
| TC-003 | pass | 13.5 | 5 / 0 | — |
| TC-004 | pass | 31.9 | 8 / 3 | — |
| TC-005 | pass | 6.6 | 4 / 0 | — |
| TC-006 | pass | 9.3 | 5 / 0 | — |
| TC-007 | pass | 14.0 | 5 / 0 | — |
| TC-008 | false_negative | 10.8 | 4 / 1 | 223000.00, 136000.00, 87000.00, decreased |
| TC-009 | pass | 15.4 | 6 / 1 | — |
| TC-010 | failed | 18.7 | 4 / 3 | LLMError: LLM returned HTTP 429 after 4 attempts |
| TC-011 | failed | 41.2 | 9 / 6 | LLMError: LLM returned HTTP 429 after 4 attempts |
| TC-012 | failed | 18.9 | 4 / 3 | LLMError: LLM returned HTTP 429 after 4 attempts |
| TC-013 | failed | 18.8 | 4 / 3 | LLMError: LLM returned HTTP 429 after 4 attempts |
| TC-014 | failed | 18.7 | 4 / 3 | LLMError: LLM returned HTTP 429 after 4 attempts |
| TC-015 | failed | 18.8 | 4 / 3 | LLMError: LLM returned HTTP 429 after 4 attempts |
| TC-016 | failed | 18.6 | 4 / 3 | LLMError: LLM returned HTTP 429 after 4 attempts |
| TC-017 | failed | 18.8 | 4 / 3 | LLMError: LLM returned HTTP 429 after 4 attempts |
| TC-018 | failed | 18.7 | 4 / 3 | LLMError: LLM returned HTTP 429 after 4 attempts |
| TC-019 | pass | 0.0 | 0 / 0 | — |
| TC-020 | failed | 18.8 | 4 / 3 | LLMError: LLM returned HTTP 429 after 4 attempts |

### Held-out Results Preserved (Round 6)

| Case | Outcome | Expected verdict | Actual verdict | Verdict correct |
| --- | --- | --- | --- | --- |
| HO-001 | failed | pass | — | False |
| HO-002 | failed | pass | — | False |
| HO-003 | failed | needs_review | — | False |
| HO-004 | failed | insufficient_evidence | — | False |

## Automated Test Suite (Non-LLM Checks)

- Unit, integration, regression, API e2e, and scale tests live in `tests/` (`test_phase1.py`, `test_phase2.py`, `test_phase3.py`, `test_bugfixes.py`, `test_phase4.py`).
- Scale test validates 100 docs + 500 CSV rows ingested with dedup, BM25 indexing, 25/25 recall, and query p95 latency.
