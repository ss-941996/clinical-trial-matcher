"""Blind, resumable title-and-condition relevance grading."""
import argparse
import concurrent.futures
import gzip
import json
import os
from pathlib import Path
import random
import time
import urllib.error
import urllib.request

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def rows(path):
    with path.open(encoding="utf-8") as stream:
        return [json.loads(line) for line in stream]


def grade(model, note, trials, timeout):
    trial_lines = "\n".join(
        f"{i}. {trial['title']} | {trial['conditions'][:180]}"
        for i, trial in enumerate(trials, 1)
    )
    prompt = (
        "You are judging clinical trial search relevance using titles and conditions only. "
        "Grade each numbered trial for the patient description independently. "
        "2 = directly relevant for further review: the main target condition and any stated "
        "population or clinical focus fit the note. 1 = plausible but broader, indirect, "
        "or insufficient detail to establish a direct match. 0 = unrelated or explicitly "
        "incompatible. Do not infer eligibility or penalize unstated details. "
        f"Return exactly {len(trials)} integer grades in original order as JSON {{\"grades\":[...]}}.\n"
        f"Patient description: {note}\nTrials:\n{trial_lines}"
    )
    schema = {"type": "object", "properties": {"grades": {
            "type": "array", "items": {"type": "integer", "enum": [0, 1, 2]},
            "minItems": len(trials), "maxItems": len(trials),
        }}, "required": ["grades"], "additionalProperties": False}
    headers = {"Content-Type": "application/json"}
    if model.startswith("gpt-"):
        url = "https://api.openai.com/v1/responses"
        headers["Authorization"] = "Bearer " + os.environ["OPENAI_API_KEY"]
        payload = {
            "model": model, "input": prompt, "store": False,
            "reasoning": {"effort": "low"},
            "text": {"format": {
                "type": "json_schema", "name": "relevance_grades",
                "schema": schema, "strict": True,
            }},
        }
    else:
        url = "http://127.0.0.1:11434/api/generate"
        payload = {
            "model": model, "prompt": prompt, "stream": False, "keep_alive": "15m",
            "format": schema,
            "options": {"temperature": 0, "seed": 941996, "num_ctx": 4096},
        }
    req = urllib.request.Request(url, json.dumps(payload).encode(), headers)
    for attempt in range(6):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as response:
                result = json.load(response)
            break
        except urllib.error.HTTPError as exc:
            if exc.code not in (408, 429, 500, 502, 503, 504) or attempt == 5:
                message = json.loads(exc.read()).get("error", {})
                raise RuntimeError(f"Judge API HTTP {exc.code}: {message}") from exc
            time.sleep(2 ** attempt + random.random())
        except (TimeoutError, urllib.error.URLError):
            if attempt == 5:
                raise
            time.sleep(2 ** attempt + random.random())
    if model.startswith("gpt-"):
        result_text = "".join(
            content["text"] for item in result["output"] if item["type"] == "message"
            for content in item["content"] if content["type"] == "output_text"
        )
    else:
        result_text = result["response"]
    values = json.loads(result_text)["grades"]
    if len(values) != len(trials) or any(type(x) is not int or x not in (0, 1, 2) for x in values):
        raise ValueError("Unexpected number or type of relevance grades")
    return values


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default="gpt-6.2-sol")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--batch", type=int, default=24)
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--calibration", type=int, default=0)
    args = parser.parse_args()
    notes = {row["id"]: row["note"] for row in read(ROOT / "experiments/nov2026/notes.json")}
    with gzip.open(HERE / "top200-trial-catalog.jsonl.gz", "rt", encoding="utf-8") as stream:
        catalog = {row["trial_id"]: row for row in map(json.loads, stream)}
    pool = rows(HERE / "blinded-top200-pool.jsonl")
    expected = read(HERE / "blinded-pilot-grades.json")["grades"]
    if args.calibration:
        note_ids = sorted(expected)
        random.Random(941996).shuffle(note_ids)
        pool = [
            row for row in pool if row["note_id"] in note_ids[:args.calibration]
            and row["trial_id"] in expected[row["note_id"]]
        ]
    prior = rows(args.out) if args.out.exists() else []
    if any(row["model"] != args.model for row in prior):
        raise ValueError("Cannot mix judging models in one file")
    done = {(r["note_id"], r["trial_id"]) for r in prior}
    grouped = {}
    for row in pool:
        qid, tid = row["note_id"], row["trial_id"]
        if (qid, tid) not in done:
            grouped.setdefault(qid, []).append(tid)
    tasks = [(qid, ids[i:i + args.batch]) for qid, ids in grouped.items()
             for i in range(0, len(ids), args.batch)]

    def assess(task):
        qid, ids = task
        values = grade(args.model, notes[qid], [catalog[tid] for tid in ids], 450)
        return [dict(note_id=qid, trial_id=tid, grade=value, model=args.model)
                for tid, value in zip(ids, values)]

    with args.out.open("a", encoding="utf-8") as stream, concurrent.futures.ThreadPoolExecutor(args.workers) as executor:
        for future in concurrent.futures.as_completed([executor.submit(assess, task) for task in tasks]):
            batch = future.result()
            for row in batch:
                stream.write(json.dumps(row) + "\n")
            stream.flush()
            prior.extend(batch)
            print(f"{len(prior)}/{len(pool)} graded", flush=True)
    if args.calibration:
        comparisons = [(r["grade"], expected[r["note_id"]][r["trial_id"]]) for r in prior]
        print(json.dumps(dict(
            pairs=len(comparisons),
            exact_agreement=sum(a == b for a, b in comparisons) / len(comparisons),
            direct_review_agreement=sum((a == 2) == (b == 2) for a, b in comparisons) / len(comparisons),
        )))


if __name__ == "__main__":
    main()
