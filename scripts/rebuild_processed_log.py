import sqlite3

db = 'chroma_db/chroma.sqlite3'
conn = sqlite3.connect(db)

rows = conn.execute(
    "SELECT DISTINCT string_value FROM embedding_metadata WHERE key='source' ORDER BY string_value"
).fetchall()
conn.close()

sources = [r[0] for r in rows if r[0]]
print(f'Unique sources: {len(sources)}')

with open('processed_files.log', 'w', encoding='utf-8') as f:
    for s in sources:
        f.write(s + '\n')

print('processed_files.log updated!')
print('First 3:', sources[:3])
