"""Submit, retrieve, and validate blinded top-200 judgments from GPT-6.2 Sol."""
import argparse
from collections import Counter
import gzip
import hashlib
import json
import os
from pathlib import Path
import tempfile

import requests

from score_top200 import load_grades, score
from benchmark import METHODS, read_json, write_json


MODEL = "gpt-6.2-sol"
ENDPOINT = "/v1/responses"
API = "https://api.openai.com"
RUN = "judge-run-gpt62-sol.json"


def request(session, method, path, **kwargs):
    response = session.request(method, API + path, timeout=(15, 180), **kwargs)
    if not response.ok:
        error = response.json().get("error", {})
        raise RuntimeError(f"{method} {path}: HTTP {response.status_code}: {error.get('message')}")
    return response


def read_requests(directory, protocol):
    with gzip.open(directory / protocol["request_file"], "rt", encoding="utf-8") as source:
        rows = list(map(json.loads, source))
    if len(rows) != protocol["requests"] or len({row['batch_id'] for row in rows}) != len(rows):
        raise ValueError("The prepared batch count or request IDs do not match the protocol.")
    return rows


def response_body(row, protocol):
    return {
        "model": MODEL,
        "store": False,
        "reasoning": {"effort": "low"},
        "max_output_tokens": 5000,
        "instructions": protocol["rubric"],
        "input": json.dumps({"note": row["note"], "trials": row["trials"]}, ensure_ascii=False),
        "text": {"format": {"type": "json_schema", "name": "trial_grades",
                            "strict": True, "schema": protocol["response_schema"]}},
    }


def parse_grades(response, row):
    model = response.get("model", "")
    if model != MODEL and not model.startswith(MODEL + "-"):
        raise ValueError(f"Unexpected response model {model!r}")
    if response.get("status") != "completed":
        raise ValueError(f"{row['batch_id']} response status {response.get('status')}: "
                         f"{response.get('incomplete_details')}")
    output = [part["text"] for item in response["output"] if item["type"] == "message"
              for part in item["content"] if part["type"] == "output_text"]
    if len(output) != 1:
        raise ValueError(f"Expected a single structured grade result for {row['batch_id']}")
    grades = json.loads(output[0])["grades"]
    expected = {trial["trial_id"] for trial in row["trials"]}
    if len(grades) != len(expected) or {grade["trial_id"] for grade in grades} != expected:
        raise ValueError(f"Missing, duplicate, or unexpected trials in {row['batch_id']}")
    if any(type(grade["grade"]) is not int or grade["grade"] not in (0, 1, 2) for grade in grades):
        raise ValueError(f"Invalid grade in {row['batch_id']}")
    return [{"note_id": row["note_id"], **grade} for grade in grades]


def submit(session, directory, protocol, rows):
    run_path = directory / RUN
    if run_path.exists():
        raise ValueError(f"A batch is already recorded in {run_path}")
    with tempfile.TemporaryFile() as batch_file:
        for row in rows:
            line = {"custom_id": row["batch_id"], "method": "POST", "url": ENDPOINT,
                    "body": response_body(row, protocol)}
            batch_file.write((json.dumps(line, ensure_ascii=False) + "\n").encode("utf-8"))
        batch_file.seek(0)
        digest = hashlib.file_digest(batch_file, "sha256").hexdigest()
        batch_file.seek(0)
        upload = request(session, "POST", "/v1/files", data={"purpose": "batch"},
                         files={"file": ("nov2026-trial-grades.jsonl", batch_file.read())}).json()
    batch = request(session, "POST", "/v1/batches", json={
        "input_file_id": upload["id"], "endpoint": ENDPOINT, "completion_window": "24h",
        "metadata": {"experiment": "nov2026-top200", "input_sha256": digest},
    }).json()
    write_json(run_path, {"batch_id": batch["id"], "input_sha256": digest, "model": MODEL,
                          "batches": len(rows), "reasoning_effort": "low"})
    return batch


