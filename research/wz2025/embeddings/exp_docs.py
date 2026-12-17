"""Re-embed only the site documents (raw or cleaned) and reuse a run's code vectors.

    .venv_emb/Scripts/python exp_docs.py --codes q06 --model Qwen/Qwen3-Embedding-0.6B --texts clean

Historical: needs the site texts (`data/golden_docs.json`,
`data/multi_docs.json`), which are not shipped; the document vectors or
embedding caches (`*.npz`, `*.pkl`), which are not shipped. Kept as the record
of how the published numbers were produced.
"""
import argparse
import json
import time

import numpy as np

from embed_local import HERE, INSTRUCTIONS, encode, load_model, recall_table


def main() -> None:
    """Embed the documents with one model and score against cached code vectors."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--codes", required=True, help="tag of the vectors_<tag>.npz to reuse")
    parser.add_argument("--model", required=True)
    parser.add_argument("--texts", default="raw", choices=("raw", "clean"))
    parser.add_argument("--quant", default="none", choices=("none", "8bit", "4bit"))
    parser.add_argument("--max-tokens", type=int, default=2048)
    parser.add_argument("--instruction", default="de", choices=("de", "en", "none"))
    args = parser.parse_args()
    inputs = json.loads((HERE / "inputs.json").read_text("utf-8"))
    cleaned = json.loads((HERE / "docs_clean.json").read_text("utf-8"))
    texts = [cleaned[d["key"]] if args.texts == "clean" else d["text"] for d in inputs["docs"]]
    codes = np.load(HERE / f"vectors_{args.codes}.npz")
    stats = {"max_temp": 0, "paused_s": 0.0}
    model = load_model(args.model, args.quant, args.max_tokens)
    prompt = None if args.instruction == "none" else f"Instruct: {INSTRUCTIONS[args.instruction]}\nQuery:"
    start = time.time()
    docs = encode(model, texts, 2048 * 2048, prompt, stats)
    took = time.time() - start
    label = f"{args.codes}-{args.texts}-{args.instruction}"
    np.save(HERE / f"docs_{label}.npy", docs)
    print(f"{label}: {len(docs) / took:.2f} docs/s, max {stats['max_temp']} °C, paused {stats['paused_s']:.0f} s")
    recall_table(codes["official"], codes["snip"], docs, inputs, label[:14])


if __name__ == "__main__":
    main()
