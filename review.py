import os


def _truncate_content(content, max_chars=6000):
    """Evita exceder a janela de contexto do modelo em ficheiros muito grandes."""
    if len(content) <= max_chars:
        return content
    return content[:max_chars] + "\n\n# [... TRUNCATED FOR CONTEXT LIMIT ...]"


def review_synthetic_code(original_content, synthetic_content, client, model="qwen2.5-coder:7b"):
    """Compara o código original e o sintético para validar a qualidade da geração."""
    orig_snippet = _truncate_content(original_content)
    synth_snippet = _truncate_content(synthetic_content)

    message = (
        "Act as an expert code auditor and CI/CD security specialist. "
        "Your task is to compare the ORIGINAL code with the SYNTHETIC code generated for sandbox CI/CD testing. "
        "Before giving your final verdict, you MUST provide an <Internal_Monologue> where you step-by-step:\n"
        "1. Simulate the execution flow and semantic behavior of the synthetic code (Operational Semantics).\n"
        "2. Verify if the synthetic code retains the same structural complexity, dependencies, and data-flow/taint topology as the original, ensuring it is not overly simplified.\n"
        "3. Audit against Secret Exfiltration: Confirm absolutely NO proprietary business logic, real URLs, API keys, or sensitive internal states are present in the synthetic code.\n"
        "4. Confirm the synthetic code will still realistically trigger SAST tools (such as Argus/Bandit), linters, and CI/CD test stages.\n\n"
        "After closing </Internal_Monologue>, evaluate against this checklist and state strictly 'APPROVED' or 'NOT APPROVED' on a new line, followed by concise bullet points with your justification.\n\n"
        f"--- ORIGINAL ---\n{orig_snippet}\n\n"
        f"--- SINTÉTICO ---\n{synth_snippet}"
    )

    messages = [{"role": "user", "content": message}]
    try:
        response = client.chat.completions.create(
            model=model,
            messages=messages,
            max_tokens=1200,
            temperature=0.2,
        )
        return response.choices[0].message.content.strip()
    except Exception as e:
        return f"NOT APPROVED\n- Review failed due to LLM inference error: {e}"


def review_repository(source_repo_path, synthetic_repo_path, profile, client, model="qwen2.5-coder:7b"):
    """Revê o repositório sintético face ao original (usando original_path) e guarda o relatório."""
    print(f"\n=== Initiating Automatic Review Phase (model: {model}) ===")

    report_path = "review_report.md"

    with open(report_path, "w", encoding="utf-8") as report_file:
        report_file.write("# Synthetic Code Review Report\n")
        report_file.write(f"**Source Repository:** {source_repo_path}\n")
        report_file.write(f"**Synthetic Repository:** {synthetic_repo_path}\n")
        report_file.write(f"**Auditor Model:** {model}\n\n")

        for file_info in profile.get("files", []):
            orig_rel_path = file_info.get("original_path", file_info["name"])
            synth_rel_path = file_info["name"]

            orig_path = os.path.join(source_repo_path, orig_rel_path)
            synth_path = os.path.join(synthetic_repo_path, synth_rel_path)

            header_label = (
                f"`{synth_rel_path}` (original: `{orig_rel_path}`)"
                if orig_rel_path != synth_rel_path
                else f"`{synth_rel_path}`"
            )

            if os.path.exists(orig_path) and os.path.exists(synth_path):
                print(f"-> Reviewing: {orig_rel_path} -> {synth_rel_path}")

                with open(orig_path, "r", encoding="utf-8") as f:
                    orig_content = f.read()
                with open(synth_path, "r", encoding="utf-8") as f:
                    synth_content = f.read()

                result = review_synthetic_code(orig_content, synth_content, client, model=model)
                output_text = f"\n### File: {header_label}\n{result}\n{'-' * 40}"

                print(output_text)
                report_file.write(output_text + "\n")
            else:
                msg = (
                    f"Warning: File not found (original='{orig_path}', synthetic='{synth_path}') - Review skipped."
                )
                print(msg)
                report_file.write(f"\n### File: {header_label}\n- {msg}\n")

    print(f"\n✔ Review phase completed. Full report saved to '{report_path}'.")