"""Prepare, clean, deduplicate, PII-filter, and split an instruction dataset for TRL SFTTrainer."""

import argparse
import hashlib
import json
import pathlib
import re
from datasets import Dataset
from transformers import AutoTokenizer

PII_PATTERNS = {
    "email": re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
    "phone": re.compile(r"\b(?:\+?1[-.\s]?)?\(?\d{3}\)?[-.\s]?\d{3}[-.\s]?\d{4}\b"),
    "ssn": re.compile(r"\b\d{3}-\d{2}-\d{4}\b"),
    "api_key": re.compile(r"\b(?:sk-[A-Za-z0-9]{20,}|hf_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16})\b"),
}


def has_pii(text: str) -> bool:
    return any(pattern.search(text) for pattern in PII_PATTERNS.values())


def clean_text(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip())


def prepare_records(raw_path: pathlib.Path, system_prompt: str) -> tuple[list[dict], dict]:
    stats = {"total": 0, "dropped_empty": 0, "dropped_pii": 0, "dropped_dupe": 0, "kept": 0}
    seen_hashes = set()
    cleaned_rows = []

    with raw_path.open("r", encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            stats["total"] += 1
            row = json.loads(line)
            user_msg = clean_text(row.get("instruction") or row.get("prompt", ""))
            assistant_msg = clean_text(row.get("response") or row.get("completion", ""))

            if not user_msg or not assistant_msg:
                stats["dropped_empty"] += 1
                continue
            if has_pii(user_msg) or has_pii(assistant_msg):
                stats["dropped_pii"] += 1
                continue

            norm_key = hashlib.sha256(f"{user_msg.lower()}||{assistant_msg.lower()}".encode("utf-8")).hexdigest()
            if norm_key in seen_hashes:
                stats["dropped_dupe"] += 1
                continue
            seen_hashes.add(norm_key)

            cleaned_rows.append({
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_msg},
                    {"role": "assistant", "content": assistant_msg},
                ]
            })
            stats["kept"] += 1

    return cleaned_rows, stats


def main() -> None:
    parser = argparse.ArgumentParser(description="Clean and format JSONL data for Hugging Face SFTTrainer.")
    parser.add_argument("--input", type=pathlib.Path, required=True, help="Input JSONL with instruction/response fields.")
    parser.add_argument("--out-dir", type=pathlib.Path, default=pathlib.Path("./prepared_data"))
    parser.add_argument("--model-id", type=str, default="Qwen/Qwen3-8B")
    parser.add_argument("--eval-ratio", type=float, default=0.1)
    parser.add_argument("--max-length", type=int, default=2048)
    parser.add_argument("--system-prompt", type=str, default="You are a concise, accurate enterprise data assistant. Output valid JSON when requested.")
    args = parser.parse_args()

    rows, stats = prepare_records(args.input, args.system_prompt)
    print("Curation summary:", json.dumps(stats))
    if len(rows) < 10:
        raise ValueError("Fewer than 10 clean examples remain after filtering; expand your dataset before training.")

    ds = Dataset.from_list(rows).train_test_split(test_size=args.eval_ratio, seed=42)
    args.out_dir.mkdir(parents=True, exist_ok=True)
    ds["train"].to_json(args.out_dir / "train.jsonl")
    ds["test"].to_json(args.out_dir / "eval.jsonl")

    tokenizer = AutoTokenizer.from_pretrained(args.model_id)
    lengths = [len(tokenizer.apply_chat_template(ex["messages"], tokenize=True)) for ex in ds["train"]]
    over_limit = sum(1 for n in lengths if n > args.max_length)
    print(f"Train={len(ds['train'])}, Eval={len(ds['test'])}, MaxTokens={max(lengths)}, Exceeding_{args.max_length}={over_limit}")


if __name__ == "__main__":
    main()
