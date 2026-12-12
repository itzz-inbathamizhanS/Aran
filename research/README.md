# Aran research prototype

Reproducible experiments behind the Aran design note.

```
./fetch_data.sh          # real public logs (Loghub, 16 systems, 32,000 lines)
python3 experiment.py    # writes results.json (about 3 minutes)
```

- `aran_core.py`: Verhoeff and Luhn checks, NIST SP 800-38G FF1 (passes the NIST sample vectors), checksum-complement tokens, exact min-entropy counts for masks.
- `test_core.py`: test vectors and invariants (`python3 -m pytest test_core.py`).
- `experiment.py`: E1 false alarms on real logs, E2 token separability, E3 leak attribution, E4 leakage of masking formats.

No real person's identifier is used anywhere. Identifiers in E2 and E3 are generated with valid checksums.

## AI and immune layers

```
./fetch_ai_data.sh       # CoNLL-2003, HiNER (Hindi), Hinglish NER tweets, UCI SMS, labelled BGL logs
pip install scikit-learn sklearn-crfsuite
python3 experiment_ai.py # writes results_ai.json (about 20 minutes on a laptop CPU)
python3 -m pytest test_ai.py
```

| File | Owner pair | What it is |
| --- | --- | --- |
| `synth.py` | all | Generated test identifiers (checksum-valid, belong to no one) and bank-style log lines in English, Hindi and Hinglish, with disjoint train and test templates and names |
| `ai/ner.py` | Bharadhwaj, Arun | CRF named-entity model for names and addresses in log text |
| `ai/context_clf.py` | Bharadhwaj, Arun | Context classifier that tells OTPs and UPI IDs from look-alike numbers and user@host strings |
| `ai/detector.py` | Bharadhwaj, Arun | Calibrated detector: fuses checksum, context and NER evidence into one probability per finding |
| `immune/ais.py` | Inbathamizhan, Aasif | Artificial immune system: V-detector negative selection, immune memory, self-tolerance |
| `immune/flows.py` | Inbathamizhan, Aasif | Simulated bank data-flow telemetry with six labelled exfiltration scenarios |
| `firewall/aran_firewall.py` | Inbathamizhan, Aasif | The wired firewall: detect, tokenise or destroy, count flows, hand them to the immune layer |
| `experiment_ai.py` | all | Experiments E5 to E9 |
| `results_ai.json` | all | Results of the last run |

Results are written up in [docs/research/ai-and-immune-layers.md](../docs/research/ai-and-immune-layers.md).

## Normaliser, registries and typo repair

```
python3 -m pytest test_registry.py
python3 experiment_registry.py      # E10 to E12, writes results_registry.json
```

| File | Owner pair | What it is |
| --- | --- | --- |
| `firewall/normalise.py` | Inbathamizhan, Aasif | Undoes escapes, other-script digits, separators, zero-width characters, split fields and base64, with a map back to the original line |
| `firewall/registry.py` | Inbathamizhan, Aasif | Cuckoo filter, own-customer registry, trace-bound OTP registry, typo neighbours |
| `ai/detector.py` | Bharadhwaj, Arun | Now adds registry evidence by Bayes' rule and scans every normalised view |
| `experiment_registry.py` | all | Experiments E10 to E12 |

Results are written up in [docs/research/normaliser-and-registries.md](../docs/research/normaliser-and-registries.md).

## Post-quantum upgrade

```
pip install "cryptography>=50"   # ships ML-KEM and ML-DSA
python3 -m pytest test_pqc.py test_shredder.py
python3 experiment_pqc.py        # writes results_pqc.json and pqc/cbom.json (about 1 minute)
python3 -m pqc.cbom ..           # cryptographic bill of materials for the repo
```

| File | Owner pair | What it is |
| --- | --- | --- |
| `pqc/hybrid.py` | Inbathamizhan, Aasif | Hybrid signatures (Ed25519 + ML-DSA-65), hybrid key sealing (X25519 + ML-KEM-768, X-Wing style combiner), Mosca's inequality |
| `pqc/cbom.py` | Inbathamizhan, Aasif | CBOM scanner: finds crypto primitives in Python code and marks what a quantum computer breaks; writes CycloneDX 1.6 |
| `experiment_pqc.py` | Inbathamizhan, Aasif | E17 retroactive un-erasure, E18 cost, E19 CBOM and Mosca table |

Report: [Post-quantum upgrade](../docs/research/post-quantum.md).

## Multi-seed & External SOTA Baselines (E20–E21)

```bash
python experiment_baselines.py --aran        # E20 5-seed + bootstrap CIs + exports bench_e9_seed11.json / bench_e15_cases.json
# In a separate venv (presidio-analyzer + spacy en_core_web_lg to avoid numpy conflicts with detector.pkl):
python experiment_baselines.py --presidio    # E21 Presidio (Default & India-custom) on identical splits -> merges into results_baselines.json
```

## Reproducibility Notes (Submitted Baseline vs. `r1-revision` Upgrades)

- **Baseline snapshot (`v1.0-submitted`):** Preserves the state reported in the original JISA manuscript (`test_pqc.py::test_cbom_finds_hybrids_and_no_128_bit_keys_in_product_code` flags the 6 classical Ed25519 edge-config signing calls in `../aran_cloud/fw_core.py`).
- **Branch `r1-revision` upgrades:** Upgrades edge-config signing (`aran_cloud/fw_core.py`, `aran_cloud/edge_plane.py`, `aran_edge/test_edge.py`) to hybrid `Ed25519+ML-DSA-65` with zero `broken` algorithms reported by `python -m pqc.cbom ..`, adds offline verification in `../aran_cloud/test_edge_signing.py`, and adds `experiment_baselines.py` / `results_baselines.json`.
- **Fast offline verification (`47` tests + CBOM):**
  ```bash
  python -m pytest test_pqc.py test_core.py test_shredder.py test_registry.py test_next.py -v   # 37 passed
  python -m pytest test_ai.py -k "not negative_selection" -v                                   # 7 passed, 1 deselected
  python -m pytest ../aran_cloud/test_fw_masking.py ../aran_cloud/test_edge_signing.py -v      # 3 passed
  python -m pqc.cbom ..                                                                        # 0 broken primitives
  ```
  (`test_ai.py::test_negative_selection_never_covers_self` fits `VDetectorNSA(coverage=0.999)` over 300 3D points and exceeds 60s on CPU, so it is deselected in quick checks.)
- **Live-service tests (`aran_cloud/`, `aran_edge/`):** Full server integration tests connect to running local services on `127.0.0.1:8000` and `127.0.0.1:8100` (start via `./scripts/run_demo.sh` or `docker compose up`), whereas `../aran_cloud/test_fw_masking.py`, `../aran_cloud/test_edge_signing.py`, and `research/` run standalone offline.


