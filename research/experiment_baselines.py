"""External SOTA Baselines (Microsoft Presidio) and Multi-Seed / Bootstrap CIs for Aran (E20-E21).

Split execution allows Presidio (which pins numpy < 2.5 in a separate venv) to evaluate on
the exact byte-for-byte same Loghub + financial telemetry splits exported by Aran:
  1) Export & evaluate Aran / Bare Regex + 5-seed / bootstrap CIs:
       python experiment_baselines.py --aran
  2) Evaluate Microsoft Presidio (Default + Custom India Recognizers) on those exact splits:
       <presidio_venv>/python experiment_baselines.py --presidio
"""
import argparse
import base64
import json
import os
import pickle
import random
import re
import secrets
import sys
import time

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
DATA = os.path.join(HERE, "data")
OUT_JSON = os.path.join(HERE, "results_baselines.json")
E9_CACHE = os.path.join(DATA, "bench_e9_seed11.json")
E15_CACHE = os.path.join(DATA, "bench_e15_cases.json")


def bootstrap_ci(arr, n_boot=1000, seed=42):
    arr = np.asarray(arr, dtype=float)
    if len(arr) == 0:
        return [0.0, 0.0]
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, len(arr), size=(n_boot, len(arr)))
    means = arr[idx].mean(axis=1)
    lo, hi = np.percentile(means, [2.5, 97.5])
    return [round(float(lo), 4), round(float(hi), 4)]


def make_e9_split(seed, logs, systems_g2, make_line_fn, templates_test):
    r = random.Random(seed)
    lines = []
    for sysname in systems_g2:
        for ln in logs[sysname]:
            if r.random() < 0.1:
                x = make_line_fn(r, *r.choice(templates_test), "test")
                off = len(ln) + 3
                spans = [[a + off, b + off, t, x[0][a:b]] for a, b, t in x[1]]
                lines.append([sysname, ln + " | " + x[0], len(ln), spans])
            else:
                lines.append([sysname, ln, len(ln), []])
    return lines


