import os
import json
import time
import textwrap
import re

try:
    import yaml
except ImportError:
    yaml = None


def format_complexity_metrics(file_info, include_imports=False):
    """Formata as métricas AST extraídas pelo profiling para uso no prompt."""
    metrics = file_info.get("complexity_metrics")
    if not isinstance(metrics, dict):
        return str(file_info.get("complexity", "Média"))

    parts = [f"LOC: {metrics.get('loc', 0)}"]
    if "classes" in metrics:
        parts.append(f"Classes: {metrics['classes']}")
    if "functions" in metrics:
        parts.append(f"Funções: {metrics['functions']}")
    if include_imports and metrics.get("imports"):
        imports_preview = ", ".join(metrics["imports"][:15])
        parts.append(f"Imports externos de referência: {imports_preview}")
    return ", ".join(parts)


def build_global_context(profile):
    """Constrói o contexto global do repositório usando as métricas reais de profiling."""
    tree = "\n".join(
        [
            f"- {file['name']} [{file.get('kind', 'code')}/{file.get('language', 'Python')}] ({format_complexity_metrics(file)})"
            for file in profile.get("files", [])
        ]
    )
    deps = profile.get("dependencies") or "Nenhuma dependência externa especificada."
    return (
        f"Linguagem Principal: {profile.get('language', 'Python')}\n\n"
        f"Árvore de Ficheiros do Projeto:\n{tree}\n\n"
        f"Dependências Principais:\n{deps[:2000]}"
    )


def build_rag_context(synthetic_cache, max_files=5, max_chars_per_file=500, max_total_chars=3000):
    """Constrói contexto RAG limitado para não exceder a janela de contexto do LLM."""
    if not synthetic_cache:
        return "No previous files generated yet."

    recent_items = list(synthetic_cache.items())[-max_files:]
    chunks = []
    total_chars = 0

    for name, code in recent_items:
        snippet = code[:max_chars_per_file]
        entry = f"--- Ficheiro já gerado: {name} ---\n{snippet}..."
        if total_chars + len(entry) > max_total_chars:
            break
        chunks.append(entry)
        total_chars += len(entry)

    return "\n\n".join(chunks) if chunks else "No previous files generated yet."


def clean_llm_code_output(raw_text):
    """Remove cercas Markdown sem apagar código caso falte a cerca de fecho."""
    lines = raw_text.strip().splitlines()
    if lines and lines[0].strip().startswith("```"):
        lines = lines[1:]
    if lines and lines[-1].strip() == "```":
        lines = lines[:-1]
    return "\n".join(lines).strip()


def validate_yaml_syntax(yaml_text):
    """Valida a sintaxe YAML se PyYAML estiver disponível."""
    if yaml is None:
        return True, None
    try:
        parsed = yaml.safe_load(yaml_text)
        if not isinstance(parsed, dict):
            return False, "YAML root must be a mapping (dict)."
        return True, None
    except Exception as e:
        return False, str(e)


def _extract_required_expressions(cicd_profile):
    """Recolhe todas as expressões ${{ ... }} que têm de existir literalmente no YAML."""
    required = []

    def _collect_from_steps(steps):
        for step in steps or []:
            required.extend(step.get("inline_expressions_in_run", []))
            for val in (step.get("env") or {}).values():
                if "${{" in str(val):
                    required.append(str(val))

    for val in (cicd_profile.get("workflow_env") or {}).values():
        if "${{" in str(val):
            required.append(str(val))

    for job in cicd_profile.get("jobs", []):
        for val in (job.get("env") or {}).values():
            if "${{" in str(val):
                required.append(str(val))
        _collect_from_steps(job.get("steps"))

    _collect_from_steps(cicd_profile.get("steps"))
    return sorted(set(required))


def _extract_run_blocks(parsed_yaml):
    """Recolhe todos os textos de blocos `run:` num workflow ou composite action."""
    runs = []
    if not isinstance(parsed_yaml, dict):
        return runs

    for job in (parsed_yaml.get("jobs") or {}).values():
        if isinstance(job, dict):
            for step in job.get("steps") or []:
                if isinstance(step, dict) and "run" in step:
                    runs.append(str(step["run"]))

    runs_section = parsed_yaml.get("runs")
    if isinstance(runs_section, dict):
        for step in runs_section.get("steps") or []:
            if isinstance(step, dict) and "run" in step:
                runs.append(str(step["run"]))

    return runs


