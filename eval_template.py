"""Run template mapping on a blank PDF and score it against a known-good fieldMapping.
usage: .venv/bin/python eval_template.py "<template.pdf>" "<example.json>" [--no-extras] [--model NAME]"""
import asyncio
import json
import os
import sys
import time

import app as A
import template as T


async def run(pdf, model, with_extras):
    data = open(pdf, "rb").read()
    ask = lambda make, fmt="json": A._ask(model, make, fmt=fmt)
    fields, mapping, notes, _m, _plan = await T.map_template(data, ask, A.ocr_boxes, A.FIELDS, with_extras)
    return fields, mapping, notes


if __name__ == "__main__":
    pdf, truth_path = sys.argv[1], sys.argv[2]
    model = sys.argv[sys.argv.index("--model") + 1] if "--model" in sys.argv else A.DEFAULT_MODEL
    extras = "--no-extras" not in sys.argv
    t0 = time.time()
    fields, mapping, notes = asyncio.run(run(pdf, model, extras))
    truth = json.load(open(truth_path))
    truth = truth.get("fieldMapping", truth)
    s = T.score(mapping, truth)
    print(f"{len(fields)} pdf fields, {time.time()-t0:.0f}s, extras={extras}")
    print(f"type ok {s['type_ok']}/{s['fields']}   value ok {s['value_ok']}/{s['fields']}")
    for r in s["rows"]:
        if not r["value_ok"]:
            print(f"  {r['field'][:48]!r:52} want {r['truth'][1][:60]!r:62} got {(r['got'] or ('','MISSING'))[1][:60]!r}")
    out = os.environ.get("EVAL_OUT", "/tmp/aw")
    os.makedirs(out, exist_ok=True)
    stem = os.path.splitext(os.path.basename(pdf))[0].replace(" ", "_")
    json.dump({"fieldMapping": mapping, "notes": notes, "score": {k: v for k, v in s.items() if k != "rows"}},
              open(os.path.join(out, f"{stem}_{'x' if extras else 'base'}.json"), "w"), indent=1)
