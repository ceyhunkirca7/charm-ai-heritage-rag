"""
evaluate_ragas.py — RAGAS evaluation script
Reads question_answering.xlsx, generates answers through rag_engine.py
and scores those answers with RAGAS metrics.

Removed : context_recall (requires manual ground-truth contexts; misleading in practice)
Fixes   : the context metadata line is stripped before being passed to RAGAS,
          and paths are resolved relative to the project root instead of the script folder.
"""

print(">>> [1/3] evaluate_ragas.py started, loading libraries...")
import os
import re
import sys
import time
import pandas as pd
from dotenv import load_dotenv

print(">>> [2/3] Loading Ragas and HuggingFace libraries (PyTorch)... (this may take 1-2 minutes)")
from datasets import Dataset
from ragas import evaluate
from ragas.run_config import RunConfig
from ragas.metrics import (
    faithfulness,
    answer_relevancy,
    context_precision
)

from langchain_openai import ChatOpenAI
from langchain_huggingface import HuggingFaceEmbeddings

print(">>> [3/3] Starting the RAG engine...")

# Project root: one level above evaluation/
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATASETS_DIR = os.path.join(PROJECT_ROOT, "evaluation", "datasets")
RESULTS_DIR  = os.path.join(PROJECT_ROOT, "evaluation", "results")

# rag_engine.py lives under src/, so add it to the import path
sys.path.insert(0, os.path.join(PROJECT_ROOT, "src"))
from rag_engine import ask

# Strips the metadata label from a context chunk
# e.g. "[Source 1: file.pdf, Page 5 | Similarity: 0.87]\n..." → "..."
_META_RE = re.compile(r"^\[Source\s+\d+:[^\]]+\]\n?", re.MULTILINE)

def clean_context_chunk(chunk: str) -> str:
    """Removes the source label at the start of a chunk before it is passed to RAGAS."""
    return _META_RE.sub("", chunk).strip()


