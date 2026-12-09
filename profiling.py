import os
import re
import ast
import json
from collections import Counter

try:
    import yaml
except ImportError:
    yaml = None

EXTENSION_TO_LANGUAGE = {
    ".py": "Python",
    ".js": "JavaScript",
    ".ts": "TypeScript",
    ".json": "JSON",
    ".yml": "YAML",
    ".yaml": "YAML",
    ".md": "Markdown",
    ".txt": "Text",
}

DEP_FILE_TO_LANGUAGE = {
    "requirements.txt": "Python",
    "pyproject.toml": "Python",
    "Pipfile": "Python",
    "package.json": "JavaScript",
    "yarn.lock": "JavaScript"
}

SHELL_SINKS = (
    "curl", "wget", "bash", "sh", "eval", "python", "python3",
    "node", "git", "gh", "echo", "sed", "awk", "grep", "jq",
)

EXPR_PATTERN = re.compile(r"\$\{\{\s*(.*?)\s*\}\}")
SECRET_PATTERN = re.compile(r"\bsecrets\.([A-Za-z0-9_]+)")
INPUT_PATTERN = re.compile(r"\binputs\.([A-Za-z0-9_-]+)")
ENV_EXPR_PATTERN = re.compile(r"\benv\.([A-Za-z0-9_]+)")

def _index_to_alpha(index):
    """Converte 1->A, 2->B, ..., 26->Z, 27->AA (evita truncagem de dígitos no Argus)."""
    letters = []
    while index > 0:
        index, rem = divmod(index - 1, 26)
        letters.append(chr(ord("A") + rem))
    return "".join(reversed(letters))

def _anonymize_expression(expr, secret_map, input_map, env_map):
    """Anonimiza nomes de segredos, inputs e env vars mantendo contextos GitHub públicos."""
    def _rep_secret(match):
        name = match.group(1)
        if name == "GITHUB_TOKEN":
            return "secrets.GITHUB_TOKEN"
        if name not in secret_map:
            secret_map[name] = f"SYNTH_SECRET_{_index_to_alpha(len(secret_map) + 1)}"
        return f"secrets.{secret_map[name]}"

    def _rep_input(match):
        name = match.group(1)
        if name not in input_map:
            input_map[name] = f"synth_input_{_index_to_alpha(len(input_map) + 1).lower()}"
        return f"inputs.{input_map[name]}"

    def _rep_env(match):
        name = match.group(1)
        if name not in env_map:
            env_map[name] = f"SYNTH_ENV_{_index_to_alpha(len(env_map) + 1)}"
        return f"env.{env_map[name]}"

    out = SECRET_PATTERN.sub(_rep_secret, expr)
    out = INPUT_PATTERN.sub(_rep_input, out)
    out = ENV_EXPR_PATTERN.sub(_rep_env, out)
    return out


def _anonymize_value(value, secret_map, input_map, env_map):
    """Preserva apenas expressões GitHub (${{ ... }}) anonimizadas; substitui literais proprietários."""
    text = str(value)
    exprs = EXPR_PATTERN.findall(text)
    if not exprs:
        return "SYNTH_LITERAL"
    anon_exprs = [
        "${{ " + _anonymize_expression(e, secret_map, input_map, env_map) + " }}"
        for e in exprs
    ]
    return " ".join(anon_exprs)


def _anonymize_env_dict(raw_env, secret_map, input_map, env_map):
    """Anonimiza um bloco `env:` preservando a ligação a contextos e segredos sintéticos."""
    if not isinstance(raw_env, dict):
        return {}
    result = {}
    for k, v in raw_env.items():
        if k not in env_map:
            env_map[k] = f"SYNTH_ENV_{_index_to_alpha(len(env_map) + 1)}"
        result[env_map[k]] = _anonymize_value(v, secret_map, input_map, env_map)
    return result