def run_aran_and_bootstrap():
    import experiment_ai as X
    import experiment_next as XN
    import experiment_registry as XR
    import synth
    from ai.ner import may_have_entities
    from aran_core import FF1, cc_detokenize_aadhaar, cc_token_aadhaar
    from firewall.aran_firewall import AranFirewall
    from firewall.normalise import Normaliser, b64_encode
    from firewall.registry import CustomerRegistry, OtpRegistry, canonical

    with open(os.path.join(HERE, "..", "app", "server", "models", "detector.pkl"), "rb") as fh:
        base_det = pickle.load(fh)

    def make_configured_det(reg=None, otp=None, gate=True, redteam_norm=False):
        d = XR.clone(
            base_det,
            normaliser=Normaliser(number_words=redteam_norm, lookalikes=redteam_norm, double_escapes=redteam_norm),
            registry=reg,
            otp_registry=otp,
            ner_gate=may_have_entities if gate else None,
        )
        return d

    # Pre-build shared CustomerRegistry decoy base once (50,000 customers -> 200,000 keys)
    shared_key = secrets.token_bytes(16)
    t_prep = time.time()
    base_reg = CustomerRegistry(shared_key, capacity=400_000)
    XR.decoy_customers(base_reg, 50_000, seed=311)
    base_reg_blob = pickle.dumps(base_reg)
    clean_proto_hit = {ln: int(len(X.prototype_scan(ln)) > 0) for ln in X.REAL2}
    print(f"[Prep] decoys + clean proto ready in {time.time() - t_prep:.1f}s", flush=True)

    # 1. Multi-seed E9 over 5 injection seeds on unseen Loghub G2
    seeds = [11, 22, 33, 44, 55]
    seed_rows = []
    e9_seed11_aran_outs = None
    e9_seed11_lines = None

    for sd in seeds:
        lines = make_e9_split(sd, X.LOGS, X.G2, synth.make_line, synth.TEMPLATES["test"])
        r_tr = random.Random(sd + 100)
        traces = ["%032x" % r_tr.getrandbits(128) for _ in lines]
        key = shared_key
        ids = {(t, canonical(t, v)) for _, _, _, sp in lines for _, _, t, v in sp if t in XR.ID_TYPES}
        reg = pickle.loads(base_reg_blob)
        for t, v in sorted(ids):
            reg.add(t, v)
        otp = OtpRegistry(key, ttl=1e9)
        for (_, _, _, sp), tr in zip(lines, traces):
            for _, _, t, v in sp:
                if t == "OTP":
                    otp.issue(v, tr)

        det = make_configured_det(reg=reg, otp=otp, gate=True, redteam_norm=False)
        fw = AranFirewall(det, key)
        t0 = time.time()
        outs = [
            fw.process(text, src="app-" + s, sink="log-platform", hour=i % 24, trace_id=traces[i])
            for i, (s, text, _, _) in enumerate(lines)
        ]
        dt = time.time() - t0

        clean_changed_vec = []
        clean_types = {}
        entity_caught_vec = []
        proto_clean_vec = []
        proto_entity_vec = []
        caught_by_type, total_by_type = {}, {}

        retok_aran = 0
        for (s, text, _, spans), (out, fs) in zip(lines, outs):
            if not spans:
                changed = int(out != text)
                clean_changed_vec.append(changed)
                for f in fs:
                    if f.p >= 0.5:
                        clean_types[f.type] = clean_types.get(f.type, 0) + 1
                proto_clean_vec.append(clean_proto_hit[text] if text in clean_proto_hit else int(len(X.prototype_scan(text)) > 0))
            else:
                proto_hits = X.prototype_scan(text)
                for a, b, typ, val in spans:
                    total_by_type[typ] = total_by_type.get(typ, 0) + 1
                    hit = int(val not in out)
                    entity_caught_vec.append(hit)
                    caught_by_type[typ] = caught_by_type.get(typ, 0) + hit
                    proto_h = any(not (pe <= a or ps >= b) for _, ps, pe in proto_hits)
                    proto_entity_vec.append(int(proto_h))
                retok_aran += sum(1 for f in det.scan(out) if f.type in ("AADHAAR", "CARD"))

        rec = float(np.mean(entity_caught_vec))
        fpr = float(np.mean(clean_changed_vec))
        tp = int(sum(entity_caught_vec))
        fp = int(sum(clean_changed_vec))
        prec = tp / max(1, tp + fp)
        f1 = 2 * prec * rec / max(1e-9, prec + rec)
        p_tp = int(sum(proto_entity_vec))
        p_fp = int(sum(proto_clean_vec))
        p_rec = float(np.mean(proto_entity_vec))
        p_prec = p_tp / max(1, p_tp + p_fp)
        p_f1 = 2 * p_prec * p_rec / max(1e-9, p_prec + p_rec)
        seed_rows.append(dict(
            seed=sd,
            recall=round(rec, 4),
            recall_ci=bootstrap_ci(entity_caught_vec),
            clean_fpr=round(fpr, 4),
            clean_fpr_ci=bootstrap_ci(clean_changed_vec),
            clean_fa_count=fp,
            clean_total=len(clean_changed_vec),
            clean_types=clean_types,
            precision=round(prec, 4),
            f1=round(f1, 4),
            lps=round(len(lines) / dt),
            tokens_redetected=retok_aran,
            proto_recall=round(p_rec, 4),
            proto_precision=round(p_prec, 4),
            proto_f1=round(p_f1, 4),
            proto_clean_fpr=round(float(np.mean(proto_clean_vec)), 4),
            proto_clean_fa=p_fp,
            proto_recall_ci=bootstrap_ci(proto_entity_vec),
            proto_fpr_ci=bootstrap_ci(proto_clean_vec),
            recall_by_type={k: round(caught_by_type[k] / total_by_type[k], 4) for k in sorted(total_by_type)},
        ))
        if sd == 11:
            e9_seed11_lines = lines
            e9_seed11_aran_outs = [out for out, _ in outs]
        print(f"[Aran E9 seed={sd}] recall={rec:.4f} prec={prec:.4f} f1={f1:.4f} clean_FA={fp}/{len(clean_changed_vec)} ({fpr:.2%}) lps={round(len(lines)/dt)} | Proto recall={p_rec:.4f} clean_FA={p_fp}", flush=True)

    # 2. Export exact E9 seed=11 lines + E15 26-trick lines for identical Presidio evaluation
    with open(E9_CACHE, "w", encoding="utf-8") as fh:
        json.dump(dict(lines=e9_seed11_lines, aran_protected=e9_seed11_aran_outs), fh, ensure_ascii=False)

    # E15 cases + Aran bootstrap CI
    rows_e15 = [x for x in X.TEST if any(t in ("AADHAAR", "CARD", "MOBILE") for _, _, t in x["spans"])][:500]
    tricks = dict(XR.TRICKS)
    tricks.update(XN.NEW_TRICKS)
    key_e15 = secrets.token_bytes(16)
    reg_e15 = CustomerRegistry(key_e15, capacity=50_000)
    for x in X.TEST:
        for a, b, t in x["spans"]:
            if t in XR.ID_TYPES:
                reg_e15.add(t, x["text"][a:b])

    e15_cases = []
    for trick, fn in tricks.items():
        if trick == "plain (control)":
            continue
        cases_for_trick = []
        for x in rows_e15:
            text, vals, pieces, last = x["text"], [], [], 0
            for a, b, typ in sorted(x["spans"]):
                v = text[a:b]
                if typ in ("AADHAAR", "CARD", "MOBILE"):
                    dgt = canonical(typ, v)
                    dgt = dgt[-10:] if typ == "MOBILE" else dgt
                    h = fn(dgt, typ) if fn else v
                    vals.append(XN.typo1(dgt, typ) if fn is XN.typo1 else dgt)
                    pieces += [text[last:a], h]
                else:
                    pieces += [text[last:a], v]
                last = b
            line = "".join(pieces) + text[last:]
            if trick == "base64 of the line":
                line = "payload=" + b64_encode(line, "std", True)
            elif trick == "base64 of base64":
                line = "payload=" + b64_encode(b64_encode(line, "std", True), "std", True)
            cases_for_trick.append([line, vals])
        e15_cases.append(dict(trick=trick, cases=cases_for_trick))

    det_e15 = make_configured_det(reg=reg_e15, gate=True, redteam_norm=True)
    fw_e15 = AranFirewall(det_e15, key_e15)
    t0 = time.time()
    aran_e15_row_scores = []
    aran_e15_trick_rates = {}
    for entry in e15_cases:
        tr = entry["trick"]
        caught = total = 0
        per_row = []
        for line, vals in entry["cases"]:
            out, _ = fw_e15.process(line, "app", "log-platform")
            dd = XN.judge_digits(out)
            rc = sum(v not in dd for v in vals)
            caught += rc
            total += len(vals)
            per_row.append(rc / len(vals))
        aran_e15_trick_rates[tr] = round(caught / total, 4)
        aran_e15_row_scores.append(per_row)
    e15_dt = time.time() - t0
    aran_row_means = np.mean(aran_e15_row_scores, axis=0)

    with open(E15_CACHE, "w", encoding="utf-8") as fh:
        json.dump(dict(cases=e15_cases, clean_lines=X.REAL2), fh, ensure_ascii=False)

    # 3. Multi-seed E3 attribution across 5 seeds x 200 trials = 1,000 trials across dump sizes
    e3_all_ok = 0
    e3_trials = 0
    for sd in seeds:
        r3 = random.Random(sd + 300)
        sinks = [f"sink-{i:02d}" for i in range(40)]
        master = secrets.token_bytes(32)
        tk_key = secrets.token_bytes(32)
        ff1 = FF1(master, 10)
        cands = [canonical("AADHAAR", synth.gen_aadhaar(r3)) for _ in range(500)]
        valid_set = set(cands)
        by_sink = {sk: [cc_token_aadhaar(ff1, tk_key, x, sk) for x in cands] for sk in sinks}
        for k in (1, 2, 5, 50):
            for _ in range(50):
                sk_true = r3.choice(sinks)
                sample = r3.sample(by_sink[sk_true], k)
                best_sk, best_hits = None, -1
                for sk in sinks:
                    hits = sum(cc_detokenize_aadhaar(ff1, tok, sk) in valid_set for tok in sample)
                    if hits > best_hits:
                        best_hits = hits
                        best_sk = sk
                e3_all_ok += int(best_sk == sk_true)
                e3_trials += 1

    out_data = {}
    if os.path.exists(OUT_JSON):
        out_data = json.load(open(OUT_JSON, encoding="utf-8"))
    out_data["aran_and_regex_multiseed"] = dict(
        e9_seeds=seed_rows,
        e9_summary=dict(
            aran_recall_mean=round(float(np.mean([x["recall"] for x in seed_rows])), 4),
            aran_recall_sd=round(float(np.std([x["recall"] for x in seed_rows], ddof=1)), 4),
            aran_clean_fpr_mean=round(float(np.mean([x["clean_fpr"] for x in seed_rows])), 5),
            aran_clean_fpr_sd=round(float(np.std([x["clean_fpr"] for x in seed_rows], ddof=1)), 5),
            aran_precision_mean=round(float(np.mean([x["precision"] for x in seed_rows])), 4),
            aran_f1_mean=round(float(np.mean([x["f1"] for x in seed_rows])), 4),
            aran_lps_mean=round(float(np.mean([x["lps"] for x in seed_rows])), 1),
            proto_recall_mean=round(float(np.mean([x["proto_recall"] for x in seed_rows])), 4),
            proto_recall_sd=round(float(np.std([x["proto_recall"] for x in seed_rows], ddof=1)), 4),
            proto_precision_mean=round(float(np.mean([x["proto_precision"] for x in seed_rows])), 4),
            proto_f1_mean=round(float(np.mean([x["proto_f1"] for x in seed_rows])), 4),
            proto_clean_fpr_mean=round(float(np.mean([x["proto_clean_fpr"] for x in seed_rows])), 4),
            proto_clean_fpr_sd=round(float(np.std([x["proto_clean_fpr"] for x in seed_rows], ddof=1)), 4),
        ),
        e15_aran=dict(
            mean_over_26_hidden_tricks=round(float(np.mean(list(aran_e15_trick_rates.values()))), 4),
            ci_95=bootstrap_ci(aran_row_means),
            tricks_fully_caught=sum(v >= 0.99 for v in aran_e15_trick_rates.values()),
            lps=round(26 * len(rows_e15) / e15_dt),
            by_trick=aran_e15_trick_rates,
        ),
        e3_attribution=dict(correct=e3_all_ok, trials=e3_trials, accuracy=round(e3_all_ok / e3_trials, 4)),
    )
    with open(OUT_JSON, "w", encoding="utf-8") as fh:
        json.dump(out_data, fh, indent=1, ensure_ascii=False)
    print("Saved Aran multi-seed + bootstrap summary to", OUT_JSON, flush=True)


