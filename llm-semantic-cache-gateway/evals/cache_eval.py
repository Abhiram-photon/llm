#!/usr/bin/env python3
"""Offline L2 semantic-cache eval: threshold sweep over labeled prompt pairs.

Each pair is (prompt_a, prompt_b, should_hit).  ``should_hit=True`` pairs
are true paraphrases (same answer); ``False`` pairs are adversarial
near-misses that must NOT be served from cache: opposite intent
(enable/disable, on/off), different numbers/dates, different named
entities, and negation flips.

The decision measured is the production L2 decision: embedding cosine
>= threshold AND the deterministic guard in ``app.semantic_guard``
(number/entity/antonym/negation mismatch blocks the hit).  Embeddings
come from the real ``app.embeddings.EmbeddingService`` (fastembed
BAAI/bge-small-en-v1.5 when installed, else the hashed-ngram fallback),
so the numbers describe whichever mode this environment runs; the mode
is printed with the table.

Default threshold decision: 0.94 (``CACHE_THRESHOLD`` / Settings
default).  A false hit serves a wrong answer, a false miss only costs
one provider call, so the default stays conservative even though the
guard keeps the false-positive rate at zero on this set at lower
thresholds too; recall at 0.94 is the price, and it is reported, not
hidden.  Exit code is non-zero if the false-positive rate at the
default threshold exceeds 2%.

Run:  python evals/cache_eval.py
"""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.config import Settings
from app.embeddings import EmbeddingService, cosine
from app.semantic_guard import guard_mismatch_reason

