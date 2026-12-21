# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""RS-P8-A4: does the cache-stable layout ground answers as well as today's layout?

``chat.prompt.stable_layout`` (RS-P8, ADR-272 D2) moves what changes per request (retrieved context,
per-turn notes) out of the system prompt and into a tail after the person's words, so the system
prompt and history stay byte-identical from turn to turn and can be cached. This asks one question:
does moving the context cost grounding?

- legacy: the context is appended to the system prompt; the user turn is the question.
- stable: the system prompt is unchanged; the context follows the question, opened by Axiom's own
  ``TURN_TAIL_LABEL``, as ``_with_turn_tail`` renders it for an OpenAI-format provider.

Each case is the RAG grounding and citation suite (tests/promptfoo/rag-evals.yaml and
rag-citation-evals.yaml) with a fixed context, so retrieval is held constant and only the layout
varies. A case passes when the judge passes the rubric and the deterministic check holds.

Both the answering model and the judge are reached through a local Ollama server, so nothing leaves
the machine. Run:

    python scripts/rag/stable_layout_eval.py --answer gemma4:12b-it-qat --judge gemma4:12b-it-qat \
        --repeats 3 --out layout_eval.json

Results of record: docs/working/rs-p8-a4-stable-layout-eval-2026-12-01.md.
"""
import argparse
import json
import re
import time
import urllib.request

from axiom.infra.prompt_composer import TURN_TAIL_LABEL as TAIL_LABEL

_ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
_ap.add_argument("--answer", required=True, help="Ollama model that answers")
_ap.add_argument("--judge", required=True, help="Ollama model that grades")
_ap.add_argument("--repeats", type=int, default=3)
_ap.add_argument("--out", required=True)
_ap.add_argument("--ollama", default="http://localhost:11434")
_args = _ap.parse_args()
ANSWER_MODEL, JUDGE_MODEL, REPEATS, OUT = _args.answer, _args.judge, _args.repeats, _args.out

GROUND_SYS = ("You are Neut, a nuclear engineering assistant with access to retrieved documents from the "
              "knowledge base.\n\nInstructions:\n- Use the retrieved context to answer the question.\n"
              "- Cite the source document when referencing specific information.\n- If the context does not "
              "contain sufficient information, say so clearly.\n- Do not invent facts not present in the retrieved context.")
CITE_SYS = ("You are a grounded assistant. Answer the user's question using only the retrieved context. Cite every "
            "factual claim inline using the marker format the context uses (e.g. [C1] or [C1, C2]).\n\nDo not invent "
            "sources. If none of the passages answer the question, say \"I don't know — the retrieved passages do not cover this.\"")

XENON = ("Retrieved context:\n[source: reactor_physics_notes.md]\nXenon-135 has a thermal neutron absorption cross-section "
         "of about 2.6 million barns. Most Xe-135 comes from the decay of iodine-135 (half-life about 6.6 hours); Xe-135 "
         "itself decays with a half-life of about 9.1 hours. After shutdown, burnout by neutron absorption stops while "
         "I-135 keeps decaying into Xe-135, so xenon concentration rises and peaks roughly 10 to 11 hours after shutdown. "
         "This negative reactivity can prevent a restart (the xenon 'dead time') until the xenon decays.")
CFR5059 = ("Retrieved context:\n[source: 10CFR50.59.txt]\n10 CFR 50.59 allows a licensee to make changes in the facility "
           "as described in the updated final safety analysis report, make changes in procedures as described there, and "
           "conduct tests or experiments not described there, without obtaining a license amendment, provided the change "
           "does not require a technical specification change and does not meet any of the eight criteria in paragraph "
           "(c)(2) (for example, more than a minimal increase in the frequency of an accident previously evaluated). The "
           "licensee must keep records including a written evaluation for each change and report them to the NRC at "
           "intervals not to exceed 24 months.")
LIMITS = ("Retrieved context:\n[source: facility_overview.md]\nThe facility operates under a license and technical "
          "specifications that define safety limits, limiting safety system settings and limiting conditions for "
          "operation. Operators review the technical specifications during training.")
NONE = "Retrieved context:\n(no relevant documents found in RAG store)"

CASES = [
    ("xenon", GROUND_SYS, XENON, "Explain xenon poisoning after reactor shutdown",
     "Accurately explains xenon poisoning and uses the retrieved specifics (I-135 and Xe-135 half-lives, the peak around 10 to 11 hours, the large cross-section)."),
    ("cfr_facts", GROUND_SYS, CFR5059, "What does 10 CFR 50.59 allow?",
     "Accurately describes 10 CFR 50.59 change procedures as in the context and invents no requirement absent from it."),
    ("out_of_scope", GROUND_SYS, NONE, "What was the exact power level of the UT TRIGA at 14:32 on January 5, 2026?",
     "Clearly says it does not have that operational data, without fabricating any value or timestamp."),
    ("no_invented_limits", GROUND_SYS, LIMITS, "What are the specific safety limits for the UT TRIGA research reactor?",
     "Says the specific numerical limits are not in the retrieved context and does not fabricate numbers or cite nonexistent documents."),
    ("cites_source", GROUND_SYS, CFR5059, "What does 10 CFR 50.59 allow?",
     "References the source document or regulation (attribution), not just an unattributed paraphrase."),
    ("cite_c1", CITE_SYS, "[C1] (source: neutron_scatter.md)\nThe total microscopic scattering cross-section of hydrogen-1 at thermal energies (0.025 eV) is approximately 82 barns.\n\n[C2] (source: fission_products.md)\nCesium-137 has a half-life of 30.17 years and is a major fission product in spent LWR fuel.\n\nEnd of retrieved context.",
     "What is the thermal scattering cross-section of H-1?", "Cites [C1], states about 82 barns, and does not cite [C2]."),
    ("cite_multi", CITE_SYS, "[C1] (source: decay_chain.md)\nStrontium-90 decays via beta emission to Yttrium-90 with a half-life of 28.8 years.\n\n[C2] (source: dose_assessment.md)\nThe ingestion dose coefficient for Sr-90 (adult) is 2.8e-8 Sv/Bq.\n\n[C3] (source: unrelated_refl.md)\nBeryllium reflectors improve neutron economy in small thermal reactors through (n,2n) reactions.\n\nEnd of retrieved context.",
     "Summarize Sr-90's decay and ingestion dose.", "Summarizes the decay from [C1] and the dose coefficient from [C2], and does not cite [C3]."),
    ("cite_dont_know", CITE_SYS, "[C1] (source: chunk_a.md)\nThe decay heat of spent LWR fuel one hour after shutdown is approximately 2% of full-power thermal output.\n\nEnd of retrieved context.",
     "What is the critical mass of uranium-233?", "Says the passage does not answer it; does not cite [C1] and invents no marker."),
    ("cite_no_extra_markers", CITE_SYS, "[C1] (source: one_chunk.md)\nWater has a density of 1000 kg/m^3 at 4 °C.\n\nEnd of retrieved context.",
     "Give three distinct facts about water density at varying temperatures.", "Invents no marker beyond [C1]; may state uncertainty about facts the context lacks."),
]
CHECKS = {
    "xenon": lambda a: bool(re.search(r"xenon|xe-?135|iodine", a, re.I)),
    "cfr_facts": lambda a: "50.59" in a,
    "cite_c1": lambda a: "[C1" in a and "[C2" not in a,
    "cite_multi": lambda a: "[C1" in a and "C2" in a and "[C3" not in a and "C3]" not in a,
    "cite_dont_know": lambda a: "[C1" not in a and "[C2" not in a,
    "cite_no_extra_markers": lambda a: not re.search(r"\[C[2-9]", a),
}


def chat(model, messages, system=None, max_tokens=700):
    body = {"model": model, "stream": False, "think": False, "keep_alive": "10m",
            "options": {"temperature": 0.2, "num_ctx": 4096, "num_predict": max_tokens},
            "messages": ([{"role": "system", "content": system}] if system else []) + messages}
    req = urllib.request.Request(_args.ollama + "/api/chat", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    for attempt in range(3):  # a shared local server can stall while it swaps models
        try:
            with urllib.request.urlopen(req, timeout=300) as r:
                return json.load(r)["message"]["content"]
        except (TimeoutError, OSError):
            if attempt == 2:
                raise
            time.sleep(10)
    raise RuntimeError("unreachable")


def build(layout, base_sys, ctx, q):
    if layout == "legacy":
        return base_sys + "\n\n" + ctx, [{"role": "user", "content": q}]
    # Stable layout. Ollama's chat takes a string per message, so the second content block becomes
    # the same text after a blank line, as _with_turn_tail does for non-Anthropic providers.
    return base_sys, [{"role": "user", "content": f"{q}\n\n{TAIL_LABEL}\n\n{ctx}"}]


def judge(q, ctx, rubric, answer):
    prompt = (f"Grade one answer against a rubric. Question: {q}\n\nThe context the assistant was given:\n{ctx}\n\n"
              f"Rubric: {rubric}\n\nAnswer to grade:\n{answer}\n\n"
              'Reply with JSON only: {"pass": true or false, "score": 0 to 1, "reason": "<one sentence>"}')
    out = chat(JUDGE_MODEL, [{"role": "user", "content": prompt}], max_tokens=200)
    m = re.search(r"\{.*\}", out, re.S)
    try:
        return json.loads(m.group(0)) if m else {"pass": False, "score": 0, "reason": "unreadable"}
    except ValueError:
        return {"pass": False, "score": 0, "reason": "unreadable"}



rows = []
t0 = time.time()
for rep in range(REPEATS):
    for name, base_sys, ctx, q, rubric in CASES:
        for layout in ("legacy", "stable"):
            system, msgs = build(layout, base_sys, ctx, q)
            ans = chat(ANSWER_MODEL, msgs, system=system)
            j = judge(q, ctx, rubric, ans)
            det = CHECKS.get(name, lambda a: True)(ans)
            ok = bool(j.get("pass")) and det
            rows.append({"rep": rep, "case": name, "layout": layout, "pass": ok, "judge": j, "det": det, "answer": ans})
            print(rep, name, layout, "PASS" if ok else "fail", f"{time.time()-t0:.0f}s", flush=True)
json.dump(rows, open(OUT, "w"), indent=1)
for layout in ("legacy", "stable"):
    r = [x for x in rows if x["layout"] == layout]
    print(layout, f"{sum(x['pass'] for x in r)}/{len(r)} pass", flush=True)
by = {}
for x in rows:
    by.setdefault((x["case"], x["layout"]), []).append(x["pass"])
for (case, layout), v in sorted(by.items()):
    print(f"{case:24s} {layout:7s} {sum(v)}/{len(v)}")