def collect(session, directory, batch, rows):
    if batch["status"] != "completed" or batch["request_counts"]["failed"]:
        raise ValueError(f"Batch is not fully successful: {batch['status']}, {batch['request_counts']}")
    expected_rows = {row["batch_id"]: row for row in rows}
    graded_rows = {}
    models = Counter()
    usage = Counter()
    with request(session, "GET", f"/v1/files/{batch['output_file_id']}/content", stream=True) as response:
        for line in response.iter_lines():
            if not line:
                continue
            result = json.loads(line)
            batch_id = result["custom_id"]
            if batch_id in graded_rows or batch_id not in expected_rows:
                raise ValueError(f"Unexpected or duplicate response for {batch_id}")
            if result.get("error") or result["response"]["status_code"] != 200:
                raise ValueError(f"Response failed for {batch_id}")
            body = result["response"]["body"]
            graded_rows[batch_id] = parse_grades(body, expected_rows[batch_id])
            models[body["model"]] += 1
            usage.update({key: body["usage"][key] for key in ("input_tokens", "output_tokens")})
    if set(graded_rows) != set(expected_rows):
        raise ValueError(f"Missing {len(set(expected_rows) - set(graded_rows))} request results")

    rankings = {method: read_json(directory / f"top200-{method}.json")["rankings"]
                for method in METHODS}
    expected_pairs = {(note, trial) for run in rankings.values() for note, trials in run.items()
                      for trial in trials}
    grades_path = directory / "blinded-top200-grades-gpt62-sol.jsonl"
    temp = grades_path.with_suffix(".tmp")
    with temp.open("w", encoding="utf-8") as target:
        for row in rows:
            for grade in graded_rows[row["batch_id"]]:
                target.write(json.dumps(grade) + "\n")
    grades = load_grades(temp, expected_pairs)
    temp.replace(grades_path)
    metrics = {method: score(run, grades) for method, run in rankings.items()}
    report_path = directory / "top200-metrics-gpt62-sol.json"
    report = {
        "batch_id": batch["id"], "models": dict(models), "usage": dict(usage),
        "notes": len(grades), "pairs": len(expected_pairs),
        "grade_counts": dict(Counter(grade for trials in grades.values() for grade in trials.values())),
        "methods": metrics,
    }
    write_json(report_path, report)
    macros = {method: result["macro"] for method, result in metrics.items()}
    summary_path = directory / "summary.json"
    summary = read_json(summary_path)
    summary["full_pool_relevance"] = {
        "notes": report["notes"], "pairs": report["pairs"], "judge": MODEL,
        "grade_counts": report["grade_counts"], "methods": macros, "report": report_path.name,
    }
    write_json(summary_path, summary)

    coverage_path = directory / "top200-coverage.json"
    coverage = read_json(coverage_path)
    coverage["recall200_status"] = f"Complete. See {report_path.name}."
    write_json(coverage_path, coverage)

    protocol_path = directory / "judge-protocol-gpt62.json"
    protocol = read_json(protocol_path)
    protocol.update(judge=MODEL, grade_status="complete", grades_file=grades_path.name,
                    metrics_file=report_path.name)
    write_json(protocol_path, protocol)
    print(json.dumps(macros, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("probe", "submit", "status", "collect"))
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    directory = args.directory
    protocol = read_json(directory / "judge-protocol-gpt62.json")
    session = requests.Session()
    session.headers["Authorization"] = f"Bearer {os.environ['OPENAI_API_KEY']}"
    if args.action == "probe":
        row = read_requests(directory, protocol)[0]
        response = request(session, "POST", ENDPOINT, json=response_body(row, protocol)).json()
        grades = parse_grades(response, row)
        print(json.dumps({"model": response["model"], "grades": len(grades), "usage": response["usage"]}))
        return
    if args.action == "submit":
        batch = submit(session, directory, protocol, read_requests(directory, protocol))
    else:
        batch_id = read_json(directory / RUN)["batch_id"]
        batch = request(session, "GET", f"/v1/batches/{batch_id}").json()
    print(json.dumps({key: batch[key] for key in ("id", "status", "request_counts", "errors")}))
    if args.action == "collect":
        collect(session, directory, batch, read_requests(directory, protocol))


if __name__ == "__main__":
    main()