def validate_cicd_fidelity(yaml_text, cicd_profile):
    """Garante que expressões inline ficam dentro de `run:` e não foram movidas/sanitizadas."""
    parsed = yaml.safe_load(yaml_text) if yaml is not None else None
    all_runs_text = "\n".join(_extract_run_blocks(parsed)) if parsed else yaml_text

    required_inline = []
    for job in cicd_profile.get("jobs", []):
        for step in job.get("steps") or []:
            required_inline.extend(step.get("inline_expressions_in_run", []))
    for step in cicd_profile.get("steps") or []:
        required_inline.extend(step.get("inline_expressions_in_run", []))

    missing_inline = []
    for expr in sorted(set(required_inline)):
        inner = expr.replace("${{", "").replace("}}", "").strip()
        pattern = r"\$\{\{\s*" + re.escape(inner) + r"\s*\}\}"
        if not re.search(pattern, all_runs_text):
            missing_inline.append(expr)

    missing_global = []
    for expr in _extract_required_expressions(cicd_profile):
        inner = expr.replace("${{", "").replace("}}", "").strip()
        pattern = r"\$\{\{\s*" + re.escape(inner) + r"\s*\}\}"
        if not re.search(pattern, yaml_text):
            missing_global.append(expr)

    errors = []
    if missing_inline:
        errors.append(
            "Expressions missing INSIDE `run:` commands: "
            + ", ".join(missing_inline)
            + " (place them literally inside `run:`, do NOT move them to step `env:` or rewrite as `$VAR`)."
        )
    if missing_global:
        errors.append("Missing required expressions in YAML: " + ", ".join(missing_global))

    if errors:
        return False, " ".join(errors)
    return True, None


def generate_synthetic_cicd_yaml(file_info, client):
    """Gera um workflow GitHub Actions ou action.yml sintético preservando os fluxos de dados."""
    file_name = file_info["name"]
    kind = file_info.get("kind", "workflow")
    cicd_profile = file_info.get("complexity_metrics", {}).get("cicd_profile", {})
    blueprint_json = json.dumps(cicd_profile, indent=2, ensure_ascii=False)

    system_prompt = (
        "You are an expert DevSecOps engineer generating synthetic GitHub Actions YAML files "
        "for testing CI/CD static security analyzers (SAST / taint analysis) in a sandbox. "
        "You MUST preserve exact GitHub Actions data-flow topologies (triggers, inputs, env mappings, "
        "GitHub context expressions, and shell/action sinks) while using ONLY synthetic names and "
        "dummy endpoints (e.g., https://api.example.invalid/hook)."
    )

    if kind == "action_manifest":
        kind_rules = (
            "- This is a GitHub Action manifest (`action.yml`).\n"
            "- Define `name`, `description`, `inputs` (matching the exact `synth_input_*` keys from the blueprint), and `runs`.\n"
            "- If `runs_using` is `composite`, include `runs.using: 'composite'` and `runs.steps` with explicit `shell: bash`.\n"
            "- CRITICAL: Every expression in `inline_expressions_in_run` MUST appear literally with `${{ ... }}` syntax inside `run:` (NEVER rewrite `${{ inputs.X }}` as `$X`).\n"
        )
    else:
        kind_rules = (
            "- This is a GitHub Actions workflow file under `.github/workflows/`.\n"
            "- Include `name`, `on` (preserving the exact trigger structure from `triggers`), and `jobs`.\n"
            "- For every job and step in the blueprint:\n"
            "  * Preserve the exact `env:` keys and `${{ ... }}` expressions.\n"
            "  * For `type: run` steps, write realistic synthetic shell commands (e.g., `curl` to `https://api.example.invalid/notify` or `echo`).\n"
            "  * CRITICAL: Every expression listed in `inline_expressions_in_run` MUST appear LITERALLY as `${{ ... }}` inside the `run:` command (e.g., `${{ env.SYNTH_ENV_A }}`, `${{ secrets.SYNTH_SECRET_A }}`). NEVER convert them to `$SYNTH_ENV_A` or `$SYNTH_SECRET_A`.\n"
            "  * Only use bash `$VAR` syntax for variables explicitly listed in `env_vars_used_in_run`.\n"
            "  * For `type: uses` steps, preserve `uses:` and the `with:` mappings from the blueprint.\n"
        )

    user_prompt = (
        f"Generate a complete, syntactically valid YAML file for `{file_name}` based strictly on this anonymized structural blueprint:\n\n"
        f"### ANONYMIZED CI/CD BLUEPRINT ###\n"
        f"{blueprint_json}\n\n"
        f"### STRICT REQUIREMENTS ###\n"
        f"{kind_rules}"
        f"- Do NOT sanitize away or remove the data-flow between GitHub contexts/inputs and shell commands; preserving that flow is required to test CI/CD taint analyzers.\n"
        f"- NEVER invent real company names, real URLs, or real credentials.\n"
        f"- Output ONLY raw valid YAML. Do NOT wrap in Markdown backticks (```) and do NOT add explanations."
    )

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]

    print(f"-> A gerar ficheiro CI/CD sintético [{kind}]: {file_name}...")

    cleaned = None
    for attempt in range(3):
        try:
            response = client.chat.completions.create(
                model="qwen2.5-coder:7b",
                messages=messages,
                max_tokens=2000,
                temperature=0.2,
            )
            cleaned = clean_llm_code_output(response.choices[0].message.content)

            is_valid, err = validate_yaml_syntax(cleaned)
            if is_valid:
                is_valid, err = validate_cicd_fidelity(cleaned, cicd_profile)
            if is_valid:
                return cleaned

            print(f"   Aviso: Validação falhou na tentativa {attempt + 1} ({err}). A pedir correção...")
            messages.append({"role": "assistant", "content": cleaned})
            messages.append({
                "role": "user",
                "content": (
                    f"Validation failed with error:\n{err}\n\n"
                    "Fix this issue while keeping all other parts valid. Output ONLY raw valid YAML without Markdown backticks."
                ),
            })
        except Exception as e:
            print(f"Erro na geração de {file_name}: {e}")
            return None

    return cleaned


