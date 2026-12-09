import json
import argparse
from collections import Counter


def load_sarif_alerts(path):
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    results = data.get("runs", [{}])[0].get("results", [])
    alerts = []
    for r in results:
        alerts.append({
            "ruleId": r.get("ruleId", "unknown"),
            "level": r.get("level", "unspecified"),
            "message": r.get("message", {}).get("text", ""),
        })
    return alerts


def compare_sarif(baseline_path, synthetic_path):
    base_alerts = load_sarif_alerts(baseline_path)
    synth_alerts = load_sarif_alerts(synthetic_path)

    base_rules = Counter((a["ruleId"], a["level"]) for a in base_alerts)
    synth_rules = Counter((a["ruleId"], a["level"]) for a in synth_alerts)

    matched = sum((base_rules & synth_rules).values())
    total_base = len(base_alerts)
    total_synth = len(synth_alerts)
    recall = (matched / total_base * 100.0) if total_base else 100.0
    precision = (matched / total_synth * 100.0) if total_synth else (100.0 if total_base == 0 else 0.0)

    print("\n=== Argus SARIF Equivalence Report ===")
    print(f"Baseline : {baseline_path} ({total_base} alerta(s))")
    print(f"Synthetic: {synthetic_path} ({total_synth} alerta(s))\n")

    print("| Regra (ruleId) | Severidade | Baseline | Sintético | Match |")
    print("| :--- | :--- | :---: | :---: | :---: |")
    all_keys = sorted(set(base_rules.keys()) | set(synth_rules.keys()))
    for rule_id, level in all_keys:
        b = base_rules[(rule_id, level)]
        s = synth_rules[(rule_id, level)]
        m = min(b, s)
        print(f"| `{rule_id}` | `{level}` | {b} | {s} | {m}/{b} |")

    print(f"\nPreservação (Recall) : {recall:.1f}% ({matched}/{total_base})")
    print(f"Precisão (Precision) : {precision:.1f}% ({matched}/{total_synth})")

    print("\n--- Detalhe dos Alertas Sintéticos ---")
    for a in synth_alerts:
        print(f"- [{a['ruleId']} | {a['level']}] {a['message']}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Compara relatórios SARIF do Argus (original vs. sintético).")
    parser.add_argument("--baseline", required=True, help="Caminho para o ficheiro .sarif original.")
    parser.add_argument("--synthetic", required=True, help="Caminho para o ficheiro .sarif sintético.")
    args = parser.parse_args()
    compare_sarif(args.baseline, args.synthetic)