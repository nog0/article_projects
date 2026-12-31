"""Journal identity from PubMed XML through the shared stage 2/3 archive."""

import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from xml.etree import ElementTree as ET

from oa_archive import archive_pdf, load_citations, open_catalog, write_citation_csv
from pubmed_fetch import _parse_record, write_csv


class JournalTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.pdf = self.root / "article.pdf"
        self.pdf.write_bytes(b"%PDF-1.4\nTest\n%%EOF\n")
        self.sources = self.root / "papers"

    def record(self, pmid, journal, nlm_id):
        article = ET.fromstring(f"""
            <PubmedArticle><MedlineCitation>
              <PMID>{pmid}</PMID>
              <Article>
                <Journal><Title>{journal}</Title></Journal>
                <ArticleTitle>Same title</ArticleTitle>
                <AuthorList><Author><LastName>Chan</LastName></Author></AuthorList>
              </Article>
              <MedlineJournalInfo><NlmUniqueID>{nlm_id}</NlmUniqueID></MedlineJournalInfo>
            </MedlineCitation></PubmedArticle>""")
        return _parse_record(article)

    def store(self, row):
        return archive_pdf(self.sources, row, "test", pdf=self.pdf, version="published",
                           url="https://example.org/paper", serial_no=row["pmid"])

    def test_pipeline_and_collisions(self):
        records = [self.record("1", "Alpha: Research", "00123R"),
                   self.record("2", "Alpha/ Research", "00888"),
                   self.record("3", "Alpha Res", "00123R")]
        citations = self.root / "pubmed.csv"
        write_csv({"records": records}, citations)
        rows, fields, inputs = load_citations(citations)
        self.assertEqual([r["nlm_id"] for r in rows], ["00123R", "00888", "00123R"])
        report = self.root / "missing.csv"
        write_citation_csv(report, fields, [values for _, values in inputs[1:]])
        first = self.store(rows[0])
        other, alias = map(self.store, load_citations(report)[0])
        self.assertEqual(Path(first["path"]).parts[0], Path(alias["path"]).parts[0])
        self.assertEqual(Path(other["path"]).parts[0], "Alpha_ Research [00888]")
        with open_catalog(self.sources) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM journals").fetchone()[0], 2)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
            for nlm_id, name, data in db.execute("SELECT nlm_id,directory,result FROM papers JOIN journals USING(nlm_id)"):
                paper = json.loads(data)
                self.assertEqual(paper["nlm_id"], nlm_id)
                self.assertEqual(Path(paper["path"]).parts[0], name)

    def test_concurrent_aliases_use_one_directory(self):
        rows = [self.record(str(i), f"Journal alias {i}", "0012345") for i in range(1, 7)]
        with ThreadPoolExecutor(max_workers=3) as pool:
            paths = [Path(record["path"]) for record in pool.map(self.store, rows)]
        self.assertEqual(len({path.parts[0] for path in paths}), 1)
        self.assertEqual(len(set(paths)), len(rows))

    def test_citation_only_identity_uses_journal_id(self):
        records = [self.record("1", "First", "123"), self.record("2", "First", "456"),
                   self.record("3", "Different abbreviation", "123")]
        for record in records:
            record["pmid"] = ""
        csv_path = self.root / "citations.csv"
        write_csv({"records": records}, csv_path)
        rows, _, original = load_citations(csv_path)
        self.assertEqual(len(rows), 2)
        self.assertEqual([item for item, _ in original], [1, 2, 1])
