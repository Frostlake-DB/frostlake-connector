"""Scanner tests: where the facade's %s binding and statement splitting read a token
whole, as the engine's lexer does. No server needed.

    python3 test/test_scanner.py
"""

import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
# Prefer a frostlake-python checkout sitting beside this repo, as test_facade.py does.
DRIVER = ROOT.parent / "frostlake-python"
if DRIVER.is_dir():
    sys.path.insert(0, str(DRIVER))

from frostlake_connector import _bind_pyformat, _split_statements  # noqa: E402


class ScannerTest(unittest.TestCase):

    def test_an_unquoted_file_url_is_one_token(self):
        # FILE_URL runs to a blank, a quote, a comma, a semicolon or a closing
        # parenthesis, so the // inside it starts no comment.
        self.assertEqual("PUT file:///tmp/a.csv @st AUTO_COMPRESS = 7",
                         _bind_pyformat("PUT file:///tmp/a.csv @st AUTO_COMPRESS = %s", (7,)))
        self.assertEqual(["PUT file:///tmp/a.csv @st", "USE SCHEMA s"],
                         _split_statements("PUT file:///tmp/a.csv @st; USE SCHEMA s"))
        # Only a scheme of the lexer's opens a URL: in myfile:// the // is a comment.
        self.assertEqual("SELECT myfile:// %s", _bind_pyformat("SELECT myfile:// %s", (7,)))

    def test_a_backtick_name_is_one_name(self):
        self.assertEqual("SELECT `a%sb`, `a--b`, 7",
                         _bind_pyformat("SELECT `a%sb`, `a--b`, %s", (7,)))
        self.assertEqual(["SELECT `a;b`", "SELECT 2"], _split_statements("SELECT `a;b`; SELECT 2"))
        # A backtick that opens no name is a character of its own.
        self.assertEqual("SELECT ` 7", _bind_pyformat("SELECT ` %s", (7,)))

    def test_a_session_variable_then_a_body(self):
        # $v is SESSION_VAR_REF, so $v$$…$$ is $v and then a $$ body.
        self.assertEqual("SELECT $v$$ %s $$, 7", _bind_pyformat("SELECT $v$$ %s $$, %s", (7,)))
        self.assertEqual(["SELECT $v$$ ; $$", "SELECT 2"],
                         _split_statements("SELECT $v$$ ; $$; SELECT 2"))

    def test_a_number_then_a_body(self):
        # 1e5 and 0x1F are one token each, so the $$ after them opens a body.
        self.assertEqual("SELECT 1e5$$ %s $$, 0x1F$$ %s $$, 7",
                         _bind_pyformat("SELECT 1e5$$ %s $$, 0x1F$$ %s $$, %s", (7,)))
        # A digit before a name is a number, and the name is read whole.
        self.assertEqual("SELECT 1x$$b, 7", _bind_pyformat("SELECT 1x$$b, %s", (7,)))


if __name__ == "__main__":
    unittest.main()
