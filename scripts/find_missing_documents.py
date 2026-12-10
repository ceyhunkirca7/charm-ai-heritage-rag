import os
import sqlite3
import shutil

# 1. Find the files already processed in the database (FAST METHOD)
db_path = "chroma_db/chroma.sqlite3"
print("Scanning the database... Finding which files have been processed... (fast SQLite mode)")

processed_files = set()
if os.path.exists(db_path):
    conn = sqlite3.connect(db_path)
    try:
        query = "SELECT DISTINCT string_value FROM embedding_metadata WHERE key = 'source'"
        results = conn.execute(query).fetchall()
        processed_files = set(row[0] for row in results if row[0])
    except Exception as e:
        print(f"Error while reading the database: {e}")
    finally:
        conn.close()
else:
    print(f"Error: {db_path} not found!")

print(f"{len(processed_files)} documents are fully processed in the database!")

# 2. Find ALL documents on the source drive
data_dir = "E:\\"  # Exactly two backslashes!
all_local_files = []
for dirpath, _, fnames in os.walk(data_dir):
    for f in fnames:
        if f.lower().endswith(('.pdf', '.docx', '.doc')):
            # Extended-length prefix (\\?\) to get past the Windows 260-character MAX_PATH limit
            full_path = os.path.abspath(os.path.join(dirpath, f))
            extended_path = "\\\\?\\" + full_path
            all_local_files.append(extended_path)

# 3. Detect the missing files and copy them into a new folder
missing_dir = "missing_documents"
missing_dir_extended = "\\\\?\\" + os.path.abspath(missing_dir)
os.makedirs(missing_dir_extended, exist_ok=True)

missing_count = 0
for fpath in all_local_files:
    fname = os.path.basename(fpath)
    if fname not in processed_files:
        missing_count += 1
        shutil.copy(fpath, os.path.join(missing_dir_extended, fname))

print(f"\nFound {missing_count} missing files!")
print(f"The missing files were copied into the '{missing_dir}' folder.")
