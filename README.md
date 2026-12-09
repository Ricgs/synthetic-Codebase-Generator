# 🧪 CI/CD Synthetic Workload Generator

Este projeto é um componente da dissertação de Mestrado focada em geração sintética de código-fonte para testes de segurança em workflows CI/CD (GitHub Actions). Consiste numa *pipeline* automatizada que extrai perfis estruturais anonimizados de repositórios reais, sintetiza equivalentes seguros recorrendo a LLMs locais e valida objetivamente a preservação de fluxos de segurança (*taint flows*) com o analisador estático **Argus**.

## 📌 Arquitetura da Pipeline

1. **Fase 1 — Profiling e Anonimização (`profiling.py`):** Analisa código Python (via AST) e ficheiros CI/CD YAML (`.github/workflows/*.yml` e `action.yml`), extraindo métricas e topologias de dados sem expor lógica proprietária, URLs ou nomes de segredos. Gera `profile.json` e `anonymization_ledger.json`.
2. **Fase 2 — Geração Sintética e Validação (`generate.py`):** Sintetiza código e workflows a partir do perfil anonimizado usando Ollama (`qwen2.5-coder:7b`), aplicando validação sintática (`yaml.safe_load`) e verificação determinística de fidelidade de expressões `${{ ... }}` nos blocos `run:`.
3. **Fase 3 — Revisão Automática (`review.py`):** Audita o repositório sintético face ao original usando um modelo configurável (ex.: `llama3:latest` para mitigar *self-preference bias*).
4. **Avaliação Objetiva (`evaluate_argus.py`):** Compara relatórios SARIF do **Argus** (baseline vs. sintético), calculando **Recall** e **Precision** por regra e severidade.

## 🚀 Como Executar

1. Garantir que o **Ollama** está em execução local com o modelo gerador (e opcionalmente um modelo auditor):
   ```bash
   ollama pull qwen2.5-coder:7b
   ollama pull llama3:latest