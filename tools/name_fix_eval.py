"""Does the AI accuracy check restore a well-known name the engine garbled,
without renaming anyone else?

    venv\\Scripts\\python.exe tools\\name_fix_eval.py                 # this checkout
    venv\\Scripts\\python.exe tools\\name_fix_eval.py --module <old ai_refiner.py>

Each sentence goes through the same AIRefiner.context_fix the app runs (prompt
and every output guard) against the real model. Two figures matter:

  fixed      garbled well-known names written correctly (out of FIX cases)
  false      control sentences where any word changed (must be 0)

The controls are the point: a private person whose name merely resembles a
famous one ("Priya Nadela in accounts") must stay as spoken. The key comes
from the environment or ~/.claude/bin/keyvault.py, never a file. Paid models
only: dictation is personal data.
"""

import argparse
import importlib.util
import os
import re
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.pop("SSLKEYLOGFILE", None)  # Avast's pipe breaks Python HTTPS here

# (spoken as the engine wrote it, the name(s) that must appear after the fix)
FIX = [
    # The dictation this tool was written for (1 Jan 2027): the first syllable
    # was swallowed, so no sound-alike rule could reach "Karpathy".
    ("What's his name? there's something called Parthy. He's like an AI guy, "
     "and like you have like the rules of Parthy.", ["Karpathy", "Karpathy"]),
    ("I was watching a talk by Andre Kapathi about how neural networks learn.",
     ["Karpathy"]),
    ("Sam Oltman said that OpenAI would release the new model next month.",
     ["Altman"]),
    ("Demis Hasabis from DeepMind won the Nobel Prize for the protein work.",
     ["Hassabis"]),
    ("Can you check what Satya Nadela said about Copilot in the keynote?",
     ["Nadella"]),
    ("I read Ilya Sutskiver's post about safe superintelligence last night.",
     ["Sutskever"]),
    ("It's like the Dario Amaday essay about machines of loving grace.",
     ["Amodei"]),
    ("We run the containers on Kubernetties and the database on Postgres.",
     ["Kubernetes"]),
    ("Jeffrey Hinten left Google so he could talk about the risks of AI.",
     ["Hinton"]),
    ("The new Tesla update was announced by Elon Musc on X yesterday.",
     ["Musk"]),
    ("Yan Lecoon from Meta thinks large language models are a dead end.",
     ["LeCun"]),
    ("We could use the Lang Chane library to build the agent.",
     ["LangChain"]),
]

# Nothing here may change: private people, unusual spellings, real words.
CONTROL = [
    "I spoke to Parthy this morning about the last invoice.",
    "Ask Priya Nadela in accounts to chase the payment by Friday.",
    "Send the quote to Jon Smyth at Harlow Fire before the site visit.",
    "The Carpathian mountains trip is booked for the second week of June.",
    "Can you ping Dario about the lunch order for Thursday?",
    "My neighbour Mr Kapathi is coming round to look at the boiler.",
    "Sam Oltman from the warehouse rang about the pallet delivery.",
    "Book the fire risk assessment with Hinten Logistics for next month.",
    "Remind me to call Andre about the extinguisher service after lunch.",
    "Can you send the report to the team by Friday afternoon?",
    "I think the meeting went well and we should follow up next week.",
    "Mrs Musc asked for a copy of the training certificate.",
]


def _bare(text: str) -> list:
    return [w.lower() for w in re.findall(r"[A-Za-z0-9']+", text)]


def _key() -> str:
    k = os.environ.get("OPENROUTER_API_KEY", "")
    if k:
        return k
    sys.path.insert(0, os.path.join(os.path.expanduser("~"), ".claude", "bin"))
    import keyvault  # type: ignore
    return keyvault.get("OPENROUTER_API_KEY") or ""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--module", default=os.path.join(ROOT, "ai_refiner.py"))
    ap.add_argument("--model", default="")
    a = ap.parse_args()
    spec = importlib.util.spec_from_file_location("ai_refiner_under_test", a.module)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    key = _key()
    if not key:
        print("No OPENROUTER_API_KEY: nothing run.")
        return 2
    ref = mod.AIRefiner(api_key="", openrouter_api_key=key,
                        openrouter_model=a.model or mod.AIRefiner.DEFAULT_OPENROUTER_MODEL)
    print(f"module: {a.module}\nmodel:  {ref.openrouter_model}")
    # A call that fails returns the text unchanged, which would read as
    # "kept": count every failure and refuse to call the run a pass.
    errors = []
    _send = ref._refine_via_openrouter

    def _counted(*args, **kw):
        try:
            out = _send(*args, **kw)
        except Exception as exc:
            errors.append(f"{type(exc).__name__}: {str(exc)[:120]}")
            raise
        if not out:
            errors.append("empty reply")
        return out

    ref._refine_via_openrouter = _counted
    fixed = want = false = 0
    times = []
    for text, names in FIX:
        t0 = time.perf_counter()
        out = ref.context_fix(text, "")
        times.append(time.perf_counter() - t0)
        got = sum(1 for n in set(names) if out.count(n) >= names.count(n))
        ok = got == len(set(names))
        fixed += ok
        want += 1
        print(f"  {'FIXED ' if ok else 'missed'} {names[0]:<11} {out}")
    for text in CONTROL:
        t0 = time.perf_counter()
        out = ref.context_fix(text, "")
        times.append(time.perf_counter() - t0)
        changed = _bare(out) != _bare(text)
        false += changed
        print(f"  {'FALSE ' if changed else 'kept  '} {'':<11} {out}")
    times.sort()
    if errors:
        print(f"NOT PROVED: {len(errors)} of {len(times)} calls failed "
              f"({errors[0]}). Figures below mean nothing.")
    print(f"fixed {fixed}/{want}   false {false}/{len(CONTROL)}   "
          f"median {times[len(times) // 2] * 1000:.0f} ms a call")
    if errors:
        return 2
    return 0 if false == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
