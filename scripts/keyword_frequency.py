import os
import glob
import re
import pandas as pd
import matplotlib.pyplot as plt
from tqdm import tqdm
import pdfplumber

# --- SETTINGS ---
TARGET_DIR = os.path.join("data", "mission_reports")

# Add the keywords you want to search for here
KEYWORDS = [
    "hazards",
    "multiple hazards",
    "multiple risks",
    "risks"
]

def extract_year(file_name):
    """Extracts the year from patterns such as _2012.pdf at the end of the file name."""
    # Looks for 4 consecutive digits in the file name (e.g. 2012, 2024)
    match = re.search(r'(\d{4})', file_name)
    if match:
        return int(match.group(1))
    return None

def read_pdf_text(file_path):
    """Reads the full text of a PDF using pdfplumber."""
    text = ""
    try:
        with pdfplumber.open(file_path) as pdf:
            for page in pdf.pages:
                page_text = page.extract_text()
                if page_text:
                    text += page_text + "\n"
    except Exception as e:
        print(f"\n[ERROR] Could not read {file_path}: {e}")
    return text.lower()

def main():
    print("="*60)
    print("   PDF KEYWORD FREQUENCY AND YEAR ANALYSIS")
    print("="*60)

    # 1. Find all PDF files in the folder
    pdf_files = glob.glob(os.path.join(TARGET_DIR, "*.pdf"))

    if not pdf_files:
        print(f"Warning: No PDF files found in '{TARGET_DIR}'!")
        print("Please put the PDFs into the folder first, then run this script again.")
        return

    results = []

    # 2. Read the files one by one and count the keywords
    print(f"Scanning {len(pdf_files)} files in total...")
    for pdf_path in tqdm(pdf_files, desc="Reading PDFs"):
        file_name = os.path.basename(pdf_path)

        year = extract_year(file_name)
        if year is None:
            # Skip files without a year in their name
            continue

        # Read the full text of the PDF
        text = read_pdf_text(pdf_path)

        # 3. Count how many times each keyword appears in the text
        for keyword in KEYWORDS:
            # Search in lowercase so the match is case-insensitive
            pattern = re.escape(keyword.lower())

            # Count the occurrences of the keyword in the text
            count = len(re.findall(pattern, text))

            results.append({
                "file": file_name,
                "year": year,
                "keyword": keyword,
                "count": count  # Total number of occurrences (not per 1000 words)
            })

    # 4. Build the DataFrame and analyse it
    if not results:
        print("No data to process. (Make sure the PDF file names contain a year)")
        return

    df = pd.DataFrame(results)

    # Group by year and keyword and sum the "count" values (total occurrences)
    summary = df.groupby(["year", "keyword"])["count"].sum().reset_index()

    # Print the result as a table in the console (print instead of display)
    print("\n--- KEYWORD USAGE COUNTS BY YEAR ---")
    print(summary.to_string(index=False))

    # 5. Plot
    # Pivot the table so it can be plotted (X axis = year, one line per keyword)
    pivot = summary.pivot(index="year", columns="keyword", values="count").fillna(0)

    # A line chart needs at least 2 years; a single year makes no sense to plot
    if len(pivot) < 2:
        print("\nAt least 2 different years of PDFs are required to draw a line chart.")
        return

    # Draw the chart
    pivot.plot(marker="o", figsize=(10,6), linewidth=2)

    plt.xlabel("Year", fontsize=12, fontweight='bold')
    plt.ylabel("Total Occurrences", fontsize=12, fontweight='bold')
    plt.title("Keyword Usage Frequency by Year (Total Count)", fontsize=14, fontweight='bold')
    plt.grid(True, linestyle="--", alpha=0.7)
    plt.xticks(pivot.index) # Show only the existing years on the X axis (no fractional years)

    # Show the chart
    plt.tight_layout()
    plt.show()

if __name__ == "__main__":
    main()