def run_presidio():
    from presidio_analyzer import AnalyzerEngine, Pattern, PatternRecognizer

    with open(E9_CACHE, encoding="utf-8") as fh:
        e9 = json.load(fh)
    with open(E15_CACHE, encoding="utf-8") as fh:
        e15 = json.load(fh)

    lines = e9["lines"]
    aran_protected = e9["aran_protected"]

    base_eng = AnalyzerEngine()
    print("[Presidio Prep] batch-processing E9 (16,000 lines) & E15 (13,000 lines) with en_core_web_lg...", flush=True)
    t_nlp0 = time.time()
    e9_texts = [t for _, t, _, _ in lines]
    e9_artifacts = [art for _, art in base_eng.nlp_engine.process_batch(texts=e9_texts, language="en", batch_size=256)]
    e15_texts = [line for entry in e15["cases"] for line, _ in entry["cases"]]
    e15_artifacts = [art for _, art in base_eng.nlp_engine.process_batch(texts=e15_texts, language="en", batch_size=256)]
    aran_prot_sample = aran_protected[:2000]
    prot_artifacts = [art for _, art in base_eng.nlp_engine.process_batch(texts=aran_prot_sample, language="en", batch_size=256)]
    print(f"[Presidio Prep] shared spaCy batch completed in {time.time() - t_nlp0:.1f}s", flush=True)

    def build_engine(with_india_custom: bool):
        eng = AnalyzerEngine(nlp_engine=base_eng.nlp_engine)
        if with_india_custom:
            eng.registry.add_recognizer(PatternRecognizer(
                supported_entity="IN_AADHAAR_CUSTOM",
                patterns=[Pattern("aadhaar", r"(?<!\d)[2-9]\d{3}[ -]?\d{4}[ -]?\d{4}(?!\d)", 0.75)],
                context=["aadhaar", "uid", "kyc"],
            ))
            eng.registry.add_recognizer(PatternRecognizer(
                supported_entity="IN_PAN_CUSTOM",
                patterns=[Pattern("pan", r"\b[A-Z]{5}\d{4}[A-Z]\b", 0.85)],
                context=["pan", "income tax"],
            ))
            eng.registry.add_recognizer(PatternRecognizer(
                supported_entity="IN_MOBILE_CUSTOM",
                patterns=[Pattern("mobile", r"(?:\+91[ -]?)?[6-9]\d{9}\b", 0.55)],
                context=["mobile", "phone", "call", "sms", "whatsapp"],
            ))
            eng.registry.add_recognizer(PatternRecognizer(
                supported_entity="IN_UPI_CUSTOM",
                patterns=[Pattern("upi", r"[A-Za-z0-9.\-_]{2,}@(?:ok(?:icici|axis|sbi|hdfcbank)|ybl|ibl|axl|paytm|upi)\b", 0.75),
                          Pattern("upi_ctx", r"[A-Za-z0-9.\-_]{2,}@[a-zA-Z]{2,}", 0.20)],
                context=["upi", "vpa", "paytm", "okicici", "ybl", "bhim", "gpay"],
            ))
            eng.registry.add_recognizer(PatternRecognizer(
                supported_entity="OTP_CUSTOM",
                patterns=[Pattern("otp", r"\b\d{4,8}\b", 0.20)],
                context=["otp", "one-time", "passcode", "verification", "pin", "code"],
            ))
            ents = ["CREDIT_CARD", "PHONE_NUMBER", "IN_AADHAAR", "IN_PAN", "PERSON", "LOCATION",
                    "IN_AADHAAR_CUSTOM", "IN_PAN_CUSTOM", "IN_MOBILE_CUSTOM", "IN_UPI_CUSTOM", "OTP_CUSTOM"]
        else:
            ents = ["CREDIT_CARD", "PHONE_NUMBER", "IN_AADHAAR", "IN_PAN", "PERSON", "LOCATION"]
        return eng, ents

    def eval_e9(name, eng, ents):
        t0 = time.time()
        clean_fa_vec = []
        clean_by_ent = {}
        ent_caught_vec = []
        by_type_c, by_type_t = {}, {}
        for (_, text, plen, spans), art in zip(lines, e9_artifacts):
            hits = eng.analyze(text=text, nlp_artifacts=art, entities=ents, language="en", score_threshold=0.5)
            if not spans:
                clean_fa_vec.append(int(len(hits) > 0))
                for h in hits:
                    clean_by_ent[h.entity_type] = clean_by_ent.get(h.entity_type, 0) + 1
            else:
                for a, b, typ, val in spans:
                    by_type_t[typ] = by_type_t.get(typ, 0) + 1
                    ov = any(not (h.end <= a or h.start >= b) for h in hits)
                    ent_caught_vec.append(int(ov))
                    by_type_c[typ] = by_type_c.get(typ, 0) + int(ov)
        dt = time.time() - t0
        # Check how many Aran tokens Presidio re-flags vs does not
        retok_hits = 0
        for ptxt, art in zip(aran_prot_sample, prot_artifacts):
            hits = eng.analyze(text=ptxt, nlp_artifacts=art, entities=["CREDIT_CARD", "IN_AADHAAR", "IN_AADHAAR_CUSTOM"], language="en", score_threshold=0.5)
            retok_hits += len(hits)

        rec = float(np.mean(ent_caught_vec))
        fpr = float(np.mean(clean_fa_vec))
        tp = int(sum(ent_caught_vec))
        fp = int(sum(clean_fa_vec))
        prec = tp / max(1, tp + fp)
        f1 = 2 * prec * rec / max(1e-9, prec + rec)
        res = dict(
            recall=round(rec, 4),
            recall_ci=bootstrap_ci(ent_caught_vec),
            clean_fpr=round(fpr, 4),
            clean_fpr_ci=bootstrap_ci(clean_fa_vec),
            clean_fa_count=fp,
            clean_total=len(clean_fa_vec),
            clean_by_entity=clean_by_ent,
            precision=round(prec, 4),
            f1=round(f1, 4),
            lps_matcher_only=round(len(lines) / dt),
            recall_by_type={k: round(by_type_c[k] / by_type_t[k], 4) for k in sorted(by_type_t)},
            aran_token_sample_flags=retok_hits,
        )
        print(f"[{name} E9] recall={rec:.4f} prec={prec:.4f} f1={f1:.4f} clean_FA={fp}/{len(clean_fa_vec)} ({fpr:.2%})", flush=True)
        return res

    def redact_with_presidio(text, art, eng, ents):
        hits = sorted(eng.analyze(text=text, nlp_artifacts=art, entities=ents, language="en", score_threshold=0.5),
                      key=lambda h: (h.start, -(h.end - h.start)))
        out = []
        pos = 0
        for h in hits:
            if h.start < pos:
                continue
            out.append(text[pos:h.start])
            out.append(f"<{h.entity_type}>")
            pos = h.end
        out.append(text[pos:])
        return "".join(out)

    def eval_e15(name, eng, ents):
        from firewall.normalise import (canonical_view, collapse_separators,
                                        fix_lookalikes, recanonical,
                                        words_to_digits)

        def judge_digits(out_txt):
            texts, frontier = [out_txt], [out_txt]
            for _ in range(2):
                nxt = []
                for t in frontier:
                    for m in re.finditer(r"[A-Za-z0-9+/_\-]{16,}={0,2}", t):
                        s = m.group().rstrip("=")
                        for dec in (base64.b64decode, base64.urlsafe_b64decode):
                            try:
                                nxt.append(dec(s + "=" * (-len(s) % 4)).decode("utf-8"))
                            except Exception:
                                pass
                texts += nxt
                frontier = nxt
            acc = []
            for t in texts:
                v = canonical_view(t)
                v = recanonical(*v)
                v = words_to_digits(*v, min_digits=4)
                v = fix_lookalikes(*v)
                s = collapse_separators(*v)[0]
                s = re.sub(r"0x[0-9a-fA-F]{6,}", lambda m: str(int(m.group(), 16)), s)
                s = re.sub(r"(?<=\d)[a-j](?=\d)", "", s)
                dig = re.sub(r"\D", "", s)
                acc += [dig, "".join(reversed(dig))]
            return " ".join(acc)

        t0 = time.time()
        caught_rows = []
        total_rows = []
        trick_rates = {}
        art_idx = 0
        n_tricks = len(e15["cases"])
        for entry in e15["cases"]:
            tr = entry["trick"]
            caught = total = 0
            c_vec, t_vec = [], []
            for line, vals in entry["cases"]:
                art = e15_artifacts[art_idx]
                art_idx += 1
                out = redact_with_presidio(line, art, eng, ents)
                dd = judge_digits(out)
                rc = sum(v not in dd for v in vals)
                caught += rc
                total += len(vals)
                c_vec.append(rc)
                t_vec.append(len(vals))
            trick_rates[tr] = round(caught / total, 4)
            caught_rows.append(c_vec)
            total_rows.append(t_vec)
        dt = time.time() - t0
        c_mat = np.asarray(caught_rows, dtype=float)
        t_mat = np.asarray(total_rows, dtype=float)
        rng = np.random.default_rng(42)
        idx = rng.integers(0, c_mat.shape[1], size=(1000, c_mat.shape[1]))
        # Exact ratio-of-totals across all 26 tricks per bootstrap resample
        boot_vals = np.mean(c_mat[:, idx].sum(axis=2) / t_mat[:, idx].sum(axis=2), axis=0)
        lo, hi = np.percentile(boot_vals, [2.5, 97.5])
        res = dict(
            mean_over_26_hidden_tricks=round(float(np.mean(list(trick_rates.values()))), 4),
            ci_95=[round(float(lo), 4), round(float(hi), 4)],
            tricks_fully_caught=sum(v >= 0.99 for v in trick_rates.values()),
            total_hidden_tricks=n_tricks,
            by_trick=trick_rates,
        )
        print(f"[{name} E15] mean_removed={res['mean_over_26_hidden_tricks']:.4f} full_tricks={res['tricks_fully_caught']}/{n_tricks}", flush=True)
        return res

    def eval_spacy_standalone():
        pii_labels = {"PERSON", "GPE", "LOC", "FAC"}
        nlp = base_eng.nlp_engine.nlp["en"] if isinstance(base_eng.nlp_engine.nlp, dict) else base_eng.nlp_engine.nlp
        t0 = time.time()
        docs9 = list(nlp.pipe(e9_texts, batch_size=256))
        dt = time.time() - t0
        clean_fa_vec, ent_caught_vec, clean_by_ent = [], [], {}
        by_type_c, by_type_t = {}, {}
        for (_, text, plen, spans), doc in zip(lines, docs9):
            hits = [(e.start_char, e.end_char, e.label_) for e in doc.ents if e.label_ in pii_labels]
            if not spans:
                clean_fa_vec.append(int(len(hits) > 0))
                for _, _, lbl in hits:
                    clean_by_ent[lbl] = clean_by_ent.get(lbl, 0) + 1
            else:
                for a, b, typ, val in spans:
                    by_type_t[typ] = by_type_t.get(typ, 0) + 1
                    ov = any(not (he <= a or hs >= b) for hs, he, _ in hits)
                    ent_caught_vec.append(int(ov))
                    by_type_c[typ] = by_type_c.get(typ, 0) + int(ov)
        rec, fpr = float(np.mean(ent_caught_vec)), float(np.mean(clean_fa_vec))
        tp, fp = int(sum(ent_caught_vec)), int(sum(clean_fa_vec))
        prec = tp / max(1, tp + fp)
        f1 = 2 * prec * rec / max(1e-9, prec + rec)
        e9_res = dict(
            recall=round(rec, 4),
            recall_ci=bootstrap_ci(ent_caught_vec),
            clean_fpr=round(fpr, 4),
            clean_fpr_ci=bootstrap_ci(clean_fa_vec),
            clean_fa_count=fp,
            clean_total=len(clean_fa_vec),
            clean_by_entity=clean_by_ent,
            precision=round(prec, 4),
            f1=round(f1, 4),
            lps=round(len(lines) / dt),
            recall_by_type={k: round(by_type_c[k] / by_type_t[k], 4) for k in sorted(by_type_t)},
        )

        from firewall.normalise import canonical_view, collapse_separators, fix_lookalikes, recanonical, words_to_digits
        def judge_digits_spacy(out_txt):
            texts_j, frontier = [out_txt], [out_txt]
            for _ in range(2):
                nxt = []
                for t in frontier:
                    for m in re.finditer(r"[A-Za-z0-9+/_\-]{16,}={0,2}", t):
                        s = m.group().rstrip("=")
                        for dec in (base64.b64decode, base64.urlsafe_b64decode):
                            try: nxt.append(dec(s + "=" * (-len(s) % 4)).decode("utf-8"))
                            except Exception: pass
                texts_j += nxt; frontier = nxt
            acc = []
            for t in texts_j:
                v = fix_lookalikes(*words_to_digits(*recanonical(*canonical_view(t)), min_digits=4))
                s = collapse_separators(*v)[0]
                s = re.sub(r"0x[0-9a-fA-F]{6,}", lambda m: str(int(m.group(), 16)), s)
                s = re.sub(r"(?<=\d)[a-j](?=\d)", "", s)
                dig = re.sub(r"\D", "", s)
                acc += [dig, "".join(reversed(dig))]
            return " ".join(acc)

        docs15 = list(nlp.pipe(e15_texts, batch_size=256))
        idx15, trick_rates, caught_rows, total_rows = 0, {}, [], []
        for entry in e15["cases"]:
            caught = total = 0
            c_vec, t_vec = [], []
            for line, vals in entry["cases"]:
                doc = docs15[idx15]; idx15 += 1
                hits = sorted([(e.start_char, e.end_char, e.label_) for e in doc.ents if e.label_ in pii_labels], key=lambda h: (h[0], -(h[1] - h[0])))
                out_p, pos = [], 0
                for hs, he, lbl in hits:
                    if hs < pos: continue
                    out_p.append(line[pos:hs]); out_p.append(f"<{lbl}>"); pos = he
                out_p.append(line[pos:])
                dd = judge_digits_spacy("".join(out_p))
                rc = sum(v not in dd for v in vals)
                caught += rc; total += len(vals); c_vec.append(rc); t_vec.append(len(vals))
            trick_rates[entry["trick"]] = round(caught / total, 4); caught_rows.append(c_vec); total_rows.append(t_vec)
        c_mat, t_mat = np.asarray(caught_rows, float), np.asarray(total_rows, float)
        rng = np.random.default_rng(42); idx_b = rng.integers(0, c_mat.shape[1], size=(1000, c_mat.shape[1]))
        bm = np.mean(c_mat[:, idx_b].sum(axis=2) / t_mat[:, idx_b].sum(axis=2), axis=0)
        e15_res = dict(
            mean_over_26_hidden_tricks=round(float(np.mean(list(trick_rates.values()))), 4),
            ci_95=[round(float(np.percentile(bm, 2.5)), 4), round(float(np.percentile(bm, 97.5)), 4)],
            tricks_fully_caught=sum(v >= 0.99 for v in trick_rates.values()),
            total_hidden_tricks=len(e15["cases"]),
        )
        print(f"[spacy_ner_lg E9] recall={rec:.4f} f1={f1:.4f} clean_FA={fp}/{len(clean_fa_vec)} E15={e15_res['mean_over_26_hidden_tricks']:.4f}", flush=True)
        return dict(e9=e9_res, e15=e15_res)

    res_presidio = {"spacy_ner_lg": eval_spacy_standalone()}
    for label, custom in (("presidio_default", False), ("presidio_india_custom", True)):
        eng, ents = build_engine(custom)
        res_presidio[label] = dict(
            e9=eval_e9(label, eng, ents),
            e15=eval_e15(label, eng, ents),
        )

    base_p = os.path.join(HERE, "results_baselines.json")
    if os.path.exists(base_p):
        with open(base_p, encoding="utf-8") as fh:
            combined = json.load(fh)
        combined["presidio_baselines"] = res_presidio
        with open(base_p, "w", encoding="utf-8") as fh:
            json.dump(combined, fh, indent=1, ensure_ascii=False)
        print("Merged Presidio + spaCy baselines into", base_p, flush=True)
    else:
        out_p = os.path.join(HERE, "results_presidio.json")
        with open(out_p, "w", encoding="utf-8") as fh:
            json.dump(dict(presidio_baselines=res_presidio), fh, indent=1, ensure_ascii=False)
        print("Saved Presidio baselines to", out_p, flush=True)


def run_e8_baselines():
    import experiment_ai as X
    X.e8()
    e8_res = X.R["e8_immune"]
    out_data = {}
    if os.path.exists(OUT_JSON):
        with open(OUT_JSON, encoding="utf-8") as fh:
            out_data = json.load(fh)
    out_data["e8_flow_baselines"] = e8_res
    with open(OUT_JSON, "w", encoding="utf-8") as fh:
        json.dump(out_data, fh, indent=1, ensure_ascii=False)
    print("Saved E8 5-method baselines to", OUT_JSON, flush=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--aran", action="store_true")
    p.add_argument("--presidio", action="store_true")
    p.add_argument("--e8", action="store_true")
    args = p.parse_args()
    if args.aran:
        run_aran_and_bootstrap()
    if args.e8:
        run_e8_baselines()
    if args.presidio:
        run_presidio()