def _analyze_steps(raw_steps, secret_map, input_map, env_map):
    """Extrai estrutura e fluxos de dados (taint paths) de uma lista de steps."""
    steps_summary = []
    if not isinstance(raw_steps, list):
        return steps_summary

    for idx, step in enumerate(raw_steps, start=1):
        if not isinstance(step, dict):
            continue

        step_info = {"step_id": f"step_{idx}"}
        if step.get("shell"):
            step_info["shell"] = str(step["shell"])

        step_env = _anonymize_env_dict(step.get("env"), secret_map, input_map, env_map)
        if step_env:
            step_info["env"] = step_env

        if "uses" in step:
            uses_val = str(step["uses"])
            step_info["type"] = "uses"
            is_local_action = uses_val.startswith("./")
            step_info["uses"] = (
                f"./.github/actions/synth_action_{_index_to_alpha(idx).lower()}"
                if is_local_action
                else uses_val
            )
            if isinstance(step.get("with"), dict):
                step_info["with"] = {
                    (f"SYNTH_PARAM_{_index_to_alpha(p_idx)}" if is_local_action else str(k)): _anonymize_value(
                        v, secret_map, input_map, env_map
                    )
                    for p_idx, (k, v) in enumerate(step["with"].items(), start=1)
                }
        elif "run" in step:
            run_script = str(step["run"])
            step_info["type"] = "run"
            step_info["run_loc"] = len(run_script.splitlines())

            inline_exprs = [
                "${{ " + _anonymize_expression(e, secret_map, input_map, env_map) + " }}"
                for e in EXPR_PATTERN.findall(run_script)
            ]
            if inline_exprs:
                step_info["inline_expressions_in_run"] = sorted(set(inline_exprs))

            referenced_envs = []
            for orig_var, synth_var in env_map.items():
                if re.search(rf"\$\{{?{re.escape(orig_var)}\}}?\b", run_script):
                    referenced_envs.append(synth_var)
            if referenced_envs:
                step_info["env_vars_used_in_run"] = sorted(set(referenced_envs))

            detected_cmds = [
                cmd for cmd in SHELL_SINKS
                if re.search(rf"(?<![A-Za-z0-9_-]){re.escape(cmd)}(?![A-Za-z0-9_-])", run_script)
            ]
            if detected_cmds:
                step_info["shell_commands_detected"] = detected_cmds

        steps_summary.append(step_info)
    return steps_summary


def analyze_cicd_yaml(file_path, kind):
    """Extrai perfil estrutural anonimizado de um GitHub Actions workflow ou action.yml."""
    stats = get_basic_stats(file_path)
    if yaml is None:
        stats["warning"] = "PyYAML não instalado; execute 'pip install pyyaml'."
        return stats

    try:
        with open(file_path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f)
    except Exception as e:
        stats["yaml_error"] = str(e)
        return stats

    if not isinstance(data, dict):
        return stats

    secret_map = {}
    input_map = {}
    env_map = {}

    if kind == "workflow":
        raw_on = data.get("on", data.get(True))
        workflow_env = _anonymize_env_dict(data.get("env"), secret_map, input_map, env_map)

        jobs_summary = []
        raw_jobs = data.get("jobs") or {}
        if isinstance(raw_jobs, dict):
            for idx, (_, job_cfg) in enumerate(raw_jobs.items(), start=1):
                if not isinstance(job_cfg, dict):
                    continue
                job_env = _anonymize_env_dict(job_cfg.get("env"), secret_map, input_map, env_map)
                job_info = {
                    "job_id": f"synth_job_{idx}",
                    "runs_on": job_cfg.get("runs-on", "ubuntu-latest"),
                    "steps": _analyze_steps(job_cfg.get("steps"), secret_map, input_map, env_map),
                }
                if job_env:
                    job_info["env"] = job_env
                jobs_summary.append(job_info)

        stats["cicd_profile"] = {
            "kind": "workflow",
            "triggers": raw_on,
            "workflow_env": workflow_env,
            "jobs": jobs_summary,
        }

    elif kind == "action_manifest":
        raw_inputs = data.get("inputs") or {}
        anon_inputs = {}
        if isinstance(raw_inputs, dict):
            for inp_name, inp_cfg in raw_inputs.items():
                synth_name = f"synth_input_{_index_to_alpha(len(input_map) + 1).lower()}"
                input_map[inp_name] = synth_name
                cfg = inp_cfg if isinstance(inp_cfg, dict) else {}
                anon_inputs[synth_name] = {
                    "required": bool(cfg.get("required", False)),
                    "has_default": "default" in cfg,
                }

        runs_cfg = data.get("runs") if isinstance(data.get("runs"), dict) else {}
        runs_using = runs_cfg.get("using", "composite")
        action_profile = {
            "kind": "action_manifest",
            "runs_using": runs_using,
            "inputs": anon_inputs,
        }

        if runs_using == "composite":
            action_profile["steps"] = _analyze_steps(
                runs_cfg.get("steps"), secret_map, input_map, env_map
            )
        elif "main" in runs_cfg:
            action_profile["main_entrypoint"] = str(runs_cfg["main"])

        stats["cicd_profile"] = action_profile

    return stats


def classify_file_kind(rel_path):
    """Classifica se o ficheiro é workflow GitHub Actions, action.yml ou código normal."""
    norm = rel_path.replace("\\", "/")
    lower = norm.lower()
    if lower.startswith(".github/workflows/") and lower.endswith((".yml", ".yaml")):
        return "workflow"
    if lower in {"action.yml", "action.yaml"}:
        return "action_manifest"
    return "code"


