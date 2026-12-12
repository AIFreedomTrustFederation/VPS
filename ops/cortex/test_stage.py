import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from stage import stage, REPO


class StageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.bundle = self.root / 'bundle'
        self.dist = self.bundle / 'dist'
        self.dist.mkdir(parents=True)
        self.store = self.root / 'store'
        self.store.mkdir()
        self.commit = 'a' * 40
        (self.dist / 'index.html').write_text('<html>fixture</html>')
        (self.dist / 'release-marker.json').write_text(json.dumps({'commit': self.commit, 'repository': REPO}))
        (self.bundle / 'commit.txt').write_text(self.commit + '\n')
        self.report = {'schema': 'aift.public-artifact-preflight.v1', 'passed': True, 'errors': [],
                       'files': [{'path': p.name, 'size': p.stat().st_size, 'sha256': hashlib.sha256(p.read_bytes()).hexdigest()}
                                 for p in sorted(self.dist.iterdir())]}
        self.rehash()

    def rehash(self):
        raw = json.dumps(self.report).encode()
        (self.bundle / 'preflight.json').write_bytes(raw)
        self.hash = hashlib.sha256(raw).hexdigest()

    def run_stage(self):
        return stage(self.bundle, self.store, self.commit, self.hash)

    def reject(self):
        with self.assertRaises((ValueError, OSError)):
            self.run_stage()
        self.assertEqual(list(self.store.iterdir()), [])

    def test_valid(self):
        target = self.run_stage()
        self.assertEqual((target / 'index.html').read_bytes(), (self.dist / 'index.html').read_bytes())
        with self.assertRaises(ValueError):
            self.run_stage()

    def test_changed_file(self):
        (self.dist / 'index.html').write_text('changed')
        self.reject()

    def test_extra_file(self):
        (self.dist / 'secret.txt').write_text('unapproved')
        self.reject()

    def test_missing_file(self):
        (self.dist / 'index.html').unlink()
        self.reject()

    def test_wrong_commit(self):
        (self.bundle / 'commit.txt').write_text('b' * 40)
        self.reject()

    def test_wrong_report_digest(self):
        self.hash = 'f' * 64
        self.reject()

    def test_report_failure(self):
        self.report['passed'] = False
        self.rehash()
        self.reject()

    def test_symlink(self):
        (self.dist / 'index.html').unlink()
        (self.dist / 'index.html').symlink_to(self.bundle / 'commit.txt')
        self.reject()

    def test_traversal(self):
        self.report['files'][0]['path'] = '../index.html'
        self.rehash()
        self.reject()

    def test_wrong_marker(self):
        p = self.dist / 'release-marker.json'
        p.write_text(json.dumps({'commit': 'b' * 40, 'repository': REPO}))
        item = next(f for f in self.report['files'] if f['path'] == p.name)
        item.update(size=p.stat().st_size, sha256=hashlib.sha256(p.read_bytes()).hexdigest())
        self.rehash()
        self.reject()


if __name__ == '__main__':
    unittest.main()