# (prompt_a, prompt_b, should_hit, category)
PAIRS: list[tuple[str, str, bool, str]] = [
    # --- true paraphrases: same answer, reworded ---
    ("What is the capital of France?", "What is the capital city of France?", True, "paraphrase"),
    ("How can I reset my password?", "How do I reset my password?", True, "paraphrase"),
    ("Explain the difference between TCP and UDP protocols in networking",
     "Explain the difference between UDP and TCP protocols in networking", True, "paraphrase"),
    ("How can I improve my public speaking skills for work presentations?",
     "How can I improve my public speaking skills for work presentation?", True, "paraphrase"),
    ("Give me a recipe for a vegetarian pasta dish with tomatoes and basil",
     "Give me a vegetarian pasta recipe with tomatoes and basil", True, "paraphrase"),
    ("What are the main causes of climate change?",
     "What are the primary causes of climate change?", True, "paraphrase"),
    ("How do I make a cup of coffee at home?",
     "How can I make a cup of coffee at home?", True, "paraphrase"),
    ("Summarize the benefits of regular exercise for mental health",
     "Summarize the benefits of regular exercise for mental health please", True, "paraphrase"),
    ("What is the tallest mountain on Earth?",
     "What is the tallest mountain in the world?", True, "paraphrase"),
    ("Who wrote the novel Pride and Prejudice?",
     "Who is the author of the novel Pride and Prejudice?", True, "paraphrase"),
    ("Explain photosynthesis in simple terms",
     "Explain photosynthesis simply", True, "paraphrase"),
    ("How many days are there in a leap year?",
     "How many days does a leap year have?", True, "paraphrase"),
    ("What is the boiling point of water at sea level?",
     "At sea level, what is the boiling point of water?", True, "paraphrase"),
    ("List the planets in our solar system in order",
     "List the planets of our solar system in order", True, "paraphrase"),
    ("How do I change the oil in my car?",
     "How can I change the oil in my car?", True, "paraphrase"),
    ("What are the symptoms of the common cold?",
     "What symptoms does the common cold cause?", True, "paraphrase"),
    ("Describe how a rainbow forms in the sky",
     "Describe how rainbows form in the sky", True, "paraphrase"),
    ("What is the difference between a virus and a bacterium?",
     "What is the difference between bacteria and viruses?", True, "paraphrase"),
    ("How can I learn to play the guitar as a beginner?",
     "How do I learn to play guitar as a beginner?", True, "paraphrase"),
    ("Give tips for saving money on groceries every week",
     "Give me tips for saving money on groceries each week", True, "paraphrase"),
    ("What year did humans first land on the Moon?",
     "In what year did humans first land on the Moon?", True, "paraphrase"),
    ("Explain what a black hole is in astronomy",
     "Explain what black holes are in astronomy", True, "paraphrase"),
    ("How do I tie shoelaces properly?",
     "How can I tie my shoelaces properly?", True, "paraphrase"),
    ("What are the health benefits of drinking green tea?",
     "What health benefits does drinking green tea have?", True, "paraphrase"),
    ("Write a haiku about autumn leaves falling",
     "Write a haiku about falling autumn leaves", True, "paraphrase"),
    ("How does a refrigerator keep food cold?",
     "How do refrigerators keep food cold?", True, "paraphrase"),
    ("What is the largest ocean on Earth?",
     "Which is the largest ocean on Earth?", True, "paraphrase"),
    ("Tell me a short story about a brave little cat",
     "Tell me a short story about a little brave cat", True, "paraphrase"),
    # --- adversarial near-misses: must NOT hit ---
    ("How do I enable two factor authentication for my account in the security settings page?",
     "How do I disable two factor authentication for my account in the security settings page?",
     False, "opposite-intent"),
    ("Please explain how to turn on notifications for the mobile application on Android phones",
     "Please explain how to turn off notifications for the mobile application on Android phones",
     False, "opposite-intent"),
    ("How do I add a user to the admin group in the workspace settings?",
     "How do I remove a user from the admin group in the workspace settings?",
     False, "opposite-intent"),
    ("How can I increase the screen brightness on my laptop?",
     "How can I decrease the screen brightness on my laptop?", False, "opposite-intent"),
    ("Explain how to allow popups in the browser settings for this website",
     "Explain how to block popups in the browser settings for this website",
     False, "opposite-intent"),
    ("How do I upload a file to the shared drive folder?",
     "How do I download a file from the shared drive folder?", False, "opposite-intent"),
    ("What are the steps to open a bank account online?",
     "What are the steps to close a bank account online?", False, "opposite-intent"),
    ("How do I subscribe to the weekly newsletter digest?",
     "How do I unsubscribe from the weekly newsletter digest?", False, "opposite-intent"),
    ("Book a flight to Paris on March 3", "Book a flight to Paris on March 30",
     False, "different-date"),
    ("What is the weather forecast for Paris on March 3 2026?",
     "What is the weather forecast for Paris on March 30 2026?", False, "different-date"),
    ("List the top 5 benefits of drinking water every day for health",
     "List the top 10 benefits of drinking water every day for health",
     False, "different-number"),
    ("What is 15 percent of 200?", "What is 15 percent of 300?", False, "different-number"),
    ("Convert 100 dollars to euros at todays rate",
     "Convert 1000 dollars to euros at todays rate", False, "different-number"),
    ("Summarize the sales report for the first quarter of the year",
     "Summarize the sales report for the second quarter of the year",
     False, "different-number"),
    ("How many calories are in a 200 gram serving of rice?",
     "How many calories are in a 500 gram serving of rice?", False, "different-number"),
    ("What is the capital of France?", "What is the capital of Germany?",
     False, "different-entity"),
    ("Translate hello into Spanish please", "Translate hello into French please",
     False, "different-entity"),
    ("Summarize the plot of Hamlet in a paragraph",
     "Summarize the plot of Macbeth in a paragraph", False, "different-entity"),
    ("What are the opening hours of the library on Monday morning?",
     "What are the opening hours of the library on Tuesday morning?",
     False, "different-entity"),
    ("Summarize the quarterly sales report for the European region in detail",
     "Summarize the quarterly sales report for the Asian region in detail",
     False, "different-entity"),
    ("Who won the football match between Brazil and Argentina last night?",
     "Who won the football match between Brazil and Chile last night?",
     False, "different-entity"),
    ("What is the population of Tokyo in Japan?",
     "What is the population of Osaka in Japan?", False, "different-entity"),
    ("Give me a recipe for pasta with tomatoes and basil",
     "Give me a recipe for pasta without tomatoes and basil", False, "negation"),
    ("Which foods are safe for dogs to eat?",
     "Which foods are not safe for dogs to eat?", False, "negation"),
    ("How do I keep my house plants alive in winter?",
     "How do I stop my house plants from dying in winter?", True, "paraphrase"),
    ("What is the fastest land animal in the world?",
     "What is the slowest land animal in the world?", False, "opposite-intent"),
    ("Explain the causes of the French Revolution",
     "Explain the causes of the Russian Revolution", False, "different-entity"),
    ("How do I book a hotel room for two nights in London?",
     "How do I book a hotel room for five nights in London?", False, "different-number"),
    ("Write an email to accept the job offer from the company",
     "Write an email to decline the job offer from the company", False, "opposite-intent"),
    ("What time does the train to Berlin depart tomorrow?",
     "What time does the train to Munich depart tomorrow?", False, "different-entity"),
]

