import os
import json
import argparse
from openai import OpenAI

from profiling import profile_repository
from generate import generate_synthetic_repo
from review import review_repository


def parse_args():
    parser = argparse.ArgumentParser(description="CI/CD Synthetic Codebase Generator")
    parser.add_argument(
        "--repo",
        default="habit-manager",
        help="Caminho para o repositório fonte local.",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Diretório de saída para o repositório sintético (default: ./synthetic-<nome>).",
    )
    parser.add_argument(
        "--profile",
        default="profile.json",
        help="Caminho para guardar/ler o ficheiro de perfil JSON.",
    )
    parser.add_argument(
        "--only-cicd",
        action="store_true",
        help="Processa apenas workflows (.github/workflows/*.yml) e action.yml (ideal para testes rápidos no Argus).",
    )
    parser.add_argument(
        "--review-model",
        default="qwen2.5-coder:7b",
        help="Modelo Ollama para a Fase 3 de revisão (ex.: qwen2.5-coder:7b ou llama3:latest).",
    )
    parser.add_argument(
        "--skip-review",
        action="store_true",
        help="Salta a Fase 3 (revisão automática por LLM).",
    )
    return parser.parse_args()


def main():
    args = parse_args()

    client = OpenAI(
        base_url="http://localhost:11434/v1",
        api_key="ollama",
    )

    source_repo = args.repo
    profile_file = args.profile

    os.makedirs(source_repo, exist_ok=True)

    # --- FASE 1: PROFILING ---
    print(f"\n=== FASE 1: Profile extraction for '{source_repo}' ===")
    if os.listdir(source_repo):
        profile = profile_repository(source_repo, profile_file, only_cicd=args.only_cicd)
    else:
        print(f"The repository '{source_repo}' is empty. Add files there to proceed.")
        if os.path.exists(profile_file):
            print(f"Using the existing local {profile_file} as a fallback...")
            with open(profile_file, "r", encoding="utf-8") as f:
                profile = json.load(f)
        else:
            print(f"No repository and no {profile_file}. Aborting.")
            return

    # --- FASE 2: GENERATION ---
    repo_slug = os.path.basename(os.path.normpath(source_repo)) or profile["project_name"]
    synthetic_repo = args.output or f"./synthetic-{repo_slug}"
    print(f"\n=== FASE 2: Synthetic Repository Generation for '{synthetic_repo}' ===")
    generate_synthetic_repo(profile, synthetic_repo, client)
    print(f"\nSuccess: Synthetic repository generated for '{synthetic_repo}'")

    # --- FASE 3: REVISION ---
    if args.skip_review:
        print("\n=== FASE 3: Review skipped (--skip-review) ===")
    elif os.listdir(source_repo):
        review_repository(source_repo, synthetic_repo, profile, client, model=args.review_model)
    else:
        print("\n=== FASE 3: Review ignored (no original base code available for comparison) ===")


if __name__ == "__main__":
    main()