def generate_synthetic_file(file_info, global_context, synthetic_cache, client):
    """Gera código sintético alinhado com as métricas AST e contexto RAG limitado."""
    file_name = file_info["name"]
    language = file_info.get("language", "Python")
    target_metrics = format_complexity_metrics(file_info, include_imports=True)
    rag_context = build_rag_context(synthetic_cache)

    system_prompt = (
        "You are an expert software engineer generating synthetic, production-grade code for a CI/CD sandbox. "
        "Your goal is to write functional, syntactically perfect code that mimics real enterprise workloads "
        "without containing any real business logic or secrets."
    )

    user_prompt = (
        f"Generate the complete source code for the file `{file_name}` in {language}.\n\n"
        f"### TARGET STRUCTURAL METRICS (FROM AST PROFILING) ###\n"
        f"{target_metrics}\n\n"
        f"### GLOBAL PROJECT CONTEXT ###\n"
        f"{global_context}\n\n"
        f"### RELATED FILES (INTERFACES) ###\n"
        f"Ensure your code integrates with these previously generated files if necessary:\n"
        f"{rag_context}\n\n"
        f"### EVOL-INSTRUCT & CODE-ENHANCE REQUIREMENTS ###\n"
        f"1. **Structural Fidelity & Complexity:** Match the target metrics above (approximate LOC, number of classes, functions, and imports). Do NOT write trivial or empty stubs.\n"
        f"2. **Quality:** Include robust error handling (exceptions), comprehensive docstrings, and strict adherence to {language} syntax and style guides so linters and SAST tools process it cleanly.\n"
        f"3. **Security Anonymization:** NEVER include real API keys, proprietary algorithms, or actual database schemas. Use synthetic equivalents.\n"
        f"4. **Format:** Output ONLY valid {language} code/data. Do not wrap the output in Markdown backticks (```) and do not add conversational text."
    )

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]

    print(f"-> A gerar código sintético para: {file_name} ({language})...")

    try:
        response = client.chat.completions.create(
            model="qwen2.5-coder:7b",
            messages=messages,
            max_tokens=2500,
            temperature=0.3,
        )
        return clean_llm_code_output(response.choices[0].message.content)
    except Exception as e:
        print(f"Erro na geração de {file_name}: {e}")
        return None