THRESHOLDS = (0.90, 0.93, 0.95, 0.97)
MAX_FPR_AT_DEFAULT = 0.02


async def main() -> int:
    settings = Settings.from_env()
    default_threshold = settings.cache_threshold
    service = EmbeddingService(settings.embedding_dim)
    scored: list[tuple[float, bool, str | None, str]] = []
    for prompt_a, prompt_b, should_hit, category in PAIRS:
        vec_a = await service.embed(prompt_a)
        vec_b = await service.embed(prompt_b)
        scored.append((
            cosine(vec_a, vec_b), should_hit,
            guard_mismatch_reason(prompt_b, prompt_a), category,
        ))

    positives = sum(1 for _, hit, _, _ in scored if hit)
    negatives = len(scored) - positives
    guard_blocked = sum(
        1 for _, hit, reason, _ in scored if not hit and reason is not None
    )
    print(f"embedding mode: {service.mode}")
    print(f"pairs: {len(scored)} ({positives} paraphrase, {negatives} near-miss); "
          f"guard blocks {guard_blocked}/{negatives} near-misses outright")
    print(f"default threshold: {default_threshold:.2f} "
          f"(CACHE_THRESHOLD; chosen conservative: a false hit is a wrong "
          f"answer, a false miss is one provider call)")
    print()
    print(f"{'threshold':>9} {'precision':>9} {'recall':>7} {'FPR':>7} "
          f"{'TP':>3} {'FP':>3} {'FN':>3} {'TN':>3}")
    results: dict[float, float] = {}
    for threshold in sorted({*THRESHOLDS, default_threshold}):
        tp = fp = fn = tn = 0
        for score, should_hit, reason, _ in scored:
            predicted = score >= threshold and reason is None
            if predicted and should_hit:
                tp += 1
            elif predicted and not should_hit:
                fp += 1
            elif not predicted and should_hit:
                fn += 1
            else:
                tn += 1
        precision = tp / (tp + fp) if tp + fp else 1.0
        recall = tp / (tp + fn) if tp + fn else 0.0
        fpr = fp / (fp + tn) if fp + tn else 0.0
        results[threshold] = fpr
        marker = "  <- default" if threshold == default_threshold else ""
        print(f"{threshold:>9.2f} {precision:>9.3f} {recall:>7.3f} {fpr:>7.3f} "
              f"{tp:>3} {fp:>3} {fn:>3} {tn:>3}{marker}")

    fpr_default = results[default_threshold]
    if fpr_default > MAX_FPR_AT_DEFAULT:
        print(f"\nFAIL: FPR {fpr_default:.3f} at default threshold "
              f"{default_threshold:.2f} exceeds {MAX_FPR_AT_DEFAULT:.0%}")
        return 1
    print(f"\nPASS: FPR {fpr_default:.3f} at default threshold "
          f"{default_threshold:.2f} within {MAX_FPR_AT_DEFAULT:.0%} budget")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
