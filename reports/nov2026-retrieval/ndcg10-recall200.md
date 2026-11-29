# November recruiting trial retrieval evaluation

BM25, MedCPT, and hybrid search used the same frozen collection of 65,160
recruiting trials and returned 200 distinct trials for each of 100 synthetic
notes.

| Retrieval method | nDCG@10 | Pooled recall@200 |
| --- | ---: | ---: |
| BM25 | 0.641886 | 73.58% |
| MedCPT | 0.693479 | 85.65% |
| Hybrid | **0.728847** | **91.89%** |

Hybrid led on both metrics across the 100 notes. Compared with MedCPT, hybrid
gained 0.03537 nDCG@10 (paired 95% bootstrap interval 0.01073 to 0.06029)
and 6.24 percentage points of pooled recall@200 (4.29 to 8.23 points).
Hybrid retrieved a larger share of directly relevant candidates on 62 notes,
tied on 22 and retrieved a smaller share on 16. The intervals use 10,000 paired
note resamples and quantify note variation conditional on the model's grades.

## Judging and scoring

GPT‑6.2 Sol graded all 32,988 distinct note–trial pairs in the union of the
three top-200 rankings, with retrieval method and rank concealed. It saw the
synthetic patient note, trial title and up to 180 characters of registry
conditions. Grades were 0 for unrelated or explicitly incompatible (18,551
pairs), 1 for potentially relevant (8,963), and 2 for directly relevant for
further review (5,474). This assesses trial search relevance. Clinical
eligibility and independent human review were outside the evaluation.

Both metrics are means over 100 notes. nDCG@10 uses linear gains and the
ideal top ten drawn from the judged union. Pooled recall@200 divides each
method's count of retrieved grade-2 trials by the grade-2 count in the
three-method union for that note. Trials outside the union are unjudged,
so 91.89% describes coverage of the judged pool.

On the 195 pairs from the earlier top-ten pilot, the new model and the
saved AI grades agreed on 154 grades (79.0%) and on 161 decisions about
whether a pair was grade 2 (82.6%). The larger evaluation regraded those
pairs and used deeper judgments for normalization. Its nDCG@10 values
therefore supersede the pilot for this 100-note comparison.

## Reproduce

From the worktree root in PowerShell, score the saved judgments without
calling the API:

```powershell
$report = 'reports/nov2026-retrieval'
python experiments/nov2026/score_top200.py --rankings $report --grades "$report/grade-top200-gpt62.jsonl" --output "$report/scored-top200-gpt62.json"
```

The scorer refuses missing, duplicate or ungraded pairs. The original grading
run used `judge_top200.py --model gpt-6.2-sol --batch 60 --workers 32` with
`--out` pointing to a new JSONL file. The saved grade file is authoritative
for reproducing the exact scores.
