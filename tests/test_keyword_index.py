"""
Tests for src/keyword_index.py (BM25 keyword index used by hybrid search).

Run from the project root:
    python -m unittest discover -s tests -v
"""
import os
import sys
import shutil
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))
from keyword_index import KeywordIndex, extract_terms, build_match_expression


class ExtractTermsTests(unittest.TestCase):
    def test_removes_stopwords_and_keeps_years(self):
        terms = extract_terms("What are the threats to Goreme National Park in 2015?")
        self.assertEqual(terms, ["threats", "goreme", "national", "park", "2015"])

    def test_turkish_question(self):
        terms = extract_terms("İstanbul'daki tarihi alanlar nelerdir?")
        self.assertIn("istanbul", terms)  # capital İ must not split the word
        self.assertNotIn("nelerdir", terms)

    def test_deduplicates_and_limits(self):
        self.assertEqual(extract_terms("park park PARK"), ["park"])
        self.assertEqual(len(extract_terms(" ".join(f"word{i}" for i in range(30)))), 12)

    def test_only_stopwords(self):
        self.assertEqual(extract_terms("what is the"), [])

    def test_match_expression_quotes_terms(self):
        # Quoting keeps FTS5 operators such as OR / NEAR / AND typed by users from breaking the query
        self.assertEqual(build_match_expression(["near", "2015"]), '"near" OR "2015"')


class KeywordIndexTests(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp()
        self.index = KeywordIndex(os.path.join(self.tmp_dir, "keyword_index.sqlite3"))
        self.index.add_chunks(
            ["c1", "c2", "c3"],
            [
                "Goreme National Park faces erosion threats from tourism.",
                "The Burra Charter was adopted by Australia ICOMOS in 1979.",
                "General guidance on the conservation of historic parks.",
            ],
            [
                {"source": "abe_goreme_national_park_2015.pdf", "page": "4"},
                {"source": "the_burra_charter_1979.pdf", "page": "1"},
                {"source": "guidance.pdf", "page": "7"},
            ],
        )

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def ids(self, query):
        return [hit["id"] for hit in self.index.search(query, k=5)]

    def test_diacritics_and_stemming(self):
        # 'Göreme' must match 'Goreme', and 'threat' must match 'threats'
        self.assertEqual(self.ids("Göreme threat")[0], "c1")

    def test_year_and_site_name(self):
        self.assertEqual(self.ids("Burra Charter 1979")[0], "c2")

    def test_source_file_name_is_searchable(self):
        # '2015' only appears in the file name of c1
        self.assertEqual(self.ids("2015"), ["c1"])

    def test_returns_text_and_metadata(self):
        hit = self.index.search("Burra", k=1)[0]
        self.assertEqual(hit["metadata"], {"source": "the_burra_charter_1979.pdf", "page": "1"})
        self.assertIn("Burra Charter", hit["text"])

    def test_upsert_replaces_text(self):
        self.index.add_chunks(["c3"], ["Rewritten chunk about gardens."], [{"source": "guidance.pdf", "page": "7"}])
        self.assertEqual(self.index.count(), 3)
        self.assertNotIn("c3", self.ids("conservation"))
        self.assertEqual(self.ids("gardens"), ["c3"])

    def test_delete_source(self):
        removed = self.index.delete_source("abe_goreme_national_park_2015.pdf")
        self.assertEqual(removed, 1)
        self.assertEqual(self.ids("Goreme"), [])
        self.assertEqual(self.index.count(), 2)

    def test_delete_chunk_prefix(self):
        # A workspace document's chunks are '<document id>:<n>'; 'd1:' must not touch 'd10:'
        self.index.add_chunks(["d1:0", "d1:1", "d10:0"], ["Venice lagoon flooding", "Venice tides", "Venice glass"],
                              [{"source": "venice.pdf", "page": "1"}] * 3)
        self.assertEqual(self.index.delete_chunk_prefix("d1:"), 2)
        self.assertEqual(self.ids("Venice"), ["d10:0"])
        self.assertEqual(self.index.count(), 4)
        self.assertEqual(self.index.delete_chunk_prefix(""), 0)   # never everything
        self.assertEqual(self.index.count(), 4)
        missing = KeywordIndex(os.path.join(self.tmp_dir, "does_not_exist.sqlite3"))
        self.assertEqual(missing.delete_chunk_prefix("d1:"), 0)
        self.assertFalse(missing.exists())

    def test_specific_terms_in_a_small_index(self):
        # Small index: a word counts as a name if a file name contains it
        self.assertEqual(self.index.specific_terms("What threatens Göreme?"), ["göreme"])
        self.assertEqual(self.index.specific_terms("Burra Charter"), ["burra", "charter"])
        self.assertEqual(self.index.specific_terms("conservation of historic gardens"), [])
        # Years always count, other numbers don't
        self.assertEqual(self.index.specific_terms("what happened in 1979 and 22"), ["1979"])

    def test_query_without_terms_and_missing_index(self):
        self.assertEqual(self.index.search("what is the"), [])
        missing = KeywordIndex(os.path.join(self.tmp_dir, "does_not_exist.sqlite3"))
        self.assertEqual(missing.search("Burra"), [])
        self.assertEqual(missing.delete_source("x.pdf"), 0)
        self.assertFalse(missing.exists())  # searching must not create an empty index


class SpecificTermsTests(unittest.TestCase):
    """Name detection in an index large enough for the rarity check (> SMALL_INDEX_CHUNKS chunks)."""

    @classmethod
    def setUpClass(cls):
        cls.tmp_dir = tempfile.mkdtemp()
        cls.index = KeywordIndex(os.path.join(cls.tmp_dir, "keyword_index.sqlite3"))
        ids, texts, metas = [], [], []
        for i in range(1195):  # general words, also present in file names
            ids.append(f"g{i}")
            texts.append("Conservation report on the national park management and tourism.")
            metas.append({"source": f"national_park_management_report_{i}.pdf", "page": "1"})
        for i in range(5):     # a site name: rare, and its documents are named after it
            ids.append(f"s{i}")
            texts.append("Goreme fairy chimneys are affected by erosion.")
            metas.append({"source": "pr_goreme_national_park_2014.pdf", "page": str(i)})
        ids.append("tr")       # a Turkish general word: rare in the mostly English texts, in no file name
        texts.append("Bölgede deprem riski yüksektir.")
        metas.append({"source": "misc.pdf", "page": "1"})
        cls.index.add_chunks(ids, texts, metas)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp_dir, ignore_errors=True)

    def test_site_name_is_specific(self):
        self.assertEqual(self.index.specific_terms("Göreme national park management"), ["göreme"])

    def test_general_words_are_not_specific(self):
        self.assertEqual(self.index.specific_terms("national park management and tourism"), [])

    def test_rare_word_outside_file_names_is_not_specific(self):
        self.assertEqual(self.index.specific_terms("deprem riski"), [])

    def test_year_is_specific(self):
        self.assertEqual(self.index.specific_terms("national park report 2014"), ["2014"])


if __name__ == "__main__":
    unittest.main()