def analyze_python_file(file_path, local_top_dirs=None):
    """Realiza análise estática via AST para extrair complexidade e imports externos."""
    stats = {"classes": 0, "functions": 0, "imports": [], "loc": 0}
    imports = set()
    local_top_dirs = local_top_dirs or set()
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            source = f.read()
            stats["loc"] = len(source.splitlines())
            tree = ast.parse(source)

            for node in ast.walk(tree):
                if isinstance(node, ast.ClassDef):
                    stats["classes"] += 1
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    stats["functions"] += 1
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".")[0]
                        if top not in local_top_dirs:
                            imports.add(alias.name)
                elif isinstance(node, ast.ImportFrom):
                    if node.module and node.level == 0:
                        top = node.module.split(".")[0]
                        if top not in local_top_dirs:
                            imports.add(node.module)
            stats["imports"] = sorted(imports)
    except Exception as e:
        stats["error"] = str(e)
    return stats


def get_basic_stats(file_path):
    """Fallback para contagem de linhas em ficheiros não-Python."""
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            return {"loc": len(f.readlines())}
    except Exception:
        return {"loc": 0}


def infer_primary_language(dep_file, files_list):
    """Infere a linguagem principal pelo ficheiro de dependências ou extensões."""
    if dep_file in DEP_FILE_TO_LANGUAGE:
        return DEP_FILE_TO_LANGUAGE[dep_file]

    code_langs = [
        f["language"]
        for f in files_list
        if f.get("language") in {"Python", "JavaScript", "TypeScript"}
    ]
    if code_langs:
        return Counter(code_langs).most_common(1)[0][0]
    return "Python"


def profile_repository(source_repo_path, output_profile_path="profile.json", only_cicd=False):
    print(f"\n=== FASE 1: Mapping repository structure for '{source_repo_path}' ===")

    ignore_dirs = {".git", "__pycache__", "venv", ".venv", "node_modules", "dist"}
    valid_extensions = set(EXTENSION_TO_LANGUAGE.keys())
    common_dependency_files = list(DEP_FILE_TO_LANGUAGE.keys())

    local_top_dirs = {
        entry for entry in os.listdir(source_repo_path)
        if os.path.isdir(os.path.join(source_repo_path, entry)) and not entry.startswith(".")
    }

    profile = {
        "project_name": "synthetic-project",
        "language": "Python",
        "dependencies_file": None,
        "dependencies": "",
        "files": [],
    }

    found_dep_file = None
    if not only_cicd:
        for dep_file in common_dependency_files:
            req_path = os.path.join(source_repo_path, dep_file)
            if os.path.exists(req_path):
                found_dep_file = dep_file
                break

        if found_dep_file:
            profile["dependencies_file"] = found_dep_file
            with open(os.path.join(source_repo_path, found_dep_file), "r", encoding="utf-8") as f:
                profile["dependencies"] = f.read()
            print(f"Dependency file found: {found_dep_file}")
        else:
            print("Warning: No standard dependency file was found.")

    anonymization_map = {}
    file_counter = 1
    workflow_counter = 1

    for root, dirs, files in os.walk(source_repo_path):
        dirs[:] = sorted([d for d in dirs if d not in ignore_dirs])

        for file in sorted(files):
            if found_dep_file and file == found_dep_file:
                continue

            ext = os.path.splitext(file)[1].lower()
            if ext not in valid_extensions:
                continue

            file_path = os.path.join(root, file)
            rel_path = os.path.relpath(file_path, source_repo_path).replace("\\", "/")
            kind = classify_file_kind(rel_path)

            if only_cicd and kind == "code":
                continue

            if kind == "workflow":
                anon_name = f".github/workflows/workflow_{workflow_counter}{ext}"
                workflow_counter += 1
            elif kind == "action_manifest":
                anon_name = f"action{ext}"
            else:
                anon_name = f"module_{file_counter}{ext}"
                file_counter += 1

            anonymization_map[rel_path] = anon_name
            print(f"-> Profiling [{kind}]: {rel_path} -> {anon_name}")

            if kind in {"workflow", "action_manifest"}:
                complexity = analyze_cicd_yaml(file_path, kind)
            elif ext == ".py":
                complexity = analyze_python_file(file_path, local_top_dirs=local_top_dirs)
            else:
                complexity = get_basic_stats(file_path)

            profile["files"].append({
                "original_path": rel_path,
                "name": anon_name,
                "kind": kind,
                "language": EXTENSION_TO_LANGUAGE.get(ext, "Text"),
                "complexity_metrics": complexity,
            })

    profile["language"] = infer_primary_language(found_dep_file, profile["files"])

    with open(output_profile_path, "w", encoding="utf-8") as f:
        json.dump(profile, f, indent=2, ensure_ascii=False)

    with open("anonymization_ledger.json", "w", encoding="utf-8") as f:
        json.dump(anonymization_map, f, indent=2, ensure_ascii=False)

    print(f"Profile structure saved successfully to {output_profile_path} ({len(profile['files'])} ficheiros).")
    return profile