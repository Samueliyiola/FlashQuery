import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv  #To load environment variables from a .env file

# Load environment variables from a .env file into the process environment
load_dotenv()

# The flashquery/ folder (this file is flashquery/src/core/config.py)
PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _project_path(value: str) -> str:
    """Resolve a relative path against the project folder, not the current
    directory, so `flashquery` writes to the same place wherever it's run."""
    path = Path(value)
    return str(path if path.is_absolute() else PROJECT_ROOT / path)


def _optional_float(value: Optional[str]) -> Optional[float]:
    """Empty setting -> None ("don't send it"), otherwise a number."""
    value = (value or "").strip()
    return float(value) if value else None


def _optional_int(value: Optional[str]) -> Optional[int]:
    value = (value or "").strip()
    return int(value) if value else None


@dataclass
class Config:
    db_host: str = os.getenv("DB_HOST", "localhost")
    db_port: int = int(os.getenv("DB_PORT", 5432))
    db_name: str = os.getenv("DB_NAME", "testdb")
    db_user: str = os.getenv("DB_USER", "user")
    db_password: str = os.getenv("DB_PASSWORD", "")
    db_sslmode: str = os.getenv("DB_SSLMODE", "disable")



    # DOCKER SANDBOX(FOR TESTING FIXES BEFORE RECOMMENDING TO USE IN PRODUCTION)
    # The ONLY database FlashQuery is allowed to run suggested SQL on.
    # Defaults match the postgres-sandbox service in docker-compose.yml.
    sandbox_image: str = os.getenv("SANDBOX_IMAGE", "flashquery-postgres-sandbox:latest")
    sandbox_host: str = os.getenv("SANDBOX_HOST", "localhost")
    sandbox_port: int = int(os.getenv("SANDBOX_PORT", 5433))
    sandbox_db: str = os.getenv("SANDBOX_DB", "sandboxdb")
    sandbox_user: str = os.getenv("SANDBOX_USER", "postgres")
    sandbox_password: str = os.getenv("SANDBOX_PASSWORD", "")

    # SANDBOX DATA SYNC (copy lab -> sandbox, see src/sandbox/sync.py)
    # The copy runs INSIDE the sandbox container, so it reaches the lab by its
    # name on the Docker network, not by localhost:<port> as seen from this PC.
    sandbox_container: str = os.getenv("SANDBOX_CONTAINER", "pg_optimizer_sandbox")
    lab_host_for_sandbox: str = os.getenv("LAB_HOST_FOR_SANDBOX", "postgres-lab")
    lab_port_for_sandbox: int = int(os.getenv("LAB_PORT_FOR_SANDBOX", "5432"))


    # LLM (Milestone 3, src/llm/client.py)
    # Any provider that speaks the OpenAI-compatible chat format works.
    # LLM_PROVIDER picks a preset address (groq, openai, openrouter, ollama);
    # LLM_BASE_URL overrides it (any other compatible provider: use "custom").
    llm_provider: str = os.getenv("LLM_PROVIDER", "groq").strip().lower()
    llm_base_url: str = os.getenv("LLM_BASE_URL", "").strip()
    llm_api_key: str = os.getenv("LLM_API_KEY", "")
    llm_model: str = os.getenv("LLM_MODEL", "").strip()
    # Reasoning models spend output tokens on thinking BEFORE the answer, so
    # this must leave room for both; a cut-off reply is broken JSON.
    llm_max_tokens: int = int(os.getenv("LLM_MAX_TOKENS", "4096"))
    # Optional settings: left EMPTY they are not sent at all, because some
    # models reject them. Temperature is deliberately not 0: at 0, "retry
    # without feedback" would repeat the same answer (see paper notes).
    llm_temperature: Optional[float] = _optional_float(os.getenv("LLM_TEMPERATURE", "0.7"))
    llm_seed: Optional[int] = _optional_int(os.getenv("LLM_SEED", ""))
    llm_reasoning_effort: str = os.getenv("LLM_REASONING_EFFORT", "").strip().lower()
    # Max time for one request, and how many times to retry a rate limit,
    # timeout or provider error before giving up.
    llm_timeout_s: float = float(os.getenv("LLM_TIMEOUT_S", "60"))
    llm_max_retries: int = int(os.getenv("LLM_MAX_RETRIES", "3"))



    # FOR GITHUB USED IN PHASE 4
    github_token: str = os.getenv("GITHUB_TOKEN", "")
    github_repo: str = os.getenv("GITHUB_REPO", "")



    # LOGGING CONFIGURATION
    log_level: str = os.getenv("LOG_LEVEL", "INFO")
    log_dir: str = _project_path(os.getenv("LOG_DIR", "logs"))


    # BENCHMARK
    benchmark_trials: int = int(os.getenv("BENCHMARK_TRIALS", "5"))
    benchmark_warmup: int = int(os.getenv("BENCHMARK_WARMUP", "2"))
    # Max time for ONE run of the query; a slower query is reported as
    # "too slow to benchmark" instead of blocking the tool.
    benchmark_timeout_ms: int = int(os.getenv("BENCHMARK_TIMEOUT_MS", "30000"))

    # FIX VALIDATION (src/sandbox/fix_validator.py)
    # Max time to build the candidate index in the sandbox. Building an index
    # reads the whole table, so this is more generous than one query run.
    index_build_timeout_ms: int = int(os.getenv("INDEX_BUILD_TIMEOUT_MS", "120000"))
    # Ask the planner (via a HypoPG hypothetical index) whether it would use
    # the index BEFORE building it for real. Off = always build and measure
    # (useful to measure what the pre-check saves, or wrongly rejects).
    hypopg_precheck: bool = os.getenv("HYPOPG_PRECHECK", "true").strip().lower() in ("1", "true", "yes")



    # FUNCTION TO VALIDATE IF ALL CONFIG VALUES ARE PRESENT AND NOT EMPTY
    def validate(self) -> None:
        errors = []

        if not self.db_password:
            errors.append("DB_PASSWORD is not set. Please set it in the environment variables or .env file.")
        
        if self.llm_api_key and not self.llm_model:
            errors.append("LLM_MODEL is required if LLM_API_KEY is set.")
        if self.github_token and not self.github_repo:
            errors.append("GITHUB_REPO is required if GITHUB_TOKEN is set.")
        if errors:
            raise ValueError("Configuration errors found:\n" + "\n".join(errors))



config = Config()