def main():
    print("=" * 60)
    print("  RAGAS EVALUATION PIPELINE")
    print("=" * 60)

    load_dotenv()

    # --- API key check ---
    if not os.getenv("GROQ_API_KEY"):
        print("ERROR: GROQ_API_KEY not found! (required by the RAG system)")
        return
    if not os.getenv("OPENAI_API_KEY"):
        print("ERROR: OPENAI_API_KEY not found! (required by the RAGAS judge model)")
        print("Please add an OPENAI_API_KEY=sk-proj-... line to your .env file.")
        return

    # --- Read the Excel dataset ---
    dataset_path = os.path.join(DATASETS_DIR, "question_answering.xlsx")
    if not os.path.exists(dataset_path):
        print(f"ERROR: {dataset_path} not found!")
        return

    print(f"1. Reading dataset: {dataset_path}")
    df = pd.read_excel(dataset_path)

    # If the first row has no "question" header, the header row was probably omitted
    if "question" not in df.columns:
        # Re-read without a header and name the first column "question"
        df = pd.read_excel(dataset_path, header=None)
        df.rename(columns={0: "question"}, inplace=True)

    required_cols = {"question"}
    if not required_cols.issubset(df.columns):
        print(f"ERROR: The Excel file must contain a 'question' column.")
        print(f"   Columns found: {list(df.columns)}")
        return

    print(f"   Found {len(df)} questions in total.")
    test_df = df.copy()

    questions      = []
    answers        = []
    contexts_list  = []
    references     = []

    from rag_engine import TOP_K as _TOP_K
    _sleep_secs = max(2, int(_TOP_K * 0.8))

    print(f"\n2. Collecting answers from the RAG system... (wait between questions: {_sleep_secs}s)")
    for idx, row in test_df.iterrows():
        q  = str(row["question"]).strip()
        print(f"  [{idx+1}/{len(test_df)}] {q[:60]}...")

        try:
            result = ask(q)
            time.sleep(_sleep_secs)   # For the Groq rate limit (scales with K)
        except Exception as api_err:
            print(f"    -> [WARNING] Groq API error: {api_err}")
            print("    -> Waiting 30 seconds (rate limit)...")
            time.sleep(30)
            try:
                result = ask(q)
            except Exception:
                print("    -> [SKIPPED] Skipping this question.")
                continue

        ctx_raw = result.get("context", "")
        if ctx_raw:
            # First split into chunks on the \n\n---\n\n separator
            raw_chunks = ctx_raw.split("\n\n---\n\n")
            # Strip the source metadata label from every chunk
            ctx_list = [clean_context_chunk(c) for c in raw_chunks if clean_context_chunk(c)]
        else:
            ctx_list = ["No context found"]

        questions.append(q)
        answers.append(result.get("answer", ""))
        contexts_list.append(ctx_list)

        # The context_precision metric needs a reference (ground-truth) answer
        ref_ans = str(row.get("answer", "")) if "answer" in row else ""
        references.append(ref_ans)

    if not questions:
        print("\n[ERROR] No questions could be processed. Cancelling the evaluation.")
        return

    # --- Convert to HuggingFace Dataset format ---
    data_dict = {
        "question":     questions,
        "answer":       answers,
        "contexts":     contexts_list,
        "reference":    references,
    }
    dataset = Dataset.from_dict(data_dict)
    print(f"\n3. Loading the RAGAS judge model for {len(questions)} questions...")

    # RAGAS judge model — gpt-4o-mini is a good speed/cost trade-off
    judge_llm        = ChatOpenAI(model="gpt-4o-mini", temperature=0.0)
    # Embeddings for answer_relevancy (suitable for mostly English documents)
    judge_embeddings = HuggingFaceEmbeddings(model_name="sentence-transformers/all-MiniLM-L6-v2")

    print("4. Scoring started... (faithfulness, answer_relevancy, context_precision)")
    try:
        results = evaluate(
            dataset=dataset,
            metrics=[faithfulness, answer_relevancy, context_precision],
            llm=judge_llm,
            embeddings=judge_embeddings,
            raise_exceptions=False,  # Skip jobs that time out, leave NaN and continue
            run_config=RunConfig(max_workers=1)  # Process one by one to avoid timeouts/rate limits
        )

        print("\n" + "=" * 60)
        print("RAGAS OVERALL AVERAGE RESULTS:")
        print(results)
        print("=" * 60)

        # Detailed per-question table
        results_df = results.to_pandas()

        # Drop very long columns (to keep the Excel file small)
        for col in ["contexts", "answer"]:
            if col in results_df.columns:
                results_df = results_df.drop(columns=[col])

        # Fill NaN values with 0 (jobs that timed out)
        metric_cols = ["faithfulness", "answer_relevancy", "context_precision"]
        metric_cols = [c for c in metric_cols if c in results_df.columns]
        still_nan = results_df[metric_cols].isnull().any(axis=1).sum()
        if still_nan > 0:
            print(f"\n[WARNING] NaN values found in {still_nan} rows. They are being set to 0.")
            results_df[metric_cols] = results_df[metric_cols].fillna(0)

        print("\nINDIVIDUAL SCORES OF THE FIRST 5 QUESTIONS:")
        print(results_df.head(5).to_string())

        from rag_engine import LLM_MODEL, TOP_K, SCORE_THRESHOLD, USE_RERANKER, INITIAL_TOP_K, TEMPERATURE
        import datetime
        safe_model_name = LLM_MODEL.replace("/", "-")
        timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M")

        k_str = f"k{INITIAL_TOP_K}_{TOP_K}" if USE_RERANKER else f"k{TOP_K}"
        filename = f"final_ragas_lastprompt_tmp{TEMPERATURE}_{safe_model_name}_{k_str}_t{SCORE_THRESHOLD}_{timestamp}.xlsx"

        os.makedirs(RESULTS_DIR, exist_ok=True)
        output_file = os.path.join(RESULTS_DIR, filename)

        # Compute the average of each metric and append it as an "Average" row at the bottom
        # NaN values count as 0 → divided by the total number of questions (N) for a fair average
        total_questions = len(results_df)
        nan_counts = {col: results_df[col].isna().sum() for col in metric_cols if col in results_df.columns}

        numeric_cols = results_df.select_dtypes(include=['number']).columns
        avg_row = {col: "" for col in results_df.columns}
        if "question" in results_df.columns:
            nan_report = ", ".join([f"{c}: {n} NaN" for c, n in nan_counts.items() if n > 0])
            avg_row["question"] = f"AVERAGE ({total_questions} questions)" + (f" [{nan_report}→counted as 0]" if nan_report else "")

        for col in numeric_cols:
            # fillna(0): turn NaN into 0, then mean() → divides by the total N
            avg_row[col] = results_df[col].fillna(0).mean()

        results_df = pd.concat([results_df, pd.DataFrame([avg_row])], ignore_index=True)


        results_df.to_excel(output_file, index=False)
        print(f"\nDetailed results and averages saved to: {output_file}")
    except Exception as e:
        import traceback
        print("\n[ERROR] An error occurred during the RAGAS evaluation:")
        traceback.print_exc()



if __name__ == "__main__":
    main()
