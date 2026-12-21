# Phase R-1 Controlled Ablation Comparison

| Arm | Configuration | Resolved | Resolve % | Repro % | False-PR % | Tokens | Cost (USD) | p50 (ms) | p95 (ms) | p vs A0 |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `A0` | Baseline local AST/git context (EW-4 parity) | 1/5 | 20.00% | 20.00% | 0.00% | 27509 | $0.00487 | 60918 | 288196 | — |
| `A1` | A0 + Qdrant semantic code retrieval | 1/5 | 20.00% | 20.00% | 0.00% | 27879 | $0.00173 | 55054 | 317802 | 1.0000 |
| `A2` | A1 + Neo4j BlastRadius & PatternMemory | 1/5 | 20.00% | 20.00% | 0.00% | 28705 | $0.00180 | 57096 | 309145 | 1.0000 |
| `K1` | Single-shot sandbox (no self-healing retries, K=1) | 1/4 | 25.00% | 25.00% | 0.00% | 10662 | $0.00082 | 27901 | 221907 | 1.0000 |
