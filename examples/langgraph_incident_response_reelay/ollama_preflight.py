"""Verify the real Ollama model and one structured agent decision."""

from __future__ import annotations

import argparse
import json

from .llm import DEFAULT_BASE_URL, OllamaLLM, load_model_lock


def _parse_args() -> argparse.Namespace:
    lock = load_model_lock()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default=lock.model)
    parser.add_argument("--model-digest")
    parser.add_argument("--allow-unpinned-model", action="store_true")
    parser.add_argument("--ollama-base-url", default=DEFAULT_BASE_URL)
    parser.add_argument("--allow-remote-ollama", action="store_true")
    parser.add_argument("--ollama-timeout", type=float, default=120.0)
    parser.add_argument("--seed", type=int, default=lock.seed)
    return parser.parse_args()


def main() -> None:
    args = _parse_args()
    llm = OllamaLLM(
        model=args.model,
        expected_digest=args.model_digest,
        base_url=args.ollama_base_url,
        timeout_seconds=args.ollama_timeout,
        seed=args.seed,
        allow_remote=args.allow_remote_ollama,
        allow_unpinned_model=args.allow_unpinned_model,
    )
    model = llm.preflight()
    decision = llm.choose_action(
        allowed_actions=("triage_incident",),
        state_view={
            "goal": "Triage a synthetic preflight incident.",
            "approval_available": False,
            "required_diagnostic_steps": 1,
            "diagnostics_completed": 0,
            "completed_effects": [],
            "last_effect": None,
        },
    )
    print(
        json.dumps(
            {
                "status": "ok",
                "model": model,
                "structured_probe": {"selected_action": decision.action},
                "generation": llm.evidence()["generation"],
            },
            sort_keys=True,
            separators=(",", ":"),
        )
    )


if __name__ == "__main__":
    main()
