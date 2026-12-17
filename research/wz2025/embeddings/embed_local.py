"""Local embedding test for WZ retrieval: embed codes + sites on this GPU, score recall.

    .venv_emb/Scripts/python embed_local.py --baseline
    .venv_emb/Scripts/python embed_local.py --model Qwen/Qwen3-Embedding-0.6B --tag q06

Runs in research/wz2025/.venv_emb (torch + sentence-transformers), reads inputs.json
and baseline_gemini.npz (dump_inputs.py). Code side = official descriptions
and 4 snippets per code, scored like production: 0.5 * official + 0.5 * best
snippet. Prints how often the gold code is among the top k candidates.

Laptop safety: CPU threads capped, VRAM capped, small batches, and a GPU
temperature guard that pauses above PAUSE_AT_C and aborts above ABORT_AT_C.

Historical: needs the site texts (`data/golden_docs.json`,
`data/multi_docs.json`), which are not shipped; the document vectors or
embedding caches (`*.npz`, `*.pkl`), which are not shipped; torch and
transformers (versions in `embeddings/REPORT.md`). Kept as the record of how
the published numbers were produced.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import time
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
PAUSE_AT_C = 82
RESUME_AT_C = 70
ABORT_AT_C = 88
CPU_THREADS = 4
VRAM_FRACTION = 0.85
INSTRUCTIONS = {
    "en": ("Given the text of a German company's website, retrieve the WZ 2025 "
           "economic activity classes that describe what the company does"),
    "de": "Finde zur Webseite eines deutschen Unternehmens die passende WZ-2025-Wirtschaftszweigklasse",
}


def gpu_temperature() -> int:
    """Current GPU temperature in °C (0 when nvidia-smi is unavailable)."""
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=temperature.gpu", "--format=csv,noheader"],
            capture_output=True, text=True, timeout=10, check=True).stdout
        return int(out.strip().splitlines()[0])
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return 0


def guard_temperature(stats: dict) -> None:
    """Pause while the GPU is hot; abort if it gets dangerously hot.

    Args:
        stats: Running stats; ``max_temp`` and ``paused_s`` are updated.

    Raises:
        SystemExit: The GPU passed :data:`ABORT_AT_C`.
    """
    temp = gpu_temperature()
    stats["max_temp"] = max(stats["max_temp"], temp)
    if temp >= ABORT_AT_C:
        raise SystemExit(f"GPU at {temp} °C, aborting")
    if temp >= PAUSE_AT_C:
        start = time.time()
        while gpu_temperature() > RESUME_AT_C:
            time.sleep(5)
        stats["paused_s"] += time.time() - start


def load_model(name: str, quant: str, max_tokens: int):
    """A SentenceTransformer on the GPU in fp16 (or 8/4-bit), capped input length."""
    import torch
    from sentence_transformers import SentenceTransformer

    torch.set_num_threads(CPU_THREADS)
    torch.cuda.set_per_process_memory_fraction(VRAM_FRACTION)
    kwargs = {"torch_dtype": torch.float16, "attn_implementation": "sdpa"}
    if quant != "none":
        from transformers import BitsAndBytesConfig

        kwargs["quantization_config"] = (
            BitsAndBytesConfig(load_in_8bit=True) if quant == "8bit" else
            BitsAndBytesConfig(load_in_4bit=True, bnb_4bit_quant_type="nf4",
                               bnb_4bit_compute_dtype=torch.float16))
    model = SentenceTransformer(name, device="cuda", model_kwargs=kwargs,
                                processor_kwargs={"padding_side": "left"})
    model.max_seq_length = max_tokens
    return model


def encode(model, texts: list[str], budget: int, prompt: str | None, stats: dict) -> np.ndarray:
    """Embed *texts* longest first, with the temperature guard.

    Attention memory grows with batch × length², so a batch holds as many
    texts as fit ``budget`` = (tokens of the longest text)² × batch size.
    """
    order = sorted(range(len(texts)), key=lambda i: -len(texts[i]))
    out = np.zeros((len(texts), model.get_sentence_embedding_dimension()), np.float32)
    start = 0
    while start < len(order):
        guard_temperature(stats)
        longest = min(model.max_seq_length, len(texts[order[start]]) // 3 + 64)
        size = int(max(1, min(64, budget // (longest * longest))))
        rows = order[start:start + size]
        vectors = model.encode([texts[i] for i in rows], batch_size=size, prompt=prompt,
                               normalize_embeddings=True, convert_to_numpy=True,
                               show_progress_bar=False)
        out[rows] = vectors
        start += size
    return out


def recall_table(official: np.ndarray, snip: np.ndarray, docs: np.ndarray,
                 inputs: dict, label: str) -> None:
    """Print gold-in-top-k for the official-only and the production mix scoring."""
    codes = inputs["codes"]
    position = {code: i for i, code in enumerate(codes)}
    rows = inputs["docs"]
    off = docs @ official.T                                  # [docs, codes]
    snip_best = np.einsum("dk,cnk->dcn", docs, snip).max(axis=2)
    for scorer, scores in (("official", off), ("mix", 0.5 * off + 0.5 * snip_best)):
        ranks = np.argsort(-scores, axis=1)[:, :20]
        for split in ("test", "all"):
            sel = [i for i, r in enumerate(rows) if split == "all" or r["split"] == split]
            golden = [i for i in sel if rows[i]["dataset"] == "golden" and rows[i]["gold"]]
            multi = [i for i in sel if rows[i]["dataset"] == "multi" and rows[i]["gold"]]

            def hit(i: int, code: str, k: int) -> bool:
                return code in position and position[code] in ranks[i, :k]

            parts = [f"{label:14} {scorer:8} {split:4}"]
            for k in (5, 10, 15, 20):
                parts.append(f"g@{k} {np.mean([hit(i, rows[i]['gold'][0], k) for i in golden]):.1%}")
            others = [(i, c) for i in multi for c in dict.fromkeys(rows[i]["gold"][1:])]
            xdiv = [(i, c) for i, c in others if c[:2] != rows[i]["gold"][0][:2]]
            parts.append(f"| multi@10 main {np.mean([hit(i, rows[i]['gold'][0], 10) for i in multi]):.0%}"
                         f" others {np.mean([hit(i, c, 10) for i, c in others]):.1%}"
                         f" xdiv {np.mean([hit(i, c, 10) for i, c in xdiv]):.0%}")
            print("  ".join(parts))


def main() -> None:
    """Embed (or load) the vectors of one model and print its recall."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--baseline", action="store_true", help="score the Gemini vectors")
    parser.add_argument("--model")
    parser.add_argument("--tag")
    parser.add_argument("--quant", default="none", choices=("none", "8bit", "4bit"))
    parser.add_argument("--max-tokens", type=int, default=4096)
    parser.add_argument("--budget", type=int, default=2048 * 2048,
                        help="batch × longest², the attention memory knob")
    parser.add_argument("--instruction", default="de", choices=("de", "en", "none"))
    args = parser.parse_args()
    inputs = json.loads((HERE / "inputs.json").read_text("utf-8"))
    if args.baseline:
        base = np.load(HERE / "baseline_gemini.npz")
        recall_table(base["official"], base["snip"], base["docs"], inputs, "gemini-001")
        return
    cache = HERE / f"vectors_{args.tag}.npz"
    if cache.exists():
        data = np.load(cache)
        official, snip, docs = data["official"], data["snip"], data["docs"]
        print(f"loaded {cache.name}: {json.loads(str(data['meta']))}")
    else:
        stats = {"max_temp": 0, "paused_s": 0.0}
        t0 = time.time()
        model = load_model(args.model, args.quant, args.max_tokens)
        t1 = time.time()
        official = encode(model, inputs["official"], args.budget, None, stats)
        snippets = encode(model, inputs["snippets"], args.budget, None, stats)
        snip = snippets.reshape(len(inputs["codes"]), inputs["snippets_per_code"], -1)
        t2 = time.time()
        prompt = (None if args.instruction == "none"
                  else f"Instruct: {INSTRUCTIONS[args.instruction]}\nQuery:")
        docs = encode(model, [d["text"] for d in inputs["docs"]], args.budget, prompt, stats)
        t3 = time.time()
        import torch

        meta = {"model": args.model, "quant": args.quant, "max_tokens": args.max_tokens,
                "instruction": args.instruction, "load_s": round(t1 - t0, 1),
                "codes_s": round(t2 - t1, 1), "docs_s": round(t3 - t2, 1),
                "docs_per_s": round(len(docs) / max(t3 - t2, 1e-9), 2),
                "peak_vram_gb": round(torch.cuda.max_memory_allocated() / 2**30, 2),
                "max_temp_c": stats["max_temp"], "paused_s": round(stats["paused_s"], 1)}
        np.savez_compressed(cache, official=official, snip=snip, docs=docs,
                            meta=json.dumps(meta))
        print(json.dumps(meta))
        hours = 2_414_065 / meta["docs_per_s"] / 3600
        print(f"2.41 M sites at this rate: {hours:.0f} h ({hours / 24:.1f} days)")
    recall_table(official, snip, docs, inputs, args.tag)


if __name__ == "__main__":
    main()
