# Fine-Tuning an Open LLM with Hugging Face PEFT and TRL

Companion dataset preparation script and Colab/Jupyter notebook for the blog post:
"How to Fine-Tune an Open LLM on Your Own Data with Hugging Face: A Practical LoRA/QLoRA Walkthrough (and When You Shouldn't)"

## Contents

- `prepare_dataset.py`: Cleans raw instruction/response JSONL data, deduplicates records, runs regex PII checks, formats into conversational `messages`, splits into `train.jsonl` and `eval.jsonl`, and checks token lengths against `max_length`.
- `finetune_lora_qlora.ipynb`: End-to-end training notebook covering pinned 2026 library versions (`transformers==5.27.0`, `peft==0.22.0`, `trl==1.13.0`, `datasets==5.2.0`, `bitsandbytes==0.50.2`), 16-bit LoRA, 4-bit QLoRA, side-by-side base vs. tuned evaluation, and merging adapters for private Hugging Face Hub / NVIDIA NIM serving.

## Quick Start

```bash
pip install transformers==5.27.0 peft==0.22.0 trl==1.13.0 datasets==5.2.0 bitsandbytes==0.50.2 accelerate==1.16.0
python prepare_dataset.py --input raw_examples.jsonl --out-dir ./prepared_data --model-id Qwen/Qwen3-8B
```