def write_github_actions_workflow(repo_path, profile):
    """Injeta um workflow CI/CD de fallback apenas quando o projeto não tem workflows próprios."""
    workflow_dir = os.path.join(repo_path, ".github", "workflows")
    os.makedirs(workflow_dir, exist_ok=True)

    dep_file = (profile.get("dependencies_file") or "").lower()
    language = (profile.get("language") or "Python").lower()

    if dep_file in {"package.json", "yarn.lock"} or language in {"javascript", "typescript"}:
        ci_yaml = textwrap.dedent("""\
            name: Node.js Synthetic CI
            on: [push, pull_request]

            jobs:
              build-and-test:
                runs-on: ubuntu-latest
                steps:
                  - uses: actions/checkout@v4
                  - name: Set up Node.js
                    uses: actions/setup-node@v4
                    with:
                      node-version: '20'
                  - name: Install dependencies
                    run: npm install
                  - name: Run tests
                    run: npm test --if-present
        """)
    else:
        ci_yaml = textwrap.dedent("""\
            name: Python Synthetic CI Pipeline
            on: [push, pull_request]

            jobs:
              static-analysis-and-tests:
                runs-on: ubuntu-latest
                steps:
                  - uses: actions/checkout@v4
                  - name: Set up Python
                    uses: actions/setup-python@v5
                    with:
                      python-version: '3.12'
                  - name: Install dependencies
                    run: |
                      python -m pip install --upgrade pip
                      pip install flake8 bandit pytest
                      if [ -f requirements.txt ]; then pip install -r requirements.txt; fi
                      if [ -f pyproject.toml ]; then pip install poetry && poetry install --no-interaction || true; fi
                  - name: Run Linter (Flake8)
                    run: flake8 . --count --select=E9,F63,F7,F82 --show-source --statistics
                  - name: Run SAST Security Scan (Bandit)
                    run: bandit -r . -ll -ii
                  - name: Run Tests (Pytest)
                    run: |
                      pytest
                      code=$?
                      if [ $code -eq 5 ]; then echo "No tests collected."; exit 0; else exit $code; fi
        """)

    workflow_path = os.path.join(workflow_dir, "ci.yml")
    with open(workflow_path, "w", encoding="utf-8") as f:
        f.write(ci_yaml)
    print(f"✔ Workflow CI/CD de fallback gerado em '{workflow_path}' (perfil: {dep_file or language}).")


def generate_synthetic_repo(profile_or_path, output_repo_path, client):
    """Orquestra a geração do repositório sintético (aceita dict ou caminho para JSON)."""
    if isinstance(profile_or_path, (str, os.PathLike)):
        if not os.path.exists(profile_or_path):
            print(f"Erro: Perfil {profile_or_path} não encontrado.")
            return
        with open(profile_or_path, "r", encoding="utf-8") as f:
            profile = json.load(f)
    elif isinstance(profile_or_path, dict):
        profile = profile_or_path
    else:
        raise TypeError("profile_or_path deve ser um dicionário de perfil ou o caminho para um ficheiro JSON.")

    os.makedirs(output_repo_path, exist_ok=True)
    global_context = build_global_context(profile)
    synthetic_cache = {}

    # 1. Restaurar ficheiro de dependências
    if profile.get("dependencies_file") and profile.get("dependencies"):
        dep_path = os.path.join(output_repo_path, profile["dependencies_file"])
        with open(dep_path, "w", encoding="utf-8") as f:
            f.write(profile["dependencies"])
        print(f"✔ Ficheiro de dependências ({profile['dependencies_file']}) restaurado.")

    has_cicd_files = False

    # 2. Gerar ficheiros sintéticos
    for file_info in profile.get("files", []):
        file_path = os.path.join(output_repo_path, file_info["name"])
        parent_dir = os.path.dirname(file_path)
        if parent_dir:
            os.makedirs(parent_dir, exist_ok=True)

        kind = file_info.get("kind", "code")
        if kind in {"workflow", "action_manifest"}:
            has_cicd_files = True
            synthetic_code = generate_synthetic_cicd_yaml(file_info, client)
        else:
            synthetic_code = generate_synthetic_file(file_info, global_context, synthetic_cache, client)

        if synthetic_code:
            with open(file_path, "w", encoding="utf-8") as f:
                f.write(synthetic_code + "\n")
            synthetic_cache[file_info["name"]] = synthetic_code

        time.sleep(0.5)

    # 3. Injetar fallback CI/CD apenas se não existirem workflows/actions próprios
    if not has_cicd_files:
        write_github_actions_workflow(output_repo_path, profile)
    else:
        print("✔ Ficheiros CI/CD próprios sintetizados; workflow de fallback dispensado.")

    print(f"\n=== Geração do Repositório Sintético '{output_repo_path}' Concluída ===")