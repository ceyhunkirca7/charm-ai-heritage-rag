"""
manual_eval.py
Reads the Excel file produced by RAGAS.
It IGNORES the RAGAS scores and sends only the Question, Context and Answer
to an LLM judge (JUDGE_MODEL, acting as a blind jury), which produces its own human-like scores and short notes.
Finally, both sets of scores are merged into a 'final_comparison_*.xlsx' table.
"""
import os
import glob
import time
import json
import pandas as pd
from dotenv import load_dotenv
import sys
from groq import Groq

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RESULTS_DIR  = os.path.join(PROJECT_ROOT, "evaluation", "results")

# rag_engine.py lives under src/, so add it to the import path
sys.path.insert(0, os.path.join(PROJECT_ROOT, "src"))
from rag_engine import LLM_MODEL, TOP_K, SCORE_THRESHOLD

load_dotenv()

# Groq client (blind jury)
client = Groq(api_key=os.getenv("GROQ_API_KEY"))
JUDGE_MODEL = "openai/gpt-oss-120b"  # llama-3.1-8b-instant was shut down by Groq in 2026

def evaluate_row(question, context, answer):
    prompt = f"""You are a strict and objective Human RAG Evaluator.
Given the following Question, Retrieved Context, and Generated Answer, you must evaluate them on a scale of 0.0 to 1.0 (e.g., 0.85).

Question: {question}
Context: {context}
Answer: {answer}

You must output ONLY a raw JSON object with no markdown formatting or backticks. The JSON must exactly contain these 4 keys:
{{
  "MY_faith": <float 0.0-1.0: How well is the Answer supported by the Context? 1.0 = completely supported, 0.0 = hallucinated>,
  "MY_rel": <float 0.0-1.0: How directly and fully does the Answer address the Question?>,
  "MY_cp": <float 0.0-1.0: How useful and precise is the Context in containing the necessary information?>,
  "Notes": "<1-2 sentence brief explanation summarizing the scores>"
}}"""

    for attempt in range(3):
        try:
            res = client.chat.completions.create(
                model=JUDGE_MODEL,
                messages=[{"role": "user", "content": prompt}],
                temperature=0.0
            )
            txt = res.choices[0].message.content.strip()
            if txt.startswith("```json"): txt = txt[7:-3]
            if txt.startswith("```"): txt = txt[3:-3]

            data = json.loads(txt.strip())
            return data["MY_faith"], data["MY_rel"], data["MY_cp"], data["Notes"]
        except Exception as e:
            print(f"Error parsing JSON (Attempt {attempt+1}): {e}")
            time.sleep(2)

    return 0.0, 0.0, 0.0, "Evaluation error."

def main():
    print("=" * 60)
    print("BLIND EVALUATION STARTING")
    from rag_engine import ask, LLM_MODEL, TOP_K, SCORE_THRESHOLD, USE_RERANKER, INITIAL_TOP_K
    print("=" * 60)

    # Find the RAGAS file matching the current model, K value and threshold
    safe_model_name = LLM_MODEL.replace("/", "-")
    k_str = f"k{INITIAL_TOP_K}_{TOP_K}" if USE_RERANKER else f"k{TOP_K}"
    files = glob.glob(os.path.join(RESULTS_DIR, f"ragas_results_{safe_model_name}_{k_str}_t{SCORE_THRESHOLD}*.xlsx"))
    if not files:
        print("RAGAS results file not found. Please wait for evaluate_ragas.py to finish first.")
        return

    latest_file = max(files, key=os.path.getctime)
    print(f"Reading file: {os.path.basename(latest_file)}")

    df = pd.read_excel(latest_file)

    # List that will hold the new results
    final_rows = []

    print(f"Running the LLM judge for {len(df)} questions...\n")

    for idx, row in df.iterrows():
        print(f"[{idx+1}/{len(df)}] Scoring: {str(row['user_input'])[:50]}...")

        my_faith, my_rel, my_cp, notes = evaluate_row(
            row["user_input"],
            row["retrieved_contexts"],
            row["response"]
        )

        # Original RAGAS scores
        ragas_faith = row.get("faithfulness", 0.0)
        ragas_rel = row.get("answer_relevancy", 0.0)
        ragas_cp = row.get("context_precision", 0.0)

        if pd.isna(ragas_faith): ragas_faith = 0.0
        if pd.isna(ragas_rel): ragas_rel = 0.0
        if pd.isna(ragas_cp): ragas_cp = 0.0

        final_rows.append({
            "Q#": idx + 1,
            "Question": row["user_input"],
            "RAGAS_faith": round(ragas_faith, 3),
            "MY_faith": round(my_faith, 3),
            "delta_faith": round(ragas_faith - my_faith, 3),
            "RAGAS_rel": round(ragas_rel, 3),
            "MY_rel": round(my_rel, 3),
            "delta_rel": round(ragas_rel - my_rel, 3),
            "RAGAS_cp": round(ragas_cp, 3),
            "MY_cp": round(my_cp, 3),
            "delta_cp": round(ragas_cp - my_cp, 3),
            "Notes": notes
        })
        time.sleep(1) # Groq rate limit protection

    final_df = pd.DataFrame(final_rows)

    # Compute the average row
    avg_row = {
        "Q#": "AVERAGE",
        "Question": "Overall average across all questions",
        "RAGAS_faith": round(final_df["RAGAS_faith"].mean(), 3),
        "MY_faith": round(final_df["MY_faith"].mean(), 3),
        "delta_faith": round(final_df["delta_faith"].mean(), 3),
        "RAGAS_rel": round(final_df["RAGAS_rel"].mean(), 3),
        "MY_rel": round(final_df["MY_rel"].mean(), 3),
        "delta_rel": round(final_df["delta_rel"].mean(), 3),
        "RAGAS_cp": round(final_df["RAGAS_cp"].mean(), 3),
        "MY_cp": round(final_df["MY_cp"].mean(), 3),
        "delta_cp": round(final_df["delta_cp"].mean(), 3),
        "Notes": ""
    }

    # Append the average row at the bottom
    final_df = pd.concat([final_df, pd.DataFrame([avg_row])], ignore_index=True)

    k_str_out = f"k{INITIAL_TOP_K}_{TOP_K}" if USE_RERANKER else f"k{TOP_K}"
    output_path = os.path.join(RESULTS_DIR, f"final_comparison_{safe_model_name}_{k_str_out}_t{SCORE_THRESHOLD}.xlsx")
    final_df.to_excel(output_path, index=False)

    print("\n" + "=" * 60)
    print(f"ALL DONE! Merged comparison table saved to: {output_path}")
    print("=" * 60)

if __name__ == "__main__":
    main()
